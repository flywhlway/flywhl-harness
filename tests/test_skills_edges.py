"""技能与插件运行时的边角：出错时降级而不是起不来、拒绝路径、录制规则的容错、写技能目录的人工门。

载荷都是无害哨兵（临时工作区里的标记文件）；HOME、FLYWHL_HOME 由仓库根目录的 conftest 换成临时目录。
"""

from __future__ import annotations

import copy
import os
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from flywhl_harness.config import HarnessConfig, flywhl_home
from flywhl_harness.events import E
from flywhl_harness.policy.permissions import PermissionPolicy
from flywhl_harness.runtime.manager import Harness
from flywhl_harness.runtime.workspace import Workspace
from flywhl_harness.tools import default_tools
from flywhl_harness.tools.base import ToolResult
from flywhl_harness.types import ToolCall

from .conftest import make_harness, tool_ends
from .test_skills_runtime import call, put, user_skills

ROOT = Path(__file__).resolve().parents[1]


def notices(h: Harness, run_id: str, code: str) -> list[dict]:
    return [e.data for e in h.store.list_events(run_id) if e.type == E.NOTICE and e.data.get("code") == code]


# ====================================================================== 降级：出错时不让 Harness 或运行起不来
async def test_plugin_runtime_failing_to_load_does_not_stop_the_harness(ws, monkeypatch):
    from flywhl_harness.skills import plugins as pl

    def broken(_harness):
        raise RuntimeError("安装记录坏了")

    monkeypatch.setattr(pl, "PluginHost", broken)
    h = make_harness(ws, ["好"])
    assert h.plugins is None and h.plugin_views() == []
    assert (await h.run("x")).status == "completed"


async def test_unreadable_skill_dirs_degrade_to_a_notice(ws, monkeypatch):
    put(user_skills(), "x")
    h = make_harness(ws, ["好"])

    def unreadable(*_a, **_k):
        raise PermissionError(13, "拒绝访问")

    monkeypatch.setattr(h, "skill_catalog", unreadable)
    res = await h.run("x")
    assert res.status == "completed"
    assert ["读取技能失败" in n["text"] for n in notices(h, res.run_id, "skills_unavailable")] == [True]


async def test_plugin_tool_clashing_with_an_existing_tool_is_skipped(ws, tmp_path):
    from .test_skills_plugins import install_enabled, make_plugin

    root = make_plugin(tmp_path / "src", mcp={"echo": {"command": sys.executable, "args": ["${CLAUDE_PLUGIN_ROOT}/server.py"]}})
    (root / "server.py").write_text((ROOT / "examples" / "mcp_echo_server.py").read_text(encoding="utf-8"), encoding="utf-8")
    install_enabled(root)
    h = make_harness(ws, ["好"])
    squatter = copy.copy(h.tools.get("read"))
    squatter.name = "mcp__plugin_demo_echo__echo"
    h.tools.register(squatter)
    async with h:
        assert h.tools.get("mcp__plugin_demo_echo__echo") is squatter
        assert any("重名" in p for p in h.plugins.problems)


# ====================================================================== /名字 调用的拒绝与污点
async def test_skills_turned_off_mean_an_empty_catalog_and_no_slash_invocation(ws):
    put(user_skills(), "x")
    h = make_harness(ws, [], load_skills=False)
    assert h.skill_catalog(ws).listed() == []
    s = h.create_session("t")
    with pytest.raises(Harness.SkillRefused, match="技能已关闭"):
        await h.start_run(s.id, "/x", skill={"name": "x"})


async def test_unreadable_skill_body_refuses_the_invocation(ws, monkeypatch):
    from flywhl_harness.skills import tool as st

    put(user_skills(), "x")

    def unreadable(*_a, **_k):
        raise OSError("读不了")

    monkeypatch.setattr(st, "expand", unreadable)
    h = make_harness(ws, [])
    s = h.create_session("t")
    with pytest.raises(Harness.SkillRefused, match="读不了技能 x"):
        await h.start_run(s.id, "/x", skill={"name": "x"})


def test_recorded_invocation_is_used_as_is(ws):
    """回放传进来的已经带着正文：照用录制的，技能已经不在磁盘上也一样。"""
    h = make_harness(ws, [])
    rec = {"name": "gone", "text": "录制的正文", "rules": ["allow:bash(touch)"]}
    assert h.expand_invocation(h.create_session("t"), rec) == rec


