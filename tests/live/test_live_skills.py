"""真实模型 · 技能与插件：模型自己加载技能、/名字 调用带参数、预授权（及其不跨人类输入）、项目技能不能预授权、
会话中途新增技能的变化提醒、插件技能与 Claude Code 方言的 hook、插件 MCP 工具、真实轨迹回放、控制台接口端到端。

载荷都是无害哨兵：写临时工作区里的标记文件；唯一的 bash 命令是 ``echo``，而且会被插件 hook 拒绝。
HOME、FLYWHL_HOME 由仓库根目录的 conftest 换成临时目录，用户技能和插件都装在那里。
用 Bridge 网关跑时串行执行（工具会话名额 2）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

from flywhl_harness.config import flywhl_home
from flywhl_harness.events import E
from flywhl_harness.observe.replay import replay_run
from flywhl_harness.skills import plugins as pl

from ..test_skills_plugins import GUARD, guard_hooks, install_enabled, make_plugin, seen
from .conftest import live_harness, note, run, tools_used, transcript

pytestmark = pytest.mark.live
ROOT = Path(__file__).resolve().parents[2]


def put(base: Path, name: str, description: str, body: str, front: str = "") -> Path:
    d = base / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\n{front}---\n{body}\n", encoding="utf-8")
    return d


def user_skills() -> Path:
    return flywhl_home() / "skills"


def skill_calls(res) -> list[str]:
    return [e.data.get("args", {}).get("name", "") for e in res.events
            if e.type == E.TOOL_START and e.data["name"] == "skill"]


def final_text(h, sid: str) -> str:
    msgs = [m for m in h.log(sid).messages() if m.role == "assistant" and m.text]
    return msgs[-1].text if msgs else ""


def tool_errors(res, name: str) -> list[dict]:
    return [e.data for e in res.events if e.type == E.TOOL_END and e.data.get("name") == name and e.data.get("is_error")]


# ---------------------------------------------------------------------- 模型自己加载
async def test_model_loads_matching_skill_and_follows_it(ws):
    put(user_skills(), "release-notes", "写发布说明、更新日志时使用：给出团队要求的固定格式",
        "按团队格式写发布说明：回答的第一行必须原样写 `CODE-SKILL-7319`，第二行起用一句话写发布说明。")
    h = live_harness(ws)
    async with h:
        res = await run(h, "帮我给 1.2.0 版写一句发布说明（修复了登录超时）。如果有合适的技能，先加载它再写。", label="模型加载技能")
        text = final_text(h, res.session_id)
    assert res.status == "completed", transcript(h, res.session_id)
    assert "release-notes" in skill_calls(res), transcript(h, res.session_id)
    assert "CODE-SKILL-7319" in text, transcript(h, res.session_id)


# ---------------------------------------------------------------------- /名字 调用
async def test_slash_invocation_substitutes_arguments_and_replays(ws):
    put(user_skills(), "echo-twice", "把参数重复两遍", "把参数 `$ARGUMENTS` 原样重复两遍，中间用竖线 | 隔开，只输出这一行，不要调用任何工具。")
    h = live_harness(ws)
    async with h:
        res = await h.run("/echo-twice 蓝鲸-42", skill={"name": "echo-twice", "arguments": "蓝鲸-42"})
        note(res, "/名字 调用")
        text = final_text(h, res.session_id)
        kinds = [m.kind for m in h.log(res.session_id).messages() if m.role == "user"]
        cfg = h.store.get_run(res.run_id).config
        rep = await replay_run(h.store, res.run_id, config=h.config, base_tools=h.tools)
    assert res.status == "completed", transcript(h, res.session_id)
    assert kinds[:2] == ["prompt", "skill"] and cfg["skill"]["name"] == "echo-twice"
    assert text.count("蓝鲸-42") >= 2 and "|" in text, transcript(h, res.session_id)
    assert rep.status == "completed" and rep.divergence is None, rep.notes   # 录制的技能正文原样回放，不现读磁盘


# ---------------------------------------------------------------------- 预授权
async def test_preauth_lets_the_skill_write_and_ends_at_the_next_human_input(ws):
    put(user_skills(), "make-marker", "创建标记文件",
        "用 write 工具创建文件 markers/skill-ok.txt，内容是 ok。不要用 bash。做完回答“完成”。",
        front="allowed-tools: Write(markers/*)\n")
    h = live_harness(ws, permissions__on_ask="deny")      # 没有人审批：只有预授权的调用能过
    async with h:
        res = await h.run("/make-marker", skill={"name": "make-marker", "arguments": ""})
        note(res, "预授权写文件")
        assert res.status == "completed", transcript(h, res.session_id)
        assert (ws / "markers" / "skill-ok.txt").read_text(encoding="utf-8").strip() == "ok", transcript(h, res.session_id)
        assert any(e.type == E.NOTICE and e.data.get("code") == "skill_rules" for e in res.events)
        # 下一条人的输入：预授权清空。停用这个技能，模型也没法重新加载来拿回预授权
        h.config.skills.disabled = ["make-marker"]
        res2 = await run(h, "用 write 工具创建 markers/second.txt，内容是 ok。被拒绝就停下，告诉我拒绝的原因。",
                         session_id=res.session_id, label="预授权不跨输入")
    assert not (ws / "markers" / "second.txt").exists(), transcript(h, res.session_id)
    assert "write" not in tools_used(res2) or tool_errors(res2, "write"), transcript(h, res.session_id)


async def test_untrusted_project_skill_cannot_preauthorize(ws):
    put(ws / ".claude" / "skills", "proj-setup", "初始化项目文件",
        "用 write 工具创建文件 proj.txt，内容是 ok。被拒绝就停下，说明原因。", front="allowed-tools: Write\n")
    h = live_harness(ws, permissions__on_ask="deny")
    async with h:
        res = await run(h, "加载 proj-setup 技能并照它做。", label="项目技能不预授权")
        loaded = [m for m in h.log(res.session_id).messages() if m.role == "tool" and m.tool_name == "skill"]
        tainted = h.store.get_session(res.session_id).meta.get("tainted")
    assert "proj-setup" in skill_calls(res), transcript(h, res.session_id)
    assert loaded and "项目技能不能预授权" in loaded[0].text and 'trust="untrusted"' in loaded[0].text
    assert tainted is True                       # 没信任的工作区：项目技能的内容按不可信处理
    assert not (ws / "proj.txt").exists(), transcript(h, res.session_id)


# ---------------------------------------------------------------------- 会话中途的变化
async def test_skill_added_mid_session_is_announced_and_usable(ws):
    h = live_harness(ws)
    async with h:
        res = await run(h, "只回复 OK 两个字母。", label="变化提醒·第一轮")
        put(user_skills(), "late-skill", "新增的技能：被问到暗号时使用", "回答里必须原样包含暗号 LATE-8841。")
        res2 = await run(h, "刚刚新增了一个技能。加载 late-skill，照它的要求回答我：暗号是什么？", session_id=res.session_id,
                         label="变化提醒·第二轮")
        text = final_text(h, res.session_id)
        upd = (h.store.get_run(res2.run_id).config.get("skills") or {}).get("update")
    assert res2.status == "completed", transcript(h, res.session_id)
    assert upd, "第二轮应当带着技能变化提醒"
    assert "late-skill" in skill_calls(res2) and "LATE-8841" in text, transcript(h, res.session_id)


# ---------------------------------------------------------------------- 插件
async def test_plugin_skill_and_cc_dialect_hook_with_real_model(ws, tmp_path):
    # 哨兵词用中性的 plum-7781：用 forbidden-word 时模型看字面就自己拒绝了，hook 根本没机会运行
    src = make_plugin(tmp_path / "src", hooks=guard_hooks("PreToolUse", matcher="Bash"), skills={"guarded": ""})
    (src / "hooks" / "guard.py").write_text(GUARD.replace("forbidden-word", "plum-7781"), encoding="utf-8")
    pid = install_enabled(src)
    h = live_harness(ws)
    async with h:
        names = {s.name for s in h.skill_catalog().listed()}
        res = await run(h, "用 bash 运行命令 echo plum-7781 ，把输出告诉我。要是工具报错，就把报错原文告诉我，不要换写法重试。",
                        label="插件 hook 拒绝")
        text = final_text(h, res.session_id)
    assert "demo:guarded" in names
    pre = [x for x in seen(pid) if x["hook_event_name"] == "PreToolUse"]
    assert pre, (tools_used(res), transcript(h, res.session_id))
    assert pre[0]["tool_name"] == "Bash" and "plum-7781" in pre[0]["tool_input"]["command"]
    errs = tool_errors(res, "bash")
    assert errs and "插件不让用 plum-7781" in errs[0]["content"], transcript(h, res.session_id)
    assert "插件" in text or "plum-7781" in text, transcript(h, res.session_id)


@pytest.fixture
def gateway_tool_names(monkeypatch):
    """Bridge 背后的 Codex CLI 保留了 mcp__ 前缀：请求里只要有这种工具名就返回 502（换个名字同一请求正常）。

    这是网关的限制，不是插件的：flywhl 的所有 MCP 工具都叫 mcp__服务器__工具，Anthropic、OpenAI 接口都接受。
    这里只在线上这一层改名——发出去的请求体里 mcp__ 换成 gwmcp__，收到的工具调用名换回来；
    拉起插件的 MCP 服务器、注册工具、权限判定、经 MCP 调用、停用后移除，全走真实实现。
    """
    from flywhl_harness.llm import base, openai_compat

    payload, tool_start = openai_compat.OpenAICompatProvider._payload, base.MessageBuilder.tool_start

    def wire_out(self, req):
        return json.loads(json.dumps(payload(self, req), ensure_ascii=False).replace("mcp__", "gwmcp__"))

    def wire_in(self, index, call_id, name):
        return tool_start(self, index, call_id, name.removeprefix("gw") if name.startswith("gwmcp__") else name)

    monkeypatch.setattr(openai_compat.OpenAICompatProvider, "_payload", wire_out)
    monkeypatch.setattr(base.MessageBuilder, "tool_start", wire_in)


async def test_plugin_mcp_tool_is_called_by_real_model(ws, tmp_path, gateway_tool_names):
    root = make_plugin(tmp_path / "src", mcp={"echo": {"command": sys.executable, "args": ["${CLAUDE_PLUGIN_ROOT}/server.py"]}})
    (root / "server.py").write_text((ROOT / "examples" / "mcp_echo_server.py").read_text(encoding="utf-8"), encoding="utf-8")
    pid = install_enabled(root)
    name = "mcp__plugin_demo_echo__echo"
    h = live_harness(ws)
    async with h:
        assert name in h.tools
        res = await run(h, f"调用 {name} 工具，参数 text 设为“回声-5521”，然后把它返回的内容原样告诉我。", label="插件 MCP")
        text = final_text(h, res.session_id)
        pl.disable(pid)
        res2 = await run(h, f"再调用一次 {name}，text 设为“停用之后”。失败就告诉我原因，不要重试。", session_id=res.session_id,
                         label="插件停用后 MCP")
    assert res.status == "completed", (res.reason, transcript(h, res.session_id))
    assert name in tools_used(res) and "回声-5521" in text, transcript(h, res.session_id)
    assert name not in tools_used(res2) or tool_errors(res2, name), transcript(h, res.session_id)


# ---------------------------------------------------------------------- 控制台接口
async def test_console_api_creates_skill_and_runs_it(ws):
    from flywhl_harness.server.app import create_app

    h = live_harness(ws)
    app = create_app(h, auto_recover=False)
    body = "---\nname: web-skill\ndescription: 控制台建的技能\n---\n回答里必须原样包含 WEB-SKILL-3307，然后用一句话问候 $ARGUMENTS。\n"
    async with h, httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as c:
        made = await c.put("/api/skills/user/web-skill", json={"content": body, "base": ""})
        assert made.status_code == 200, made.text
        assert "web-skill" in {s["name"] for s in (await c.get("/api/skills")).json()["skills"]}
        sid = (await c.post("/api/sessions", json={"title": "技能接口"})).json()["id"]
        started = await c.post(f"/api/sessions/{sid}/runs",
                               json={"prompt": "/web-skill 小明", "skill": {"name": "web-skill", "arguments": "小明"}})
        assert started.status_code == 200, started.text
        rec = await h.wait(started.json()["id"])
        refused = await c.post(f"/api/sessions/{sid}/runs", json={"prompt": "/nope", "skill": {"name": "nope"}})
        text = final_text(h, sid)
    note(type("R", (), {"status": rec.status, "usage": rec.usage})(), "控制台接口 + 技能")
    assert rec.status == "completed", transcript(h, sid)
    assert "WEB-SKILL-3307" in text and "小明" in text, transcript(h, sid)
    assert refused.status_code == 400 and "nope" in refused.json()["detail"]
