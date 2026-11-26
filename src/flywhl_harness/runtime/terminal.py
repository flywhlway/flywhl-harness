"""集成终端：控制台里给人用的宿主 shell（伪终端）。

只给人用：不注册任何 agent 工具，agent 没有入口能写终端；这是用户自己的 shell，所以环境变量不剥离密钥。

起进程
------
``pty.fork()`` 会绕过测试里替换 ``subprocess.Popen`` 的执行绊线，``preexec_fn`` 在多线程下 fork 不安全。
所以用 ``Popen`` 起一个辅助 Python：它把 stdin（伪终端从端）设成控制终端，再 exec 成 shell。
``start_new_session`` 让 shell 自成一个会话和进程组，关的时候按进程组发信号。

输出
----
读循环每次最多读 64KB，写进 256KB 的环形缓冲，按累计字节偏移编号；页面刷新、断线重连时按偏移补发。
每个订阅者（一条 WebSocket）攒够 32KB 或等 8ms 发一批，处理完要回 ack。某个订阅者未确认的数据超过 512KB、
或者还没发出去的数据快要被环形缓冲覆盖时，暂停读主端：背压一路传回进程，输出不丢。

生命周期
--------
页面断开不杀进程；没有订阅者满 30 分钟发 SIGHUP；进程退出后缓冲再留 5 分钟；全局最多 10 个；
关闭时先对进程组 SIGHUP，宽限期后 SIGKILL。日志只记打开、关闭、退出，不记内容。
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import logging
import os
import pwd
import secrets
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
from pathlib import Path
from typing import Any, Sequence

log = logging.getLogger("flywhl.terminal")

RING = 256 * 1024          # 回放缓冲
READ_CHUNK = 64 * 1024     # 每次从主端读多少
FRAME = 64 * 1024          # 每个 WebSocket 帧最多多少字节
FLUSH_BYTES = 32 * 1024    # 攒够这么多立刻发
FLUSH_DELAY = 0.008        # 否则最多等 8ms
MAX_UNACKED = 512 * 1024   # 某个订阅者没确认的超过这个数就停读
MAX_BEHIND = 192 * 1024    # 某个订阅者还没发出去的超过这个数也停读（环形缓冲 256KB，留出余量免得被覆盖）
MAX_INPUT = 1024 * 1024    # 进程不读 stdin 时最多替它攒多少输入
IDLE_HUP = 30 * 60
KEEP_EXITED = 5 * 60
MAX_TERMINALS = 10
KILL_GRACE = 2.0
SHUTDOWN_GRACE = 3.0

# 辅助进程：把 stdin（伪终端从端）设成控制终端，再 exec 成 shell
_HELPER = "import os,sys,fcntl,termios; fcntl.ioctl(0, termios.TIOCSCTTY, 0); os.execvp(sys.argv[1], sys.argv[1:])"


class TerminalError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def default_shell() -> list[str]:
    """登录 shell：取 pwd 条目里的，没有就依次用 /bin/zsh、/bin/bash、/bin/sh。"""
    try:
        sh = pwd.getpwuid(os.getuid()).pw_shell
    except KeyError:
        sh = ""
    for cand in (sh, "/bin/zsh", "/bin/bash", "/bin/sh"):
        if cand and os.path.isabs(cand) and os.access(cand, os.X_OK):
            return [cand, "-l"]
    raise TerminalError(500, "找不到可用的 shell")


def shell_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """复制宿主的环境变量（人自己的终端，不剥离密钥），再补上终端相关的几项。"""
    env = dict(os.environ if base is None else base)
    env.pop("NO_COLOR", None)
    env.update(TERM="xterm-256color", COLORTERM="truecolor", TERM_PROGRAM="flywhl")
    if not any(env.get(k) for k in ("LC_ALL", "LC_CTYPE", "LANG")):
        env["LANG"] = "en_US.UTF-8"
    return env


def clamp_size(v: Any, default: int) -> int:
    try:
        return max(1, min(1000, int(v)))
    except (TypeError, ValueError):
        return default


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


class Subscriber:
    """一条连接（WebSocket）的读取进度。pos：下一个要发的字节偏移；unacked：发了但还没确认的字节数。"""

    def __init__(self, term: "Terminal", pos: int):
        self.term = term
        self.pos = pos
        self.unacked = 0
        self.wake = asyncio.Event()
        self.wake.set()

    def take(self, limit: int = FRAME) -> tuple[bytes, bool]:
        """取下一批要发的数据。第二项为真表示掉队了（要的数据已经被环形缓冲覆盖），pos 已经跳到缓冲开头。"""
        t = self.term
        lagged = self.pos < t.start
        if lagged:
            self.pos = t.start
        i = self.pos - t.start
        data = bytes(t.buf[i:i + limit])
        self.pos += len(data)
        self.unacked += len(data)
        t._check_pause()
        return data, lagged

    def pending(self) -> int:
        return self.term.offset - self.pos

    def ack(self, n: Any) -> None:
        try:
            n = max(0, int(n))
        except (TypeError, ValueError):
            return
        self.unacked = max(0, self.unacked - n)
        self.wake.set()   # 发送端可能正因为没确认的太多而停着
        self.term._maybe_resume()

    def close(self) -> None:
        self.term._unsubscribe(self)


class Terminal:
    def __init__(self, tid: str, project: str, root: Path, cwd: Path, argv: Sequence[str], env: dict[str, str],
                 cols: int, rows: int):
        self.tid, self.project, self.root, self.cwd = tid, project, root, cwd
        self.argv, self.env = list(argv), env
        self.cols, self.rows = cols, rows
        self.title = cwd.name or str(cwd)
        self.buf = bytearray()
        self.offset = 0                     # 累计输出的字节数
        self.subs: set[Subscriber] = set()
        self.created = time.time()
        self.detached_at = time.monotonic()  # 最后一个订阅者离开的时间
        self.exit: dict[str, Any] | None = None
        self.exited_at: float | None = None
        self.closed = False                  # 主端已关、不会再有输出
        self.master = -1
        self.proc: subprocess.Popen | None = None
        self._reading = False
        self._eof = False
        self._inbuf = bytearray()
        self._writing = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._done = asyncio.Event()
        self._kill_timer: asyncio.TimerHandle | None = None

    @property
    def start(self) -> int:
        return self.offset - len(self.buf)

    @property
    def alive(self) -> bool:
        return self.exit is None

    def info(self) -> dict[str, Any]:
        rel = os.path.relpath(self.cwd, self.root)
        return {"tid": self.tid, "title": self.title, "cwd": "" if rel == "." else rel, "cols": self.cols, "rows": self.rows,
                "pid": self.proc.pid if self.proc else None, "alive": self.alive, "exit": self.exit,
                "created": self.created, "offset": self.offset, "attached": len(self.subs)}

    # ------------------------------------------------------------------ 进程
    def spawn(self) -> None:
        self._loop = asyncio.get_running_loop()
        master, slave = os.openpty()
        try:
            _set_winsize(slave, self.rows, self.cols)
            self.proc = subprocess.Popen([sys.executable, "-I", "-S", "-c", _HELPER, *self.argv],
                                         stdin=slave, stdout=slave, stderr=slave, cwd=self.cwd, env=self.env,
                                         start_new_session=True, close_fds=True)
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        os.set_blocking(master, False)
        self.master = master
        self._resume()
        # 等进程退出用单独的线程：默认线程池还要给文件读写用，十个终端各占一个会把它占满
        threading.Thread(target=self._wait, name=f"terminal-{self.tid}", daemon=True).start()

    def _wait(self) -> None:
        assert self.proc is not None
        rc = self.proc.wait()
        with contextlib.suppress(RuntimeError):   # 事件循环已经关了
            assert self._loop is not None
            self._loop.call_soon_threadsafe(self._on_exit, rc)

    def _on_exit(self, rc: int) -> None:
        self.exit = {"code": rc if rc >= 0 else None, "signal": -rc if rc < 0 else None}
        self.exited_at = time.monotonic()
        if self._kill_timer:
            self._kill_timer.cancel()
        log.info("终端 %s 退出：%s", self.tid, self.exit)
        # 留一点时间把最后的输出读完，再关主端（还占着从端的后台进程会收到挂断）
        assert self._loop is not None
        self._loop.call_later(0.15, self._finish)

    def _finish(self) -> None:
        if self.closed:
            return
        if self.master >= 0:
            for _ in range(16):   # 退出前最后的输出：最多再读 1MB
                try:
                    data = os.read(self.master, READ_CHUNK)
                except (BlockingIOError, OSError):
                    break
                if not data:
                    break
                self._append(data)
            self._pause()
            if self._writing:
                with contextlib.suppress(Exception):
                    self._loop.remove_writer(self.master)   # type: ignore[union-attr]
            with contextlib.suppress(OSError):
                os.close(self.master)
            self.master = -1
        self.closed = True
        self._done.set()
        for s in self.subs:
            s.wake.set()

    # ------------------------------------------------------------------ 读
    def _resume(self) -> None:
        if self._reading or self._eof or self.master < 0:
            return
        assert self._loop is not None
        self._loop.add_reader(self.master, self._on_readable)
        self._reading = True

    def _pause(self) -> None:
        if not self._reading:
            return
        assert self._loop is not None
        with contextlib.suppress(Exception):
            self._loop.remove_reader(self.master)
        self._reading = False

    def _on_readable(self) -> None:
        try:
            data = os.read(self.master, READ_CHUNK)
        except BlockingIOError:
            return
        except OSError:   # Linux：从端都关了时是 EIO
            data = b""
        if not data:
            self._eof = True
            self._pause()
            return
        self._append(data)

    def _append(self, data: bytes) -> None:
        self.buf += data
        if len(self.buf) > RING:
            del self.buf[:len(self.buf) - RING]
        self.offset += len(data)
        for s in self.subs:
            s.wake.set()
        self._check_pause()

    def _blocked(self) -> bool:
        return any(s.unacked > MAX_UNACKED or s.pending() > MAX_BEHIND for s in self.subs)

    def _check_pause(self) -> None:
        if self._reading and self._blocked():
            self._pause()

    def _maybe_resume(self) -> None:
        if not self._reading and not self._blocked():
            self._resume()

    # ------------------------------------------------------------------ 订阅
    def subscribe(self, from_offset: int | None) -> Subscriber:
        """from_offset：客户端已经收到的字节数（重连补发）；None 表示从缓冲开头回放。"""
        pos = self.start if from_offset is None or from_offset < 0 else min(from_offset, self.offset)
        s = Subscriber(self, pos)
        self.subs.add(s)
        return s

    def _unsubscribe(self, s: Subscriber) -> None:
        self.subs.discard(s)
        if not self.subs:
            self.detached_at = time.monotonic()
        self._maybe_resume()

    # ------------------------------------------------------------------ 写与尺寸
    def write(self, data: bytes) -> None:
        if self.closed or self.master < 0 or not data:
            return
        if len(self._inbuf) + len(data) > MAX_INPUT:
            raise TerminalError(429, "输入太多，终端里的程序没有在读")
        self._inbuf += data
        self._flush_input()

    def _flush_input(self) -> None:
        while self._inbuf and self.master >= 0:
            try:
                n = os.write(self.master, self._inbuf[:FRAME])
            except BlockingIOError:
                break
            except OSError:
                self._inbuf.clear()
                break
            del self._inbuf[:n]
        assert self._loop is not None
        if self._inbuf and not self._writing and self.master >= 0:
            self._loop.add_writer(self.master, self._flush_input)
            self._writing = True
        elif not self._inbuf and self._writing:
            with contextlib.suppress(Exception):
                self._loop.remove_writer(self.master)
            self._writing = False

    def resize(self, cols: Any, rows: Any) -> None:
        self.cols, self.rows = clamp_size(cols, self.cols), clamp_size(rows, self.rows)
        if self.master >= 0:
            with contextlib.suppress(OSError):
                _set_winsize(self.master, self.rows, self.cols)   # 内核随后给前台进程组发 SIGWINCH

    # ------------------------------------------------------------------ 结束
    def _signal(self, sig: int) -> None:
        if self.proc is None or self.exit is not None:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):   # 进程组刚好走完：macOS 报 PermissionError
            os.killpg(self.proc.pid, sig)

    def hangup(self, grace: float = KILL_GRACE) -> None:
        """先 SIGHUP，宽限期后还没退就对进程组 SIGKILL。"""
        self._signal(signal.SIGHUP)
        if self.exit is None and self._kill_timer is None and self._loop is not None:
            self._kill_timer = self._loop.call_later(grace, self._signal, signal.SIGKILL)

    async def wait_closed(self, timeout: float | None = None) -> bool:
        try:
            await asyncio.wait_for(self._done.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False


class TerminalManager:
    """所有项目的终端（全局上限 10 个）。``shell`` / ``env`` 只给测试用：默认是登录 shell 与宿主环境。"""

    def __init__(self, *, limit: int = MAX_TERMINALS, idle: float = IDLE_HUP, keep: float = KEEP_EXITED,
                 shell: Sequence[str] | None = None, env: dict[str, str] | None = None, tick: float = 30):
        self.limit, self.idle, self.keep, self.tick = limit, idle, keep, tick
        self.shell, self.env = shell, env
        self.terms: dict[str, Terminal] = {}
        self._reaper: asyncio.Task | None = None

    def _prune(self) -> None:
        now = time.monotonic()
        for tid, t in list(self.terms.items()):
            if t.closed and t.exited_at is not None and now - t.exited_at > self.keep:
                del self.terms[tid]

    async def create(self, project: str, root: Path, cwd: str | None = None, cols: Any = 80, rows: Any = 24) -> Terminal:
        self._prune()
        if sum(1 for t in self.terms.values() if t.alive) >= self.limit:
            raise TerminalError(429, f"最多同时开 {self.limit} 个终端，先关掉一些")
        base = Path(os.path.realpath(root))
        where = Path(os.path.realpath(base / (cwd or "")))
        if where != base and base not in where.parents:
            raise TerminalError(400, "终端的工作目录要在项目里面")
        if not where.is_dir():
            raise TerminalError(400, f"{cwd or '.'} 不是目录")
        argv = list(self.shell) if self.shell else default_shell()
        tid = "t_" + secrets.token_hex(6)
        t = Terminal(tid, project, base, where, argv, shell_env(self.env), clamp_size(cols, 80), clamp_size(rows, 24))
        try:
            t.spawn()
        except OSError as e:
            raise TerminalError(500, f"启动 shell 失败：{e}") from None
        self.terms[tid] = t
        log.info("打开终端 %s（项目 %s，pid %s）", tid, project, t.proc.pid if t.proc else None)
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.create_task(self._reap_loop())
        return t

    def get(self, project: str, tid: str) -> Terminal:
        t = self.terms.get(tid)
        if t is None or t.project != project:
            raise TerminalError(404, "终端不存在或已经回收")
        return t

    def count(self, project: str) -> int:
        """这个项目里还活着的终端数（项目列表显示，移除项目前检查）"""
        return sum(1 for t in self.terms.values() if t.project == project and t.alive)

    def list(self, project: str) -> list[dict[str, Any]]:
        self._prune()
        return [t.info() for t in sorted(self.terms.values(), key=lambda x: x.created) if t.project == project]

    async def close(self, project: str, tid: str) -> None:
        t = self.get(project, tid)
        t.hangup()
        await t.wait_closed(KILL_GRACE + 2)
        self.terms.pop(tid, None)
        log.info("关闭终端 %s", tid)

    async def _reap_loop(self) -> None:
        while self.terms:
            await asyncio.sleep(self.tick)
            now = time.monotonic()
            for t in list(self.terms.values()):
                if t.alive and not t.subs and now - t.detached_at > self.idle:
                    log.info("终端 %s 没人看着超过 %d 秒，挂断", t.tid, self.idle)
                    t.hangup()
            self._prune()

    async def aclose(self) -> None:
        """服务关停：所有进程组先 SIGHUP，3 秒后还在的 SIGKILL，等进程都退出、主端都关掉。"""
        if self._reaper:
            self._reaper.cancel()
        terms = list(self.terms.values())
        for t in terms:
            t.hangup(SHUTDOWN_GRACE)
        await asyncio.gather(*(t.wait_closed(SHUTDOWN_GRACE + 2) for t in terms))
        for t in terms:   # 进程已退出但主端还没关（事件循环来不及处理）的，在这里收尾
            if not t.closed and t.exit is not None:
                t._finish()
        self.terms.clear()


__all__ = ["MAX_TERMINALS", "Subscriber", "Terminal", "TerminalError", "TerminalManager", "clamp_size", "default_shell",
           "shell_env"]
