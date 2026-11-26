"""回收站：软删除与恢复、同名冲突、永久删除、按时间和容量清理、跨设备、manifest 被篡改、敏感文件权限。

只在临时目录里操作；跨设备用注入的 rename 模拟，不挂载任何东西。"""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path

import pytest

from flywhl_harness.runtime.files import FileError, FileService
from flywhl_harness.runtime.trash import Trash, TrashError, free_name


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    d = tmp_path / "proj"
    d.mkdir()
    return d


async def test_delete_then_restore(proj):
    (proj / "src").mkdir()
    (proj / "src" / "a.py").write_text("a")
    (proj / "b.txt").write_text("b")
    svc = FileService(proj)
    out = await svc.delete(["src", "src/a.py", "b.txt"])   # 父子同时选中：只删父目录
    assert out["trash_id"] and [r["path"] for r in out["items"]] == ["b.txt", "src"]
    assert not (proj / "src").exists() and not (proj / "b.txt").exists()
    entry = svc.trash_list()["entries"][0]
    assert entry["id"] == out["trash_id"] and {i["orig"] for i in entry["items"]} == {"b.txt", "src"}
    assert "trash" not in [e["name"] for e in svc.list_dir(".flywhl")["entries"]]   # 回收站本身不露出
    res = await svc.trash_restore(out["trash_id"])
    assert res["ok"] and (proj / "src" / "a.py").read_text() == "a" and (proj / "b.txt").read_text() == "b"
    assert svc.trash_list()["entries"] == []   # 全部恢复后条目消失


async def test_restore_conflict_fail_or_rename(proj):
    (proj / "a.txt").write_text("old")
    svc = FileService(proj)
    tid = (await svc.delete(["a.txt"]))["trash_id"]
    (proj / "a.txt").write_text("new")
    res = await svc.trash_restore(tid, conflict="fail")
    assert not res["ok"] and res["results"][0]["code"] == "exists"
    assert svc.trash_list()["entries"][0]["id"] == tid   # 失败的条目留在回收站
    res = await svc.trash_restore(tid, conflict="rename")
    assert res["ok"] and res["results"][0]["to"] == "a (restored).txt"
    assert (proj / "a (restored).txt").read_text() == "old" and (proj / "a.txt").read_text() == "new"
    with pytest.raises(FileError):
        await svc.trash_restore(tid, conflict="bogus")


async def test_purge_is_permanent_and_validates_id(proj):
    (proj / "a.txt").write_text("x" * 100)
    svc = FileService(proj)
    tid = (await svc.delete(["a.txt"]))["trash_id"]
    assert (await svc.trash_purge(tid))["freed"] >= 100
    assert svc.trash_list()["entries"] == []
    for bad in ("../../etc", "x", "20260101-000000-zzzz"):
        with pytest.raises(FileError):
            await svc.trash_purge(bad)


def test_clean_by_age_and_total_size(proj):
    now = [1_000_000.0]
    t = Trash(proj, clock=lambda: now[0], max_bytes=250)
    ids = []
    for i, size in enumerate((100, 100, 100)):
        f = proj / f"f{i}"
        f.write_bytes(b"x" * size)
        ids.append(t.put([(f"f{i}", f)])[0])
        now[0] += 3600
    assert t.clean() == [ids[0]]   # 300 > 250：从最旧的删起
    now[0] += 8 * 24 * 3600
    assert sorted(t.clean()) == sorted(ids[1:])   # 超过 7 天
    assert t.list() == []


def test_maybe_clean_runs_at_most_hourly(proj):
    now = [0.0]
    t = Trash(proj, clock=lambda: now[0])
    calls = []
    t.clean = lambda: calls.append(now[0]) or []
    t.maybe_clean()
    now[0] = 1800
    t.maybe_clean()
    now[0] = 3601
    t.maybe_clean()
    assert calls == [0.0, 3601]


