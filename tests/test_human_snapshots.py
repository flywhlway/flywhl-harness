"""人工写入的快照合并：30 秒窗口、agent 打过快照后重新打、删除每次都打、慢快照只提示一次、未启用快照；
与 agent 共用同一个 Workspace 实例；回滚预览标出人工改过的文件。

时钟全部注入；影子仓库在临时目录里。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from flywhl_harness.runtime.files import FileService, HumanSnapshots, files_for
from flywhl_harness.runtime.projects import HarnessPool, ServeOverrides
from flywhl_harness.runtime.workspace import Workspace
from flywhl_harness.server.app import create_app

from .conftest import make_harness

ORIGIN = "http://127.0.0.1:8765"


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    d = tmp_path / "proj"
    d.mkdir()
    return d


async def _messages(ws: Workspace) -> list[str]:
    return [r["message"] for r in await ws.shadow.log(100)]


async def test_saves_within_window_make_one_snapshot(proj):
    now = [100.0]
    ws = Workspace(proj)
    svc = FileService(proj, shadow=ws.shadow, clock=lambda: now[0])
    (proj / "a.txt").write_text("0")
    for i in range(1, 5):
        now[0] += 5
        await svc.write("a.txt", str(i), svc.read("a.txt")["etag"])
    assert (await _messages(ws)).count("before human edit") == 1
    now[0] += 31   # 窗口外
    out = await svc.write("a.txt", "x", svc.read("a.txt")["etag"])
    assert out["snapshot"]["sha"] and (await _messages(ws)).count("before human edit") == 2


async def test_agent_snapshot_inside_window_forces_a_new_one(proj):
    now = [0.0]
    ws = Workspace(proj)
    svc = FileService(proj, shadow=ws.shadow, clock=lambda: now[0])
    (proj / "a.txt").write_text("0")
    await svc.write("a.txt", "1", svc.read("a.txt")["etag"])
    await ws.shadow.snapshot("before write a.txt")   # agent 的写前快照
    now[0] += 5
    out = await svc.write("a.txt", "2", svc.read("a.txt")["etag"])
    assert out["snapshot"]["merged"] is False
    assert (await _messages(ws)).count("before human edit") == 2


async def test_delete_always_snapshots(proj):
    now = [0.0]
    ws = Workspace(proj)
    svc = FileService(proj, shadow=ws.shadow, clock=lambda: now[0])
    for n in ("a", "b"):
        (proj / n).write_text(n)
    await svc.delete(["a"])
    await svc.delete(["b"])
    assert (await _messages(ws)).count("before human edit") == 2


async def test_slow_snapshot_warns_once(proj, monkeypatch):
    ws = Workspace(proj)
    snaps = HumanSnapshots(ws.shadow, clock=lambda: 0.0)
    ticks = iter([0.0, 3.0, 10.0, 13.0])
    monkeypatch.setattr("flywhl_harness.runtime.files.time.perf_counter", lambda: next(ticks))
    first = await snaps.before(force=True)
    second = await snaps.before(force=True)
    assert first["slow"] is True and second["slow"] is False


async def test_without_snapshots_writes_still_work(proj):
    ws = Workspace(proj, snapshots=False)
    svc = FileService(proj, shadow=ws.shadow)
    out = await svc.write("n.txt", "x", None)
    assert out["snapshot"] == {"enabled": False, "sha": None} and (proj / "n.txt").read_text() == "x"


async def test_file_service_shares_the_agents_workspace(tmp_path):
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    h = make_harness(ws_dir, ["好"], snapshots=True)
    s = h.create_session("t")
    assert files_for(h).shadow is h.workspace(s).shadow is h.workspace_at(ws_dir).shadow
    assert files_for(h) is files_for(h)


async def test_rollback_preview_marks_human_edits(tmp_path):
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    (ws_dir / "keep.txt").write_text("k")
    (ws_dir / "agent.txt").write_text("a")
    h = make_harness(ws_dir, ["好"], snapshots=True)
    pool = HarnessPool(h, overrides=ServeOverrides(provider="mock"), auto_recover=False)
    pool.start()
    app = create_app(h, auto_recover=False, pool=pool)
    s = h.create_session("t")
    sha = await h.workspace(s).shadow.snapshot("before write agent.txt")
    await asyncio.sleep(1.1)   # 提交时间按秒记：人工写入要落在快照之后
    (ws_dir / "agent.txt").write_text("changed by agent")
    svc = files_for(h)
    await svc.write("keep.txt", "edited by human", svc.read("keep.txt")["etag"])
    await svc.write("new.txt", "human new", None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as c:
        r = await c.get(f"/api/sessions/{s.id}/rollback-preview", params={"sha": sha})
        assert r.status_code == 200, r.json()
        body = r.json()
        over = {x["path"]: x["human"] for x in body["overwritten"]}
        assert over == {"agent.txt": False, "keep.txt": True}
        assert {x["path"]: x["human"] for x in body["deleted"]} == {"new.txt": True}
        assert sorted(body["human"]) == ["keep.txt", "new.txt"]
        same = await c.get(f"/api/p/{pool.default_id}/sessions/{s.id}/rollback-preview", params={"sha": sha})
        assert same.json()["human"] == body["human"]
        assert (await c.get(f"/api/sessions/{s.id}/rollback-preview", params={"sha": "zz"})).status_code == 400
        assert (await c.get("/api/sessions/nope/rollback-preview", params={"sha": sha})).status_code == 404


async def test_session_pointing_outside_the_project_gets_no_snapshot_operations(tmp_path):
    """会话库在工作区里时可能是随仓库带进来的：里面的会话写着项目外的工作区，控制台不对它列快照、预览或回滚。"""
    ws_dir, outside = tmp_path / "ws", tmp_path / "elsewhere"
    ws_dir.mkdir()
    outside.mkdir()
    (outside / "mine.txt").write_text("别动")
    h = make_harness(ws_dir, ["好"], snapshots=True)
    app = create_app(h, auto_recover=False)
    s = h.create_session("forged", workspace=str(outside))
    sha = await h.workspace(s).shadow.snapshot("伪造的快照")
    (outside / "later.txt").write_text("快照之后才有")
    assert h.foreign_workspace(h.create_session("ok", workspace=str(ws_dir / "sub"))) is None
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as c:
        hdr = {"Origin": ORIGIN}
        assert (await c.get(f"/api/sessions/{s.id}/snapshots")).json() == []
        r = await c.get(f"/api/sessions/{s.id}/rollback-preview", params={"sha": sha})
        assert r.status_code == 409 and r.json()["code"] == "foreign_workspace" and "不在本项目里" in r.json()["detail"]
        r = await c.post(f"/api/sessions/{s.id}/rollback", json={"sha": sha}, headers=hdr)
        assert r.status_code == 409 and "不在本项目里" in r.json()["detail"]
    assert (outside / "later.txt").exists() and (outside / "mine.txt").read_text() == "别动"


def test_shared_data_dir_does_not_restrict_session_workspaces(tmp_path):
    """会话库在工作区之外（共用数据目录）：一个 Harness 本来就服务多个工作区，不按项目限制。"""
    ws_dir, other = tmp_path / "ws", tmp_path / "other"
    ws_dir.mkdir()
    other.mkdir()
    h = make_harness(ws_dir, ["好"], data_dir=str(tmp_path / "shared-data"))
    assert h.foreign_workspace(h.create_session("别处", workspace=str(other))) is None


async def test_snapshots_say_which_session_left_them(proj):
    """同一工作区的会话共用一串快照：每条标出是谁留下的，子代理的算本会话，手动保存的标“手动”，回滚这类没有归属的不标。"""
    h = make_harness(proj, ["好"], snapshots=True)
    app = create_app(h, auto_recover=False)
    a = h.create_session("甲", workspace=str(proj))
    b = h.create_session("乙", workspace=str(proj))
    child = h.create_session("子代理", workspace=str(proj), parent_session_id=a.id)
    ws = h.workspace(a)
    shas: dict[str, str] = {}
    for s in (a, b, child):
        run = h.store.create_run(s.id, "写文件")
        sha = await ws.shadow.snapshot(f"before write call-{s.title}")
        h.store.step_started(run.id, f"call-{s.title}", tool="write", effect="write", idem_key="k", input_hash="h", snapshot=sha)
        shas[s.title] = sha
    human = await ws.shadow.snapshot("before human edit")
    restore = await ws.shadow.snapshot("restore 0123456789")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as c:
        rows = (await c.get(f"/api/sessions/{a.id}/snapshots")).json()
    by = {r["sha"]: r for r in rows}
    assert by[shas["甲"]]["owner"]["mine"] is True and by[shas["甲"]]["owner"]["session_title"] == "甲"
    assert by[shas["乙"]]["owner"]["mine"] is False and by[shas["乙"]]["owner"]["session_id"] == b.id
    assert by[shas["子代理"]]["owner"]["mine"] is True and by[shas["子代理"]]["owner"]["parent_session_id"] == a.id
    assert by[human]["owner"] == {"human": True, "mine": False}
    assert "owner" not in by[restore]
    assert h.store.snapshot_owners([]) == {}