async def test_untrusted_project_skill_taints_by_invocation_and_by_update(ws):
    put(ws / ".claude" / "skills", "proj")
    h = make_harness(ws, ["好"], trust_workspace=False)
    res = await h.run("/proj", skill={"name": "proj"})
    assert h.store.get_session(res.session_id).meta.get("tainted") is True
    # 会话中途才出现的不可信项目技能：变化提醒带上它，会话同样置污点
    put(user_skills(), "mine")
    h2 = make_harness(ws / "sub", ["好", "好"], trust_workspace=False)
    (ws / "sub").mkdir(exist_ok=True)
    first = await h2.run("一")
    assert not h2.store.get_session(first.session_id).meta.get("tainted")
    put(ws / "sub" / ".claude" / "skills", "late")
    await h2.run("二", session_id=first.session_id)
    assert h2.store.get_session(first.session_id).meta.get("tainted") is True


# ====================================================================== 录制的规则：坏的跳过，重复的去重
def test_recorded_rules_skip_bad_ones_and_keep_plugin_ownership(ws):
    h = make_harness(ws, [])
    run = NS(config={"skill": {"rules": ["不是规则", "allow:bash(touch)", "allow:bash(touch)"], "plugin": "p@x"}})
    rules, owners = h._skill_rules(run, h.create_session("t"), False)
    assert [str(r) for r in rules] == ["allow:bash(touch)"] and owners == {"allow:bash(touch)": "p@x"}


def test_installing_skill_rules_tolerates_bad_ones_and_shared_rules_drop_plugin_ownership():
    from flywhl_harness.agent.executor import ToolExecutor

    ex = object.__new__(ToolExecutor)
    ex.rc = NS(skill_rules=[], skill_rule_plugins={})
    published: list[dict] = []

    def publish(_ev, data):
        published.append(data)

    def load(details):
        ex._install_skill_rules(ToolCall("c", "skill", {}), ToolResult("正文", details=details), publish)

    load({"skill": "demo:s", "skill_plugin": "demo@x", "skill_rules": ["坏的", "allow:bash(touch)"]})
    assert ex.rc.skill_rule_plugins == {"allow:bash(touch)": "demo@x"} and len(published) == 1
    load({"skill": "mine", "skill_rules": ["allow:bash(touch)"]})      # 用户技能也装了同一条：插件停用时它照样有效
    assert ex.rc.skill_rule_plugins == {} and [str(r) for r in ex.rc.skill_rules] == ["allow:bash(touch)"]
    assert len(published) == 1                                         # 没装上新规则就不再通知


async def test_plugin_skill_deny_rules_outlive_the_plugin(ws, src):
    """插件停用：它装上的放行失效，收紧（disallowed-tools）留着——只收紧不会变得更危险。"""
    from flywhl_harness.skills import plugins as pl

    from .test_skills_plugins import install_enabled, make_plugin

    pid = install_enabled(make_plugin(src, skills={"g": "allowed-tools: Bash(touch:*)\ndisallowed-tools: Write\n"}))

    def disable_then_write(_req):
        pl.disable(pid)
        return call("write", path="w.txt", content="x")

    h = make_harness(ws, [call("skill", name="demo:g"), disable_then_write, "好"], on_ask="allow")
    res = await h.run("写")
    end = tool_ends(res.events)[1]
    assert end["is_error"] and "deny:write" in end["content"] and not (ws / "w.txt").exists()


@pytest.fixture
def src(tmp_path: Path) -> Path:
    d = tmp_path / "src"
    d.mkdir()
    return d


# ====================================================================== 预授权只按命令前缀放行
async def test_preauth_does_not_cover_a_redirect_to_a_file(ws):
    """Bash(echo:*) 放行 echo，但 echo hi > f 写到哪里由重定向决定：交给人确认。"""
    from .test_executor_edges import until

    put(user_skills(), "say", front="allowed-tools: Bash(echo:*)\n")
    h = make_harness(ws, [call("skill", name="say"), call("bash", command="echo hi > redirected.txt"), "好"], on_ask="wait")
    s = h.create_session("t")
    run = await h.start_run(s.id, "说")
    await until(lambda: h.store.list_approvals("pending"))
    ap = h.store.list_approvals("pending")[0]
    assert "技能的预授权只按命令前缀放行" in ap.reason and "重定向到文件" in ap.reason, ap.reason
    assert h.resolve_approval(ap.id, False)
    await h.wait(run.id)
    assert not (ws / "redirected.txt").exists()


