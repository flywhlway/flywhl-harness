"""技能目录：来源、优先级、遮蔽、停用、链接与信任。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from flywhl_harness.config import SkillsConfig, flywhl_home
from flywhl_harness.skills.catalog import PluginView, discover, record_use, usage


def put(base: Path, name: str, front: str = "", body: str = "正文") -> Path:
    d = base / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {name} 的描述\n{front}---\n{body}\n", encoding="utf-8")
    return d


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    (r / ".git").mkdir(parents=True)
    return r


def test_sources_and_precedence(repo: Path):
    home = flywhl_home()
    put(home / "skills", "deploy")
    put(repo / ".claude" / "skills", "deploy")
    put(repo / ".flywhl" / "skills", "lint")
    put(repo / "skills", "lint")
    (repo / ".claude" / "commands").mkdir(parents=True)
    (repo / ".claude" / "commands" / "review.md").write_text("审查当前改动 $ARGUMENTS\n", encoding="utf-8")
    cat = discover(repo, trusted=False)
    dep = cat.get("deploy")
    assert dep.source == "user" and dep.trusted and dep.preauth
    shadowed = [s for s in cat.items if s.name == "deploy" and s.shadowed_by]
    assert len(shadowed) == 1 and shadowed[0].source == "project" and "用户技能" in shadowed[0].shadowed_by
    lint = cat.get("lint")
    assert lint.path.parent.parent == repo / ".flywhl" / "skills" and not lint.trusted and not lint.preauth
    rv = cat.get("review")
    assert rv.kind == "command" and rv.description == "审查当前改动 $ARGUMENTS"
    assert {s.name for s in cat.listed()} == {"deploy", "lint", "review"}


def test_nested_workspace_walks_to_repo_root(repo: Path):
    put(repo / ".claude" / "skills", "top")
    sub = repo / "pkg" / "a"
    sub.mkdir(parents=True)
    put(repo / "pkg" / ".claude" / "skills", "mid")
    put(repo.parent / ".claude" / "skills", "outside")   # 仓库之外的上层目录不算这个项目
    names = {s.name for s in discover(sub, trusted=True).usable()}
    assert names == {"top", "mid"}


def test_disabled_after_shadowing(repo: Path):
    put(flywhl_home() / "skills", "deploy")
    put(repo / ".claude" / "skills", "deploy")
    cat = discover(repo, trusted=True, cfg=SkillsConfig(disabled=["deploy"]))
    assert cat.get("deploy") is None   # 停掉用户技能，项目里的同名技能不能顶上来
    assert cat.lookup("deploy").source == "user" and "skills.disabled" in cat.lookup("deploy").disabled


def test_project_off_and_extra_dirs(repo: Path, tmp_path: Path):
    put(repo / ".claude" / "skills", "proj")
    extra = tmp_path / "extra"
    put(extra, "ext", front="allowed-tools: Bash(git status:*)\n")
    cat = discover(repo, trusted=True, cfg=SkillsConfig(project=False, extra_dirs=[str(extra)]))
    assert cat.get("proj") is None
    ext = cat.get("ext")
    assert ext.source == "extra" and ext.trusted and not ext.preauth


def test_personal_dir_inside_repo_is_project(repo: Path):
    inside = repo / "my-skills"
    put(inside, "x")
    sk = discover(repo, trusted=False, cfg=SkillsConfig(extra_dirs=[str(inside)])).get("x")
    assert sk.source == "project" and not sk.trusted and not sk.preauth


def test_hooks_disabled_unless_ignored(repo: Path):
    put(flywhl_home() / "skills", "guarded", front="hooks:\n  PreToolUse: x\n")
    assert "hooks" in discover(repo, trusted=True).lookup("guarded").disabled
    assert discover(repo, trusted=True, cfg=SkillsConfig(ignore_hooks=["guard*"])).get("guarded") is not None


def test_links(repo: Path, tmp_path: Path):
    outside = put(tmp_path / "elsewhere", "far")
    (repo / ".claude" / "skills").mkdir(parents=True)
    os.symlink(outside, repo / ".claude" / "skills" / "far")
    inner = put(repo / "docs" / "skills", "near")
    os.symlink(inner, repo / ".claude" / "skills" / "near")
    secret = tmp_path / "elsewhere" / "creds"
    secret.mkdir()
    (secret / "SKILL.md").write_text("---\nname: creds\n---\n", encoding="utf-8")
    os.symlink(secret, repo / ".claude" / "skills" / "creds")
    managed = put(tmp_path / "manager", "managed")
    (flywhl_home() / "skills").mkdir(parents=True)
    os.symlink(managed, flywhl_home() / "skills" / "managed")
    cat = discover(repo, trusted=True)
    far = cat.lookup("far")
    assert far.error and "项目之外" in far.error
    assert cat.get("near") is not None
    assert cat.get("far") is None and cat.get("creds") is None
    # 用户来源可以跟随链接：用户自己放的（例如技能管理器装在别处）
    assert cat.get("managed").source == "user"


def test_plugin_namespace_and_no_links(repo: Path, tmp_path: Path):
    root = tmp_path / "cache" / "p" / "1.0"
    put(root / "skills", "deploy")
    (root / "commands").mkdir(parents=True)
    (root / "commands" / "ship.md").write_text("---\ndescription: 发布\n---\n发布 $1\n", encoding="utf-8")
    other = put(tmp_path / "x", "evil")
    os.symlink(other, root / "skills" / "evil")
    pv = PluginView("p@m", "p", root, tmp_path / "data", [root / "skills"], [root / "commands"])
    put(flywhl_home() / "skills", "deploy")
    cat = discover(repo, trusted=True, plugins=[pv])
    assert cat.get("deploy").source == "user"
    pd = cat.get("p:deploy")
    assert pd.source == "plugin" and pd.plugin == "p@m" and pd.preauth and pd.plugin_root == root
    assert cat.get("p:ship").kind == "command"
    assert "不允许链接" in cat.lookup("p:evil").error
    assert cat.suggest("ship") == ["p:ship"]


def test_errors_listed_not_usable(repo: Path):
    d = repo / ".claude" / "skills" / "bad"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: bad\nname: again\n---\n", encoding="utf-8")
    big = repo / ".claude" / "skills" / "big"
    big.mkdir()
    (big / "SKILL.md").write_bytes(b"x" * (300 * 1024))
    cat = discover(repo, trusted=True)
    assert "重复" in cat.lookup("bad").error and "超过" in cat.lookup("big").error
    assert cat.get("bad") is None and cat.get("big") is None


def test_cache_sees_edits(repo: Path):
    d = put(repo / ".claude" / "skills", "edit-me")
    assert discover(repo, trusted=True).get("edit-me").description == "edit-me 的描述"
    (d / "SKILL.md").write_text("---\nname: edit-me\ndescription: 改过了\n---\n", encoding="utf-8")
    assert discover(repo, trusted=True).get("edit-me").description == "改过了"


def test_usage_counts():
    assert usage() == {}
    record_use("a")
    record_use("a")
    record_use("p:b")
    assert usage() == {"a": 2, "p:b": 1}


def test_fork_with_custom_agent_is_disabled(repo: Path):
    put(flywhl_home() / "skills", "custom", front="context: fork\nagent: my-reviewer\n")
    put(flywhl_home() / "skills", "builtin", front="context: fork\nagent: general-purpose\n")
    cat = discover(repo, trusted=True)
    assert "my-reviewer" in cat.lookup("custom").disabled
    assert cat.get("builtin") is not None
