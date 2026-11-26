"""「记忆」页的接口：版本冲突、回收站、只读策略、密钥拦截、多项目挂载。

不执行任何命令：模型是脚本化模型，这里只走 HTTP 接口。HOME 与 FLYWHL_HOME 由根目录的 conftest 换成临时目录，
记忆目录（``$FLYWHL_HOME/memory``）和用户指令都写在那里。"""

from __future__ import annotations

from pathlib import Path

import httpx

from flywhl_harness.memory.store import MemoryStore, instructions_path, memory_root
from flywhl_harness.runtime.projects import HarnessPool, ServeOverrides, project_id
from flywhl_harness.server.app import create_app

from .conftest import make_harness

ORIGIN = "http://127.0.0.1:8765"


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN)


def _app(tmp_path: Path, *, policy: str = "full", **cfg):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    h = make_harness(ws, ["好的"], **cfg)
    return h, create_app(h, auto_recover=False, config_policy=policy)


def _body(content: str = "正文", *, type: str = "project", description: str = "描述", base: str = "") -> dict:
    return {"type": type, "description": description, "content": content, "base": base}


# ---------------------------------------------------------------------- 读写与冲突
async def test_overview_lists_both_scopes_without_content(tmp_path):
    h, app = _app(tmp_path)
    async with _client(app) as c:
        assert (await c.put("/api/memory/user/style", json=_body("用户范围的正文", type="feedback"))).status_code == 200
        assert (await c.put("/api/memory/project/build", json=_body("项目范围的正文"))).status_code == 200
        resp = await c.get("/api/memory")
    body = resp.json()
    assert body["enabled"] and body["writable"] and body["problem"] is None and body["read_only"] is None
    assert body["root"] == str(memory_root())
    assert [m["name"] for m in body["scopes"]["user"]["items"]] == ["style"]
    assert [m["name"] for m in body["scopes"]["project"]["items"]] == ["build"]
    assert body["scopes"]["project"]["root"] == str(h.workspace_root)
    assert "正文" not in resp.text                     # 总览只带描述，正文要单独取


async def test_save_returns_is_new_and_keeps_created_timestamp(tmp_path):
    _, app = _app(tmp_path)
    async with _client(app) as c:
        first = (await c.put("/api/memory/project/a", json=_body("一"))).json()
        assert first["is_new"] and first["changed"] and first["origin"] == "user" and first["session"] is None
        assert isinstance(first["created"], str) and first["created"][:4].isdigit()   # 不被布尔值覆盖
        same = (await c.put("/api/memory/project/a", json=_body("一", base=first["etag"]))).json()
        assert not same["is_new"] and not same["changed"]
        got = (await c.get("/api/memory/project/a")).json()
    assert got["content"] == "一" and got["created"] == first["created"]


async def test_stale_base_is_a_conflict_not_an_overwrite(tmp_path):
    _, app = _app(tmp_path)
    async with _client(app) as c:
        v1 = (await c.put("/api/memory/project/a", json=_body("第一版"))).json()
        v2 = (await c.put("/api/memory/project/a", json=_body("别处改的", base=v1["etag"]))).json()
        stale = await c.put("/api/memory/project/a", json=_body("拿旧版本改的", base=v1["etag"]))
        assert stale.status_code == 409
        exists = await c.put("/api/memory/project/a", json=_body("当成新建", base=""))
        assert exists.status_code == 409                 # 已经有了还当新建：同样不覆盖
        gone = await c.delete("/api/memory/project/a", params={"base": v1["etag"]})
        assert gone.status_code == 409
        assert (await c.get("/api/memory/project/a")).json()["content"] == "别处改的"
        assert (await c.delete("/api/memory/project/a", params={"base": v2["etag"]})).status_code == 200


async def test_bad_input_is_400_and_unknown_is_404(tmp_path):
    _, app = _app(tmp_path)
    async with _client(app) as c:
        assert (await c.put("/api/memory/project/Bad_Name", json=_body())).status_code == 400
        assert (await c.put("/api/memory/project/a", json=_body(type="secret"))).status_code == 400
        assert (await c.put("/api/memory/user/a", json=_body(type="project"))).status_code == 400   # 用户范围不收项目事实
        assert (await c.put("/api/memory/project/a", json=_body("x" * 9000))).status_code == 400
        assert (await c.get("/api/memory/project/missing")).status_code == 404
        assert (await c.get("/api/memory/other/a")).status_code == 404


async def test_secrets_are_refused_in_entries_and_instructions(tmp_path, monkeypatch):
    monkeypatch.setenv("FLYWHL_TEST_API_KEY", "sk-sentinel-0123456789abcdef")
    _, app = _app(tmp_path)
    async with _client(app) as c:
        cases = [_body("key 是 sk-sentinel-0123456789abcdef"), _body("仓库 https://bob:hunter2@git.example.com/x"),
                 _body(description="password=hunter2hunter2")]
        for b in cases:
            resp = await c.put("/api/memory/project/leak", json=b)
            assert resp.status_code == 400 and "不能保存" in resp.json()["detail"], b
        etag = (await c.get("/api/memory/instructions")).json()["etag"]
        resp = await c.put("/api/memory/instructions", json={"text": "token: abcdef123456", "base": etag})
        assert resp.status_code == 400
        assert (await c.get("/api/memory/project/leak")).status_code == 404
    assert not instructions_path().exists()


