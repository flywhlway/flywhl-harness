"""档位（profile）：教学档与现有默认值逐字段一致，生产力档只改对照表里的字段，显式写的字段盖过档位，项目配置选不了档位。
以及生产力档带来的“沙箱里的命令免确认”（permissions.auto_allow_sandboxed）的边界。"""

from __future__ import annotations

import warnings
from dataclasses import asdict
from pathlib import Path

import pytest

from flywhl_harness import config_edit as ce
from flywhl_harness.config import (PROFILE_DEFAULTS, PROFILE_NAMES, HarnessConfig, UntrustedConfigWarning, apply_profile,
                                   flywhl_home, split_untrusted)
from flywhl_harness.policy.permissions import Boundary, Decision, PermissionPolicy
from flywhl_harness.runtime.projects import ServeOverrides
from flywhl_harness.runtime.workspace import Workspace
from flywhl_harness.tools import default_tools
from flywhl_harness.tools.confine import Confinement
from flywhl_harness.tools.egress import parse_rules


def _flat(d: dict, prefix: str = "") -> dict:
    out = {}
    for k, v in d.items():
        if isinstance(v, dict) and k not in ("backend", "mcp_servers", "extra_body"):
            out.update(_flat(v, f"{prefix}{k}."))
        else:
            out[f"{prefix}{k}"] = v
    return out


def _user_config(text: str) -> None:
    f = flywhl_home() / "config.toml"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text, encoding="utf-8")


# ---------------------------------------------------------------------- 档位本身
def test_teaching_profile_is_exactly_the_existing_defaults(tmp_path):
    """教学档 = 字段声明的默认值：直接构造、显式选教学档、什么都不写，三者逐字段相同。"""
    plain = asdict(HarnessConfig())
    assert plain["profile"] == "teaching"
    assert asdict(apply_profile(HarnessConfig(), "teaching")) == plain
    assert asdict(HarnessConfig.load(workspace=str(tmp_path))) == {**plain, "workspace": str(tmp_path)}
    assert asdict(HarnessConfig.load(workspace=str(tmp_path), profile="teaching")) == {**plain, "workspace": str(tmp_path)}


def test_teaching_defaults_are_pinned():
    """教学档的关键默认值（任务说明里列出的现状）不能被档位改动顺手改掉。"""
    c = HarnessConfig()
    assert (c.enable_demo_tools, c.budget.max_turns, c.budget.max_tool_calls, c.max_stop_blocks, c.web.fetch_scope) == \
        (True, 40, 200, 3, "ask")
    assert (c.permissions.mode, c.permissions.on_ask, c.permissions.auto_allow_sandboxed) == ("default", "wait", False)


def test_productivity_profile_changes_only_the_listed_fields():
    teach = _flat(asdict(HarnessConfig()))
    prod = _flat(asdict(apply_profile(HarnessConfig(), "productivity")))
    changed = {k for k in teach if teach[k] != prod[k]}
    assert changed == set(_flat(PROFILE_DEFAULTS["productivity"])) | {"profile"}
    assert prod["permissions.mode"] == "accept_edits" and prod["permissions.auto_allow_sandboxed"] is True
    assert (prod["budget.max_turns"], prod["budget.max_tool_calls"], prod["enable_demo_tools"]) == (200, 1000, False)
    # 安全边界不随档位变
    for k in ("permissions.sandbox", "permissions.sandbox_network", "permissions.network_allow", "permissions.on_ask",
              "permissions.strip_secret_env", "trust_workspace", "snapshots"):
        assert prod[k] == teach[k], k


def test_unknown_profile_is_an_error(tmp_path):
    with pytest.raises(ValueError, match="profile"):
        HarnessConfig(profile="turbo")
    with pytest.raises(ValueError, match="profile"):
        HarnessConfig.load(workspace=str(tmp_path), profile="turbo")
    _user_config('profile = "turbo"\n')
    with pytest.raises(ValueError, match="profile"):
        HarnessConfig.load(workspace=str(tmp_path))


