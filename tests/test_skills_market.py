"""插件市场：来源解析、保留名、加固的 git 拉取（链接、子模块、sha 锁定）、条目来源限制、从市场装与更新。

git 仓库都在临时目录里现建，用 file:// 拉取（只有用户直接添加的市场才放行 file）。不联网。
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from flywhl_harness.skills import market as mk
from flywhl_harness.skills import plugins as pl
from flywhl_harness.skills.plugins import PluginError

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "init.defaultBranch=main",
       "-c", "commit.gpgsign=false"]


def git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run([*GIT, "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env).stdout.strip()


def market_repo(base: Path, name: str = "team", plugins: list | None = None) -> Path:
    repo = base / f"{name}-repo"
    (repo / ".claude-plugin").mkdir(parents=True)
    (repo / ".claude-plugin" / "marketplace.json").write_text(json.dumps({
        "name": name, "owner": {"name": "t"},
        "plugins": plugins if plugins is not None else [{"name": "tool", "source": "./plugins/tool", "description": "工具"}],
    }, ensure_ascii=False), encoding="utf-8")
    d = repo / "plugins" / "tool" / "skills" / "use"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: use\ndescription: 用法\n---\n第一版\n", encoding="utf-8")
    (repo / "plugins" / "tool" / ".claude-plugin").mkdir()
    (repo / "plugins" / "tool" / ".claude-plugin" / "plugin.json").write_text('{"name": "tool", "version": "1.0.0"}',
                                                                                encoding="utf-8")
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    return repo


# ====================================================================== 来源与别名
def test_parse_source_and_reserved_aliases(tmp_path):
    assert mk.parse_source("acme/tools#v1") == {"type": "git", "url": "https://github.com/acme/tools.git", "repo": "acme/tools",
                                                "ref": "v1"}
    assert mk.parse_source(str(tmp_path))["type"] == "dir"
    for bad in ("git@github.com:a/b.git", "http://x/y.git", "ssh://x/y", "acme/tools#../x"):
        with pytest.raises(PluginError):
            mk.parse_source(bad)
    with pytest.raises(PluginError, match="账号密码"):
        mk.parse_source("https://user:pw@example.com/r.git")
    gh = {"repo": "acme/x"}
    for alias in ("local", "official", "anthropic-tools", "claude-plugins"):
        with pytest.raises(PluginError, match="保留名"):
            mk.check_alias(alias, gh)
    mk.check_alias("claude-plugins", {"repo": "anthropics/claude-plugins"})
    # 按提交号取：GitHub 经上游仓库也能取到 fork 里的提交，保留名只认分支、标签
    # PR 的 refs/pull/* 同理：git 把 pull/1/head 补全成 refs/pull/1/head
    for ref in ("a" * 40, "deadbee", "0123456789ABCDEF", "pull/1/head", "refs/pull/1/merge", "refs/changes/1", "refs/x"):
        with pytest.raises(PluginError, match="不能按提交号或 PR 引用"):
            mk.check_alias("claude-plugins", mk.parse_source(f"anthropics/claude-plugins#{ref}"))
    for ref in ("v1.2", "main", "release/2", "refs/heads/main", "refs/tags/v1"):
        mk.check_alias("claude-plugins", mk.parse_source(f"anthropics/claude-plugins#{ref}"))
    mk.check_alias("team", mk.parse_source("acme/tools#" + "a" * 40))
    with pytest.raises(PluginError, match="不合格"):
        mk.check_alias("Team_A", gh)


# ====================================================================== git 拉取
async def test_git_fetch_is_hardened_and_checks_tree(tmp_path):
    repo = market_repo(tmp_path)
    dest = tmp_path / "out"
    commit = await mk.git_fetch(f"file://{repo}", dest, allow_file=True)
    assert commit == git(repo, "rev-parse", "HEAD") and not (dest / ".git").exists()
    assert (dest / ".claude-plugin" / "marketplace.json").is_file()
    with pytest.raises(PluginError, match="https"):
        await mk.git_fetch(f"file://{repo}", tmp_path / "no", allow_file=False)
    with pytest.raises(PluginError, match="对不上|not our ref"):   # 服务端直接拒，或者取到的提交对不上
        await mk.git_fetch(f"file://{repo}", tmp_path / "sha", sha="0" * 40, allow_file=True)
    assert not (tmp_path / "sha").exists()
    os.symlink("/etc/hosts", repo / "evil")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "link")
    with pytest.raises(PluginError, match="链接"):
        await mk.git_fetch(f"file://{repo}", tmp_path / "link", allow_file=True)
    assert not (tmp_path / "link").exists()


async def test_git_fetch_by_sha(tmp_path):
    repo = market_repo(tmp_path)
    first = git(repo, "rev-parse", "HEAD")
    (repo / "x.txt").write_text("2", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "two")
    assert await mk.git_fetch(f"file://{repo}", tmp_path / "a", sha=first, allow_file=True) == first
    assert not (tmp_path / "a" / "x.txt").exists()


async def test_git_fetch_rejects_submodules(tmp_path):
    sub = market_repo(tmp_path, "sub")
    repo = market_repo(tmp_path, "main")
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run([*GIT, "-c", "protocol.file.allow=always", "-C", str(repo), "submodule", "add", "-q", str(sub), "vendor"],
                   check=True, capture_output=True, env=env)
    git(repo, "commit", "-q", "-m", "sub")
    with pytest.raises(PluginError, match="子模块"):
        await mk.git_fetch(f"file://{repo}", tmp_path / "out", allow_file=True)


# ====================================================================== 市场与安装
async def test_add_browse_install_update_remove(tmp_path):
    repo = market_repo(tmp_path)
    m = await mk.add(f"file://{repo}")
    assert m["alias"] == "team" and (pl.plugins_dir() / m["path"]).is_dir()
    with pytest.raises(PluginError, match="已经有"):
        await mk.add(f"file://{repo}")
    assert [e["id"] for e in mk.browse("team")] == ["tool@team"]
    rec = await mk.install("team", "tool")
    assert rec["id"] == "tool@team" and rec["enabled"] is False
    pl.enable("tool@team", pl.review("tool@team")["digest"])
    assert mk.browse("team")[0]["enabled"] is True
    with pytest.raises(PluginError, match="先卸载"):
        mk.remove("team")
    # 市场有了新提交：刷新市场，再更新插件，确认过的插件进入待确认
    (repo / "plugins" / "tool" / "skills" / "use" / "SKILL.md").write_text("---\nname: use\n---\n第二版\n", encoding="utf-8")
    git(repo, "commit", "-q", "-am", "v2")
    assert (await mk.refresh("team"))["commit"] == git(repo, "rev-parse", "HEAD")
    up = await mk.update("tool@team")
    assert up["status"] == "pending" and "+第二版" in pl.review("tool@team")["diff"]["text_diffs"][0]["diff"]
    pl.uninstall("tool@team")
    mk.remove("team")
    assert mk.listing() == [] and not (pl.plugins_dir() / m["path"]).exists()


async def test_local_dir_market_is_referenced_in_place(tmp_path):
    repo = market_repo(tmp_path)
    m = await mk.add(str(repo), alias="mine")
    assert m["source"] == {"type": "dir", "path": str(repo.resolve())}
    assert (await mk.install("mine", "tool"))["id"] == "tool@mine"


async def test_manifest_name_must_match_the_marketplace_entry(tmp_path):
    """条目 other 指向的插件清单写的是 tool：装出来会是 tool@team，冒用另一个条目的身份，之后真正的 tool 也装不上。"""
    repo = market_repo(tmp_path, plugins=[{"name": "tool", "source": "./plugins/tool"}, {"name": "other", "source": "./plugins/tool"}])
    await mk.add(str(repo))
    with pytest.raises(PluginError, match="名字对不上"):
        await mk.install("team", "other")
    assert (await mk.install("team", "tool"))["id"] == "tool@team"
    assert not any(p.name.startswith(".staging-") for p in (pl.cache_dir()).iterdir())   # 拒绝时临时副本也删了


@pytest.mark.parametrize("source, msg", [
    ("../outside", "./ 开头"), ("./../../etc", "出了市场目录"),
    ({"source": "url", "url": "file:///etc"}, "https"), ({"source": "npm", "package": "x"}, "不支持"),
    ({"source": "github", "repo": "a/b/c"}, "不合格"), ({"source": "git-subdir", "url": "http://x/y.git", "path": "p"}, "https"),
])
async def test_entry_sources_are_restricted(tmp_path, source, msg):
    repo = market_repo(tmp_path, plugins=[{"name": "tool", "source": source}])
    await mk.add(str(repo))
    with pytest.raises(PluginError, match=msg):
        await mk.install("team", "tool")


async def test_local_install_updates_from_its_directory(tmp_path):
    src = tmp_path / "p"
    (src / "skills" / "s").mkdir(parents=True)
    (src / "skills" / "s" / "SKILL.md").write_text("---\nname: s\n---\n一\n", encoding="utf-8")
    pid = pl.install(src)["id"]
    assert pid == "p@local"
    assert (await mk.update(pid))["status"] == "latest"
    (src / "skills" / "s" / "SKILL.md").write_text("---\nname: s\n---\n二\n", encoding="utf-8")
    assert (await mk.update(pid))["status"] == "replaced"     # 从没确认过：直接换掉，启用时照样要确认


def test_reserved_name_cannot_be_claimed_through_path_tricks():
    for url in ("https://github.com/anthropics/../evil/x.git", "https://github.com/anthropics/%2e%2e/evil/x.git",
                "https://github.com/anthropics\\..\\evil/x.git", "https://github.com:8443/anthropics/x.git",
                "https://github.com/anthropics/x.git?u=evil", "https://github.com/anthropics/../../evil"):
        with pytest.raises(PluginError):
            mk.check_alias("claude-official", {"type": "git", "url": url})
    mk.check_alias("claude-official", {"type": "git", "url": "https://github.com/anthropics/claude-plugins.git"})
    with pytest.raises(PluginError):
        mk.parse_source("https://github.com/anthropics/../evil/x.git")
    with pytest.raises(PluginError, match="保留名"):
        mk.check_alias("official", {"type": "git", "repo": "anthropics/.."})


@pytest.mark.parametrize("url", ["https://127.0.0.1/x.git", "https://localhost/x.git", "https://10.1.2.3/x.git",
                                 "https://169.254.169.254/latest", "https://[::1]/x.git"])
async def test_entry_urls_must_resolve_to_public_addresses(tmp_path, url):
    repo = market_repo(tmp_path, plugins=[{"name": "tool", "source": {"source": "url", "url": url}}])
    await mk.add(str(repo))
    with pytest.raises(PluginError, match="内网或保留地址"):
        await mk.install("team", "tool")


def test_public_pin_formats_curl_resolve(monkeypatch):
    monkeypatch.setattr(mk.socket, "getaddrinfo", lambda *a, **k: [(None, None, None, "", ("140.82.112.3", 443))])
    assert mk.public_pin("https://github.com/a/b.git") == ["-c", "http.curloptResolve=github.com:443:140.82.112.3"]
    monkeypatch.setattr(mk.socket, "getaddrinfo", lambda *a, **k: [(None, None, None, "", ("2606:50c0:8000::153", 443, 0, 0))])
    assert mk.public_pin("https://x.example/a.git")[1].endswith(":443:[2606:50c0:8000::153]")


async def test_pinned_fetch_needs_a_git_that_honours_the_pin(tmp_path, monkeypatch):
    """旧 git 会悄悄忽略 http.curloptResolve：钉不住就不拉。假 git 只回版本号，不联网。"""
    assert mk.git_version("git version 2.53.0") == (2, 53) and mk.git_version("git version 2.36.6 (Apple Git-1)") == (2, 36)
    assert mk.git_version("whatever") == (0, 0)
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "git").write_text("#!/bin/sh\necho 'git version 2.30.1'\n", encoding="utf-8")
    (fake / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}:/usr/bin:/bin")
    monkeypatch.setattr(mk.socket, "getaddrinfo", lambda *a, **k: [(None, None, None, "", ("140.82.112.3", 443))])
    with pytest.raises(PluginError, match="2.37"):
        await mk.git_fetch("https://github.com/a/b.git", tmp_path / "out", public_only=True)
    assert not (tmp_path / "out").exists()


async def test_failed_fetch_leaves_an_existing_destination_alone(tmp_path):
    repo = market_repo(tmp_path)
    dest = tmp_path / "keep"
    dest.mkdir()
    (dest / "mine.txt").write_text("别删", encoding="utf-8")
    with pytest.raises(FileExistsError):
        await mk.git_fetch(f"file://{repo}", dest, allow_file=True)
    assert (dest / "mine.txt").read_text(encoding="utf-8") == "别删"
