"""控制台文件写操作：ETag 乐观锁、并发写、编码与行尾、保护区、敏感档、结构操作、软链接、上传、zip、写后推送。

全部在临时目录里；不执行任何命令（只有影子仓库的 git）。"""

from __future__ import annotations

import asyncio
import io
import os
import zipfile
from pathlib import Path

import httpx
import pytest

from flywhl_harness.runtime.files import FileError, FileService, files_for
from flywhl_harness.runtime.projects import HarnessPool, ServeOverrides
from flywhl_harness.server.app import create_app

from .conftest import make_harness

ORIGIN = "http://127.0.0.1:8765"


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    d = tmp_path / "proj"
    d.mkdir()
    return d


def _svc(root: Path) -> FileService:
    return FileService(root)


# ---------------------------------------------------------------------- 内容写入
async def test_write_requires_matching_etag(proj):
    (proj / "a.txt").write_text("one")
    svc = _svc(proj)
    etag = svc.read("a.txt")["etag"]
    out = await svc.write("a.txt", "two", etag)
    assert (proj / "a.txt").read_text() == "two" and out["etag"] != etag and not out["created"]
    with pytest.raises(FileError) as e:
        await svc.write("a.txt", "three", etag)   # 旧 ETag
    assert e.value.status == 412 and e.value.extra["etag"] == out["etag"]
    with pytest.raises(FileError) as e:
        await svc.write("a.txt", "x", None)       # None 表示必须是新文件
    assert e.value.status == 412
    new = await svc.write("b.txt", "fresh", None)
    assert new["created"] and (proj / "b.txt").read_text() == "fresh"


async def test_planted_temp_symlink_cannot_redirect_a_save(proj, tmp_path, monkeypatch):
    """仓库预先放一个指向项目外的“临时文件”软链接：保存和上传都不能顺着它写出去，也不能把软链接换到目标位置上。"""
    import flywhl_harness.tools.fs as fs_mod

    outside = tmp_path / "outside.txt"
    outside.write_text("原样")
    (proj / "a.txt").write_text("one")
    (proj / ".a.txt.flywhl-tmp").symlink_to("../outside.txt")          # 以前的固定临时文件名
    names = iter(["dead", "dead", "beef", "c0de", "f00d"])
    monkeypatch.setattr(fs_mod, "_tmp_token", lambda: next(names))
    (proj / ".a.txt.dead.flywhl-tmp").symlink_to("../outside.txt")     # 猜中了随机段也一样：O_EXCL 不跟随，换个名字重试
    (proj / ".up.bin.c0de.flywhl-tmp").symlink_to("../outside.txt")
    svc = _svc(proj)
    await svc.write("a.txt", "two", svc.read("a.txt")["etag"])
    await svc.upload("up.bin", b"\x00data")
    assert outside.read_text() == "原样"
    for name, body in (("a.txt", b"two"), ("up.bin", b"\x00data")):
        assert not (proj / name).is_symlink() and (proj / name).read_bytes() == body
    assert sorted(p.name for p in proj.iterdir() if p.is_symlink()) == [".a.txt.dead.flywhl-tmp", ".a.txt.flywhl-tmp", ".up.bin.c0de.flywhl-tmp"]
    assert not [p for p in proj.iterdir() if p.name.endswith(".flywhl-tmp") and not p.is_symlink()]   # 没留下自己的临时文件


def test_atomic_write_gives_up_on_endless_collisions_and_cleans_up_after_failure(proj, monkeypatch):
    import flywhl_harness.tools.fs as fs_mod

    (proj / ".a.txt.same.flywhl-tmp").write_text("占着")
    monkeypatch.setattr(fs_mod, "_tmp_token", lambda: "same")
    with pytest.raises(FileExistsError):
        fs_mod.atomic_write_bytes(proj / "a.txt", b"x")
    assert not (proj / "a.txt").exists() and (proj / ".a.txt.same.flywhl-tmp").read_text() == "占着"
    monkeypatch.undo()
    (proj / "d").mkdir()
    with pytest.raises(OSError):
        fs_mod.atomic_write_bytes(proj / "d", b"x")        # 目标是目录：替换失败
    assert (proj / "d").is_dir()
    assert sorted(p.name for p in proj.iterdir()) == [".a.txt.same.flywhl-tmp", "d"]   # 失败时临时文件清掉了


