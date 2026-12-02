"""集成终端：伪终端进程、回放缓冲、背压、生命周期，以及经过真实 uvicorn 的 WebSocket 全链路。

载荷约定：会真正在 shell 里执行的只有无害哨兵（往隔离的 TMPDIR 里 touch 一个标记文件）和只读命令
（echo、stty size、pwd、head 读 /dev/zero 再 tr）。shell 用 /bin/sh、不加 -l，HOME、TMPDIR、工作目录都在 tmp_path 里。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from flywhl_harness.runtime.terminal import MAX_BEHIND, RING, TerminalError, TerminalManager, clamp_size, default_shell, shell_env

from .conftest import make_harness

pytestmark = pytest.mark.skipif(os.name != "posix", reason="伪终端只在 POSIX 上有")

TOKEN = "k" * 24
SENTINEL = b'touch "$TMPDIR/flywhl-sentinel"\r'


@pytest.fixture
def iso(tmp_path: Path) -> SimpleNamespace:
    home, tmp, root = tmp_path / "term-home", tmp_path / "term-tmp", tmp_path / "proj"
    for d in (home, tmp, root / "sub"):
        d.mkdir(parents=True)
    env = {"HOME": str(home), "TMPDIR": str(tmp), "PATH": "/usr/bin:/bin", "PS1": "$ ", "LC_ALL": "C", "NO_COLOR": "1"}
    return SimpleNamespace(home=home, tmp=tmp, root=root, env=env, sentinel=tmp / "flywhl-sentinel")


@pytest.fixture
async def mgr(iso):
    m = TerminalManager(shell=["/bin/sh"], env=iso.env)
    yield m
    await m.aclose()


async def read_until(sub, needle: bytes, timeout: float = 10) -> bytes:
    """从订阅里读到出现 needle 为止，边读边确认（和浏览器一样）。掉队直接判失败：这些用例都不该丢输出。"""
    out = bytearray()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while needle not in out:
        if sub.pending():
            data, lagged = sub.take()
            assert not lagged, "输出被回放缓冲覆盖了"
            out += data
            sub.ack(len(data))
            continue
        left = deadline - loop.time()
        if left <= 0:
            raise AssertionError(f"等不到 {needle!r}，最后收到：{bytes(out[-400:])!r}")
        sub.wake.clear()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(sub.wake.wait(), min(left, 0.5))
    return bytes(out)


async def wait_for(cond, timeout: float = 10) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond():
        if loop.time() > deadline:
            raise AssertionError("条件一直不成立")
        await asyncio.sleep(0.02)


def group_gone(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    return False


# ---------------------------------------------------------------------- 进程与环境
async def test_sentinel_lands_in_the_isolated_tmpdir(mgr, iso):
    t = await mgr.create("p", iso.root)
    sub = t.subscribe(None)
    t.write(SENTINEL)
    await wait_for(iso.sentinel.exists)
    t.write(b"echo done-$((40+2))\r")
    await read_until(sub, b"done-42")


async def test_shell_gets_terminal_env_and_project_cwd(mgr, iso):
    t = await mgr.create("p", iso.root, "sub", cols=80, rows=24)
    sub = t.subscribe(None)
    t.write(b'echo "<<$TERM|$COLORTERM|$TERM_PROGRAM|${NO_COLOR-unset}|$(pwd)>>"\r')
    out = await read_until(sub, b">>\r\n")
    line = out[out.rindex(b"<<xterm"):]
    term, color, prog, nocolor, cwd = line[2:line.index(b">>")].decode().split("|")
    assert (term, color, prog, nocolor) == ("xterm-256color", "truecolor", "flywhl", "unset")
    assert os.path.realpath(cwd) == os.path.realpath(iso.root / "sub")
    assert t.info()["cwd"] == "sub"


async def test_resize_reaches_the_program(mgr, iso):
    t = await mgr.create("p", iso.root, cols=80, rows=24)
    sub = t.subscribe(None)
    t.write(b"stty size\r")
    await read_until(sub, b"24 80")
    t.resize(132, 41)
    t.write(b"stty size\r")
    await read_until(sub, b"41 132")
    t.resize(0, 99999)   # 越界的尺寸夹到 1–1000
    assert (t.cols, t.rows) == (1, 1000)


def test_default_shell_is_a_login_shell_and_env_keeps_host_values(monkeypatch):
    argv = default_shell()
    assert os.path.isabs(argv[0]) and argv[1:] == ["-l"]
    env = shell_env({"PATH": "/x", "SECRET_FOR_ME": "1", "NO_COLOR": "1"})
    assert env["PATH"] == "/x" and env["SECRET_FOR_ME"] == "1", "人自己的终端，不剥离环境变量"
    assert "NO_COLOR" not in env and env["LANG"].endswith("UTF-8")
    assert shell_env({"LC_ALL": "C"}).get("LANG") is None


# ---------------------------------------------------------------------- 回放与背压
async def test_reconnect_replays_from_offset(mgr, iso):
    t = await mgr.create("p", iso.root)
    sub = t.subscribe(None)
    t.write(b"echo one-$((0+1))\r")
    await read_until(sub, b"one-1")
    seen = sub.pos
    sub.close()   # 页面断开：进程照常运行
    t.write(b"echo two-$((1+1))\r")
    await wait_for(lambda: b"two-2" in t.buf)
    again = t.subscribe(seen)
    out = await read_until(again, b"two-2")
    assert b"one-1" not in out
    assert t.subscribe(None).pos == t.start and t.subscribe(10**12).pos == t.offset


async def test_slow_reader_pauses_the_pty_without_losing_output(mgr, iso):
    """没人读时停读主端：进程被写阻塞，缓冲不会被覆盖；读起来之后 2MB 一个字节不少。"""
    t = await mgr.create("p", iso.root)
    sub = t.subscribe(None)
    total = 2_000_000
    # Q 的八进制是 121：回显的命令行里没有大写 Q，数 Q 就是数输出
    t.write(f"head -c {total} /dev/zero | tr '\\0' '\\121'; echo; echo done-$((2+2))\r".encode())
    await wait_for(lambda: not t._reading)
    await asyncio.sleep(0.3)
    assert MAX_BEHIND <= sub.pending() <= RING and t.offset < total
    out = await read_until(sub, b"done-4", timeout=60)
    assert out.count(b"Q") == total


# ---------------------------------------------------------------------- 生命周期
async def test_exit_code_is_reported_and_buffer_kept(mgr, iso):
    t = await mgr.create("p", iso.root)
    sub = t.subscribe(None)
    t.write(b"echo bye-$((1+1)); exit 3\r")
    assert await t.wait_closed(10)
    assert t.exit == {"code": 3, "signal": None}
    assert b"bye-2" in await read_until(sub, b"bye-2")
    [info] = mgr.list("p")
    assert info["alive"] is False and info["exit"]["code"] == 3
    assert b"bye-2" in bytes(t.buf), "退出后缓冲还留着，刷新页面能看到最后的输出"
    t.write(b"ignored\r")   # 已经关了：静默忽略


async def test_close_hangs_up_then_kills_the_process_group(mgr, iso):
    t = await mgr.create("p", iso.root)
    sub = t.subscribe(None)
    t.write(b"trap '' HUP; echo armed-$((1+1))\r")   # 不理 SIGHUP 的 shell：宽限期后 SIGKILL
    await read_until(sub, b"armed-2")
    pgid = t.proc.pid
    await mgr.close("p", t.tid)
    assert t.exit == {"code": None, "signal": signal.SIGKILL}
    assert group_gone(pgid)
    assert mgr.list("p") == []
    with pytest.raises(TerminalError) as e:
        mgr.get("p", t.tid)
    assert e.value.status == 404


async def test_shutdown_hangs_up_every_terminal(iso):
    m = TerminalManager(shell=["/bin/sh"], env=iso.env)
    ts = [await m.create("p", iso.root) for _ in range(2)]
    await m.aclose()
    assert all(t.closed and not t.alive and group_gone(t.proc.pid) for t in ts)
    assert m.terms == {}


async def test_terminal_limit(iso):
    m = TerminalManager(shell=["/bin/sh"], env=iso.env, limit=1)
    try:
        await m.create("p", iso.root)
        with pytest.raises(TerminalError) as e:
            await m.create("q", iso.root)
        assert e.value.status == 429
    finally:
        await m.aclose()


async def test_idle_terminal_without_viewers_is_hung_up(iso):
    m = TerminalManager(shell=["/bin/sh"], env=iso.env, idle=0, tick=0.05)
    try:
        t = await m.create("p", iso.root)
        watched = await m.create("p", iso.root)
        watched.subscribe(None)
        assert await t.wait_closed(10)
        assert watched.alive, "有人看着的终端不回收"
    finally:
        await m.aclose()


@pytest.mark.parametrize("cwd", ["..", "../..", "missing", "link-out"])
async def test_cwd_must_be_a_directory_inside_the_project(mgr, iso, tmp_path, cwd):
    (iso.root / "link-out").symlink_to(tmp_path)
    with pytest.raises(TerminalError) as e:
        await mgr.create("p", iso.root, cwd)
    assert e.value.status == 400
    assert mgr.terms == {}


async def test_projects_do_not_see_each_others_terminals(mgr, iso):
    t = await mgr.create("p", iso.root)
    assert [x["tid"] for x in mgr.list("p")] == [t.tid] and mgr.list("q") == []
    with pytest.raises(TerminalError):
        mgr.get("q", t.tid)


# ---------------------------------------------------------------------- 边界：都不往 shell 里送命令，或只送只读命令
def test_default_shell_falls_back_when_the_account_has_none(monkeypatch):
    import pwd

    def no_account(uid):
        raise KeyError(uid)

    monkeypatch.setattr(pwd, "getpwuid", no_account)
    argv = default_shell()
    assert argv[0] in ("/bin/zsh", "/bin/bash", "/bin/sh") and argv[1] == "-l"
    monkeypatch.setattr(os, "access", lambda *a, **k: False)
    with pytest.raises(TerminalError) as e:
        default_shell()
    assert e.value.status == 500


def test_sizes_are_clamped_and_bad_values_fall_back():
    assert (clamp_size("x", 80), clamp_size(None, 24), clamp_size(0, 80), clamp_size(5000, 80), clamp_size("33", 80)) == (80, 24, 1, 1000, 33)


async def test_bad_ack_is_ignored(mgr, iso):
    t = await mgr.create("p", iso.root)
    sub = t.subscribe(None)
    sub.unacked = 10
    for junk in ("x", None, [1]):
        sub.ack(junk)
    assert sub.unacked == 10
    sub.ack(-5)   # 负数按 0 算：不会把没确认的字节数加回去
    assert sub.unacked == 10
    sub.close()


async def test_late_viewer_is_told_what_was_lost(mgr, iso):
    """没人看着时输出照读，超出回放缓冲的部分丢掉；之后从 0 订阅的连接会被告知掉队，并从缓冲开头接着收。"""
    t = await mgr.create("p", iso.root)
    first = t.subscribe(None)
    t.write(b"head -c %d /dev/zero | tr '\\0' '\\121'; echo DO''NE\r" % (RING + 50_000))
    first.close()
    await wait_for(lambda: t.offset > RING + 50_000 and b"DONE" in bytes(t.buf[-300:]))
    late = t.subscribe(0)
    data, lagged = late.take()
    assert lagged and t.start > 0 and late.pos == t.start + len(data)
    late.close()


async def test_input_backlog_is_refused(mgr, iso, monkeypatch):
    import flywhl_harness.runtime.terminal as term

    t = await mgr.create("p", iso.root)
    monkeypatch.setattr(term, "MAX_INPUT", 8)
    with pytest.raises(TerminalError) as e:
        t.write(b"123456789")
    assert e.value.status == 429 and not t._inbuf, "超限的输入一个字节都不写"
    assert await t.wait_closed(0.01) is False, "还在运行：等待关闭会超时"


async def test_spawn_failure_is_reported(mgr, iso, monkeypatch):
    import flywhl_harness.runtime.terminal as term

    def boom(*a, **k):
        raise OSError("没有这个程序")

    monkeypatch.setattr(term.subprocess, "Popen", boom)
    with pytest.raises(TerminalError) as e:
        await mgr.create("p", iso.root)
    assert e.value.status == 500 and "没有这个程序" in str(e.value)
    assert mgr.list("p") == []


async def test_exited_terminals_are_forgotten_after_keep(iso):
    m = TerminalManager(shell=["/bin/sh", "-c", "exit 0"], env=iso.env, keep=0)
    try:
        t = await m.create("p", iso.root)
        await wait_for(lambda: t.closed)
        await asyncio.sleep(0.01)
        await m.create("p", iso.root)   # 新建时顺手清掉过了保留期的
        assert t.tid not in m.terms
    finally:
        await m.aclose()


# ---------------------------------------------------------------------- 真实 uvicorn + WebSocket
@pytest.fixture
async def server(iso):
    """真实的 uvicorn（随机端口）：WebSocket 握手、403、ping 配置都和 flywhl serve 一样。"""
    pytest.importorskip("websockets")
    import uvicorn

    from flywhl_harness.cli import _ws_options, console_server
    from flywhl_harness.runtime.projects import HarnessPool, ServeOverrides, project_id
    from flywhl_harness.server.app import create_app

    h = make_harness(iso.root, ["好"])
    pool = HarnessPool(h, overrides=ServeOverrides(provider="mock"), auto_recover=False)
    mgr = TerminalManager(shell=["/bin/sh"], env=iso.env)
    app = create_app(h, auto_recover=False, token=TOKEN, pool=pool, terminals=mgr)
    srv = console_server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on", **_ws_options()))
    task = asyncio.create_task(srv.serve())
    await wait_for(lambda: srv.started)
    port = srv.servers[0].sockets[0].getsockname()[1]
    base = f"127.0.0.1:{port}"
    async with httpx.AsyncClient(base_url=f"http://{base}", headers={"Authorization": f"Bearer {TOKEN}"}) as c:
        yield SimpleNamespace(c=c, base=base, pid=project_id(h.workspace_root), mgr=mgr, srv=srv, task=task)
    srv.should_exit = True
    await task


async def collect(ws, until, timeout: float = 10) -> tuple[bytes, list[dict]]:
    """收 WebSocket 消息直到 until(输出, 控制消息) 为真；每收到一批输出就回 ack。"""
    out, ctl = bytearray(), []
    async with asyncio.timeout(timeout):
        while not until(out, ctl):
            m = await ws.recv()
            if isinstance(m, bytes):
                out += m
                await ws.send(json.dumps({"type": "ack", "bytes": len(m)}))
            else:
                ctl.append(json.loads(m))
    return bytes(out), ctl


async def test_websocket_end_to_end(server, iso):
    from websockets.asyncio.client import connect
    from websockets.exceptions import InvalidStatus

    info = (await server.c.get("/api/info")).json()
    assert info["capabilities"]["terminal"] == {"enabled": True}
    r = await server.c.post(f"/api/p/{server.pid}/terms", json={"cols": 90, "rows": 20})
    assert r.status_code == 200
    tid = r.json()["tid"]
    url = f"ws://{server.base}/api/p/{server.pid}/terms/{tid}/ws"
    origin, cookie = f"http://{server.base}", {"Cookie": f"flywhl_token={TOKEN}"}

    for kw in ({"origin": "http://evil.example", "additional_headers": cookie},   # 跨站
               {"origin": origin},                                                   # 没带令牌
               {"origin": origin, "uri": url + f"?token={TOKEN}"}):                  # 令牌放在查询串里不算
        with pytest.raises(InvalidStatus) as e:
            async with connect(kw.pop("uri", url), **kw):
                pass
        assert e.value.response.status_code == 403

    async with connect(url + "?from=abc", origin=origin, additional_headers=cookie) as ws:   # 偏移不是数字：从头开始
        hello = json.loads(await ws.recv())
        assert hello["type"] == "hello" and (hello["cols"], hello["rows"]) == (90, 20) and hello["alive"]
        for junk in ("不是 JSON", "[1, 2]", json.dumps({"type": "ack", "bytes": "x"})):   # 收到看不懂的控制消息：忽略，连接不断
            await ws.send(junk)
        await ws.send(json.dumps({"type": "resize", "cols": 101, "rows": 31}))
        await ws.send(b"stty size; " + SENTINEL)
        out, _ = await collect(ws, lambda o, c: b"31 101" in o)
        await wait_for(iso.sentinel.exists)
        seen = hello["offset"] + len(out)

    async with connect(url + f"?from={seen}", additional_headers={"Authorization": f"Bearer {TOKEN}"}) as ws:   # 命令行客户端
        hello = json.loads(await ws.recv())
        assert hello["offset"] == seen
        await ws.send(b"exit 5\r")
        out, ctl = await collect(ws, lambda o, c: any(m["type"] == "exit" for m in c))
        assert b"31 101" not in out, "从偏移补发，不重放已经收到的"
        assert ctl[-1] == {"type": "exit", "code": 5, "signal": None}

    async with connect(f"ws://{server.base}/api/p/{server.pid}/terms/t_nope/ws", origin=origin,
                       additional_headers=cookie) as ws:
        assert json.loads(await ws.recv())["type"] == "error"

    assert (await server.c.patch(f"/api/p/{server.pid}/terms/{tid}", json={"title": "构建"})).json()["title"] == "构建"
    assert (await server.c.patch(f"/api/p/{server.pid}/terms/t_nope", json={"title": "x"})).status_code == 404
    assert (await server.c.delete(f"/api/p/{server.pid}/terms/t_nope")).status_code == 404
    assert (await server.c.delete(f"/api/p/{server.pid}/terms/{tid}")).json() == {"ok": True}
    assert (await server.c.get(f"/api/p/{server.pid}/terms")).json() == []
    assert (await server.c.post(f"/api/p/{server.pid}/terms", json={"cwd": ".."})).status_code == 400


async def test_shutdown_with_the_console_open_still_hangs_up_terminals(server):
    """页面开着（文件变更推送和终端 WebSocket 都连着）时停服务：很快退出，lifespan 收尾照常执行，终端进程组都挂断。
    推送流不会自己结束，而 uvicorn 的优雅关停要等所有连接断开：不主动收尾的话服务退不出来，终端也没人挂断。"""
    from websockets.asyncio.client import connect

    tid = (await server.c.post(f"/api/p/{server.pid}/terms", json={})).json()["tid"]
    t = server.mgr.get(server.pid, tid)
    url = f"ws://{server.base}/api/p/{server.pid}/terms/{tid}/ws"
    loop = asyncio.get_running_loop()
    async with server.c.stream("GET", "/api/events", params={"client": "shutdown-probe-1"}) as sse:
        got, chunks = "", sse.aiter_text()
        while "hello" not in got:
            got += await anext(chunks)
        ws = await connect(url, origin=f"http://{server.base}", additional_headers={"Cookie": f"flywhl_token={TOKEN}"})
        assert json.loads(await ws.recv())["type"] == "hello"
        t0 = loop.time()
        server.srv.should_exit = True
        await asyncio.wait_for(asyncio.shield(server.task), 8)
        assert loop.time() - t0 < 5
        with contextlib.suppress(Exception):
            await ws.close()
    assert t.closed and not t.alive and group_gone(t.proc.pid)
    assert server.mgr.terms == {}


async def test_project_list_counts_terminals_and_removal_waits_for_them(server, iso):
    """项目列表显示每个项目还活着的终端数；项目里还有终端时不能移除，关掉以后才行。"""
    other = iso.root.parent / "other"
    other.mkdir()
    pid = (await server.c.post("/api/projects", json={"path": str(other)})).json()["id"]

    def count(projects, p):
        return next(x["terminals"] for x in projects if x["id"] == p)

    tid = (await server.c.post(f"/api/p/{pid}/terms", json={})).json()["tid"]
    projects = (await server.c.get("/api/projects")).json()
    assert count(projects, pid) == 1 and count(projects, server.pid) == 0
    r = await server.c.delete(f"/api/projects/{pid}")
    assert r.status_code == 409 and "终端" in r.json()["detail"]
    assert (await server.c.delete(f"/api/p/{pid}/terms/{tid}")).json() == {"ok": True}
    assert count((await server.c.get("/api/projects")).json(), pid) == 0
    assert (await server.c.delete(f"/api/projects/{pid}")).status_code == 200
