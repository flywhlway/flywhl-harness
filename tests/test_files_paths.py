"""控制台文件服务的纯逻辑：路径规则、保护区、敏感档、忽略、列表、分段读、索引、搜索、单文件对比。

夹具全部在临时目录里现场生成；只跑 git 的只读命令（init / add / commit 都在临时仓库里）。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from flywhl_harness.policy.sensitive import sensitivity
from flywhl_harness.runtime.files import (CHUNK, FULL_READ, FileError, FileService, natural_key, norm_rel,
                                          sensitivity_fast)
from flywhl_harness.runtime.workspace import Workspace


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@localhost", "-c", "commit.gpgsign=false", *args],
                   cwd=root, check=True, capture_output=True)


def _svc(root: Path, **kw) -> FileService:
    return FileService(root, **kw)


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    """干净的项目根：tmp_path 本身还放着隔离用的 home/，整目录列表的断言会被它干扰。"""
    d = tmp_path / "proj"
    d.mkdir()
    return d


# ---------------------------------------------------------------------- 路径
@pytest.mark.parametrize("raw,want", [("", ""), (".", ""), ("a/./b", "a/b"), ("a//b/", "a/b"), ("a/../b", "b"),
                                      ("%2e%2e/x", "%2e%2e/x")])
def test_norm_rel_normalises_lexically(raw, want):
    assert norm_rel(raw) == want


@pytest.mark.parametrize("raw,code", [("../x", "outside"), ("a/../../x", "outside"), ("/etc/passwd", "outside"),
                                      ("~/x", "outside"), ("a\0b", "invalid"), ("a/" * 2100, "invalid")])
def test_norm_rel_rejects_escapes(raw, code):
    with pytest.raises(FileError) as e:
        norm_rel(raw)
    assert e.value.code == code


def test_symlink_outside_root_cannot_be_read_but_is_listed(tmp_path):
    root, out = tmp_path / "p", tmp_path / "secret"
    root.mkdir()
    out.mkdir()
    (out / "data.txt").write_text("top secret")
    (root / "link").symlink_to(out)
    (root / "flink").symlink_to(out / "data.txt")
    svc = _svc(root)
    for p in ("link/data.txt", "flink"):
        with pytest.raises(FileError) as e:
            svc.read(p)
        assert e.value.code == "outside"
    names = {e["name"]: e for e in svc.list_dir("")["entries"]}
    assert names["flink"]["kind"] == "link" and names["flink"]["outside"] is True
    assert names["link"]["link_target"] == str(out)


def test_symlink_inside_root_reads_target(tmp_path):
    (tmp_path / "real.txt").write_text("hello")
    (tmp_path / "alias.txt").symlink_to("real.txt")
    svc = _svc(tmp_path)
    assert svc.read("alias.txt")["text"] == "hello"
    e = {x["name"]: x for x in svc.list_dir("")["entries"]}["alias.txt"]
    assert e["kind"] == "file" and e["link_target"] == "real.txt"


# ---------------------------------------------------------------------- 保护区与敏感档
def test_flywhl_dir_is_hidden_except_config_and_skills(tmp_path):
    d = tmp_path / ".flywhl"
    (d / "skills" / "demo").mkdir(parents=True)
    (d / "config.toml").write_text("max_tokens = 1\n")
    (d / "harness.db").write_text("db")
    (d / "server_token").write_text("t")
    svc = _svc(tmp_path)
    assert [e["name"] for e in svc.list_dir(".flywhl")["entries"]] == ["skills", "config.toml"]
    assert svc.read(".flywhl/config.toml")["text"] == "max_tokens = 1\n"
    for p in (".flywhl/harness.db", ".flywhl/server_token", "sub/../.flywhl/harness.db"):
        with pytest.raises(FileError) as e:
            svc.read(p)
        assert e.value.code in ("protected", "sensitive")
    (tmp_path / "db-link").symlink_to(d / "harness.db")   # 软链接绕不过去：按真实路径再判一次
    with pytest.raises(FileError) as e:
        svc.read("db-link")
    assert e.value.code == "protected"


def test_nested_project_flywhl_and_custom_data_dir_are_hidden(tmp_path):
    (tmp_path / "inner" / ".flywhl").mkdir(parents=True)
    (tmp_path / "inner" / ".flywhl" / "harness.db").write_text("x")
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "harness.db").write_text("x")
    svc = _svc(tmp_path, data_dirs=[tmp_path / "state"])
    assert svc.list_dir("inner/.flywhl")["entries"] == []
    assert "state" not in [e["name"] for e in svc.list_dir("")["entries"]]
    with pytest.raises(FileError):
        svc.read("state/harness.db")


def test_git_dir_is_listed_readonly(tmp_path):
    _git(tmp_path, "init", "-q")
    svc = _svc(tmp_path)
    git = {e["name"]: e for e in svc.list_dir("")["entries"]}[".git"]
    assert git["readonly"] is True and git["ignored"] is True
    assert "HEAD" in [e["name"] for e in svc.list_dir(".git")["entries"]]
    assert svc.read(".git/HEAD")["text"].startswith("ref:")


def test_sensitive_files_deny_and_ask(tmp_path):
    (tmp_path / ".env").write_text("KEY=1")
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "id_ed25519").write_text("PRIVATE")
    svc = _svc(tmp_path)
    with pytest.raises(FileError) as e:
        svc.read(".ssh/id_ed25519", reveal=True)
    assert (e.value.code, e.value.extra["level"]) == ("sensitive", "deny")
    with pytest.raises(FileError) as e:
        svc.read(".env")
    assert e.value.extra["level"] == "ask"
    assert svc.read(".env", reveal=True)["text"] == "KEY=1"
    ents = {e["name"]: e for e in svc.list_dir("")["entries"]}
    assert ents[".env"]["sensitive"] == "ask" and ents[".ssh"]["sensitive"] is None
    assert {e["name"]: e["sensitive"] for e in svc.list_dir(".ssh")["entries"]} == {"id_ed25519": "deny"}
    # 换个名字的软链接指向凭证：按真实路径判
    (tmp_path / "notes.txt").symlink_to(tmp_path / ".ssh" / "id_ed25519")
    with pytest.raises(FileError) as e:
        svc.read("notes.txt", reveal=True)
    assert e.value.code == "sensitive"


@pytest.mark.parametrize("path", ["/w/.ssh/config", "/w/.SSH/Config", "/w/a/id_rsa.pub", "/w/.env", "/w/x/.env.local",
                                  "/w/.npmrc", "/w/.zsh_history", "/w/.kube/config", "/w/src/main.py", "/w/.envrc",
                                  "/w/.flywhl/server_token", "/w/.docker/config.json", "/w/docs/env.md",
                                  "/w/deploy/id_r\u017fa", "/w/.aw\u017f/credentials", "/w/.\u017f\u017fh/config"])
def test_fast_sensitivity_matches_policy(path):
    assert sensitivity_fast(path) == sensitivity(path)


@pytest.mark.parametrize("path", ["/w/deploy/id_r\u017fa",            # ſ（长 s）：APFS 当 s
                                  "/w/.aw\u017f/credentials",
                                  "/h/.\u017f\u017fh/id_ed25519",
                                  "/w/.SSH/ID_RSA",
                                  "/w/.sSh/config"])
def test_case_folding_variants_still_hit_the_credential_tier(path):
    """macOS 的文件系统按 Unicode 大小写折叠：这些路径打开的都是凭证文件，判定要和文件系统一个口径。"""
    assert sensitivity(path) == "deny" and sensitivity_fast(path) == "deny"


def test_case_folded_protected_zone_cannot_be_read(tmp_path):
    (tmp_path / ".flywhl").mkdir()
    (tmp_path / ".flywhl" / "notes.txt").write_text("内部数据")
    svc = _svc(tmp_path)
    for path in (".FLYWHL/notes.txt", ".Flywhl/notes.txt"):
        with pytest.raises(FileError) as e:
            svc.read(path)
        assert e.value.code == "protected", path
    assert svc.zone(".GIT/config") == "git" and svc.zone(".flywhl/Skills/a.md") is None


# ---------------------------------------------------------------------- 忽略
def test_gitignore_marks_entries_and_cache_invalidates(tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / ".gitignore").write_text("*.log\nbuild/\n")
    (tmp_path / "a.log").write_text("x")
    (tmp_path / "a.py").write_text("x")
    (tmp_path / "build").mkdir()
    svc = _svc(tmp_path)
    ign = {e["name"]: e["ignored"] for e in svc.list_dir("")["entries"]}
    assert ign["a.log"] and ign["build"] and not ign["a.py"] and not ign[".gitignore"]
    (tmp_path / ".gitignore").write_text("*.py\n")
    svc.invalidate_ignore()
    ign = {e["name"]: e["ignored"] for e in svc.list_dir("")["entries"]}
    assert ign["a.py"] and not ign["a.log"]


def test_project_git_config_cannot_run_programs(tmp_path):
    """项目自己的 .git/config 是不可信输入：fsmonitor 指向的程序不能被控制台的 git 调用执行。"""
    _git(tmp_path, "init", "-q")
    marker = tmp_path.parent / "fsmonitor-ran"
    hook = tmp_path.parent / "fsmon.sh"
    hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    hook.chmod(0o755)
    _git(tmp_path, "config", "core.fsmonitor", str(hook))
    (tmp_path / "a.txt").write_text("x")
    svc = _svc(tmp_path)
    svc.list_dir("")
    svc.index()
    assert not marker.exists()


def test_non_git_uses_builtin_ignores(proj):
    (proj / "node_modules").mkdir()
    (proj / ".DS_Store").write_text("")
    (proj / "src").mkdir()
    ign = {e["name"]: e["ignored"] for e in _svc(proj).list_dir("")["entries"]}
    assert ign == {"node_modules": True, "src": False, ".DS_Store": True}


# ---------------------------------------------------------------------- 列表
def test_list_orders_dirs_first_naturally_and_pages(proj):
    for n in ("b", "A", "file10.txt", "file2.txt", "File1.txt"):
        (proj / n).mkdir() if n in ("b", "A") else (proj / n).write_text("")
    svc = _svc(proj)
    page = svc.list_dir("", limit=3)
    assert [e["name"] for e in page["entries"]] == ["A", "b", "File1.txt"]
    rest = svc.list_dir("", cursor=page["next_cursor"], limit=3)
    assert [e["name"] for e in rest["entries"]] == ["file2.txt", "file10.txt"] and rest["next_cursor"] is None
    assert natural_key("file2") < natural_key("file10")


def test_list_ten_thousand_entries_is_fast(tmp_path):
    big = tmp_path / "big"
    big.mkdir()
    for i in range(10_000):
        (big / f"f{i}.txt").write_bytes(b"")
    svc = _svc(tmp_path)
    t = time.perf_counter()
    page = svc.list_dir("big")
    took = time.perf_counter() - t
    assert len(page["entries"]) == 500 and page["total"] == 10_000
    # 300ms 是在开发机和一次性容器里验收的数字。覆盖率模式的逐行跟踪、托管 CI 运行器上和别的作业共用的磁盘与 CPU
    # 都会让墙钟时间抖动（GitHub 的运行器实测 329ms、338ms）：这两种情况放宽到 1 秒，只防数量级的退化
    relaxed = "coverage" in sys.modules or os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS")
    budget = 1.0 if relaxed else 0.3
    assert took < budget, f"列出 1 万个条目的第一页用了 {took * 1000:.0f}ms"


def test_list_missing_and_not_dir(tmp_path):
    (tmp_path / "f").write_text("")
    svc = _svc(tmp_path)
    with pytest.raises(FileError) as e:
        svc.list_dir("nope")
    assert e.value.status == 404
    with pytest.raises(FileError) as e:
        svc.list_dir("f")
    assert e.value.code == "not_dir"


# ---------------------------------------------------------------------- 读
def test_read_small_text_with_etag_bom_and_crlf(tmp_path):
    (tmp_path / "w.txt").write_bytes(b"\xef\xbb\xbfa\r\nb\r\n")
    svc = _svc(tmp_path)
    r = svc.read("w.txt")
    assert r["text"] == "a\r\nb\r\n" and r["bom"] is True and r["eol"] == "crlf" and r["readonly"] is False
    assert r["etag"] == svc.stat("w.txt")["etag"]
    (tmp_path / "w.txt").write_bytes(b"changed")
    assert svc.read("w.txt")["etag"] != r["etag"]


def test_read_binary_and_non_utf8(tmp_path):
    (tmp_path / "b.bin").write_bytes(b"\x00\x01\x02")
    (tmp_path / "g.txt").write_bytes("中文".encode("gbk"))
    svc = _svc(tmp_path)
    assert svc.read("b.bin")["binary"] is True and svc.read("b.bin")["text"] is None
    g = svc.read("g.txt")
    assert g["encoding"] is None and g["readonly"] is True and g["text"]


def test_read_large_file_in_utf8_aligned_chunks(tmp_path):
    body = ("一二三四五六七八九十" * 200_000).encode()   # 6MB，全是 3 字节字符
    assert len(body) > FULL_READ
    (tmp_path / "big.txt").write_bytes(body)
    svc = _svc(tmp_path)
    first = svc.read("big.txt")
    assert first["truncated"] and first["readonly"] and first["range"][0] == 0
    assert first["range"][1] <= CHUNK and "�" not in first["text"]
    nxt = svc.read("big.txt", offset=first["range"][1] + 1)   # 故意从字符中间开始
    assert "�" not in nxt["text"] and nxt["range"][0] % 3 == 0


def test_large_file_chunks_start_and_end_on_line_boundaries(tmp_path):
    """分段显示的都是整行：从任意字节偏移（比如“末尾”= 总长 - 一段）开始，也会跳到下一行开头；段尾停在换行后。"""
    line = "0000000 日志行 lorem ipsum\n".encode()
    body = b"".join(f"{i:07d}".encode() + line[7:] for i in range(FULL_READ // len(line) + 5000))
    (tmp_path / "log.txt").write_bytes(body)
    svc = _svc(tmp_path)
    first = svc.read("log.txt")
    a, b = first["range"]
    assert a == 0 and body[b - 1:b] == b"\n" and first["text"].endswith("\n")
    nxt = svc.read("log.txt", offset=b)   # 正好在行首：原样接上
    assert nxt["range"][0] == b and nxt["text"].startswith(f"{first['text'].count(chr(10)):07d}")
    off = len(body) - CHUNK   # 前端“末尾”按钮的偏移，这里落在行中间
    assert off % len(line)
    tail = svc.read("log.txt", offset=off)
    assert body[tail["range"][0] - 1:tail["range"][0]] == b"\n" and tail["range"][1] == len(body)
    assert all(ln[:7].isdigit() for ln in tail["text"].splitlines())


def test_read_huge_file_gives_meta_only(tmp_path):
    p = tmp_path / "huge.bin"
    with p.open("wb") as f:
        f.truncate(51 * 1024 * 1024)
    r = _svc(tmp_path).read("huge.bin")
    assert r["too_large"] and r["text"] is None


# ---------------------------------------------------------------------- raw 的类型与安全头
@pytest.mark.parametrize("name,ctype,frameable", [
    ("a.html", "text/plain; charset=utf-8", False), ("a.js", "text/plain; charset=utf-8", False),
    ("a.svg", "image/svg+xml", False), ("a.xml", "text/plain; charset=utf-8", False),
    ("a.png", "image/png", False), ("a.pdf", "application/pdf", True), ("a.unknown", "text/plain; charset=utf-8", False),
])
def test_raw_types_are_never_executable(tmp_path, name, ctype, frameable):
    (tmp_path / name).write_text("<script>alert(1)</script>")
    _, media, headers = _svc(tmp_path).raw(name)
    assert media == ctype and headers["X-Content-Type-Options"] == "nosniff"
    csp = headers["Content-Security-Policy"]
    assert ("sandbox" in csp) != frameable
    assert ("X-Frame-Options" in headers) == frameable


def test_raw_html_render_is_sandboxed(tmp_path):
    (tmp_path / "p.html").write_text("<h1>x</h1>")
    _, media, headers = _svc(tmp_path).raw("p.html", render=True)
    assert media.startswith("text/html") and headers["Content-Security-Policy"].startswith("sandbox;")
    assert "script-src" not in headers["Content-Security-Policy"]


# ---------------------------------------------------------------------- 索引与搜索
def test_index_git_excludes_ignored_sensitive_and_protected(proj):
    _git(proj, "init", "-q")
    (proj / ".gitignore").write_text("*.log\n")
    for p in ("src/a.py", "b.log", ".env", ".flywhl/harness.db", ".flywhl/config.toml", "node_modules/x.js"):
        (proj / p).parent.mkdir(parents=True, exist_ok=True)
        (proj / p).write_text("x")
    _git(proj, "add", "src/a.py", ".gitignore")
    _git(proj, "commit", "-qm", "init")
    (proj / "new.md").write_text("x")   # 未跟踪、未忽略
    os.remove(proj / "src" / "a.py")    # 已跟踪但删掉了
    idx = _svc(proj).index()
    assert idx["git"] and sorted(idx["files"]) == [".flywhl/config.toml", ".gitignore", "new.md"]


def test_index_without_git_walks_and_caps(proj):
    for i in range(30):
        (proj / f"f{i}.txt").write_text("")
    (proj / "node_modules").mkdir()
    (proj / "node_modules" / "x.js").write_text("")
    idx = _svc(proj).index(limit=10)
    assert not idx["git"] and len(idx["files"]) == 10 and idx["truncated"]


async def test_search_groups_by_file_and_reports_ranges(tmp_path):
    (tmp_path / "a.py").write_text("def foo():\n    return foo_bar\n")
    (tmp_path / "b.txt").write_text("Foo\n")
    (tmp_path / ".env").write_text("foo=secret\n")
    svc = _svc(tmp_path)
    r = await svc.search("foo")
    paths = {f["path"]: f["matches"] for f in r["files"]}
    assert set(paths) == {"a.py", "b.txt"}   # 敏感文件不进搜索
    assert paths["a.py"][0]["ranges"] == [[4, 7]]
    assert set({f["path"] for f in (await svc.search("foo", case=True))["files"]}) == {"a.py"}
    word = await svc.search("foo", word=True, case=True)
    assert [m["line"] for m in word["files"][0]["matches"]] == [1]
    assert {f["path"] for f in (await svc.search("foo", include="*.txt"))["files"]} == {"b.txt"}
    assert {f["path"] for f in (await svc.search("foo", exclude="*.txt"))["files"]} == {"a.py"}
    assert (await svc.search(r"fo+\(", regex=True))["total"] == 1


async def test_symlinks_into_the_data_dir_stay_out_of_search_and_diff(tmp_path):
    """项目里放一个指向 .flywhl/ 的软链接：搜索和对比按真实路径判，数据目录里的内容不能借道出来。"""
    ws = Workspace(tmp_path)
    (tmp_path / "a.txt").write_text("plain\n")
    (tmp_path / ".flywhl" / "notes.txt").write_text("NEEDLE 内部数据\n")
    (tmp_path / "peek").symlink_to(".flywhl")
    (tmp_path / "peek.txt").symlink_to(".flywhl/notes.txt")
    (tmp_path / "ok.txt").write_text("NEEDLE 正常文件\n")
    svc = _svc(tmp_path, shadow=ws.shadow)
    assert {f["path"] for f in (await svc.search("NEEDLE"))["files"]} == {"ok.txt"}
    sha = await ws.shadow.snapshot("基线")
    with pytest.raises(FileError) as e:
        await svc.diff("peek.txt", sha)
    assert e.value.status == 403


async def test_search_bad_regex_and_catastrophic_backtracking(tmp_path):
    (tmp_path / "a.txt").write_text("a" * 40 + "!\n")
    svc = _svc(tmp_path)
    with pytest.raises(FileError) as e:
        await svc.search("(", regex=True)
    assert e.value.code == "invalid"
    t = time.perf_counter()
    with pytest.raises(FileError) as e:
        await svc.search(r"(a+)+$", regex=True, timeout=1.0)
    assert e.value.code == "search_timeout" and time.perf_counter() - t < 5


async def test_search_skips_symlink_escaping_root(tmp_path):
    root, out = tmp_path / "p", tmp_path / "o"
    root.mkdir()
    out.mkdir()
    (out / "s.txt").write_text("needle\n")
    (root / "s.txt").symlink_to(out / "s.txt")
    (root / "ok.txt").write_text("needle\n")
    r = await _svc(root).search("needle")
    assert [f["path"] for f in r["files"]] == ["ok.txt"]


# ---------------------------------------------------------------------- 快照版本与单文件对比
async def test_read_at_snapshot_and_diff(tmp_path):
    ws = Workspace(tmp_path)
    (tmp_path / "a.txt").write_text("one\ntwo\n")
    sha = await ws.shadow.snapshot("s1")
    (tmp_path / "a.txt").write_text("one\nTWO\n")
    svc = _svc(tmp_path, shadow=ws.shadow)
    old = await svc.read_at("a.txt", sha)
    assert old["text"] == "one\ntwo\n" and old["readonly"]
    d = (await svc.diff("a.txt", sha))["diff"]
    assert "-two" in d and "+TWO" in d and d.startswith("--- a/a.txt")
    with pytest.raises(FileError) as e:
        await svc.read_at("missing.txt", sha)
    assert e.value.status == 404
    with pytest.raises(FileError) as e:
        await svc.read_at("a.txt", "--output=/tmp/x")
    assert e.value.code == "invalid"
    (tmp_path / "a.txt").unlink()
    assert "+++ /dev/null" in (await svc.diff("a.txt", sha))["diff"]