# ---------------------------------------------------------------------- 回收站
async def test_delete_restore_and_purge(tmp_path):
    _, app = _app(tmp_path)
    async with _client(app) as c:
        v = (await c.put("/api/memory/project/a", json=_body("要删的"))).json()
        item = (await c.delete("/api/memory/project/a", params={"base": v["etag"]})).json()
        assert item["reason"] == "delete" and item["name"] == "a"
        trash = (await c.get("/api/memory/trash")).json()["items"]
        assert [t["id"] for t in trash] == [item["id"]]
        back = await c.post(f"/api/memory/trash/project/{item['id']}/restore")
        assert back.status_code == 200 and back.json()["content"] == "要删的"
        assert (await c.get("/api/memory/trash")).json()["items"] == []

        v = (await c.get("/api/memory/project/a")).json()
        item = (await c.delete("/api/memory/project/a", params={"base": v["etag"]})).json()
        assert (await c.delete(f"/api/memory/trash/project/{item['id']}")).status_code == 200
        assert (await c.get("/api/memory/trash")).json()["items"] == []
        assert (await c.post(f"/api/memory/trash/project/{item['id']}/restore")).status_code == 400


async def test_console_overwrite_keeps_the_old_version_in_trash(tmp_path):
    _, app = _app(tmp_path)
    async with _client(app) as c:
        v1 = (await c.put("/api/memory/project/a", json=_body("旧"))).json()
        await c.put("/api/memory/project/a", json=_body("新", base=v1["etag"]))
        trash = (await c.get("/api/memory/trash")).json()["items"]
    assert [(t["name"], t["reason"]) for t in trash] == [("a", "overwrite")]


# ---------------------------------------------------------------------- 用户指令
async def test_instructions_roundtrip_and_conflict(tmp_path):
    _, app = _app(tmp_path)
    async with _client(app) as c:
        cur = (await c.get("/api/memory/instructions")).json()
        assert cur["text"] == "" and cur["enabled"] is True
        etag = (await c.put("/api/memory/instructions", json={"text": "- 回复用中文\n", "base": cur["etag"]})).json()["etag"]
        assert instructions_path().read_text(encoding="utf-8") == "- 回复用中文\n"
        stale = await c.put("/api/memory/instructions", json={"text": "覆盖", "base": cur["etag"]})
        assert stale.status_code == 409
        assert (await c.put("/api/memory/instructions", json={"text": "二", "base": etag})).status_code == 200
        overview = (await c.get("/api/memory")).json()
    assert overview["instructions"]["bytes"] == len("二".encode())


# ---------------------------------------------------------------------- 只读与停用
async def test_readonly_policy_can_look_but_not_write(tmp_path):
    h, app = _app(tmp_path, policy="readonly")
    MemoryStore(memory_root(), h.workspace_root).save("project", "a", type="project", description="d", content="c",
                                                      origin="user", session=None, base="")
    etag = h.memory.get("project", "a").etag
    async with _client(app) as c:
        assert (await c.get("/api/memory")).json()["writable"] is False
        assert (await c.get("/api/memory/project/a")).status_code == 200
        writes = [c.put("/api/memory/project/b", json=_body()),
                  c.delete("/api/memory/project/a", params={"base": etag}),
                  c.put("/api/memory/instructions", json={"text": "x", "base": ""}),
                  c.post("/api/memory/trash/project/x/restore"),
                  c.delete("/api/memory/trash/project/x"),
                  c.post("/api/memory/adopt", json={"key": "old-0123456789"})]
        for w in writes:
            resp = await w
            assert resp.status_code == 403, resp.text
    assert h.memory.get("project", "a") is not None and h.memory.get("project", "b") is None


async def test_disabled_memory_reports_why(tmp_path):
    _, app = _app(tmp_path, memory__enabled=False)
    async with _client(app) as c:
        body = (await c.get("/api/memory")).json()
        assert body["enabled"] is False and "关闭" in body["problem"] and "scopes" not in body
        resp = await c.put("/api/memory/project/a", json=_body())
    assert resp.status_code == 409 and "关闭" in resp.json()["detail"]


async def test_newer_format_makes_the_store_read_only(tmp_path):
    root = memory_root()
    root.mkdir(parents=True, exist_ok=True)
    (root / "FORMAT").write_text("99\n", encoding="utf-8")
    _, app = _app(tmp_path)
    async with _client(app) as c:
        body = (await c.get("/api/memory")).json()
        assert body["read_only"]
        resp = await c.put("/api/memory/project/a", json=_body())
    assert resp.status_code == 409


# ---------------------------------------------------------------------- 多项目
async def test_user_scope_is_shared_and_project_scope_follows_the_project(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    h = make_harness(ws, ["好的"])
    pool = HarnessPool(h, overrides=ServeOverrides(provider="mock"), auto_recover=False)
    pool.start()
    app = create_app(h, auto_recover=False, pool=pool)
    other = tmp_path / "other"
    other.mkdir()
    async with _client(app) as c:
        pid = (await c.post("/api/projects", json={"path": str(other), "name": "第二个"})).json()["id"]
        assert pid == project_id(other.resolve())
        await c.put("/api/memory/user/style", json=_body("共用", type="feedback"))
        await c.put("/api/memory/project/only-default", json=_body("默认项目的"))
        await c.put(f"/api/p/{pid}/memory/project/only-other", json=_body("第二个项目的"))
        mine = (await c.get("/api/memory")).json()["scopes"]
        theirs = (await c.get(f"/api/p/{pid}/memory")).json()["scopes"]
    assert [m["name"] for m in mine["user"]["items"]] == [m["name"] for m in theirs["user"]["items"]] == ["style"]
    assert [m["name"] for m in mine["project"]["items"]] == ["only-default"]
    assert [m["name"] for m in theirs["project"]["items"]] == ["only-other"]
    assert mine["project"]["key"] != theirs["project"]["key"]