def test_explicit_fields_override_the_profile_defaults(tmp_path):
    """用户配置选了生产力档，又显式写了某几项：写了的以用户为准，没写的取生产力档。"""
    _user_config('profile = "productivity"\n[budget]\nmax_turns = 50\n[permissions]\nmode = "default"\n')
    cfg = HarnessConfig.load(workspace=str(tmp_path))
    assert cfg.profile == "productivity"
    assert cfg.budget.max_turns == 50 and cfg.permissions.mode == "default"
    assert cfg.budget.max_tool_calls == 1000 and cfg.permissions.auto_allow_sandboxed is True


def test_profile_precedence(tmp_path, monkeypatch):
    """显式参数 > FLYWHL_PROFILE > -c 文件 > 用户配置 > 教学档。"""
    _user_config('profile = "productivity"\n')
    assert HarnessConfig.load(workspace=str(tmp_path)).profile == "productivity"
    given = tmp_path / "given.toml"
    given.write_text('profile = "teaching"\n', encoding="utf-8")
    assert HarnessConfig.load(given, workspace=str(tmp_path)).profile == "teaching"
    monkeypatch.setenv("FLYWHL_PROFILE", "productivity")
    trace: dict = {}
    cfg = HarnessConfig.load(given, workspace=str(tmp_path), trace=trace)
    assert cfg.profile == "productivity" and trace["env"]["profile"] == "FLYWHL_PROFILE"
    cfg = HarnessConfig.load(given, workspace=str(tmp_path), profile="teaching")
    assert cfg.profile == "teaching" and cfg.budget.max_turns == 40


