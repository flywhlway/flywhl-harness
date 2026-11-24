"""多项目接口：/api 与 /api/p/{pid} 双挂载、项目清单的增删改、工作区与项目配置的信任、目录补全。

不执行任何命令：模型是内置演示模型（只回文字的提示词）或脚本化模型，hook 只登记、不触发。"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import httpx
import pytest

from flywhl_harness import Harness, ScriptedProvider
from flywhl_harness.config import flywhl_home
from flywhl_harness.runtime.projects import HarnessPool, ServeOverrides, project_id
from flywhl_harness.runtime.store import ApprovalRecord
from flywhl_harness.server.app import create_app

from .conftest import make_harness

ORIGIN = "http://127.0.0.1:8765"
HOOK = '[[hooks]]\nevent = "stop"\ncommand = "python3 check.py"\n'


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN)


def _dir(p: Path, files: dict[str, str] | None = None) -> Path:
    p.mkdir(parents=True, exist_ok=True)
    for name, text in (files or {}).items():
        (p / name).write_text(text, encoding="utf-8")
    return p


def _app(tmp_path: Path, *, overrides: ServeOverrides | None = None, factory=None, **pool_kw):
    h = make_harness(_dir(tmp_path / "ws"), ["默认项目的回答"])
    pool = HarnessPool(h, overrides=overrides or ServeOverrides(provider="mock"), auto_recover=False,
                       factory=factory, **pool_kw)
    pool.start()
    return h, pool, create_app(h, auto_recover=False, pool=pool)


async def _wait_run(c: httpx.AsyncClient, base: str, rid: str) -> dict:
    for _ in range(200):
        run = (await c.get(f"{base}/runs/{rid}")).json()
        if run["terminal"]:
            return run
        await asyncio.sleep(0.02)
    raise AssertionError(f"运行没有结束：{run}")


# ---------------------------------------------------------------------- 双挂载与旧接口
async def test_old_routes_stay_on_the_default_project_and_are_mirrored_under_its_pid(tmp_path):
    h, pool, app = _app(tmp_path)
    pid = project_id(h.workspace_root)
    async with _client(app) as c:
        info = (await c.get("/api/info")).json()
        assert info["workspace"] == str(h.workspace_root)
        assert info["projects"]["default"] == pid and info["projects"]["current"] == pid
        s = (await c.post("/api/sessions", json={"title": "旧接口"})).json()
        same = (await c.get(f"/api/p/{pid}/sessions")).json()
        assert [x["id"] for x in same] == [s["id"]]
        assert (await c.get(f"/api/p/{pid}/info")).json()["workspace"] == str(h.workspace_root)
        assert (await c.get("/api/p/p_00000000/sessions")).status_code == 404
    assert pool.opened(pid) is h


async def test_second_project_gets_its_own_harness_and_session_db(tmp_path):
    """验收：临时目录作为第二个项目添加进来，新建会话、用演示模型跑一轮，会话库写在它自己的 .flywhl/ 里。"""
    h, pool, app = _app(tmp_path)
    other = _dir(tmp_path / "scratch" / "second")
    async with _client(app) as c:
        resp = await c.post("/api/projects", json={"path": str(other), "name": "第二个"})
        assert resp.status_code == 201
        p = resp.json()
        assert p["name"] == "第二个" and p["root"] == str(other.resolve()) and not p["open"] and not p["default"]
        base = f"/api/p/{p['id']}"
        assert (await c.get(f"{base}/info")).json()["workspace"] == str(other.resolve())
        s = (await c.post(f"{base}/sessions", json={"title": "在第二个项目里"})).json()
        run = (await c.post(f"{base}/sessions/{s['id']}/runs", json={"prompt": "你是谁"})).json()
        done = await _wait_run(c, base, run["id"])
        assert done["status"] == "completed"
        detail = (await c.get(f"{base}/sessions/{s['id']}")).json()
        assert detail["messages"][-1]["role"] == "assistant" and not any(m["role"] == "tool" for m in detail["messages"])
        assert [x["id"] for x in (await c.get("/api/sessions")).json()] == []      # 默认项目看不到
        listed = {x["id"]: x for x in (await c.get("/api/projects")).json()}
        assert listed[p["id"]]["open"] and listed[pool.default_id]["default"]
    db = other.resolve() / ".flywhl" / "harness.db"
    with sqlite3.connect(db) as con:
        assert [r[0] for r in con.execute("SELECT title FROM sessions")] == ["在第二个项目里"]
    assert not (Path(h.data_dir) / "harness.db").exists() or s["id"] not in (Path(h.data_dir) / "harness.db").read_bytes().decode("latin-1")
    await pool.aclose()


# ---------------------------------------------------------------------- 清单
@pytest.mark.parametrize("where", ["/", "home", "flywhl", "relative", "missing"])
async def test_adding_dangerous_roots_is_refused(tmp_path, where):
    _, pool, app = _app(tmp_path)
    (flywhl_home()).mkdir(parents=True, exist_ok=True)
    path = {"/": "/", "home": str(Path.home()), "flywhl": str(flywhl_home()), "relative": "ws",
            "missing": str(tmp_path / "nope")}[where]
    async with _client(app) as c:
        resp = await c.post("/api/projects", json={"path": path})
    assert resp.status_code == 400 and resp.json()["detail"]
    assert [p.id for p in pool.projects()] == [pool.default_id]


async def test_patch_delete_and_duplicates(tmp_path):
    _, pool, app = _app(tmp_path)
    root = _dir(tmp_path / "a")
    async with _client(app) as c:
        p = (await c.post("/api/projects", json={"path": str(root)})).json()
        assert (await c.post("/api/projects", json={"path": str(root)})).status_code == 409
        patched = (await c.patch(f"/api/projects/{p['id']}", json={"name": "改名", "pinned": True})).json()
        assert patched["name"] == "改名" and patched["pinned"] is True
        assert (await c.patch(f"/api/projects/{p['id']}", json={"name": "  "})).status_code == 400
        assert (await c.delete(f"/api/projects/{pool.default_id}")).status_code == 409
        await c.get(f"/api/p/{p['id']}/info")                       # 打开它
        pool.busy = lambda h: True
        assert (await c.delete(f"/api/projects/{p['id']}")).status_code == 409
        pool.busy = lambda h: False
        assert (await c.delete(f"/api/projects/{p['id']}")).json() == {"ok": True}
        assert (await c.delete(f"/api/projects/{p['id']}")).status_code == 404
    assert root.is_dir() and (root / ".flywhl").is_dir()           # 移除不碰文件


async def test_project_writes_need_same_origin(tmp_path):
    _, _, app = _app(tmp_path)
    async with _client(app) as c:
        resp = await c.post("/api/projects", json={"path": str(_dir(tmp_path / "a"))},
                            headers={"Origin": "http://127.0.0.1:9999"})
    assert resp.status_code == 403


async def test_shared_data_dir_is_refused_with_409(tmp_path, monkeypatch):
    h, _, app = _app(tmp_path)
    monkeypatch.setenv("FLYWHL_DATA_DIR", str(h.data_dir))
    async with _client(app) as c:
        p = (await c.post("/api/projects", json={"path": str(_dir(tmp_path / "a"))})).json()
        resp = await c.get(f"/api/p/{p['id']}/sessions")
    assert resp.status_code == 409 and "数据目录" in resp.json()["detail"]


async def test_default_pool_from_create_app_does_not_open_other_projects(tmp_path):
    """create_app 没拿到池（因此也没有命令行覆盖项）时只服务默认项目。"""
    h = make_harness(_dir(tmp_path / "ws"), [])
    async with _client(create_app(h, auto_recover=False)) as c:
        p = (await c.post("/api/projects", json={"path": str(_dir(tmp_path / "a"))})).json()
        assert (await c.get(f"/api/p/{p['id']}/info")).status_code == 409
        assert (await c.get(f"/api/p/{project_id(h.workspace_root)}/info")).status_code == 200


# ---------------------------------------------------------------------- 信任
async def test_workspace_trust_clears_taint_for_new_sessions(tmp_path):
    _, _, app = _app(tmp_path)
    root = _dir(tmp_path / "a", {"AGENTS.md": "用中文回答\n"})
    async with _client(app) as c:
        p = (await c.post("/api/projects", json={"path": str(root)})).json()
        assert p["trusted"] is False
        base = f"/api/p/{p['id']}"
        before = (await c.post(f"{base}/sessions", json={})).json()
        assert before["meta"].get("tainted") is True
        assert (await c.post(f"/api/projects/{p['id']}/trust", json={})).status_code == 400
        trusted = (await c.post(f"/api/projects/{p['id']}/trust", json={"confirm": True})).json()
        assert trusted["trusted"] is True
        after = (await c.post(f"{base}/sessions", json={})).json()
        assert "tainted" not in after["meta"]
        old = (await c.get(f"{base}/sessions/{before['id']}")).json()
        assert old["session"]["meta"].get("tainted") is True       # 已有的会话不变


async def test_untrusted_project_config_hooks_stay_off_until_trusted(tmp_path):
    _, pool, app = _app(tmp_path)
    root = _dir(tmp_path / "a", {"flywhl.toml": HOOK})
    async with _client(app) as c:
        p = (await c.post("/api/projects", json={"path": str(root)})).json()
        base = f"/api/p/{p['id']}"
        assert (await c.get(f"{base}/settings")).json()["hooks"] == []
        listed = {x["id"]: x for x in (await c.get("/api/projects")).json()}[p["id"]]
        assert listed["warnings"] and "check.py" in listed["warnings"][0]
        digest = listed["config_trust"]["digest"]
        assert (await c.post(f"/api/projects/{p['id']}/trust-config", json={"digest": "0" * 64})).status_code == 409
        pool.busy = lambda h: True
        assert (await c.post(f"/api/projects/{p['id']}/trust-config", json={"digest": digest})).status_code == 409
        pool.busy = lambda h: False
        ok = (await c.post(f"/api/projects/{p['id']}/trust-config", json={"digest": digest})).json()
        assert ok["warnings"] == [] and ok["restart_required"] is False
        hooks = (await c.get(f"{base}/settings")).json()["hooks"]
        assert [x["command"] for x in hooks] == ["python3 check.py"]
        # 已经信任过：再确认一次没有东西可信任
        assert (await c.post(f"/api/projects/{p['id']}/trust-config", json={"digest": digest})).status_code == 409
    await pool.aclose()


async def test_config_changed_after_viewing_is_not_trusted(tmp_path):
    _, pool, app = _app(tmp_path)
    root = _dir(tmp_path / "a", {"flywhl.toml": HOOK})
    async with _client(app) as c:
        p = (await c.post("/api/projects", json={"path": str(root)})).json()
        await c.get(f"/api/p/{p['id']}/info")
        digest = {x["id"]: x for x in (await c.get("/api/projects")).json()}[p["id"]]["config_trust"]["digest"]
        (root / "flywhl.toml").write_text(HOOK.replace("check.py", "other.py"), encoding="utf-8")
        resp = await c.post(f"/api/projects/{p['id']}/trust-config", json={"digest": digest})
        assert resp.status_code == 409 and "变了" in resp.json()["detail"]
        assert (await c.get(f"/api/p/{p['id']}/settings")).json()["hooks"] == []
    await pool.aclose()


async def test_default_project_config_trust_needs_a_restart(tmp_path):
    from flywhl_harness.config import TrustRequest, is_trusted

    req = TrustRequest(tmp_path / "flywhl.toml", "ab" * 32, ["hooks：python3 check.py"])
    _, pool, app = _app(tmp_path, default_config_trust=req)
    async with _client(app) as c:
        listed = {x["id"]: x for x in (await c.get("/api/projects")).json()}[pool.default_id]
        assert listed["warnings"] == req.risky and listed["config_trust"]["digest"] == req.digest
        assert (await c.post(f"/api/projects/{pool.default_id}/trust-config", json={"digest": "cd" * 32})).status_code == 409
        ok = (await c.post(f"/api/projects/{pool.default_id}/trust-config", json={"digest": req.digest})).json()
    assert ok["restart_required"] is True and ok["warnings"] == [] and is_trusted(req)


# ---------------------------------------------------------------------- 审批角标与目录补全
async def test_info_counts_pending_approvals_across_open_projects(tmp_path):
    _, pool, app = _app(tmp_path, factory=lambda cfg: Harness(cfg, provider=ScriptedProvider([]), model="scripted"))
    async with _client(app) as c:
        p = (await c.post("/api/projects", json={"path": str(_dir(tmp_path / "a"))})).json()
        assert (await c.get("/api/info")).json()["projects"]["pending_approvals"] == 0
        h2 = await pool.get(p["id"])
        s = h2.create_session("x")
        run = h2.store.create_run(s.id, "p")
        h2.store.create_approval(ApprovalRecord("ap_1", run.id, s.id, "c1", "write", {"path": "a.txt"}, "写 a.txt",
                                                "medium", "测试", "pending"))
        info = (await c.get("/api/info")).json()["projects"]
        assert info["pending_approvals"] == 1 and info["open"] == 2
        assert (await c.get(f"/api/p/{p['id']}/info")).json()["projects"]["current"] == p["id"]
        listed = {x["id"]: x for x in (await c.get("/api/projects")).json()}
        assert listed[p["id"]]["pending_approvals"] == 1 and listed[pool.default_id]["pending_approvals"] == 0
        assert (await c.get("/api/approvals")).json() == []          # /api/approvals 仍然只看默认项目
    await pool.aclose()


async def test_dirs_lists_only_home_subdirectories(tmp_path):
    _, _, app = _app(tmp_path)
    for d in ("code/alpha", "code/beta", ".ssh"):
        (Path.home() / d).mkdir(parents=True)
    async with _client(app) as c:
        top = (await c.get("/api/dirs")).json()
        assert top["dirs"] == ["code"] and top["parent"] is None
        assert (await c.get("/api/dirs", params={"path": "~/code"})).json()["dirs"] == ["alpha", "beta"]
        assert ".ssh" not in (await c.get("/api/dirs", params={"hidden": "true"})).json()["dirs"]
        assert (await c.get("/api/dirs", params={"path": "/"})).status_code == 400
        assert (await c.get("/api/dirs", params={"path": "~/.ssh"})).status_code == 400


async def test_trusting_an_unopened_inner_config_updates_the_outer_guards(tmp_path):
    _, pool, app = _app(tmp_path)
    outer = _dir(tmp_path / "outer")
    inner = _dir(outer / "inner", {"flywhl.toml": 'data_dir = "state"\n'})
    async with _client(app) as c:
        po = (await c.post("/api/projects", json={"path": str(outer)})).json()
        pi = (await c.post("/api/projects", json={"path": str(inner)})).json()
        await c.get(f"/api/p/{po['id']}/info")
        h = pool.opened(po["id"])
        assert str(inner.resolve() / "state") not in h.confinement.protected
        _, req = pool.load_config(inner.resolve())
        resp = await c.post(f"/api/projects/{pi['id']}/trust-config", json={"digest": req.digest})
        assert resp.status_code == 200 and pool.opened(pi["id"]) is None
        assert str(inner.resolve() / "state") in h.confinement.protected
    await pool.aclose()
