"""文件变更推送：watcher 的两种模式、来源标注、订阅与宽限期、断线重连不泄漏、SSE 接口。

只在临时目录里写文件，不执行命令。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from flywhl_harness.runtime.files import files_for
from flywhl_harness.runtime.projects import HarnessPool, ServeOverrides
from flywhl_harness.runtime.watch import FileEvents, ProjectWatcher, native_available
from flywhl_harness.server.app import create_app

from .conftest import make_harness

ORIGIN = "http://127.0.0.1:8765"


async def _until(pred, timeout: float = 5.0, step: float = 0.02):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if pred():
            return loop.time()
        await asyncio.sleep(step)
    raise AssertionError("等待超时")


def _pool(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    h = make_harness(ws, ["好"])
    pool = HarnessPool(h, overrides=ServeOverrides(provider="mock"), auto_recover=False)
    pool.start()
    return h, pool, ws


# ---------------------------------------------------------------------- ProjectWatcher
async def test_poll_mode_reports_within_three_seconds(tmp_path):
    (tmp_path / "a.txt").write_text("1")
    got: list = []
    w = ProjectWatcher(tmp_path, got.extend, targets=lambda: ({""}, {"a.txt"}), force_poll=True)
    w.start()
    try:
        await asyncio.sleep(0.3)   # 让第一轮扫描记下基线
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        (tmp_path / "a.txt").write_text("22")
        (tmp_path / "b.txt").write_text("new")
        t1 = await _until(lambda: ("a.txt", "modified") in got and ("b.txt", "added") in got, timeout=4)
        assert w.mode == "poll" and t1 - t0 < 3.0
        (tmp_path / "b.txt").unlink()
        await _until(lambda: ("b.txt", "removed") in got, timeout=4)
    finally:
        await w.stop()
    assert not w.running


@pytest.mark.skipif(not native_available(), reason="没装 watchfiles")
async def test_native_mode_reports_within_one_second(tmp_path):
    got: list = []
    w = ProjectWatcher(tmp_path, got.extend, targets=lambda: (set(), set()))
    w.start()
    try:
        await asyncio.sleep(0.5)   # FSEvents / inotify 就绪
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        (tmp_path / "n.txt").write_text("x")
        t1 = await _until(lambda: any(p == "n.txt" for p, _ in got), timeout=3)
        assert w.mode == "watchfiles", w.fallback_reason
        assert t1 - t0 < 1.0
        (tmp_path / ".git").mkdir()
        (tmp_path / ".git" / "index").write_text("x")
        (tmp_path / ".flywhl").mkdir()
        (tmp_path / ".flywhl" / "harness.db").write_text("x")
        (tmp_path / ".n.txt.flywhl-tmp").write_text("x")
        (tmp_path / "m.txt").write_text("x")
        await _until(lambda: any(p == "m.txt" for p, _ in got), timeout=3)
        assert not any(p.startswith((".git/", ".flywhl/")) or p.endswith(".flywhl-tmp") for p, _ in got), got
    finally:
        await w.stop()


async def test_native_failure_falls_back_to_polling(tmp_path, monkeypatch):
    from flywhl_harness.runtime import watch as watch_mod

    class Broken:
        class Change:
            added, modified, deleted = 1, 2, 3

        @staticmethod
        def awatch(*a, **kw):
            raise OSError("inotify watch limit reached")

    monkeypatch.setattr(watch_mod, "watchfiles", Broken)
    got: list = []
    w = ProjectWatcher(tmp_path, got.extend, targets=lambda: (set(), {"f.txt"}), file_interval=0.1, dir_interval=0.1)
    w.start()
    try:
        await _until(lambda: w.mode == "poll")
        assert "inotify" in w.fallback_reason
        await asyncio.sleep(0.2)
        (tmp_path / "f.txt").write_text("x")
        await _until(lambda: ("f.txt", "added") in got)
    finally:
        await w.stop()


# ---------------------------------------------------------------------- FileEvents
async def test_origin_human_agent_external(tmp_path):
    h, pool, ws = _pool(tmp_path)
    hub = FileEvents(pool, force_poll=True)
    c, _ = hub.connect("client-0001")
    await hub.subscribe("client-0001", pool.default_id, [""], [])
    svc = files_for(h)
    svc.note_human("a.txt")
    hub._changes(pool.default_id, [("a.txt", "modified"), ("b.txt", "added")])
    msg = c.queue.get_nowait()
    assert {x["path"]: x["origin"] for x in msg["changes"]} == {"a.txt": "human", "b.txt": "external"}
    h._active["fake-run"] = object()   # 有活动 Run：其余来源记为 agent
    try:
        hub._changes(pool.default_id, [("b.txt", "modified")])
        assert c.queue.get_nowait()["changes"][0]["origin"] == "agent"
    finally:
        h._active.pop("fake-run")
    await hub.aclose()


async def test_delete_and_recreate_in_one_batch_is_reported_by_what_is_on_disk(tmp_path):
    """回滚、git 检出会先删后写：同一批里同一路径的多种变更合成一条，按磁盘现状定，不能报成“已删除”。"""
    h, pool, ws = _pool(tmp_path)
    hub = FileEvents(pool, force_poll=True)
    c, _ = hub.connect("client-0009")
    await hub.subscribe("client-0009", pool.default_id, [""], [])
    (ws / "back.txt").write_text("回来了")
    hub._changes(pool.default_id, [("back.txt", "removed"), ("back.txt", "added"), ("gone.txt", "added"),
                                   ("gone.txt", "removed"), ("new.txt", "added"), ("new.txt", "added")])
    got = {x["path"]: (x["kind"], x["size"]) for x in c.queue.get_nowait()["changes"]}
    assert got == {"back.txt": ("modified", len("回来了".encode())), "gone.txt": ("removed", None), "new.txt": ("added", None)}
    await hub.aclose()


async def test_only_subscribed_paths_are_delivered_and_ignore_changes_flagged(tmp_path):
    h, pool, ws = _pool(tmp_path)
    hub = FileEvents(pool, force_poll=True)
    c, _ = hub.connect("client-0002")
    await hub.subscribe("client-0002", pool.default_id, ["src"], ["README.md"])
    hub._changes(pool.default_id, [("src/a.py", "modified"), ("src/deep/b.py", "added"), ("README.md", "modified"),
                                   ("other.txt", "added")])
    assert [x["path"] for x in c.queue.get_nowait()["changes"]] == ["src/a.py", "README.md"]
    hub._changes(pool.default_id, [(".gitignore", "modified")])
    m = c.queue.get_nowait()
    assert m["ignore_changed"] is True and m["changes"] == []
    await hub.aclose()


async def test_resubscribe_and_reconnect_do_not_leak(tmp_path):
    h, pool, ws = _pool(tmp_path)
    t = [0.0]
    hub = FileEvents(pool, force_poll=True, grace=10.0, clock=lambda: t[0])
    before = len(asyncio.all_tasks())
    for i in range(30):
        c, gen = hub.connect("client-0003")
        await hub.subscribe("client-0003", pool.default_id, [""], [f"f{i}.txt"])
        hub.disconnect(c, gen)
    assert len(hub.watchers) == 1 and len(hub.clients) == 1
    assert len(asyncio.all_tasks()) <= before + 2   # 一个 watcher、一个巡检
    t[0] = 5.0
    await hub.reap()
    assert len(hub.watchers) == 1   # 还在宽限期里：订阅保留
    t[0] = 11.0
    await hub.reap()
    assert hub.clients == {} and hub.watchers == {}
    await asyncio.sleep(0)
    await hub.aclose()
    assert len(asyncio.all_tasks()) <= before


async def test_unsubscribe_stops_watcher_and_reconnect_ends_old_stream(tmp_path):
    h, pool, ws = _pool(tmp_path)
    hub = FileEvents(pool, force_poll=True)
    c, gen = hub.connect("client-0004")
    old_q = c.queue
    await hub.subscribe("client-0004", pool.default_id, [""], [])
    w = hub.watchers[pool.default_id]
    await hub.subscribe("client-0004", pool.default_id, [], [])
    assert hub.watchers == {} and not w.running
    c2, gen2 = hub.connect("client-0004")   # 同一个 cid 在旧流断开之前又连了一次
    from flywhl_harness.runtime.watch import _CLOSE
    assert old_q.get_nowait() is _CLOSE and c2.queue is not old_q and gen2 == gen + 1
    hub.disconnect(c, gen)   # 旧流的断开不影响新流
    assert hub.clients["client-0004"].connected
    await hub.aclose()


# ---------------------------------------------------------------------- 订阅生效（settle）
async def test_settle_native_means_changes_from_now_on_are_seen(tmp_path):
    if not native_available():
        pytest.skip("没有安装 watchfiles")
    got: list = []
    w = ProjectWatcher(tmp_path, got.extend, targets=lambda: (set(), set()))
    w.start()
    try:
        assert await w.settle(5) is True   # 不靠 sleep 猜监听什么时候建好
        (tmp_path / "right-after.txt").write_text("x")
        await _until(lambda: any(p == "right-after.txt" for p, _ in got), timeout=3)
        assert w.mode == "watchfiles", w.fallback_reason
        assert await w.settle(0.5) is True   # 建好之后再问，立刻返回
    finally:
        await w.stop()


async def test_settle_poll_records_the_baseline_of_new_targets_before_returning(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.txt").write_text("1")
    got: list = []
    dirs: set[str] = set()
    files: set[str] = set()
    # 间隔拉到 30 秒：不靠 settle 催，这个测试里一轮都等不到
    w = ProjectWatcher(tmp_path, got.extend, targets=lambda: (dirs, files), force_poll=True, dir_interval=30, file_interval=30)
    w.start()
    try:
        assert await w.settle(5) is True
        dirs.add("sub")           # 订阅范围在 watcher 起来之后才加进来（展开目录、打开文件）
        files.add("sub/a.txt")
        assert await w.settle(5) is True   # 返回时基线已经记下
        (tmp_path / "sub" / "a.txt").write_text("22")
        (tmp_path / "sub" / "b.txt").write_text("new")
        assert got == []
        assert await w.settle(5) is True   # 再催一轮：上面两处改动都比得出来
        assert ("sub/a.txt", "modified") in got and ("sub/b.txt", "added") in got, got
    finally:
        await w.stop()


async def test_settle_after_native_failure_waits_for_a_poll_round(tmp_path, monkeypatch):
    from flywhl_harness.runtime import watch as watch_mod

    class Broken:
        class Change:
            added, modified, deleted = 1, 2, 3

        @staticmethod
        def awatch(*a, **kw):
            raise OSError("inotify watch limit reached")

    monkeypatch.setattr(watch_mod, "watchfiles", Broken)
    (tmp_path / "f.txt").write_text("1")
    got: list = []
    w = ProjectWatcher(tmp_path, got.extend, targets=lambda: (set(), {"f.txt"}), file_interval=30, dir_interval=30)
    w.start()
    try:
        assert await w.settle(5) is True   # 等监听的人被叫醒后改等轮询的一轮，不会一直挂着
        assert w.mode == "poll"
        (tmp_path / "f.txt").write_text("22")
        assert await w.settle(5) is True
        assert ("f.txt", "modified") in got
    finally:
        await w.stop()


async def test_settle_gives_up_when_the_watcher_is_not_running_or_too_slow(tmp_path, monkeypatch):
    w = ProjectWatcher(tmp_path, lambda _ch: None, targets=lambda: (set(), set()), force_poll=True)
    assert await w.settle(0.2) is False   # 还没 start
    w.start()
    try:
        assert await w.settle(5) is True

        def slow_scan(*a, **kw):
            import time as _t
            _t.sleep(0.4)
            return []

        monkeypatch.setattr(w, "_scan", slow_scan)
        assert await w.settle(0.05) is False   # 这一轮扫不完：超时返回，不抛异常
    finally:
        await w.stop()
    assert await w.settle(0.2) is False   # 停了之后


async def test_subscribe_answers_only_after_the_new_paths_are_covered(tmp_path):
    """订阅的应答就是“可以核对了”的信号：应答之后的改动必须有事件，哪怕订阅范围是刚加进来的。"""
    h, pool, ws = _pool(tmp_path)
    (ws / "src").mkdir()
    (ws / "src" / "m.py").write_text("x = 1\n")
    hub = FileEvents(pool, force_poll=True, dir_interval=30, file_interval=30)
    try:
        c, _gen = hub.connect("client-0101")
        first = await hub.subscribe("client-0101", pool.default_id, [""], [])
        assert first["ready"] is True
        # 展开 src、打开 m.py：订阅范围变了。应答一回来就改磁盘，不留任何等待
        second = await hub.subscribe("client-0101", pool.default_id, ["", "src"], ["src/m.py"])
        assert second["ready"] is True
        (ws / "src" / "m.py").write_text("x = 2  # 改了\n")
        (ws / "src" / "n.py").write_text("y = 1\n")
        third = await hub.subscribe("client-0101", pool.default_id, ["", "src"], ["src/m.py"])   # 催一轮扫描
        assert third["ready"] is True
        seen: dict[str, str] = {}
        while not c.queue.empty():
            msg = c.queue.get_nowait()
            if isinstance(msg, dict) and msg.get("type") == "fs":
                seen.update({x["path"]: x["kind"] for x in msg["changes"]})
        assert seen.get("src/m.py") == "modified" and seen.get("src/n.py") == "added", seen
        # 清空订阅：没有 watcher 可等，直接应答
        cleared = await hub.subscribe("client-0101", pool.default_id, [], [])
        assert cleared["ready"] is True and pool.default_id not in hub.watchers
    finally:
        await hub.aclose()
        await pool.aclose()


async def test_subscribe_reports_not_ready_instead_of_hanging(tmp_path, monkeypatch):
    h, pool, ws = _pool(tmp_path)
    hub = FileEvents(pool, force_poll=True, settle_timeout=0.05)
    try:
        hub.connect("client-0102")

        async def never(self, timeout=3.0):
            await asyncio.sleep(timeout)
            return False

        monkeypatch.setattr(ProjectWatcher, "settle", never)
        res = await hub.subscribe("client-0102", pool.default_id, [""], [])
        assert res["ready"] is False and res["dirs"] == 1   # 订阅照样登记，只是不保证没有空窗
    finally:
        await hub.aclose()
        await pool.aclose()


async def test_subscribe_validation(tmp_path):
    h, pool, ws = _pool(tmp_path)
    hub = FileEvents(pool, force_poll=True)
    from flywhl_harness.runtime.files import FileError
    with pytest.raises(FileError):
        hub.connect("短")
    with pytest.raises(FileError) as e:
        await hub.subscribe("client-none", pool.default_id, [""], [])
    assert e.value.code == "no_client"
    hub.connect("client-0005")
    with pytest.raises(FileError) as e:
        await hub.subscribe("client-0005", "p_00000000", [""], [])
    assert e.value.status == 404
    with pytest.raises(FileError) as e:
        await hub.subscribe("client-0005", pool.default_id, ["../x"], [])
    assert e.value.code == "outside"
    await hub.aclose()


# ---------------------------------------------------------------------- SSE 接口
async def test_sse_stream_delivers_hello_fs_and_project_events(tmp_path):
    h, pool, ws = _pool(tmp_path)
    app = create_app(h, auto_recover=False, pool=pool)
    events: FileEvents = app.state.file_events
    events.force_poll = True
    events.watcher_opts.update(file_interval=0.1, dir_interval=0.1)
    seen: list = []
    deliver = events._changes
    events._changes = lambda pid, ch: (seen.append(ch), deliver(pid, ch))   # 流在读队列，队列本身总是空的：记下分发
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as c:
        stream = asyncio.create_task(c.get("/api/events", params={"client": "page-00000001"}))
        await _until(lambda: "page-00000001" in events.clients)
        r = await c.post("/api/events/page-00000001/subscribe", json={"pid": pool.default_id, "dirs": [""]})
        assert r.status_code == 200 and r.json()["mode"] == "poll"
        await asyncio.sleep(0.3)
        (ws / "hello.txt").write_text("x")
        await _until(lambda: seen, timeout=3)
        assert (await c.post(f"/api/projects/{pool.default_id}/trust", json={"confirm": True})).status_code == 200
        await asyncio.sleep(0.05)
        events.close_client("page-00000001")
        resp = await asyncio.wait_for(stream, 5)
        assert (await c.post("/api/events/nope-0000/subscribe", json={"pid": pool.default_id})).status_code == 404
        assert (await c.get("/api/events", params={"client": "x"})).status_code == 400
    msgs = [json.loads(line[6:]) for line in resp.text.splitlines() if line.startswith("data: ")]
    assert msgs[0]["type"] == "hello" and msgs[0]["mode"] == "poll"
    fs = [m for m in msgs if m["type"] == "fs"]
    assert fs and fs[0]["changes"][0]["path"] == "hello.txt" and fs[0]["changes"][0]["kind"] == "added"
    assert {"type": "project", "pid": pool.default_id, "event": "trust"} in msgs
    assert resp.headers["content-type"].startswith("text/event-stream")
    await events.aclose()