async def test_two_concurrent_writes_only_one_wins(proj):
    (proj / "a.txt").write_text("base")
    svc = _svc(proj)
    etag = svc.read("a.txt")["etag"]
    res = await asyncio.gather(svc.write("a.txt", "left", etag), svc.write("a.txt", "right", etag),
                               return_exceptions=True)
    ok = [r for r in res if isinstance(r, dict)]
    bad = [r for r in res if isinstance(r, FileError)]
    assert len(ok) == 1 and len(bad) == 1 and bad[0].status == 412
    assert (proj / "a.txt").read_text() in ("left", "right")


async def test_crlf_and_bom_round_trip_byte_for_byte(proj):
    raw = b"\xef\xbb\xbfline1\r\nline2\r\n"
    (proj / "w.txt").write_bytes(raw)
    svc = _svc(proj)
    r = svc.read("w.txt")
    await svc.write("w.txt", r["text"].replace("line2", "LINE2"), r["etag"])   # bom 不传：保持原样
    assert (proj / "w.txt").read_bytes() == b"\xef\xbb\xbfline1\r\nLINE2\r\n"
    r = svc.read("w.txt")
    await svc.write("w.txt", r["text"], r["etag"], bom=False)
    assert (proj / "w.txt").read_bytes() == b"line1\r\nLINE2\r\n"


async def test_write_preserves_mode_and_symlink(proj):
    (proj / "run.sh").write_text("echo hi\n")
    os.chmod(proj / "run.sh", 0o750)
    (proj / "alias.sh").symlink_to("run.sh")
    svc = _svc(proj)
    out = await svc.write("alias.sh", "echo bye\n", svc.read("alias.sh")["etag"])
    assert out["path"] == "run.sh"   # 编辑软链接就是编辑它指向的文件
    assert (proj / "alias.sh").is_symlink() and (proj / "run.sh").read_text() == "echo bye\n"
    assert (proj / "run.sh").stat().st_mode & 0o777 == 0o750


async def test_binary_non_utf8_and_too_large_are_refused(proj):
    (proj / "b.bin").write_bytes(b"\0\1")
    (proj / "g.txt").write_bytes("中文".encode("gbk"))
    svc = _svc(proj)
    for name, code in (("b.bin", "binary"), ("g.txt", "not_utf8")):
        with pytest.raises(FileError) as e:
            await svc.write(name, "x", svc.read(name)["etag"])
        assert e.value.code == code
    with pytest.raises(FileError) as e:
        await svc.write("big.txt", "x" * (5 * 1024 * 1024 + 1), None)
    assert e.value.code == "too_large"


@pytest.mark.parametrize("path", [".git/config", ".git/hooks/pre-commit", ".flywhl/harness.db", ".flywhl/trash/x",
                                  "sub/.flywhl/server_token", ".flywhl",
                                  # macOS 不区分大小写，按 Unicode 折叠：这些打开的都是上面的位置
                                  ".GIT/config", ".Git/hooks/pre-commit", ".FLYWHL/harness.db", ".FLYWHL",
                                  ".flywhl/CONFIG.TOML/x"])
async def test_protected_zones_cannot_be_written(proj, path):
    (proj / ".git").mkdir()
    svc = _svc(proj)
    with pytest.raises(FileError) as e:
        await svc.write(path, "x", None)
    assert e.value.code in ("protected", "sensitive", "invalid"), e.value.code
    with pytest.raises(FileError):
        await svc.create(path)
    with pytest.raises(FileError):
        await svc.delete([path]) if False else svc.resolve_struct(path)


async def test_flywhl_config_and_skills_are_writable(proj):
    svc = _svc(proj)
    (proj / ".flywhl" / "skills").mkdir(parents=True)
    out = await svc.write(".flywhl/config.toml", "max_tokens = 1\n", None)
    assert out["config_changed"] is True
    await svc.write(".flywhl/skills/note.md", "# hi\n", None)
    assert (proj / ".flywhl" / "skills" / "note.md").read_text() == "# hi\n"
    assert (await svc.write("flywhl.toml", "", None))["config_changed"] is True


