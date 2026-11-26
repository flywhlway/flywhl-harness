"""命令行：flywhl skills / flywhl plugin。不建 Harness；启用必须先看确认页（非交互要带 --digest）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from flywhl_harness.cli import main
from flywhl_harness.config import flywhl_home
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
