"""「技能」页的接口：用户技能的版本与校验、预授权确认、回收目录、插件的确认启用、市场、策略、多项目挂载。

只走 HTTP 接口，不执行任何命令：插件里没有 hook 与 MCP，模型是脚本化模型。HOME 与 FLYWHL_HOME 由根目录的
conftest 换成临时目录，用户技能和插件都装在那里。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from flywhl_harness.runtime.projects import HarnessPool, ServeOverrides, project_id
from flywhl_harness.server.app import create_app
from flywhl_harness.skills.catalog import state_dir, user_skills_dir

from .conftest import make_harness

ORIGIN = "http://127.0.0.1:8765"


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN)


def _app(tmp_path: Path, *, policy: str = "full", **cfg):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    h = make_harness(ws, ["好的"], **cfg)
    return h, create_app(h, auto_recover=False, config_policy=policy)


def _md(name: str, body: str = "正文", extra: str = "") -> str:
    return f"---\nname: {name}\ndescription: {name} 的说明\n{extra}---\n{body}\n"


def _plugin(base: Path, name: str = "tool") -> Path:
    src = base / name
    (src / "skills" / "use").mkdir(parents=True)
    (src / "skills" / "use" / "SKILL.md").write_text(_md("use", "插件技能正文"), encoding="utf-8")
    (src / ".claude-plugin").mkdir()
    (src / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name, "version": "1.0.0"}), encoding="utf-8")
    return src


# ---------------------------------------------------------------------- 技能
async def test_user_skill_lifecycle_with_versions_and_trash(tmp_path):
    h, app = _app(tmp_path)
    (h.workspace_root / ".claude" / "skills" / "repo").mkdir(parents=True)
    (h.workspace_root / ".claude" / "skills" / "repo" / "SKILL.md").write_text(_md("repo"), encoding="utf-8")
    async with _client(app) as c:
        made = await c.put("/api/skills/user/notes", json={"content": _md("notes", "第一版"), "base": ""})
        assert made.status_code == 200, made.text
        etag = made.json()["etag"]
        assert (user_skills_dir() / "notes" / "SKILL.md").read_text(encoding="utf-8").endswith("第一版\n")
        again = await c.put("/api/skills/user/notes", json={"content": _md("notes"), "base": ""})
        assert again.status_code == 409 and again.json()["detail"]["code"] == "conflict"   # 同名已存在
        stale = await c.put("/api/skills/user/notes", json={"content": _md("notes"), "base": "0" * 16})
        assert stale.status_code == 409
        (user_skills_dir() / "notes" / "ref.md").write_text("参考", encoding="utf-8")
        got = (await c.get("/api/skills/item/notes")).json()
        assert got["editable"] and got["etag"] == etag and "第一版" in got["text"] and got["files"] == ["ref.md"]
        ov = (await c.get("/api/skills")).json()
        by = {s["name"]: s for s in ov["skills"]}
        assert by["notes"]["editable"] and by["notes"]["source"] == "user"
        assert by["repo"]["source"] == "project" and not by["repo"]["editable"]
        assert (await c.delete("/api/skills/user/notes", params={"base": "x"})).status_code == 409
        gone = await c.delete("/api/skills/user/notes", params={"base": etag})
        assert gone.status_code == 200
        trash = Path(gone.json()["trash"])
        assert trash.parent == state_dir() / "trash" and (trash / "ref.md").is_file()   # 整个目录挪走，能找回来
        assert not (user_skills_dir() / "notes").exists()
        assert (await c.get("/api/skills/item/notes")).status_code == 404


@pytest.mark.parametrize("content, msg", [
    (_md("other"), "和目录名"),
    ("---\nname: [坏\n---\n", "读不懂"),
    (_md("notes", "连接串 password=hunter2hunter2"), "不能保存"),
    (_md("notes", "x" * (300 * 1024)), "超过"),
])
async def test_user_skill_is_validated_before_writing(tmp_path, content, msg):
    _, app = _app(tmp_path)
    async with _client(app) as c:
        resp = await c.put("/api/skills/user/notes", json={"content": content, "base": ""})
    assert resp.status_code == 400 and msg in resp.json()["detail"], resp.text
    assert not (user_skills_dir() / "notes").exists()


async def test_bad_names_and_symlinks_are_refused(tmp_path):
    _, app = _app(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    user_skills_dir().mkdir(parents=True, exist_ok=True)
    (user_skills_dir() / "linked").symlink_to(outside)
    async with _client(app) as c:
        assert (await c.put("/api/skills/user/Bad_Name", json={"content": _md("x"), "base": ""})).status_code == 400
        resp = await c.put("/api/skills/user/linked", json={"content": _md("linked"), "base": ""})
    assert resp.status_code == 400 and "软链接" in resp.json()["detail"]
    assert list(outside.iterdir()) == []


async def test_new_allowed_tools_need_confirmation(tmp_path):
    _, app = _app(tmp_path)
    content = _md("deploy", extra="allowed-tools: Bash(make deploy:*)\n")
    async with _client(app) as c:
        ask = await c.put("/api/skills/user/deploy", json={"content": content, "base": ""})
        assert ask.status_code == 409
        detail = ask.json()["detail"]
        assert detail["code"] == "confirm" and "Bash(make deploy:*)" in detail["risky"][0]
        assert not (user_skills_dir() / "deploy").exists()
        ok = await c.put("/api/skills/user/deploy", json={"content": content, "base": "", "confirm": detail["digest"]})
        assert ok.status_code == 200
        # 只改正文、预授权不变：不再确认
        same = await c.put("/api/skills/user/deploy", json={"content": content.replace("正文", "新正文"),
                                                            "base": ok.json()["etag"]})
        assert same.status_code == 200


async def test_overview_still_lists_skills_when_they_are_turned_off(tmp_path):
    _, app = _app(tmp_path, load_skills=False)
    d = user_skills_dir() / "notes"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(_md("notes"), encoding="utf-8")
    async with _client(app) as c:
        ov = (await c.get("/api/skills")).json()
    assert ov["enabled"] is False and [s["name"] for s in ov["skills"]] == ["notes"]


# ---------------------------------------------------------------------- 插件
async def test_plugin_install_review_enable_disable_uninstall(tmp_path):
    _, app = _app(tmp_path)
    src = _plugin(tmp_path)
    async with _client(app) as c:
        assert (await c.post("/api/plugins/install", json={"source": "tool"})).status_code == 400   # 相对路径不收
        rec = (await c.post("/api/plugins/install", json={"source": str(src)})).json()
        assert rec["id"] == "tool@local" and rec["enabled"] is False
        rv = (await c.get("/api/plugins/tool@local/review")).json()
        assert rv["intact"] and [s["name"] for s in rv["skills"]] == ["tool:use"]
        bad = await c.post("/api/plugins/tool@local/enable", json={"digest": "0" * 64})
        assert bad.status_code == 400 and "摘要" in bad.json()["detail"]
        assert (await c.post("/api/plugins/tool@local/enable", json={"digest": rv["digest"]})).status_code == 200
        listed = (await c.get("/api/plugins")).json()
        assert listed["items"][0]["enabled"] is True and listed["sandbox"]["level"]
        assert "tool:use" in {s["name"] for s in (await c.get("/api/skills")).json()["skills"]}
        assert "插件技能正文" in (await c.get("/api/skills/item/tool:use")).json()["text"]
        assert (await c.post("/api/plugins/tool@local/disable")).status_code == 200
        assert "tool:use" not in {s["name"] for s in (await c.get("/api/skills")).json()["skills"]}   # 停用立即生效
        assert (await c.delete("/api/plugins/tool@local")).status_code == 200
        assert (await c.get("/api/plugins")).json()["items"] == []
        assert (await c.get("/api/plugins/tool@local/review")).status_code == 400


async def test_marketplace_from_a_local_directory(tmp_path):
    _, app = _app(tmp_path)
    repo = tmp_path / "market"
    (repo / ".claude-plugin").mkdir(parents=True)
    (repo / ".claude-plugin" / "marketplace.json").write_text(json.dumps({
        "name": "team", "owner": {"name": "t"}, "plugins": [{"name": "tool", "source": "./plugins/tool", "description": "工具"}],
    }), encoding="utf-8")
    _plugin(repo / "plugins")
    async with _client(app) as c:
        m = await c.post("/api/marketplaces", json={"source": str(repo)})
        assert m.status_code == 200 and m.json()["alias"] == "team"
        assert [x["alias"] for x in (await c.get("/api/marketplaces")).json()["items"]] == ["team"]
        assert [e["id"] for e in (await c.get("/api/marketplaces/team/plugins")).json()["items"]] == ["tool@team"]
        rec = (await c.post("/api/plugins/install", json={"source": "tool@team"})).json()
        assert rec["id"] == "tool@team"
        busy = await c.delete("/api/marketplaces/team")
        assert busy.status_code == 400 and "先卸载" in busy.json()["detail"]
        assert (await c.delete("/api/plugins/tool@team")).status_code == 200
        assert (await c.delete("/api/marketplaces/team")).status_code == 200


# ---------------------------------------------------------------------- 策略与挂载
async def test_market_operations_do_not_block_the_server_loop(tmp_path, monkeypatch):
    """市场操作里有同步重活（复制并哈希插件目录、删目录、阻塞的 DNS）：放在工作线程的事件循环里跑，服务照常响应。"""
    import asyncio
    import time

    from flywhl_harness.skills import market as mk

    async def slow_refresh(alias):
        time.sleep(0.4)
        await asyncio.sleep(0)          # 协程照样能 await：在它自己的事件循环里
        return {"alias": alias}

    monkeypatch.setattr(mk, "refresh", slow_refresh)
    _, app = _app(tmp_path)
    ticks = 0

    async def tick():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.02)
            ticks += 1

    t = asyncio.create_task(tick())
    try:
        async with _client(app) as c:
            resp = await c.post("/api/marketplaces/x/refresh")
    finally:
        t.cancel()
    assert resp.status_code == 200 and resp.json() == {"alias": "x"}
    assert ticks >= 10, ticks


async def test_readonly_policy_can_look_but_not_write(tmp_path):
    _, app = _app(tmp_path, policy="readonly")
    async with _client(app) as c:
        assert (await c.get("/api/skills")).json()["policy"] == "readonly"
        for method, url, body in [("put", "/api/skills/user/x", {"content": _md("x"), "base": ""}),
                                  ("post", "/api/plugins/install", {"source": "/tmp/x"}),
                                  ("post", "/api/plugins/x@local/disable", None),
                                  ("delete", "/api/plugins/x@local", None),
                                  ("post", "/api/marketplaces", {"source": "/tmp/x"})]:
            resp = await c.request(method, url, json=body)
            assert resp.status_code == 403, (url, resp.text)


async def test_safe_policy_blocks_loosening_but_allows_disable(tmp_path):
    _, app = _app(tmp_path, policy="safe")
    src = _plugin(tmp_path)
    from flywhl_harness.skills import plugins as pl

    pid = pl.install(src)["id"]
    pl.enable(pid, pl.review(pid)["digest"])
    async with _client(app) as c:
        for method, url, body in [("put", "/api/skills/user/x", {"content": _md("x"), "base": ""}),
                                  ("post", "/api/plugins/install", {"source": str(src)}),
                                  ("post", f"/api/plugins/{pid}/enable", {"digest": "x"}),
                                  ("post", f"/api/plugins/{pid}/update", None),
                                  ("post", "/api/marketplaces", {"source": str(tmp_path)})]:
            resp = await c.request(method, url, json=body)
            assert resp.status_code == 403 and "本机执行命令" in resp.json()["detail"], (url, resp.text)
        assert (await c.post(f"/api/plugins/{pid}/disable")).status_code == 200
        assert (await c.delete(f"/api/plugins/{pid}")).status_code == 200


async def test_safe_policy_cannot_take_down_a_plugins_hooks(tmp_path):
    """带 hook 的插件：停用、卸载就是拆掉它的 hook（可能是 PreToolUse 守卫），和删除配置里的 hook 一样算放宽。"""
    from flywhl_harness.skills import plugins as pl

    _, app = _app(tmp_path, policy="safe")
    src = _plugin(tmp_path, "guard")
    (src / "hooks").mkdir()
    (src / "hooks" / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": "true"}]}]}}), encoding="utf-8")
    pid = pl.install(src)["id"]
    pl.enable(pid, pl.review(pid)["digest"])
    async with _client(app) as c:
        assert [p["guards"] for p in (await c.get("/api/plugins")).json()["items"]] == [True]
        for resp in (await c.post(f"/api/plugins/{pid}/disable"), await c.delete(f"/api/plugins/{pid}")):
            assert resp.status_code == 403, resp.text
        assert pl.Registry().load()[pid]["enabled"]
    pl.disable(pid)                                  # 停用之后 hook 本来就不运行，卸载不再算放宽
    async with _client(app) as c:
        assert (await c.delete(f"/api/plugins/{pid}")).status_code == 200


async def test_project_prefix_sees_its_own_project_skills(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    h = make_harness(ws, ["好的"])
    pool = HarnessPool(h, overrides=ServeOverrides(provider="mock"), auto_recover=False)
    pool.start()
    app = create_app(h, auto_recover=False, pool=pool)
    other = tmp_path / "other"
    (other / ".claude" / "skills" / "only-here").mkdir(parents=True)
    (other / ".claude" / "skills" / "only-here" / "SKILL.md").write_text(_md("only-here"), encoding="utf-8")
    async with _client(app) as c:
        pid = (await c.post("/api/projects", json={"path": str(other), "name": "第二个"})).json()["id"]
        assert pid == project_id(other.resolve())
        mine = {s["name"] for s in (await c.get("/api/skills")).json()["skills"]}
        theirs = {s["name"] for s in (await c.get(f"/api/p/{pid}/skills")).json()["skills"]}
    assert "only-here" not in mine and "only-here" in theirs