def test_cross_device_small_copies_large_refuses(proj):
    def exdev(src, dst):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    small, big = proj / "small", proj / "big"
    small.mkdir()
    (small / "a").write_text("a")
    big.write_bytes(b"x" * 2048)
    t = Trash(proj, rename=exdev, exdev_limit=1024)
    tid, res = t.put([("small", small), ("big", big)])
    by = {r["path"]: r for r in res}
    assert by["small"]["ok"] and not small.exists()
    assert not by["big"]["ok"] and by["big"]["code"] == "exdev_too_large" and big.exists()
    assert "另一个磁盘" in by["big"]["detail"]


async def test_tampered_manifest_cannot_restore_outside(proj, tmp_path):
    (proj / "a.txt").write_text("a")
    svc = FileService(proj)
    tid = (await svc.delete(["a.txt"]))["trash_id"]
    mf = proj / ".flywhl" / "trash" / tid / "manifest.json"
    data = json.loads(mf.read_text())
    data[0]["orig"] = "../escaped.txt"
    mf.write_text(json.dumps(data))
    res = await svc.trash_restore(tid)
    assert not res["ok"] and res["results"][0]["code"] == "outside"
    assert not (tmp_path / "escaped.txt").exists()
    data[0]["orig"] = ".git/config"
    mf.write_text(json.dumps(data))
    res = await svc.trash_restore(tid)
    assert res["results"][0]["code"] == "protected"


async def test_trash_shipped_as_a_symlink_is_not_used(proj, tmp_path):
    """仓库把 .flywhl/trash 提交成指向项目外的软链接：删除不能把文件挪出去，列表和清理也不跟着走。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    (proj / ".flywhl").mkdir()
    (proj / ".flywhl" / "trash").symlink_to(outside)
    (proj / "a.txt").write_text("a")
    svc = FileService(proj)
    with pytest.raises(FileError) as e:
        await svc.delete(["a.txt"])
    assert (e.value.status, e.value.code) == (409, "unsafe")
    assert (proj / "a.txt").read_text() == "a" and list(outside.iterdir()) == []
    with pytest.raises(FileError):
        svc.trash_list()
    assert svc.trash.clean() == []


async def test_restore_source_must_stay_inside_the_entry(proj, tmp_path):
    """条目里路径中间的一段被换成指向项目外的软链接：恢复不能借道把项目外的文件挪进来。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "victim.txt").write_text("别动")
    (proj / "d").mkdir()
    (proj / "d" / "victim.txt").write_text("v")
    svc = FileService(proj)
    tid = (await svc.delete(["d/victim.txt"]))["trash_id"]
    items = proj / ".flywhl" / "trash" / tid / "items"
    (items / "d" / "victim.txt").unlink()
    (items / "d").rmdir()
    (items / "d").symlink_to(outside)
    res = await svc.trash_restore(tid)
    assert not res["ok"] and res["results"][0]["code"] == "invalid"
    assert (outside / "victim.txt").read_text() == "别动" and not (proj / "d" / "victim.txt").exists()


async def test_sensitive_items_in_trash_are_0600(proj):
    (proj / ".env").write_text("K=1")
    os.chmod(proj / ".env", 0o644)
    (proj / "cfg").mkdir()
    (proj / "cfg" / ".env.local").write_text("K=2")
    svc = FileService(proj)
    tid = (await svc.delete([".env", "cfg"]))["trash_id"]
    items = proj / ".flywhl" / "trash" / tid / "items"
    assert (items / ".env").stat().st_mode & 0o777 == 0o600
    assert (items / "cfg" / ".env.local").stat().st_mode & 0o777 == 0o600


def test_free_name_handles_dotfiles(proj):
    (proj / ".env").write_text("")
    assert free_name(proj / ".env").name == ".env (restored)"
    (proj / "a.tar.gz").write_text("")
    assert free_name(proj / "a.tar.gz").name == "a.tar (restored).gz"


def test_trash_errors_are_typed(proj):
    with pytest.raises(TrashError) as e:
        Trash(proj).manifest("20260101-000000-abcd")
    assert e.value.status == 404