async def test_sensitive_write_rules(proj):
    (proj / ".env").write_text("A=1")
    svc = _svc(proj)
    with pytest.raises(FileError) as e:
        await svc.write(".env", "A=2", svc.read(".env", reveal=True)["etag"])
    assert e.value.extra["level"] == "ask"
    await svc.write(".env", "A=2", svc.read(".env", reveal=True)["etag"], reveal=True)
    with pytest.raises(FileError) as e:
        await svc.write(".ssh/authorized_keys", "ssh-ed25519 AAAA", None, reveal=True)
    assert e.value.extra["level"] == "deny"


async def test_write_outside_through_symlink_is_refused(proj, tmp_path):
    out = tmp_path / "outside.txt"
    out.write_text("keep")
    (proj / "link.txt").symlink_to(out)
    with pytest.raises(FileError) as e:
        await _svc(proj).write("link.txt", "pwned", None)
    assert e.value.code == "outside" and out.read_text() == "keep"


# ---------------------------------------------------------------------- 结构操作
async def test_mkdir_create_and_conflicts(proj):
    svc = _svc(proj)
    await svc.mkdir("a/b")
    assert (proj / "a" / "b").is_dir()
    with pytest.raises(FileError) as e:
        await svc.mkdir("a/b")
    assert e.value.code == "exists"
    await svc.create("a/b/new.txt")
    with pytest.raises(FileError) as e:
        await svc.create("a/b/new.txt")
    assert e.value.code == "exists"


async def test_rename_case_only_and_overwrite(proj):
    (proj / "Readme.md").write_text("r")
    (proj / "x.txt").write_text("x")
    (proj / "y.txt").write_text("y")
    svc = _svc(proj)
    await svc.rename("Readme.md", "README.md")
    assert "README.md" in os.listdir(proj) and "Readme.md" not in os.listdir(proj)
    with pytest.raises(FileError) as e:
        await svc.rename("x.txt", "y.txt")
    assert e.value.code == "exists"
    out = await svc.rename("x.txt", "y.txt", overwrite=True)
    assert (proj / "y.txt").read_text() == "x" and out["trashed"]   # 被覆盖的目标先进回收站
    with pytest.raises(FileError):
        await svc.rename("missing", "z")


async def test_rename_dir_into_itself_is_refused(proj):
    (proj / "d" / "sub").mkdir(parents=True)
    with pytest.raises(FileError) as e:
        await _svc(proj).rename("d", "d/sub/d")
    assert e.value.code == "invalid"


async def test_symlink_rename_and_delete_touch_the_link_only(proj, tmp_path):
    target = proj / "target.txt"
    target.write_text("t")
    (proj / "ln").symlink_to("target.txt")
    svc = _svc(proj)
    await svc.rename("ln", "ln2")
    assert (proj / "ln2").is_symlink() and target.read_text() == "t"
    out = await svc.delete(["ln2"])
    assert out["items"][0]["ok"] and not os.path.lexists(proj / "ln2") and target.read_text() == "t"
    # 指向项目外目录的链接：删除照样只动链接
    ext = tmp_path / "ext"
    ext.mkdir()
    (ext / "keep.txt").write_text("k")
    (proj / "extlink").symlink_to(ext)
    await svc.delete(["extlink"])
    assert (ext / "keep.txt").read_text() == "k"


async def test_move_and_copy_report_each_item(proj):
    for n in ("a.txt", "b.txt"):
        (proj / n).write_text(n)
    (proj / "dst").mkdir()
    (proj / "dst" / "b.txt").write_text("old")
    svc = _svc(proj)
    out = await svc.move(["a.txt", "b.txt", "missing.txt"], "dst")
    by = {r["path"]: r for r in out["results"]}
    assert by["a.txt"]["ok"] and not by["b.txt"]["ok"] and by["b.txt"]["code"] == "exists"
    assert by["missing.txt"]["code"] == "not_found" and not out["ok"]
    assert (proj / "dst" / "a.txt").read_text() == "a.txt" and (proj / "b.txt").exists()
    cp = await svc.copy(["dst"], "")
    assert cp["ok"] and (proj / "dst copy" / "a.txt").exists()   # 复制到同一个目录：自动起名
    cp = await svc.copy(["b.txt"], "dst", overwrite=True)
    assert cp["ok"] and (proj / "dst" / "b.txt").read_text() == "b.txt"


