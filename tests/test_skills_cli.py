"""命令行：flywhl skills / flywhl plugin。不建 Harness；启用必须先看确认页（非交互要带 --digest）。"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import pytest

from flywhl_harness.cli import main
from flywhl_harness.config import HarnessConfig, SkillsConfig, flywhl_home
from flywhl_harness.skills import cli as scli
from flywhl_harness.skills import plugins as pl


def run(capsys, *argv: str) -> tuple[int, str, str]:
    with pytest.raises(SystemExit) as e:
        main(list(argv))
    out = capsys.readouterr()
    return int(e.value.code or 0), out.out, out.err


def plugin_dir(base: Path) -> Path:
    root = base / "demo"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "demo", "version": "1.0.0"}), encoding="utf-8")
    (root / "skills" / "greet").mkdir(parents=True)
    (root / "skills" / "greet" / "SKILL.md").write_text("---\nname: greet\ndescription: 打招呼\n---\n你好\n", encoding="utf-8")
    return root


def test_skills_list_show_path(capsys, ws):
    d = flywhl_home() / "skills" / "deploy"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: deploy\ndescription: 发布流程\n---\n第一步\n", encoding="utf-8")
    p = ws / ".claude" / "skills" / "lint"
    p.mkdir(parents=True)
    (p / "SKILL.md").write_text("---\nname: lint\ndescription: 检查\n---\n", encoding="utf-8")
    code, out, _ = run(capsys, "skills", "-w", str(ws))
    assert code == 0 and "deploy" in out and "发布流程" in out and "lint" in out and "（不可信）" in out
    code, out, _ = run(capsys, "skills", "show", "deploy", "-w", str(ws))
    assert code == 0 and "第一步" in out
    code, _, err = run(capsys, "skills", "show", "nope", "-w", str(ws))
    assert code == 1 and "没有名为 nope" in err
    code, out, _ = run(capsys, "skills", "path", "-w", str(ws))
    assert str(flywhl_home() / "skills") in out


def test_plugin_install_enable_needs_digest_when_not_interactive(capsys, ws, tmp_path):
    src = plugin_dir(tmp_path)
    code, out, _ = run(capsys, "plugin", "validate", str(src), "-w", str(ws))
    assert code == 0 and "demo 1.0.0" in out
    code, out, _ = run(capsys, "plugin", "install", str(src), "-w", str(ws))
    assert code == 0 and "demo@local（未启用）" in out
    code, out, err = run(capsys, "plugin", "enable", "demo@local", "-w", str(ws))   # pytest 下 stdin 不是终端
    assert code == 1 and "--digest" in err and "demo:greet" in out                   # 确认页照样打印
    assert pl.Registry().get("demo@local")["enabled"] is False
    code, _, err = run(capsys, "plugin", "enable", "demo@local", "--digest", "0" * 64, "-w", str(ws))
    assert code == 1 and "确认页" in err
    digest = pl.review("demo@local")["digest"]
    code, out, _ = run(capsys, "plugin", "enable", "demo@local", "--digest", digest, "-w", str(ws))
    assert code == 0 and pl.Registry().get("demo@local")["enabled"] is True
    code, out, _ = run(capsys, "skills", "-w", str(ws))
    assert "demo:greet" in out
    code, out, _ = run(capsys, "plugin", "list", "-w", str(ws))
    assert "demo@local" in out and "已启用" in out
    code, out, _ = run(capsys, "plugin", "disable", "demo@local", "-w", str(ws))
    assert code == 0 and pl.Registry().get("demo@local")["enabled"] is False
    code, out, _ = run(capsys, "plugin", "uninstall", "demo@local", "-w", str(ws))
    assert code == 0 and pl.Registry().load() == {}


def test_marketplace_cli(capsys, ws, tmp_path):
    repo = tmp_path / "mkt"
    (repo / ".claude-plugin").mkdir(parents=True)
    (repo / ".claude-plugin" / "marketplace.json").write_text(json.dumps(
        {"name": "team", "owner": {"name": "t"}, "plugins": [{"name": "demo", "source": "./demo", "description": "演示"}]}),
        encoding="utf-8")
    plugin_dir(repo)
    code, out, _ = run(capsys, "plugin", "marketplace", "add", str(repo), "-w", str(ws))
    assert code == 0 and "已添加市场 team" in out
    code, out, _ = run(capsys, "plugin", "marketplace", "browse", "team", "-w", str(ws))
    assert "demo@team" in out
    code, out, _ = run(capsys, "plugin", "install", "demo@team", "-w", str(ws))
    assert code == 0 and "demo@team" in out
    code, _, err = run(capsys, "plugin", "marketplace", "remove", "team", "-w", str(ws))
    assert code == 1 and "先卸载" in err


def test_plugin_strings_are_escaped_before_reaching_the_terminal():
    """插件来的描述里带 ESC、回车、双向覆盖和换行：打印前一律转义，不能改颜色、覆盖行或伪造确认页的行。"""
    from flywhl_harness.skills.cli import _scrub, safe

    evil = "ok\x1b[8m藏起来\r✓ 会运行\u202egnp.exe\n摘要：假的"
    out = safe(evil)
    assert "\x1b" not in out and "\r" not in out and "\u202e" not in out and "\n" not in out
    assert "\\x1b[8m" in out and "\\u202e" in out and "藏起来" in out
    assert safe("中文 与 emoji 🙂") == "中文 与 emoji 🙂"
    rv = _scrub({"description": evil, "diff": {"text_diffs": [{"diff": "-a\n+b\x1b[2J"}]}, "n": 3})
    assert "\n" not in rv["description"] and rv["n"] == 3
    assert rv["diff"]["text_diffs"][0]["diff"] == "-a\n+b\\x1b[2J"


# ====================================================================== 直接调 cmd_*：配置、交互输入由测试给出
def _cfg(ws: Path, **kw) -> HarnessConfig:
    skills = kw.pop("skills", None) or SkillsConfig()
    return HarnessConfig(workspace=str(ws), trust_workspace=True, skills=skills, **kw)


def _skill(base: Path, name: str, front: str = "", body: str = "正文\n") -> Path:
    d = base / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {name} 的用法\n{front}---\n{body}", encoding="utf-8")
    return d


def skills_cmd(capsys, cfg: HarnessConfig, action: str = "list", target: str | None = None) -> tuple[int, str, str]:
    code = scli.cmd_skills(argparse.Namespace(action=action, target=target), cfg)
    out = capsys.readouterr()
    return code, out.out, out.err


def plugin_cmd(capsys, cfg: HarnessConfig, action: str, target: str | None = None, extra: str | None = None,
               **kw) -> tuple[int, str, str]:
    ns = argparse.Namespace(action=action, target=target, extra=extra, digest=kw.get("digest"),
                            keep_data=kw.get("keep_data", False), name=kw.get("name"))
    code = asyncio.run(scli.cmd_plugin(ns, cfg))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_skills_list_says_why_a_skill_cannot_be_used(capsys, ws):
    home = flywhl_home() / "skills"
    (home / "garbled").mkdir(parents=True)
    (home / "garbled" / "SKILL.md").write_bytes(b"---\nname: garbled\n---\n\xff\xfe")
    _skill(home, "off")
    _skill(home, "dup")
    _skill(ws / ".claude" / "skills", "dup")
    cfg = _cfg(ws, load_skills=False, skills=SkillsConfig(disabled=["off"]))
    code, out, _ = skills_cmd(capsys, cfg)
    assert code == 0 and "关闭了技能（load_skills = false）" in out
    assert "读不懂：不是 UTF-8 文本" in out and "已停用：用户配置 skills.disabled 停用了它" in out
    assert "被用户技能" in out and "遮蔽" in out


def test_skills_show_spells_out_invocation_flags_preauth_and_unsupported_fields(capsys, ws):
    _skill(flywhl_home() / "skills", "flags",
           "disable-model-invocation: true\nuser-invocable: false\nallowed-tools: Bash(touch:*)\ncontext: fork\n")
    _skill(ws / ".claude" / "skills", "proj", "allowed-tools: Bash(touch:*)\n")
    cfg = _cfg(ws)
    code, out, _ = skills_cmd(capsys, cfg, "show", "flags")
    assert code == 0 and "只能 /名字 调用；不能 /名字 调用；带预授权" in out
    assert "allowed-tools：Bash(touch:*)" in out and "! context: fork" in out
    code, out, _ = skills_cmd(capsys, cfg, "show", "proj")
    assert code == 0 and "（这个来源不预授权）" in out and "带预授权" not in out
    with pytest.raises(SystemExit, match="要给技能名"):
        skills_cmd(capsys, cfg, "show")


def test_empty_catalog_says_where_skills_go(capsys, ws):
    code, out, _ = skills_cmd(capsys, _cfg(ws))
    assert code == 0 and "没有技能。放一个" in out


def test_plugin_views_only_take_enabled_untampered_plugins(ws, tmp_path):
    from .test_skills_plugins import install_enabled, make_plugin

    cfg = _cfg(ws)
    pl.install(make_plugin(tmp_path / "a", "idle"))
    pid = install_enabled(make_plugin(tmp_path / "b", "live"))
    assert [v.id for v in scli._plugin_views(cfg)] == [pid]
    assert scli._plugin_views(_cfg(ws, skills=SkillsConfig(plugins=False))) == []
    root = pl._abs(pl.Registry().get(pid)["path"])
    f = root / "skills" / "greet" / "SKILL.md"
    f.chmod(0o644)                                           # 版本目录装好后是只读的
    f.write_text("---\nname: greet\n---\n改过了\n", encoding="utf-8")
    assert scli._plugin_views(cfg) == []                     # 摘要对不上：当没启用
    pl.Registry().path.write_text("{不是 JSON", encoding="utf-8")
    assert scli._plugin_views(cfg) == []                     # 安装记录坏了：技能清单照样出，只是没有插件技能


def test_plugin_review_page_update_flow_and_interactive_enable(capsys, ws, tmp_path, monkeypatch):
    """确认页把 hook、MCP（含展开的变量、和用户配置重名的）、待确认的更新差异都摆出来；交互启用要输入 y。"""
    from .test_skills_plugins import guard_hooks, make_plugin

    src = make_plugin(tmp_path, hooks=guard_hooks("PreToolUse"), mcp={
        "echo": {"command": sys.executable, "args": ["${CLAUDE_PLUGIN_ROOT}/server.py"], "env": {"TOKEN": "${DEMO_TOKEN}"}},
        "taken": {"command": "true"}, "remote": {"type": "http", "url": "https://example.invalid/mcp"}})
    cfg = _cfg(ws, mcp_servers={"plugin_demo_taken": {"command": "true"}})
    assert plugin_cmd(capsys, cfg, "install", str(src))[0] == 0
    code, out, _ = plugin_cmd(capsys, cfg, "update", "demo@local")
    assert code == 0 and "已是最新" in out
    skill = src / "skills" / "greet" / "SKILL.md"
    skill.write_text(skill.read_text(encoding="utf-8") + "第二版\n", encoding="utf-8")
    code, out, _ = plugin_cmd(capsys, cfg, "update", "demo@local")
    assert code == 0 and "已更新（还没启用过" in out

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _p: "n")
    code, out, _ = plugin_cmd(capsys, cfg, "enable", "demo@local")
    assert code == 1 and "没有启用" in out and pl.Registry().get("demo@local")["enabled"] is False
    assert "PreToolUse" in out and "会运行" in out and "环境变量：TOKEN" in out and "DEMO_TOKEN" in out
    assert "plugin_demo_taken：不运行，和用户配置里的 MCP 服务器重名" in out and "只支持 stdio 服务器" in out
    monkeypatch.setattr("builtins.input", lambda _p: "y")
    code, out, _ = plugin_cmd(capsys, cfg, "enable", "demo@local")
    assert code == 0 and pl.Registry().get("demo@local")["enabled"] is True

    skill.write_text(skill.read_text(encoding="utf-8") + "第三版\n", encoding="utf-8")
    code, out, _ = plugin_cmd(capsys, cfg, "update", "demo@local")
    assert code == 0 and "有新版本，确认前仍用旧版本" in out
    code, out, _ = plugin_cmd(capsys, cfg, "show", "demo@local")
    assert code == 0 and "这是待确认的更新：新增 0、删除 0、修改 1 个文件" in out and "+第三版" in out
    code, out, _ = plugin_cmd(capsys, cfg, "list")
    assert "已启用，有待确认的更新" in out


def test_plugin_cli_odds_and_ends(capsys, ws, tmp_path):
    from .test_skills_plugins import make_plugin

    off = _cfg(ws, skills=SkillsConfig(plugins=False))
    code, out, _ = plugin_cmd(capsys, off, "list")
    assert code == 0 and "没有安装插件" in out and "关闭了插件（skills.plugins = false）" in out
    with pytest.raises(SystemExit, match="要给目标"):
        plugin_cmd(capsys, off, "show")
    with pytest.raises(SystemExit, match="不认识的操作 bogus"):
        plugin_cmd(capsys, off, "bogus", "x")
    code, _, err = plugin_cmd(capsys, off, "disable", "nope@local")
    assert code == 1 and err.startswith("✗ ")

    src = make_plugin(tmp_path, manifest={"agents": "./agents"}, skills={"greet": "context: fork\n"})
    code, out, _ = plugin_cmd(capsys, off, "validate", str(src))
    assert code == 0 and "✓ demo 1.0.0" in out and "! 不支持：子代理（agents）" in out
    assert plugin_cmd(capsys, off, "install", str(src))[0] == 0
    code, out, _ = plugin_cmd(capsys, off, "show", "demo@local")
    assert code == 0 and "不支持的组件：子代理（agents）" in out and "    ! context: fork" in out
    skill = src / "skills" / "greet" / "SKILL.md"
    skill.write_text(skill.read_text(encoding="utf-8") + "新\n", encoding="utf-8")
    assert "已更新" in plugin_cmd(capsys, off, "update", "demo@local")[1]
    code, out, _ = plugin_cmd(capsys, off, "prune")
    assert code == 0 and "清理了 1 个版本目录：" in out          # 换掉的旧版本
    data = pl.data_dir("demo@local", "hook")
    data.mkdir(parents=True, exist_ok=True)
    code, out, _ = plugin_cmd(capsys, off, "uninstall", "demo@local", keep_data=True)
    assert code == 0 and "保留了数据目录" in out and data.exists()


def test_marketplace_cli_list_update_browse_and_bad_input(capsys, ws, tmp_path):
    repo = tmp_path / "mkt"
    (repo / ".claude-plugin").mkdir(parents=True)
    (repo / ".claude-plugin" / "marketplace.json").write_text(json.dumps(
        {"name": "team", "owner": {"name": "t"}, "plugins": [{"name": "demo", "source": "./demo", "description": "演示"}]}),
        encoding="utf-8")
    plugin_dir(repo)
    cfg = _cfg(ws)
    assert plugin_cmd(capsys, cfg, "marketplace", "add", str(repo), name="mine")[0] == 0
    code, out, _ = plugin_cmd(capsys, cfg, "marketplace", "list")
    assert code == 0 and "mine" in out and str(repo) in out
    code, out, _ = plugin_cmd(capsys, cfg, "marketplace", "update", "mine")
    assert code == 0 and "本地目录就地引用，不用更新" in out
    assert plugin_cmd(capsys, cfg, "install", "demo@mine")[0] == 0
    code, out, _ = plugin_cmd(capsys, cfg, "marketplace", "browse", "mine")
    assert code == 0 and "demo@mine" in out and "已安装" in out
    with pytest.raises(SystemExit, match="要给目标"):
        plugin_cmd(capsys, cfg, "marketplace", "browse")
    with pytest.raises(SystemExit, match="不认识的操作 marketplace bogus"):
        plugin_cmd(capsys, cfg, "marketplace", "bogus", "x")
    assert plugin_cmd(capsys, cfg, "uninstall", "demo@mine")[0] == 0
    code, out, _ = plugin_cmd(capsys, cfg, "marketplace", "remove", "mine")
    assert code == 0 and "已移除市场 mine" in out and "mine" not in plugin_cmd(capsys, cfg, "marketplace", "list")[1]