def test_project_config_cannot_choose_the_profile(tmp_path, monkeypatch):
    """启动目录的 flywhl.toml 写档位一律丢弃并告警：信任过也一样（档位放宽审批）。"""
    (tmp_path / "flywhl.toml").write_text('profile = "productivity"\n[budget]\nmax_turns = 12\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    with pytest.warns(UntrustedConfigWarning, match="profile"):
        cfg = HarnessConfig.load(trust=lambda req: True)
    assert cfg.profile == "teaching" and cfg.permissions.mode == "default" and cfg.budget.max_turns == 12
    # 用户自己选了生产力档时，项目配置写教学档同样不算
    _user_config('profile = "productivity"\n')
    (tmp_path / "flywhl.toml").write_text('profile = "teaching"\n', encoding="utf-8")
    with pytest.warns(UntrustedConfigWarning):
        assert HarnessConfig.load().profile == "productivity"


def test_project_config_turning_on_sandboxed_auto_allow_needs_trust(tmp_path):
    safe, risky = split_untrusted({"permissions": {"auto_allow_sandboxed": True}})
    assert risky == ["permissions.auto_allow_sandboxed = True"] and safe == {"permissions": {}}
    safe, risky = split_untrusted({"permissions": {"auto_allow_sandboxed": False}})
    assert not risky and safe == {"permissions": {"auto_allow_sandboxed": False}}
    (tmp_path / "flywhl.toml").write_text('[permissions]\nauto_allow_sandboxed = true\n', encoding="utf-8")
    with warnings.catch_warnings(record=True):
        warnings.simplefilter("always")
        cfg = HarnessConfig.load(project_root=tmp_path)
    assert cfg.permissions.auto_allow_sandboxed is False


def test_cli_and_serve_overrides_carry_the_profile(tmp_path):
    from flywhl_harness.cli import main   # noqa: F401  导入即校验参数表能建起来

    ov = ServeOverrides(profile="productivity")
    assert ov.load_kwargs()["profile"] == "productivity" and "profile" in ov.keys()
    cfg = ov.apply(HarnessConfig.load(workspace=str(tmp_path), **ov.load_kwargs()))
    assert cfg.profile == "productivity" and cfg.permissions.mode == "accept_edits"
    assert "profile" not in ServeOverrides().keys()


def test_profile_names_cover_the_defaults_table():
    assert set(PROFILE_DEFAULTS) == set(PROFILE_NAMES)


# ---------------------------------------------------------------------- 控制台
def test_console_schema_and_loosening_know_the_profile():
    f = ce.schema_map()["profile"]
    assert f.kind == "enum" and tuple(f.choices) == PROFILE_NAMES and f.default == "teaching"
    assert ce.validate({"profile": "productivity"}) == {}
    assert "profile" in ce.validate({"profile": "turbo"})
    a, b = ce.user_config({}), ce.user_config({"profile": "productivity"})
    assert b.permissions.mode == "accept_edits" and b.budget.max_turns == 200   # 按档位取默认值，与 load 一致
    lines = ce.loosened(a, b)
    assert lines[0].startswith("档位：teaching → productivity")
    assert "权限模式：default → accept_edits" in lines and "沙箱里的命令免确认（auto_allow_sandboxed）" in lines
    # 两档不是单纯的包含关系：退回教学档时联网读取范围从 cited 放宽到 ask，同样要确认
    assert ce.loosened(b, a) == ["读取范围：cited → ask"]
    # 生产力档里显式改回 default 模式：放宽里不再有模式这一行
    c = ce.user_config({"profile": "productivity", "permissions": {"mode": "default"}})
    assert "权限模式：default → accept_edits" not in ce.loosened(a, c)


# ---------------------------------------------------------------------- 沙箱里的命令免确认
def _policy(tmp_path: Path, boundary: Boundary, *, auto: bool = True, mode: str = "default") -> tuple[PermissionPolicy, dict]:
    ws = Workspace(tmp_path, tmp_path / ".flywhl", snapshots=False)
    tools = {t.name: t for t in default_tools(HarnessConfig(), tmp_path / ".flywhl")}
    return PermissionPolicy(mode, workspace=ws, auto_allow_sandboxed=auto, boundary=boundary), tools


ACTIVE = Boundary(active=True, closed_network=False, level="linux")
CLOSED = Boundary(active=True, closed_network=True, level="linux")


@pytest.mark.parametrize("cmd,boundary,want", [
    ("pytest -q", CLOSED, Decision.ALLOW),                 # 写级：沙箱兜得住
    ("python3 calc.py", CLOSED, Decision.ALLOW),
    ("mkdir -p build && touch build/x", CLOSED, Decision.ALLOW),
    ("python3 calc.py", ACTIVE, Decision.ASK),             # 白名单里有主机：脚本能连出去，分级挡不住，照问
    ("pytest -q", ACTIVE, Decision.ASK),
    ("pip install requests", ACTIVE, Decision.ASK),
    ("pip install requests", CLOSED, Decision.ALLOW),      # 网络完全关闭：出不去
    ("python3 -c 'print(1)'", CLOSED, Decision.ALLOW),
    ("git push --force origin main", CLOSED, Decision.ASK),   # 高危照问
    ("rm -rf ~", CLOSED, Decision.DENY),                   # 灾难性命令照拒（纯判定，不执行）
    ("cat ~/.ssh/id_rsa", CLOSED, Decision.DENY),          # 凭证位置照拒（纯判定）
    ("git status \"$(touch x)\"", CLOSED, Decision.ASK),   # 实际执行的程序不在命令文本里
    ("echo x > .claude/skills/a/SKILL.md", CLOSED, Decision.ASK),   # 写技能目录：托管 ask
    ("pytest -q", Boundary(), Decision.ASK),               # 沙箱没生效：不放行
    ("pytest -q", Boundary(active=False, problem="sandbox-exec 启动失败"), Decision.ASK),
])
def test_sandboxed_auto_allow_boundaries(tmp_path, cmd, boundary, want):
    policy, tools = _policy(tmp_path, boundary)
    assert policy.evaluate(tools["bash"], {"command": cmd}).decision == want


def test_sandboxed_auto_allow_is_off_unless_configured(tmp_path):
    policy, tools = _policy(tmp_path, CLOSED, auto=False)
    assert policy.evaluate(tools["bash"], {"command": "pytest -q"}).decision == Decision.ASK


def test_sandboxed_auto_allow_keeps_taint_and_the_human_gate(tmp_path):
    policy, tools = _policy(tmp_path, CLOSED)
    assert policy.evaluate(tools["bash"], {"command": "pytest -q"}, tainted=True).decision == Decision.ASK
    tools["bash"].confinement = Confinement("linux", "allowlist")
    r = policy.evaluate(tools["bash"], {"command": "touch x", "outside_sandbox": True})
    assert r.decision == Decision.ASK and r.human_only


def test_sandboxed_auto_allow_respects_user_rules_and_modes(tmp_path):
    ws = Workspace(tmp_path, tmp_path / ".flywhl", snapshots=False)
    tools = {t.name: t for t in default_tools(HarnessConfig(), tmp_path / ".flywhl")}
    p = PermissionPolicy("default", ["ask:bash(pytest*)"], workspace=ws, auto_allow_sandboxed=True, boundary=CLOSED)
    assert p.evaluate(tools["bash"], {"command": "pytest -q"}).decision == Decision.ASK   # 用户的 ask 规则先于模式
    p = PermissionPolicy("plan", workspace=ws, auto_allow_sandboxed=True, boundary=CLOSED)
    assert p.evaluate(tools["bash"], {"command": "pytest -q"}).decision == Decision.DENY  # plan 是只读上限
    policy, _ = _policy(tmp_path, CLOSED, mode="accept_edits")
    assert policy.evaluate(tools["bash"], {"command": "pytest -q"}).decision == Decision.ALLOW


@pytest.mark.parametrize("box,active,closed", [
    (Confinement(), False, False),                                            # off
    (Confinement("linux", "allowlist"), True, True),                          # 空白名单
    (Confinement("linux", "deny"), True, True),
    (Confinement("linux", "allow"), True, False),
    (Confinement("macos", "allowlist", parse_rules(["pypi.org"])), True, False),
    (Confinement("linux", "allowlist", sockets=[("/run/x.sock", "/run/x.sock")]), True, False),
    (Confinement("off", "allowlist", problem="没有 bwrap"), False, False),
])
def test_boundary_is_derived_from_the_real_confinement(box, active, closed):
    b = Boundary.of(box)
    assert (b.active, b.closed_network) == (active, closed)


class RecordingBash:
    """替身 bash：权限判定、人工门与真 bash 完全一样（继承 ShellTool），执行时只记下命令，不真的跑。"""

    @staticmethod
    def install(h) -> list[str]:
        from flywhl_harness.tools.base import ToolResult
        from flywhl_harness.tools.shell import BashTool as ShellTool

        ran: list[str] = []

        class _Fake(ShellTool):
            async def execute(self, args, ctx):
                ran.append(args["command"])
                return ToolResult("ok")

        fake = _Fake()
        fake.confinement = h.confinement
        h.tools.register(fake, replace=True)
        return ran


async def test_productivity_profile_runs_sandboxed_commands_without_asking(ws):
    """端到端：生产力档 + 沙箱生效，写级命令不建审批卡（on_ask = wait 也不挂起）。"""
    from .conftest import make_harness

    h = make_harness(ws, [{"tool_calls": [{"name": "bash", "args": {"command": "pytest -q"}}]}, "完成"], on_ask="wait")
    h.config.permissions.auto_allow_sandboxed = True
    h.confinement = Confinement("linux", "allowlist")
    ran = RecordingBash.install(h)
    res = await h.run("跑测试")
    assert res.status == "completed" and ran == ["pytest -q"]
    assert h.store.list_approvals(None) == []
