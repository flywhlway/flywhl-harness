"""配置界面的接口与热更新：保存后重建项目的 Harness，忙的项目等运行结束，失败时保留旧的；放宽要确认；按暴露面限制。

不执行任何命令：模型是内置演示模型或脚本化模型；配置里的 hook 只登记、不触发（重建失败的用例在构造时就被拒绝）。
HOME 与 FLYWHL_HOME 由根目录的 conftest 换成临时目录，用户配置与密钥都写在那里。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from flywhl_harness import Harness, ScriptedProvider, keystore
from flywhl_harness import config_edit as ce
from flywhl_harness.config import HarnessConfig, TrustRequest
from flywhl_harness.runtime import projects as projects_mod
from flywhl_harness.runtime.projects import HarnessPool, ServeOverrides
from flywhl_harness.server.app import create_app
from flywhl_harness.tools.base import Effect, tool

ORIGIN = "http://127.0.0.1:8765"
HOOK = '[[hooks]]\nevent = "stop"\ncommand = "python3 check.py"\n'


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN)


def _loader(ws: Path):
    """与 cli 的 default_loader 同样的形状：不弹确认，等待信任的那一份随结果返回。"""
    def load(*, user_data=None, trace=None):
        pending: list[TrustRequest] = []
        cfg = HarnessConfig.load(project_root=ws, trust=lambda req: pending.append(req) or False, user_data=user_data,
                                 trace=trace, provider="mock")
        if trace is not None:
            trace["cli"] = {"provider"}
        return cfg, (pending[0] if pending else None)
    return load


def _setup(tmp_path: Path, *, policy: str = "full", factory=None, files: dict[str, str] | None = None):
    ws = tmp_path / "ws"
    ws.mkdir()
    for name, text in (files or {}).items():
        (ws / name).write_text(text, encoding="utf-8")
    load = _loader(ws)
    cfg, pending = load()
    make = factory or Harness
    h = make(cfg)
    pool = HarnessPool(h, overrides=ServeOverrides(provider="mock"), auto_recover=False, default_loader=load,
                       factory=make, default_config_trust=pending)
    pool.start()
    return h, pool, create_app(h, auto_recover=False, pool=pool, config_policy=policy)


async def _until(cond, timeout: float = 5.0) -> None:
    for _ in range(int(timeout / 0.02)):
        if cond():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("等待超时")


async def _save(c, values: dict, *, confirm: str | None = None):
    base = (await c.get("/api/config")).json()["base"]
    return await c.put("/api/config", json={"values": values, "base": base, "confirm": confirm})


# ---------------------------------------------------------------------- 读取
async def test_get_config_lists_schema_values_and_sources(tmp_path, monkeypatch):
    ce.write_user({"budget": {"max_turns": 7}, "api_key": "sk-sentinel-in-file"}, ce.MISSING)
    monkeypatch.setenv("FLYWHL_THINKING", "enabled")
    _, pool, app = _setup(tmp_path, files={"flywhl.toml": "max_tokens = 300\n"})
    async with _client(app) as c:
        resp = await c.get("/api/config")
    body = resp.json()
    assert "sk-sentinel-in-file" not in resp.text                   # 密钥不出服务端
    assert body["user"]["api_key"] == ce.MASK and body["user"]["budget.max_turns"] == 7
    assert {f["key"] for f in body["schema"]} == set(ce._leaves())
    proj = body["project"]
    assert proj["default"] and proj["effective"]["budget.max_turns"] == 7 and proj["effective"]["max_tokens"] == 300
    assert proj["sources"]["budget.max_turns"] == ["user"] and proj["sources"]["max_tokens"] == ["project"]
    assert proj["sources"]["thinking"] == ["env"] and proj["sources"]["provider"] == ["cli"]
    assert proj["env"]["thinking"] == "FLYWHL_THINKING" and proj["unapplied"] == []
    assert body["policy"] == "full" and body["hot"] is True and body["status"][pool.default_id]["state"] == "applied"


# ---------------------------------------------------------------------- 保存与热更新
async def test_saving_rebuilds_the_idle_default_project_and_retires_the_old_one(tmp_path):
    h, pool, app = _setup(tmp_path)
    async with _client(app) as c:
        resp = await _save(c, {"budget.max_turns": 9, "max_tokens": 1234})
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"][pool.default_id]["state"] == "applied"
        assert sorted(resp.json()["changed"]) == ["budget.max_turns", "max_tokens"]
        new = pool.default
        assert new is not h and h.retired and new.config.budget.max_turns == 9
        assert (await c.get("/api/info")).json()["budget"]["max_turns"] == 9   # 请求落在新的 Harness 上
        # 会话库是同一个：之前的会话还在
        s = (await c.post("/api/sessions", json={"title": "热更新之后"})).json()
        assert any(x["id"] == s["id"] for x in (await c.get("/api/sessions")).json())
        same = await _save(c, {"budget.max_turns": 9, "max_tokens": 1234})   # 生效的配置没变：不重建
        assert same.status_code == 200 and pool.default is new
    with pytest.raises(Harness.Retired):
        await h.start_run(s["id"], "旧对象不能再起运行")
    assert ce.read_user()[0] == {"budget": {"max_turns": 9}, "max_tokens": 1234}


async def test_stale_base_is_a_conflict(tmp_path):
    _, _, app = _setup(tmp_path)
    async with _client(app) as c:
        base = (await c.get("/api/config")).json()["base"]
        ce.write_user({"max_tokens": 10}, base)   # 别处改了文件
        resp = await c.put("/api/config", json={"values": {"max_tokens": 20}, "base": base})
    assert resp.status_code == 409 and resp.json()["detail"]["code"] == "conflict"
    assert ce.read_user()[0] == {"max_tokens": 10}


async def test_invalid_values_are_rejected_with_per_key_errors(tmp_path):
    _, _, app = _setup(tmp_path)
    async with _client(app) as c:
        resp = await _save(c, {"budget.max_turns": "many", "permissions.mode": "root"})
    errors = resp.json()["detail"]["errors"]
    assert resp.status_code == 422 and {"budget.max_turns", "permissions.mode"} <= set(errors)
    assert ce.read_user()[1] == ce.MISSING   # 没有写文件


async def test_loosening_needs_the_exact_confirmation_digest(tmp_path):
    _, pool, app = _setup(tmp_path)
    async with _client(app) as c:
        values = {"permissions.mode": "bypass", "permissions.rules": ["allow:bash(git push*)"]}
        pre = (await c.post("/api/config/preview", json={"values": values})).json()
        assert len(pre["risky"]) == 2 and pre["errors"] == {} and not pre["blocked"]
        first = await _save(c, values)
        assert first.status_code == 409 and first.json()["detail"]["code"] == "confirm"
        assert first.json()["detail"]["digest"] == pre["digest"]
        wrong = await _save(c, values, confirm=ce.digest_of(["别的清单"]))
        assert wrong.status_code == 409
        more = {**values, "permissions.on_ask": "allow"}        # 确认之后又多放宽了一项：旧摘要不算数
        assert (await _save(c, more, confirm=pre["digest"])).status_code == 409
        ok = await _save(c, values, confirm=pre["digest"])
        assert ok.status_code == 200, ok.text
    assert pool.default.config.permissions.mode == "bypass"


async def test_masked_secrets_survive_a_save_without_being_sent_back(tmp_path):
    ce.write_user({"hooks": [{"event": "stop", "command": "python3 check.py", "env": {"API_TOKEN": "tok-sentinel"}}]},
                  ce.MISSING)
    _, _, app = _setup(tmp_path)
    async with _client(app) as c:
        user = (await c.get("/api/config")).json()["user"]
        assert user["hooks"][0]["env"]["API_TOKEN"] == ce.MASK
        resp = await _save(c, {**user, "budget.max_turns": 11})
        assert resp.status_code == 200, resp.text
    saved = ce.read_user()[0]
    assert saved["hooks"][0]["env"]["API_TOKEN"] == "tok-sentinel" and saved["budget"]["max_turns"] == 11


async def test_busy_project_is_rebuilt_after_its_run_ends(tmp_path, monkeypatch):
    monkeypatch.setattr(projects_mod, "APPLY_POLL", 0.05)
    gate, entered = asyncio.Event(), []

    @tool(name="hold", effect=Effect.READ)
    async def hold(ctx) -> str:
        """等用例放行。"""
        entered.append(True)
        await gate.wait()
        return "完成"

    def factory(cfg):
        h = Harness(cfg, provider=ScriptedProvider([{"tool_calls": [{"name": "hold", "args": {}}]}, "结束"]),
                    model="scripted")
        h.tools.register(hold)
        return h

    h, pool, app = _setup(tmp_path, factory=factory)
    async with _client(app) as c:
        sid = (await c.post("/api/sessions", json={"title": "长任务"})).json()["id"]
        rid = (await c.post(f"/api/sessions/{sid}/runs", json={"prompt": "开始"})).json()["id"]
        await _until(lambda: entered)
        resp = await _save(c, {"budget.max_turns": 5})
        assert resp.json()["status"][pool.default_id]["state"] == "pending"
        assert pool.default is h and h.config.budget.max_turns == 40   # 正在跑的运行用开跑时的配置
        cfg = (await c.get("/api/config")).json()
        assert "budget.max_turns" in cfg["project"]["unapplied"]
        gate.set()
        await _until(lambda: pool.default is not h)
        assert pool.default.config.budget.max_turns == 5 and h.retired
        assert (await c.get(f"/api/runs/{rid}")).json()["status"] == "completed"
        assert pool.apply_states()[pool.default_id]["state"] == "applied"


async def test_failed_rebuild_keeps_the_old_harness(tmp_path):
    h, pool, app = _setup(tmp_path)
    # require_pinned 下没锁版本的包：Harness 构造时就拒绝，hook 不会执行
    values = {"permissions.require_pinned": True, "hooks": [{"event": "stop", "command": "npx cowsay-sentinel"}]}
    async with _client(app) as c:
        pre = (await c.post("/api/config/preview", json={"values": values})).json()
        resp = await _save(c, values, confirm=pre["digest"])
        assert resp.status_code == 200
        st = resp.json()["status"][pool.default_id]
        assert st["state"] == "failed" and "require_pinned" in st["error"]
        assert pool.default is h and not h.retired
        assert (await c.get("/api/info")).status_code == 200


async def test_external_edits_are_applied_by_the_watcher(tmp_path):
    h, pool, app = _setup(tmp_path)
    pool.start_watch(interval=0.05)
    try:
        ce.write_user({"budget": {"max_turns": 13}}, ce.MISSING)
        await _until(lambda: pool.default is not h)
        assert pool.default.config.budget.max_turns == 13
        keystore.put("OPENROUTER_API_KEY", "or-sentinel")   # 只换密钥、配置不变：同样要重建（provider 拿新密钥）
        mid = pool.default
        await _until(lambda: pool.default is not mid)
    finally:
        await pool.aclose()


async def test_default_project_config_trust_applies_without_restart(tmp_path):
    _, pool, app = _setup(tmp_path, files={"flywhl.toml": HOOK})
    req = pool.default_config_trust
    assert req is not None and pool.default.config.hooks == []
    async with _client(app) as c:
        ok = (await c.post(f"/api/projects/{pool.default_id}/trust-config", json={"digest": req.digest})).json()
    assert ok["restart_required"] is False and ok["apply"]["state"] == "applied"
    assert [x.command for x in pool.default.config.hooks] == ["python3 check.py"] and pool.default_config_trust is None


async def test_projects_opened_later_read_the_new_config_and_open_ones_are_rebuilt(tmp_path):
    _, pool, app = _setup(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    async with _client(app) as c:
        pid = (await c.post("/api/projects", json={"path": str(other)})).json()["id"]
        await c.get(f"/api/p/{pid}/info")
        before = pool.opened(pid)
        resp = await _save(c, {"budget.max_turns": 21})
        assert resp.json()["status"][pid]["state"] == "applied"
        assert pool.opened(pid) is not before and pool.opened(pid).config.budget.max_turns == 21
        assert (await c.get(f"/api/config?project={pid}")).json()["project"]["effective"]["budget.max_turns"] == 21
    await pool.aclose()


# ---------------------------------------------------------------------- 密钥
async def test_secrets_are_write_only(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    _, _, app = _setup(tmp_path)
    async with _client(app) as c:
        resp = await c.put("/api/config/secrets/OPENAI_API_KEY", json={"value": "sk-ui-sentinel"})
        assert resp.status_code == 200 and resp.json()["status"] == "saved" and "sk-ui-sentinel" not in resp.text
        prov = await c.get("/api/config/providers")
        assert "sk-ui-sentinel" not in prov.text
        body = prov.json()
        assert body["secrets"]["OPENAI_API_KEY"] == "saved"
        assert {p["name"]: p for p in body["profiles"]}["openai"]["key"] == "saved"
        assert any(m["name"] == "deepseek-flash" for m in body["models"])
        assert (await c.put("/api/config/secrets/bad-name", json={"value": "x"})).status_code == 400
        assert (await c.put("/api/config/secrets/X_KEY", json={"value": "a\nb"})).status_code == 400
        gone = await c.delete("/api/config/secrets/OPENAI_API_KEY")
        assert gone.json()["removed"] and gone.json()["status"] is None
    assert keystore.lookup("OPENAI_API_KEY") is None


# ---------------------------------------------------------------------- 暴露面
async def test_safe_policy_blocks_loosening_but_allows_the_rest(tmp_path):
    _, pool, app = _setup(tmp_path, policy="safe")
    async with _client(app) as c:
        pre = (await c.post("/api/config/preview", json={"values": {"permissions.sandbox": "off"}})).json()
        assert pre["blocked"]
        blocked = await _save(c, {"permissions.sandbox": "off"}, confirm=pre["digest"])
        assert blocked.status_code == 403 and blocked.json()["detail"]["code"] == "blocked"
        test = await c.post("/api/config/test-model", json={"values": {"base_url": "https://elsewhere.example/v1"}})
        assert test.status_code == 403                       # 测试也不能把请求发到新地址
        assert (await _save(c, {"budget.max_turns": 3})).status_code == 200
        assert (await c.get("/api/config")).json()["policy_reason"]
    assert pool.default.config.budget.max_turns == 3


async def test_readonly_policy_only_reads(tmp_path):
    _, _, app = _setup(tmp_path, policy="readonly")
    async with _client(app) as c:
        assert (await c.get("/api/config")).json()["policy"] == "readonly"
        assert (await _save(c, {"budget.max_turns": 3})).status_code == 403
        assert (await c.put("/api/config/secrets/A_KEY", json={"value": "x"})).status_code == 403
        assert (await c.delete("/api/config/secrets/A_KEY")).status_code == 403
        assert (await c.post("/api/config/test-model", json={})).status_code == 403
        assert (await c.post("/api/config/apply")).status_code == 403
    assert ce.read_user()[1] == ce.MISSING


def test_config_policy_matrix():
    from flywhl_harness.server.exposure import config_policy

    assert config_policy(expose=False, no_token=False, terminal=True) == "full"
    assert config_policy(expose=True, no_token=False, terminal=False) == "safe"
    assert config_policy(expose=True, no_token=False, terminal=True) == "full"
    assert config_policy(expose=False, no_token=True, terminal=False) == "readonly"


# ---------------------------------------------------------------------- 连通性测试
async def test_test_model_confirms_new_destinations_and_runs_the_checks(tmp_path):
    _, _, app = _setup(tmp_path)
    async with _client(app) as c:
        moved = await c.post("/api/config/test-model", json={"values": {"base_url": "https://elsewhere.example/v1"}})
        assert moved.status_code == 409 and moved.json()["detail"]["code"] == "confirm"
        res = await c.post("/api/config/test-model", json={})   # 当前配置：内置演示模型，不联网
        assert res.status_code == 200
        body = res.json()
        assert body["spec"].startswith("mock:") and isinstance(body["steps"], list)


def test_cli_default_loader_matches_the_startup_load(tmp_path, monkeypatch):
    import argparse

    from flywhl_harness.cli import default_loader

    (tmp_path / "flywhl.toml").write_text("max_tokens = 222\n" + HOOK)
    monkeypatch.chdir(tmp_path)
    args = argparse.Namespace(config=None, workspace=str(tmp_path), provider="mock", model=None, mode="plan", yes=False,
                              sandbox=None, net_allow=None, network=None, approve=None)
    trace: dict = {}
    cfg, pending = default_loader(args)(trace=trace)
    assert cfg.max_tokens == 222 and cfg.permissions.mode == "plan" and cfg.hooks == []
    assert pending is not None and any("check.py" in r for r in pending.risky)
    assert {"provider", "permissions.mode", "workspace"} <= trace["cli"]
    cfg2, _ = default_loader(args)(user_data={"budget": {"max_turns": 4}})
    assert cfg2.budget.max_turns == 4 and json.dumps(ce.read_user()[0]) == "{}"   # 试加载不写文件


async def test_preview_text_never_carries_a_secret_back(tmp_path):
    """放宽项会引用 hook 命令和 MCP 启动参数，校验错误会带上写错的那一项：返回之前都要把密钥换掉。"""
    ce.write_user({"hooks": [{"event": "stop", "command": "python3 a.py --token tok-old-sentinel"}]}, ce.MISSING)
    _, _, app = _setup(tmp_path)
    async with _client(app) as c:
        user = (await c.get("/api/config")).json()["user"]
        values = {**user, "hooks": [*user["hooks"], {"event": "stop", "command": "python3 b.py --token tok-new-sentinel"}],
                  "mcp_servers": {"m": {"command": "srv-sentinel", "args": ["--api-key", "k-mcp-sentinel"]}}}
        r = (await c.post("/api/config/preview", json={"values": values})).json()
        assert r["risky"] and "tok-new-sentinel" not in json.dumps(r) and "k-mcp-sentinel" not in json.dumps(r), r
        bad = {**user, "mcp_servers": {"m": {"command": "srv", "nope": 1, "env": {"SVC_TOKEN": "env-sentinel"}}}}
        r = (await c.post("/api/config/preview", json={"values": bad})).json()
        assert r["errors"] and "env-sentinel" not in json.dumps(r), r
        assert "tok-old-sentinel" not in (await c.get("/api/config")).text
