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