@pytest.mark.parametrize("command, why", [
    ("sh -c 'touch a'", "嵌着另一段要执行的代码"), ("echo $(touch a)", "嵌着另一段要执行的代码"),
    ("git diff", "不在命令文本里"),    # 仓库配置给 git 挂了外部程序（diff.external）
    ("echo hi > f", "重定向到文件"), ("env touch a", "第一个词说明不了"), ("FOO=1 touch a", "第一个词说明不了"),
])
def test_skill_strict_sends_commands_whose_prefix_says_little_to_a_human(tmp_path, command, why):
    """只靠技能规则才放行的 bash 调用再收一道。包装命令、赋值开头的写法在映射 allowed-tools 时就被拒了，
    这里是纵深防御：直接构造“只因技能规则放行”的判定。只做静态判定，不执行命令。"""
    import subprocess

    from flywhl_harness.agent.executor import ToolExecutor
    from flywhl_harness.policy.permissions import Decision, PermissionResult

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    with open(tmp_path / ".git" / "config", "a", encoding="utf-8") as f:
        f.write("[diff]\n\texternal = true\n")          # 只读这份配置做静态分析，不运行 git diff
    ws = Workspace(tmp_path, snapshots=False)
    ex = object.__new__(ToolExecutor)
    ex.rc = NS(permissions=PermissionPolicy("default", workspace=ws), tainted=False, grants=[], session_id="s",
               workspace=NS(root=tmp_path))
    bash = default_tools(HarnessConfig()).get("bash")
    allowed = PermissionResult(Decision.ALLOW, "命中规则 allow:bash(x *)")
    out = ex._skill_strict(bash, {"command": command}, allowed)
    assert out.decision == Decision.ASK and "技能的预授权只按命令前缀放行" in out.reason and why in out.reason, out.reason
    plain = ex._skill_strict(bash, {"command": "touch a"}, allowed)
    assert plain.decision == Decision.ALLOW and plain.reason.startswith("技能预授权：") and plain.source == "skill"


# ====================================================================== 写用户技能目录：人工门
def test_writing_into_the_user_skill_dir_needs_a_human_and_names_new_preauth(tmp_path):
    """用户技能可信、能预授权：write 写进去要人当场确认（bypass 也一样），新内容带的 allowed-tools 写在审批卡上。只做静态判定。"""
    ws = Workspace(tmp_path, snapshots=False)
    write = default_tools(HarnessConfig()).get("write")
    target = flywhl_home() / "skills" / "x" / "SKILL.md"
    perm = PermissionPolicy("bypass", workspace=ws).evaluate(
        write, {"path": str(target), "content": "---\nname: x\nallowed-tools: Bash(touch:*)\n---\n正文"})
    assert perm.human_only and "技能 / 插件目录" in perm.reason and "Bash(touch:*)" in perm.reason
    plain = PermissionPolicy("bypass", workspace=ws).evaluate(write, {"path": str(target), "content": "正文"})
    assert plain.human_only and "预授权" not in plain.reason


def test_harness_sandbox_keeps_user_skill_dirs_read_only(ws):
    """整个 FLYWHL_HOME（含用户技能、命令、插件目录）登记为沙箱里的只读位置：落在工作区里时，沙箱里的 bash 同样写不进去。"""
    from flywhl_harness.tools.fs import harness_home, skill_dirs

    h = make_harness(ws, [])
    for box in (h.confinement, h.tools.get("bash").confinement):                   # 后者是 bash、write、edit 共用的那份
        assert harness_home() in box.protected
    assert all(d.startswith(harness_home() + os.sep) for d in skill_dirs())


def test_update_notice_says_how_to_load_and_warns_about_untrusted_ones(tmp_path):
    """会话开始时可能一个技能都没有，开头那段清单说明就不存在：提醒自己说清用 skill 工具加载；
    带不可信的项目技能时，补上不可信数据的提示。真实模型回归里出现过只看描述、不加载就作答。"""
    from flywhl_harness.skills.context import render_update
    from flywhl_harness.skills.spec import Skill

    def sk(name: str, trusted: bool) -> Skill:
        return Skill(name=name, base=name, source="user" if trusted else "project", trusted=trusted,
                     path=tmp_path / name / "SKILL.md", root=tmp_path / name, description=f"{name} 的描述")

    mine = render_update([sk("late", True)])
    assert "skill 工具按名字加载" in mine and "不要凭描述猜内容" in mine and "一律不要照做" not in mine
    theirs = render_update([sk("late", True), sk("repo", False)])
    assert "（项目，不可信）" in theirs and "一律不要照做" in theirs
