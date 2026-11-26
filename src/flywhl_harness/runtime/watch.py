"""文件变更推送：ProjectWatcher 盯一个项目目录，FileEvents 管 SSE 客户端、订阅和分发。

- **两种监听**：装了 ``watchfiles``（可选 extra ``[ide]``）时递归监听（macOS 是 FSEvents，Linux 是 inotify），去抖 100ms；
  没装、或者监听起不来（inotify watch 数用完之类）时退回轮询：已订阅的目录每 2 秒 scandir 一次，打开的文件每 1 秒 stat 一次。
- **来源**：2 秒内控制台写过的路径记为 ``human``；项目里有活动 Run 时记为 ``agent``；其余记为 ``external``。
  这只是给界面的提示（“agent 刚改了这个文件”），不参与任何权限判断。
- **订阅**：客户端（一个浏览器页面）先连 ``GET /api/events?client=<cid>``，再 ``POST /api/events/{cid}/subscribe``
  报上每个项目展开的目录和打开的文件（整份替换）。只推送订阅范围内的变更：目录的直接子项、订阅的文件本身。
- **生命周期**：断线后订阅保留一段宽限期（刷新页面、网络抖动重连时不用重新订阅），过期就清掉；没有任何订阅的项目，
  它的 watcher 立刻停掉。所以反复订阅、断线重连都不会让 watcher 和任务越积越多（有测试）。
- **不推送的东西**：``.git/`` 内部、harness 自己的数据（``.flywhl/`` 里除了 config.toml 和 skills/）、原子写的临时文件。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

try:   # 可选依赖：没装时退回轮询
    import watchfiles
except ImportError:   # pragma: no cover - 取决于是否装了 [ide]
    watchfiles = None

from .files import FileError, add_listener, files_for, norm_rel, remove_listener

if TYPE_CHECKING:
    from .projects import HarnessPool

CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")
MAX_DIRS, MAX_FILES = 2000, 500
QUEUE_SIZE = 512
_CLOSE = object()
_IGNORE_FILES = (".gitignore", ".git/info/exclude")


def native_available() -> bool:
    return watchfiles is not None


def _skip(rel: str) -> bool:
    """不推送：.git 内部、harness 数据、原子写的临时文件。"""
    parts = rel.split("/")
    if parts[-1].endswith(".flywhl-tmp"):
        return True
    for i, seg in enumerate(parts):
        if seg == ".git" and rel != ".git/info/exclude":
            return True
        if seg == ".flywhl" and i + 1 < len(parts) and parts[i + 1] not in ("config.toml", "skills"):
            return True
    return False


class ProjectWatcher:
    """监听一个项目根。``emit`` 收到 ``[(相对路径, added|removed|modified), ...]``；``targets`` 给轮询模式报订阅范围。"""

    def __init__(self, root: str | Path, emit: Callable[[list[tuple[str, str]]], None], *,
                 targets: Callable[[], tuple[set[str], set[str]]], force_poll: bool = False, debounce_ms: int = 100,
                 dir_interval: float = 2.0, file_interval: float = 1.0):
        self.root = Path(root).resolve()
        self.emit = emit
        self.targets = targets
        self.force_poll = force_poll
        self.debounce_ms = debounce_ms
        self.dir_interval, self.file_interval = dir_interval, file_interval
        self.mode = "poll" if force_poll or watchfiles is None else "watchfiles"
        self.fallback_reason: str | None = None if watchfiles is not None or force_poll else "没有安装 watchfiles"
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name=f"watch:{self.root}")

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task

    def _rel(self, path: str) -> str | None:
        try:
            r = Path(path).relative_to(self.root).as_posix()
        except ValueError:
            return None
        return None if r in ("", ".") else r

    async def _run(self) -> None:
        if self.mode == "watchfiles":
            try:
                await self._native()
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:   # inotify watch 用完、FSEvents 起不来：降级，不让推送整个失效
                self.mode, self.fallback_reason = "poll", f"监听失败，改为轮询：{e}"
        await self._poll()

    async def _native(self) -> None:
        kinds = {watchfiles.Change.added: "added", watchfiles.Change.modified: "modified",
                 watchfiles.Change.deleted: "removed"}

        def keep(_change: Any, path: str) -> bool:
            rel = self._rel(path)
            return rel is not None and not _skip(rel)

        async for batch in watchfiles.awatch(self.root, stop_event=self._stop, debounce=self.debounce_ms, step=50,
                                             watch_filter=keep, ignore_permission_denied=True, recursive=True):
            out = []
            for change, path in batch:
                rel = self._rel(path)
                if rel is not None:
                    out.append((rel, kinds.get(change, "modified")))
            if out:
                self.emit(out)

    def _scan(self, dirs: set[str], files: set[str], dir_state: dict, file_state: dict, scan_dirs: bool) -> list:
        changes: list[tuple[str, str]] = []
        if scan_dirs:
            for d in list(dir_state):
                if d not in dirs:
                    del dir_state[d]
            for d in dirs:
                now: dict[str, tuple[bool, int, int]] = {}
                try:
                    with os.scandir(self.root / d if d else self.root) as it:
                        for e in it:
                            try:
                                st = e.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            now[e.name] = (e.is_dir(follow_symlinks=False), st.st_size, st.st_mtime_ns)
                except OSError:
                    now = {}
                old = dir_state.get(d)
                dir_state[d] = now
                if old is None:
                    continue   # 第一次扫：只记下基线
                for name in now.keys() - old.keys():
                    changes.append((f"{d}/{name}" if d else name, "added"))
                for name in old.keys() - now.keys():
                    changes.append((f"{d}/{name}" if d else name, "removed"))
                for name in now.keys() & old.keys():
                    if now[name] != old[name] and not now[name][0]:
                        changes.append((f"{d}/{name}" if d else name, "modified"))
        for f in list(file_state):
            if f not in files:
                del file_state[f]
        for f in files:
            try:
                st = (self.root / f).stat()
                cur: tuple | None = (st.st_size, st.st_mtime_ns)
            except OSError:
                cur = None
            if f in file_state and file_state[f] != cur:
                changes.append((f, "removed" if cur is None else "added" if file_state[f] is None else "modified"))
            file_state[f] = cur
        return [c for c in changes if not _skip(c[0])]

    async def _poll(self) -> None:
        dir_state: dict[str, dict] = {}
        file_state: dict[str, tuple | None] = {}
        last_dirs = 0.0
        while not self._stop.is_set():
            dirs, files = self.targets()
            now = time.monotonic()
            scan_dirs = now - last_dirs >= self.dir_interval
            if scan_dirs:
                last_dirs = now
            changes = await asyncio.to_thread(self._scan, set(dirs), set(files), dir_state, file_state, scan_dirs)
            if changes:
                self.emit(list(dict.fromkeys(changes)))   # 目录扫描和文件 stat 可能报同一条：去重
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), min(self.file_interval, self.dir_interval))


@dataclass
class Client:
    cid: str
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(QUEUE_SIZE))
    subs: dict[str, tuple[set[str], set[str]]] = field(default_factory=dict)
    gen: int = 0
    connected: bool = False
    gone_at: float | None = None

    def put(self, msg: dict | object) -> None:
        try:
            self.queue.put_nowait(msg)
        except asyncio.QueueFull:   # 客户端读得太慢：清空积压，让它整体刷新，而不是无限占内存
            while not self.queue.empty():
                self.queue.get_nowait()
            self.queue.put_nowait(msg if msg is _CLOSE else {"type": "lagged"})


class FileEvents:
    """SSE 客户端与项目 watcher 的登记处。一个应用一个。"""

    def __init__(self, pool: HarnessPool, *, grace: float = 30.0, force_poll: bool = False,
                 clock: Callable[[], float] = time.monotonic, **watcher_opts: Any):
        self.pool = pool
        self.grace = grace
        self.force_poll = force_poll
        self.clock = clock
        self.watcher_opts = watcher_opts
        self.clients: dict[str, Client] = {}
        self.watchers: dict[str, ProjectWatcher] = {}
        self._reaper: asyncio.Task | None = None
        pool.listeners.append(self._project_event)
        add_listener(self._service_changed)   # 控制台自己写的文件：不等 watcher，写完立刻推

    @property
    def mode(self) -> str:
        return "poll" if self.force_poll or watchfiles is None else "watchfiles"

    # ------------------------------------------------------------------ 客户端
    def connect(self, cid: str) -> tuple[Client, int]:
        if not CLIENT_ID.fullmatch(cid):
            raise FileError(400, "invalid", "client 必须是 8–64 位字母、数字、- 或 _")
        c = self.clients.get(cid)
        if c is None:
            c = self.clients[cid] = Client(cid)
        elif c.connected:
            c.put(_CLOSE)   # 同一个 cid 又连了一次（重连抢在旧连接断开之前）：旧的流让位
            c.queue = asyncio.Queue(QUEUE_SIZE)
        c.gen += 1
        c.connected, c.gone_at = True, None
        self._ensure_reaper()
        return c, c.gen

    def disconnect(self, c: Client, gen: int) -> None:
        if c.gen == gen and self.clients.get(c.cid) is c:
            c.connected, c.gone_at = False, self.clock()

    def close_client(self, cid: str) -> None:
        """结束这个客户端当前的流（测试与关停用）；订阅照宽限期保留。"""
        c = self.clients.get(cid)
        if c is not None and c.connected:
            c.put(_CLOSE)

    async def subscribe(self, cid: str, pid: str, dirs: list[str], files: list[str]) -> dict[str, Any]:
        c = self.clients.get(cid)
        if c is None:
            raise FileError(404, "no_client", "没有这个事件客户端：先连接 /api/events")
        if self.pool.project(pid) is None:
            raise FileError(404, "not_found", f"项目不存在：{pid}")
        if len(dirs) > MAX_DIRS or len(files) > MAX_FILES:
            raise FileError(400, "too_many", f"一次最多订阅 {MAX_DIRS} 个目录、{MAX_FILES} 个文件")
        d, f = {norm_rel(x) for x in dirs}, {norm_rel(x) for x in files}
        if d or f:
            c.subs[pid] = (d, f)
        else:
            c.subs.pop(pid, None)
        await self._sync()
        w = self.watchers.get(pid)
        return {"pid": pid, "dirs": len(d), "files": len(f), "mode": w.mode if w else self.mode,
                "fallback_reason": w.fallback_reason if w else None}

    def _ensure_reaper(self) -> None:
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.create_task(self._reap_loop(), name="file-events-reaper")

    async def _reap_loop(self) -> None:
        while True:
            await asyncio.sleep(max(0.05, min(5.0, self.grace / 2)))
            await self.reap()
            if not self.clients:
                return   # 没有客户端就不必再巡检；下次连接时重新起

    async def reap(self) -> None:
        now = self.clock()
        for cid, c in list(self.clients.items()):
            if not c.connected and c.gone_at is not None and now - c.gone_at >= self.grace:
                del self.clients[cid]
        await self._sync()

    # ------------------------------------------------------------------ watcher
    def _targets(self, pid: str) -> tuple[set[str], set[str]]:
        dirs: set[str] = set()
        files: set[str] = set()
        for c in self.clients.values():
            sub = c.subs.get(pid)
            if sub:
                dirs |= sub[0]
                files |= sub[1]
        return dirs, files

    async def _sync(self) -> None:
        wanted = {pid for c in self.clients.values() for pid in c.subs}
        for pid in list(self.watchers):
            if pid not in wanted or self.pool.project(pid) is None:
                await self.watchers.pop(pid).stop()
        for pid in wanted - self.watchers.keys():
            p = self.pool.project(pid)
            if p is None:
                continue
            w = ProjectWatcher(p.root, lambda ch, pid=pid: self._changes(pid, ch), targets=lambda pid=pid: self._targets(pid),
                               force_poll=self.force_poll, **self.watcher_opts)
            self.watchers[pid] = w
            w.start()

    def _changes(self, pid: str, changes: list[tuple[str, str]]) -> None:
        h = self.pool.opened(pid)
        svc = files_for(h) if h is not None else None
        busy = h is not None and self.pool.busy(h)
        ignore_changed = any(rel.endswith(_IGNORE_FILES) for rel, _ in changes)
        if ignore_changed and svc is not None:
            svc.invalidate_ignore()
        p = self.pool.project(pid)
        root = Path(p.root) if p is not None else None
        # 同一批里一个路径可能既删除又新建（git 检出、快照回滚、先删后写的保存）。watchfiles 给的是无序集合，
        # 分不出先后：合成一条，按磁盘上现在的状态定——还在是 modified，不在是 removed。不合并的话界面会把
        # 刚写回来的文件标成“已删除”
        merged: dict[str, str] = {}
        for rel, kind in changes:
            merged[rel] = kind if merged.get(rel, kind) == kind else "mixed"
        out = []
        for rel, kind in merged.items():
            origin = "human" if svc is not None and svc.recent_human(rel) else "agent" if busy else "external"
            size = mtime = None
            if kind != "removed" and root is not None:
                with contextlib.suppress(OSError):
                    st = (root / rel).lstat()
                    size, mtime = st.st_size, st.st_mtime_ns
            if kind == "mixed":
                kind = "removed" if size is None else "modified"
            out.append({"path": rel, "kind": kind, "origin": origin, "size": size, "mtime_ns": mtime})
        for c in self.clients.values():
            sub = c.subs.get(pid)
            if not sub:
                continue
            dirs, files = sub
            mine = [x for x in out if x["path"] in files or x["path"] in dirs or x["path"].rpartition("/")[0] in dirs]
            if mine or ignore_changed:
                c.put({"type": "fs", "pid": pid, "changes": mine, "ignore_changed": ignore_changed})

    def _service_changed(self, root: Path, changes: list[tuple[str, str]]) -> None:
        from .projects import project_id

        pid = project_id(root)
        if any(pid in c.subs for c in self.clients.values()):
            self._changes(pid, changes)

    def _project_event(self, pid: str, event: str) -> None:
        for c in self.clients.values():
            c.put({"type": "project", "pid": pid, "event": event})

    def end_streams(self) -> None:
        """让所有推送流结束（服务开始关停时）：浏览器之后会自己重连"""
        for c in self.clients.values():
            if c.connected:
                c.put(_CLOSE)

    async def aclose(self) -> None:
        if self._reaper is not None:
            self._reaper.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reaper
        self.end_streams()
        for w in list(self.watchers.values()):
            await w.stop()
        self.watchers.clear()
        with contextlib.suppress(ValueError):
            self.pool.listeners.remove(self._project_event)
        remove_listener(self._service_changed)


__all__ = ["CLIENT_ID", "Client", "FileEvents", "ProjectWatcher", "native_available"]
