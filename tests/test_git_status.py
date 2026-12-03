"""文件树的 git 标记（FileService.git_status）与 .git 默认不列。

安全要点：git status 刷新索引时会给 stat 变了的文件算哈希，顺带执行仓库配置里的 clean / process 过滤器。
过滤器命令换成无害哨兵（在临时目录里 touch 一个标记文件），断言我们的调用不会执行它，再用普通 git status 对照，
证明同样的布置确实会触发过滤器。所有路径都在 tmp_path 里，git 不读全局和系统配置。"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from flywhl_harness.runtime import files as files_mod
from flywhl_harness.runtime.files import FileService

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="没有 git")


def _env(home: Path) -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", ""), "HOME": str(home), "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}


def git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          cwd=cwd, env=_env(cwd), check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    (r / "sub").mkdir(parents=True)
    (r / ".flywhl").mkdir()
    for name, text in {"a.txt": "a\n", "b.txt": "b\n", "gone.txt": "x\n", "sub/c.txt": "c\n", ".flywhl/config.toml": ""}.items():
        (r / name).write_text(text)
    git(r, "init", "-q")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "init")
    return r


def test_status_codes(repo):
    (repo / "a.txt").write_text("changed\n")
    (repo / "gone.txt").unlink()
    (repo / "new.txt").write_text("n\n")
    git(repo, "add", "new.txt")
    (repo / "loose.txt").write_text("u\n")
    (repo / "fresh").mkdir()
    (repo / "fresh" / "x.txt").write_text("x\n")
    (repo / ".flywhl" / "state.db").write_text("harness 自己的数据")   # 保护区：文件树里看不到，也不报
    st = FileService(repo).git_status()
    assert st["git"] is True and st["truncated"] is False
    assert st["files"] == {"a.txt": "M", "gone.txt": "D", "new.txt": "A", "loose.txt": "U"}
    assert st["untracked_dirs"] == ["fresh"]


def test_project_in_a_subdirectory_only_sees_its_own_files(repo):
    (repo / "a.txt").write_text("changed\n")
    (repo / "sub" / "c.txt").write_text("changed\n")
    st = FileService(repo / "sub").git_status()
    assert st["files"] == {"c.txt": "M"}, "路径相对项目根，项目外的改动不报"


def test_not_a_git_repo(tmp_path):
    (tmp_path / "plain").mkdir()
    assert FileService(tmp_path / "plain").git_status() == {"git": False, "files": {}, "untracked_dirs": [], "truncated": False}


def test_truncated_when_too_many(repo, monkeypatch):
    monkeypatch.setattr(files_mod, "GIT_STATUS_LIMIT", 2)
    for i in range(5):
        (repo / f"n{i}.txt").write_text("x")
    st = FileService(repo).git_status()
    assert st["truncated"] is True and len(st["files"]) == 2


@pytest.mark.parametrize("code,xy", [("U", "??"), ("C", "UU"), ("C", "AA"), ("A", "AM"), ("D", " D"), ("M", " M"), ("M", "R "), (None, "  ")])
def test_git_code(code, xy):
    assert files_mod._git_code(xy) == code


def test_git_failure_gives_no_marks(repo, monkeypatch):
    svc = FileService(repo)
    assert svc.is_git()

    def boom(*a, **kw):
        raise subprocess.TimeoutExpired("git", 1)

    monkeypatch.setattr(svc, "_user_git", boom)
    assert svc.git_status()["skipped"] == "git status 失败或超时"


def test_git_error_exit_gives_no_marks(repo, monkeypatch):
    svc = FileService(repo)
    assert svc.is_git()
    real = svc._user_git

    def failing_status(*args, **kw):
        r = real(*args, **kw)
        return subprocess.CompletedProcess(r.args, 128, b"", b"fatal") if "status" in args else r

    monkeypatch.setattr(svc, "_user_git", failing_status)
    assert svc.git_status()["skipped"] == "git status 失败"


@pytest.mark.parametrize("kind", ["clean", "process"])
def test_repo_filters_do_not_run(repo, tmp_path, kind):
    """项目的 .git/config 不可信（agent 在沙箱里也可能改到）：控制台进程跑 git status 时不能执行里面的过滤器。"""
    sentinel = tmp_path / f"ran-{kind}"
    cmd = f"touch {shlex.quote(str(sentinel))}; cat" if kind == "clean" else f"touch {shlex.quote(str(sentinel))}"
    git(repo, "config", f"filter.evil.{kind}", cmd)
    git(repo, "config", "filter.evil.required", "true")
    (repo / ".gitattributes").write_text("*.txt filter=evil\n")
    # 内容不变、只把 mtime 往后挪：git 刷新索引时要重新算哈希，这时才会调用过滤器
    st = (repo / "a.txt").stat()
    os.utime(repo / "a.txt", (st.st_atime + 30, st.st_mtime + 30))

    out = FileService(repo).git_status()
    assert not sentinel.exists(), "仓库配置里的过滤器被执行了"
    assert out["files"].get(".gitattributes") == "U" and "a.txt" not in out["files"]

    # 对照：同样的布置下普通 git status 会执行过滤器，说明上面的断言确实有意义
    subprocess.run(["git", "status", "--porcelain"], cwd=repo, env=_env(repo), capture_output=True)
    assert sentinel.exists()


def test_repo_fsmonitor_hook_does_not_run(repo, tmp_path):
    """core.fsmonitor 写成命令时，git status 会把它当钩子执行；控制台进程的调用要把它关掉（project_git 的 -c）。"""
    sentinel = tmp_path / "ran-fsmonitor"
    hook = tmp_path / "fsmonitor-hook"
    hook.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(sentinel))}\nexit 1\n")
    hook.chmod(0o755)
    git(repo, "config", "core.fsmonitor", str(hook))

    FileService(repo).git_status()
    assert not sentinel.exists(), "仓库配置里的 fsmonitor 钩子被执行了"

    # 对照：普通 git status 会调用它。个别 git 版本不走钩子时，这条用例没有意义，跳过
    subprocess.run(["git", "status", "--porcelain"], cwd=repo, env=_env(repo), capture_output=True)
    if not sentinel.exists():
        pytest.skip("这个 git 版本的 status 不调用 fsmonitor 钩子")


def test_filter_name_that_cannot_be_neutralised_skips_status(repo, tmp_path):
    sentinel = tmp_path / "ran-odd"
    try:
        git(repo, "config", "filter.a=b.clean", f"touch {shlex.quote(str(sentinel))}; cat")
    except subprocess.CalledProcessError:
        pytest.skip("这个 git 版本不接受带 = 的过滤器名")
    (repo / ".gitattributes").write_text("*.txt filter=a=b\n")
    out = FileService(repo).git_status()
    assert out["skipped"] == "过滤器配置无法安全屏蔽" and out["files"] == {}
    assert not sentinel.exists()


def test_list_can_leave_out_dot_git(repo):
    svc = FileService(repo)
    names = [e["name"] for e in svc.list_dir("")["entries"]]
    assert ".git" in names, "接口默认行为不变"
    names = [e["name"] for e in svc.list_dir("", git_dir=False)["entries"]]
    assert ".git" not in names and "a.txt" in names