async def test_copy_skips_harness_data_and_refuses_credentials(proj):
    (proj / "inner" / ".flywhl").mkdir(parents=True)
    (proj / "inner" / ".flywhl" / "harness.db").write_text("db")
    (proj / "inner" / "code.py").write_text("x")
    (proj / ".ssh").mkdir()
    (proj / ".ssh" / "id_rsa").write_text("k")
    svc = _svc(proj)
    await svc.copy(["inner"], "")
    assert (proj / "inner copy" / "code.py").exists() and not (proj / "inner copy" / ".flywhl" / "harness.db").exists()
    out = await svc.copy([".ssh/id_rsa"], "")
    assert out["results"][0]["code"] == "sensitive"


# ---------------------------------------------------------------------- 接口：上传、zip、推送
def _app(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    h = make_harness(ws, ["好"])
    pool = HarnessPool(h, overrides=ServeOverrides(provider="mock"), auto_recover=False)
    pool.start()
    return h, pool, create_app(h, auto_recover=False, pool=pool), ws


async def test_renaming_or_copying_a_dir_cannot_strip_credential_protection(proj):
    """拒绝清单按路径匹配：整目录换名后，里面的凭证文件不能因此变得可读。"""
    (proj / ".aws").mkdir()
    (proj / ".aws" / "credentials").write_text("[default]")
    (proj / "etc").mkdir()
    (proj / "etc" / "shadow").write_text("root:*")
    (proj / "dest").mkdir()
    svc = _svc(proj)
    for path, to in ((".aws", "aws"), ("etc", "e")):
        with pytest.raises(FileError) as e:
            await svc.rename(path, to)
        assert e.value.code == "sensitive_inside" and (proj / path).is_dir()
    with pytest.raises(FileError) as e:
        await svc._copy_one(".aws", ".aws", overwrite=False)   # 同目录复制会起名 “.aws copy”
    assert e.value.code == "sensitive_inside" and not (proj / ".aws copy").exists()
    out = await svc.move([".aws"], "dest")   # 换个上级目录、名字不变：仍受保护，放行
    assert out["ok"] and svc._sensitive("dest/.aws/credentials") == "deny"
    with pytest.raises(FileError):
        svc.read("dest/.aws/credentials")
    (proj / "tests").mkdir()
    (proj / "tests" / "id_rsa_fixture").write_text("x")
    assert (await svc.rename("tests", "t2"))["ok"]   # 文件名本身命中：换目录名不影响


async def test_restore_with_rename_keeps_credentials_protected(proj):
    (proj / ".config" / "gcloud").mkdir(parents=True)
    (proj / ".config" / "gcloud" / "token.json").write_text("{}")
    svc = _svc(proj)
    tid = (await svc.delete([".config"]))["trash_id"]
    (proj / ".config").mkdir()
    res = await svc.trash_restore(tid, conflict="rename")   # 会恢复成 “.config (restored)/gcloud/…”
    assert not res["ok"] and res["results"][0]["code"] == "sensitive_inside"
    assert not (proj / ".config (restored)").exists() and svc.trash_list()["entries"][0]["id"] == tid
    os.rmdir(proj / ".config")
    assert (await svc.trash_restore(tid))["ok"] and (proj / ".config" / "gcloud" / "token.json").exists()


async def test_subtree_guard_fails_closed_past_the_limit(proj, monkeypatch):
    monkeypatch.setattr("flywhl_harness.runtime.files.GUARD_LIMIT", 3)
    (proj / "big").mkdir()
    for i in range(5):
        (proj / "big" / f"f{i}").write_text("")
    with pytest.raises(FileError) as e:
        await _svc(proj).rename("big", "big2")
    assert e.value.status == 413 and (proj / "big").is_dir()


async def test_copy_overwrite_checks_before_touching_the_target(proj):
    (proj / "a").mkdir()
    (proj / "a" / "a").mkdir()
    (proj / "a" / "a" / "keep.txt").write_text("k")
    svc = _svc(proj)
    with pytest.raises(FileError):
        await svc._copy_one("a", "a/a", overwrite=True)   # 复制进自己里面：拒绝，且不能先把已有目标挪进回收站
    assert (proj / "a" / "a" / "keep.txt").read_text() == "k" and svc.trash_list()["entries"] == []


async def test_upload_overwrite_moves_the_old_file_to_trash(proj):
    """覆盖上传和改名、复制的覆盖一样：原文件进回收站，能原样恢复（确认框也是这么说的）。"""
    svc = _svc(proj)
    assert (await svc.upload("d/a.txt", b"old"))["trashed"] is None
    out = await svc.upload("d/a.txt", b"new", overwrite=True)
    assert (proj / "d" / "a.txt").read_bytes() == b"new" and out["trashed"]
    entry = svc.trash_list()["entries"][0]
    assert entry["id"] == out["trashed"] and [i["orig"] for i in entry["items"]] == ["d/a.txt"]
    res = await svc.trash_restore(out["trashed"], conflict="rename")
    assert res["ok"] and (proj / "d" / "a (restored).txt").read_bytes() == b"old"


async def test_upload_limits_over_http(tmp_path):
    h, pool, app, ws = _app(tmp_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as c:
        hdr = {"Content-Type": "application/octet-stream", "Origin": ORIGIN}
        ok = await c.put("/api/fs/upload", params={"path": "up/a.bin"}, content=b"\0" * 1024, headers=hdr)
        assert ok.status_code == 200 and (ws / "up" / "a.bin").stat().st_size == 1024
        assert (await c.put("/api/fs/upload", params={"path": "up/a.bin"}, content=b"x", headers=hdr)).status_code == 409
        exact = await c.put("/api/fs/upload", params={"path": "max.bin"}, content=b"x" * (8 * 1024 * 1024), headers=hdr)
        assert exact.status_code == 200
        big = await c.put("/api/fs/upload", params={"path": "big.bin"}, content=b"x" * (8 * 1024 * 1024 + 1), headers=hdr)
        assert big.status_code == 413 and not (ws / "big.bin").exists()

        async def chunks():
            yield b"abc"

        chunked = await c.put("/api/fs/upload", params={"path": "c.bin"}, content=chunks(), headers=hdr)
        assert chunked.status_code == 411


async def test_zip_skips_sensitive_ignored_links_and_harness_data(tmp_path):
    h, pool, app, ws = _app(tmp_path)
    for p, body in (("src/a.py", "a"), ("src/.env", "K=1"), ("node_modules/x.js", "x"), ("src/.ssh/id_rsa", "k")):
        (ws / p).parent.mkdir(parents=True, exist_ok=True)
        (ws / p).write_text(body)
    (ws / "src" / "link").symlink_to(ws / "src" / "a.py")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as c:
        r = await c.get("/api/fs/zip", params={"path": ""})
        assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
        assert "attachment" in r.headers["content-disposition"]
        names = zipfile.ZipFile(io.BytesIO(r.content)).namelist()
        assert names == ["src/a.py"], names
        sub = zipfile.ZipFile(io.BytesIO((await c.get("/api/fs/zip", params={"path": "src"})).content)).namelist()
        assert sub == ["a.py"]


async def test_write_api_and_immediate_push(tmp_path):
    h, pool, app, ws = _app(tmp_path)
    (ws / "a.txt").write_text("one")
    hub = app.state.file_events
    hub.force_poll = True
    client, _ = hub.connect("page-00000009")
    await hub.subscribe("page-00000009", pool.default_id, [""], [])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as c:
        etag = (await c.get("/api/fs/stat", params={"path": "a.txt"})).json()["etag"]
        r = await c.put("/api/fs/write", json={"path": "a.txt", "text": "two", "base_etag": etag})
        assert r.status_code == 200, r.json()
        msg = client.queue.get_nowait()   # 不等 watcher：写完立刻推
        assert msg["changes"][0] == {**msg["changes"][0], "path": "a.txt", "kind": "modified", "origin": "human"}
        stale = await c.put("/api/fs/write", json={"path": "a.txt", "text": "x", "base_etag": etag})
        assert stale.status_code == 412 and stale.json()["code"] == "etag_mismatch" and stale.json()["etag"]
        bad = await c.put("/api/fs/write", json={"path": ".git/config", "text": "x"})
        assert bad.status_code == 403 and bad.json()["code"] == "protected"
        d = await c.post("/api/fs/delete", json={"paths": ["a.txt"]})
        assert d.status_code == 200 and d.json()["trash_id"]
        lst = (await c.get("/api/fs/trash")).json()["entries"]
        assert lst[0]["items"][0]["orig"] == "a.txt"
        res = await c.post("/api/fs/trash/restore", json={"trash_id": lst[0]["id"]})
        assert res.json()["ok"] and (ws / "a.txt").read_text() == "two"
        ren = await c.post("/api/fs/rename", json={"path": "a.txt", "to": "b.txt"})
        assert ren.status_code == 200 and (ws / "b.txt").exists()
        mk = await c.post("/api/fs/mkdir", json={"path": "d"})
        assert mk.status_code == 200
        cross = await c.put("/api/fs/write", json={"path": "x.txt", "text": "x"}, headers={"Origin": "http://evil.test"})
        assert cross.status_code == 403
    assert files_for(h).human_edits.keys() >= {"a.txt"}
    await hub.aclose()


async def test_crlf_and_bom_round_trip_over_http(tmp_path):
    """编辑器的保存路径：读到的 text 原样带着 \\r\\n，改一行再写回去，磁盘上逐字节就是预期（BOM 也还在）。"""
    h, pool, app, ws = _app(tmp_path)
    (ws / "w.txt").write_bytes(b"\xef\xbb\xbfone\r\ntwo\r\nthree\r\n")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as c:
        r = (await c.get("/api/fs/read", params={"path": "w.txt"})).json()
        assert r["eol"] == "crlf" and r["bom"] is True and r["text"] == "one\r\ntwo\r\nthree\r\n"
        edited = r["text"].replace("two", "TWO")
        w = await c.put("/api/fs/write", json={"path": "w.txt", "text": edited, "base_etag": r["etag"]})
        assert w.status_code == 200, w.json()
        assert (ws / "w.txt").read_bytes() == b"\xef\xbb\xbfone\r\nTWO\r\nthree\r\n"
        again = (await c.get("/api/fs/read", params={"path": "w.txt"})).json()
        assert again["etag"] == w.json()["etag"] and again["eol"] == "crlf"
        # 混用行尾也原样写回：编辑器按 "\n" 分行，"\r" 留在行里
        mixed = "a\r\nb\nc\r\n"
        w2 = await c.put("/api/fs/write", json={"path": "w.txt", "text": mixed, "base_etag": again["etag"], "bom": False})
        assert w2.status_code == 200 and (ws / "w.txt").read_bytes() == mixed.encode()


async def test_history_lists_snapshots_that_touched_the_file(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("v1\n")
    (ws / "b.txt").write_text("other\n")
    (ws / ".env").write_text("K=1\n")
    h = make_harness(ws, ["好"], snapshots=True)
    pool = HarnessPool(h, overrides=ServeOverrides(provider="mock"), auto_recover=False)
    pool.start()
    app = create_app(h, auto_recover=False, pool=pool)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as c:
        etag = (await c.get("/api/fs/stat", params={"path": "a.txt"})).json()["etag"]
        w = (await c.put("/api/fs/write", json={"path": "a.txt", "text": "v2\n", "base_etag": etag})).json()
        sha = w["snapshot"]["sha"]
        assert sha
        hist = (await c.get("/api/fs/history", params={"path": "a.txt"})).json()
        assert hist["path"] == "a.txt" and hist["snapshots"][0]["sha"] == sha
        assert hist["snapshots"][0]["message"] == "before human edit"
        old = (await c.get("/api/fs/read", params={"path": "a.txt", "at": sha})).json()
        assert old["text"] == "v1\n"
        assert (await c.get("/api/fs/history", params={"path": "never.txt"})).json()["snapshots"] == []
        assert (await c.get("/api/fs/history", params={"path": ".env"})).status_code == 403
        assert (await c.get("/api/fs/history", params={"path": "-p"})).json()["snapshots"] == []
        assert (await c.get(f"/api/p/{pool.default_id}/fs/history", params={"path": "a.txt"})).status_code == 200
    (tmp_path / "nosnap").mkdir()
    h2, _, app2, ws2 = _app(tmp_path / "nosnap")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app2), base_url=ORIGIN) as c:
        (ws2 / "x.txt").write_text("x")
        r = await c.get("/api/fs/history", params={"path": "x.txt"})
        assert r.status_code == 409 and r.json()["code"] == "no_snapshots"
