"""随仓库带进来的数据目录：会话库的来源记录、被 git 跟踪的文件、提示与隔离办法，以及项目外工作区的会话不开跑。

真正执行的只有 git 本身（在临时目录里建仓库、ls-files）和脚本化模型。仓库配置里的 fsmonitor 载荷只是在隔离的
临时目录里 touch 一个哨兵文件：加固失效时它会被执行（没加固的 ``git ls-files`` 确实会调用 fsmonitor）。"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from flywhl_harness.cli import _print_data_warning
from flywhl_harness.config import flywhl_home
from flywhl_harness.runtime import origin
from flywhl_harness.runtime.manager import ForeignWorkspace
from flywhl_harness.runtime.origin import check_data_dir, machine_key, peek
from flywhl_harness.runtime.projects import HarnessPool, ServeOverrides, project_id
from flywhl_harness.runtime.store import Store
from flywhl_harness.server.app import create_app

from .conftest import make_harness

ORIGIN = "http://127.0.0.1:8765"
HDR = {"Origin": ORIGIN}


def _git(root: Path, *args: str) -> str:
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@localhost", "-c", "init.defaultBranch=main", *args],
                       cwd=root, capture_output=True, text=True, check=True)
    return r.stdout


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    return path


def _db(ws: Path) -> Path:
    """在 ws/.flywhl/ 里建一份本机的会话库（新建时带上来源记录），关掉。"""
    st = Store(ws / ".flywhl" / "harness.db")
    st.create_session("t", str(ws))
    st.close()
    return ws / ".flywhl" / "harness.db"


def _strip_origin(db: Path) -> None:
    """去掉来源记录：和旧版本建的库一样。"""
    con = sqlite3.connect(db)
    con.execute("DELETE FROM meta")
    con.commit()
    con.close()


def _key_file() -> Path:
    return flywhl_home() / origin.KEY_FILE


def _new_key(created_at: float) -> None:
    """换一份本机标识，生成时间可控：模拟换了一台机器，或者本机标识比会话库早生成。"""
    _key_file().write_text(json.dumps({"key": os.urandom(32).hex(), "created_at": created_at}))


def _cmds(w) -> list[str]:
    return [s["cmd"] for s in w.steps if s.get("cmd")]


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN)


def _running(h, session_id: str) -> str:
    """一个停在 running 的 Run，Worker 已经不在（心跳为空，stale_after_seconds=0 时立即算过期）。"""
    run = h.store.create_run(session_id, "p")
    h.state.transition(run.id, "queued")
    h.state.transition(run.id, "running", worker_id="w-dead")
    return run.id


# ---------------------------------------------------------------------- 来源记录
def test_new_db_is_stamped_and_reads_as_local(tmp_path):
    ws = tmp_path / "ws"
    db = _db(ws)
    assert peek(db) == "local"
    st = Store(db)
    assert origin.settle(st, tracked=False) == "local"
    assert check_data_dir(ws, ws / ".flywhl", store=st) is None
    assert origin.settle(Store(":memory:"), tracked=False) is None   # 内存库不下结论


def test_db_from_another_machine_is_flagged_and_never_restamped(tmp_path):
    ws = tmp_path / "ws"
    db = _db(ws)
    _new_key(time.time())   # 本机标识不一样了：等于这份库是在别的机器上建的
    assert peek(db) == "foreign"
    st = Store(db)
    w = check_data_dir(ws, ws / ".flywhl", store=st)
    assert w is not None and w.reasons == ["foreign"] and "不是在这台机器上建的" in w.message
    cmds = _cmds(w)
    assert cmds and cmds[0].startswith("mv .flywhl/harness.db .flywhl/harness.db.untrusted-")
    assert 'for f in .flywhl/harness.db-wal .flywhl/harness.db-shm; do [ ! -e "$f" ] || mv' in cmds[0]   # 有才挪
    assert not any("git rm" in c for c in cmds)   # 没被跟踪：不用改索引
    assert origin.settle(st, tracked=False) == "foreign" and db.exists()


def test_legacy_db_older_than_the_machine_key_is_adopted(tmp_path):
    """旧版本建的库（没有来源记录）：比本机标识早，打开时补写本机的记录，之后就是本机建的。"""
    ws = tmp_path / "ws"
    db = _db(ws)
    _strip_origin(db)
    _key_file().unlink()   # 升级之前：还没有本机标识
    assert peek(db) == "legacy"
    assert not _key_file().exists()   # 只读核对不生成标识
    st = Store(db)
    assert check_data_dir(ws, ws / ".flywhl", store=st) is None
    assert st.get_meta("origin") is not None and peek(db) == "local"


def test_db_without_a_record_that_appeared_after_the_key_stays_suspicious(tmp_path):
    """没有来源记录、却比本机标识晚出现：不是旧版本建的（记录被人去掉了，或者是别处带来的），不认下。"""
    ws = tmp_path / "ws"
    db = _db(ws)
    _strip_origin(db)
    _new_key(1.0)   # 本机标识很早以前就有了
    assert peek(db) == "unknown"
    st = Store(db)
    w = check_data_dir(ws, ws / ".flywhl", store=st)
    assert w is not None and w.reasons == ["unknown"] and "没有来源记录" in w.message
    assert st.get_meta("origin") is None


def test_a_record_without_any_machine_key_can_only_come_from_elsewhere(tmp_path):
    db = _db(tmp_path / "ws")
    _key_file().unlink()   # 本机从没生成过标识，也就从没签过任何库
    assert peek(db) == "foreign"


def test_garbled_record_is_flagged_not_trusted(tmp_path):
    """记录被改得不成样子（不是 JSON、缺字段）：签名核对不了，按别处建的算，不当作没有记录去认下。"""
    ws = tmp_path / "ws"
    db = _db(ws)
    for raw in ("{坏", json.dumps({"id": "x"})):
        con = sqlite3.connect(db)
        con.execute("UPDATE meta SET value=? WHERE key='origin'", (raw,))
        con.commit()
        con.close()
        assert peek(db) == "foreign"
        w = check_data_dir(ws, ws / ".flywhl", store=Store(db))
        assert w is not None and w.reasons == ["foreign"]


def test_files_that_are_not_a_session_db_decide_nothing(tmp_path):
    """没打开的项目里放着空文件或别的东西：只读核对下不了结论，也不报错（打开时 Store 自己会报）。"""
    db = tmp_path / "ws" / ".flywhl" / "harness.db"
    db.parent.mkdir(parents=True)
    machine_key()
    for content in (b"", b"not a sqlite file" * 100):
        db.write_bytes(content)
        assert peek(db) is None


def test_broken_machine_key_is_left_alone_and_decides_nothing(tmp_path):
    ws = tmp_path / "ws"
    db = _db(ws)
    _key_file().write_text("坏了")
    assert peek(db) is None
    assert check_data_dir(ws, ws / ".flywhl", store=Store(db)) is None
    assert _key_file().read_text() == "坏了"   # 不覆盖：覆盖会让本机建的库全都对不上
    fresh = Store(tmp_path / "new" / "harness.db")   # 新建会话库照常可用，只是不带来源记录
    assert fresh.get_meta("origin") is None and fresh.create_session("t", str(ws)).id


def test_machine_key_is_owner_only_and_a_concurrent_creator_wins(tmp_path, monkeypatch):
    state, key = machine_key()
    assert state == "ok" and key is not None and _key_file().stat().st_mode & 0o777 == 0o600
    assert machine_key() == ("ok", key)
    _key_file().unlink()
    real_link = os.link

    def racing_link(src, dst):   # 链接到位之前，另一个进程已经写好了它的标识
        _new_key(123.0)
        return real_link(src, dst)

    monkeypatch.setattr(origin.os, "link", racing_link)
    state, theirs = machine_key()
    assert state == "ok" and theirs is not None and theirs.created_at == 123.0
    assert not list(flywhl_home().glob(f".{origin.KEY_FILE}.*"))   # 临时文件清掉了


# ---------------------------------------------------------------------- 被 git 跟踪的文件
def test_tracked_db_is_flagged_but_committable_files_are_not(tmp_path):
    ws = _repo(tmp_path / "ws")
    db = _db(ws)
    data = ws / ".flywhl"
    (data / "config.toml").write_text('model = "x"\n')
    (data / "skills" / "a").mkdir(parents=True)
    (data / "skills" / "a" / "SKILL.md").write_text("# a\n")
    (data / ".gitignore").write_text("*\n")
    _git(ws, "add", "-f", ".flywhl/config.toml", ".flywhl/skills/a/SKILL.md", ".flywhl/.gitignore")
    st = Store(db)
    assert check_data_dir(ws, data, store=st) is None   # 项目配置、技能、忽略规则本来就可以提交

    _git(ws, "add", "-f", ".flywhl/harness.db")
    w = check_data_dir(ws, data, store=st)
    assert w is not None and w.reasons == ["tracked"]
    assert w.tracked == [".flywhl/harness.db"] and w.tracked_total == 1
    assert "被 git 跟踪" in w.message and "不会在这里开跑" in w.message
    cmds = _cmds(w)
    assert cmds[0].startswith("mv .flywhl/harness.db .flywhl/harness.db.untrusted-")
    assert "git rm -r --cached --quiet -- .flywhl/harness.db" in cmds
    assert db.exists() and _git(ws, "ls-files", ".flywhl/harness.db")   # 只提示，文件和索引都没动


def test_tracked_legacy_db_is_not_adopted(tmp_path):
    ws = _repo(tmp_path / "ws")
    db = _db(ws)
    _strip_origin(db)
    _key_file().unlink()
    _git(ws, "add", "-f", ".flywhl/harness.db")
    st = Store(db)
    w = check_data_dir(ws, ws / ".flywhl", store=st)
    assert w is not None and "tracked" in w.reasons
    assert st.get_meta("origin") is None   # 被跟踪的库不认下


def test_case_variant_counts_only_where_it_is_the_same_directory(tmp_path):
    """macOS 上仓库里的 .FLYWHL/harness.db 就是 .flywhl/harness.db；区分大小写的文件系统上它是另一个目录，不算。"""
    ws = _repo(tmp_path / "ws")
    (ws / ".FLYWHL").mkdir()
    (ws / ".FLYWHL" / "harness.db").write_bytes(b"x")
    _git(ws, "add", "-f", ".FLYWHL/harness.db")
    data = ws / ".flywhl"
    data.mkdir(exist_ok=True)
    w = check_data_dir(ws, data)
    if os.path.samefile(ws / ".FLYWHL", data):
        assert w is not None and w.tracked == [".FLYWHL/harness.db"]
        assert "git rm -r --cached --quiet -- .FLYWHL/harness.db" in _cmds(w)
    else:
        assert w is None


def test_data_dir_shipped_as_a_tracked_symlink_is_flagged(tmp_path):
    ws = _repo(tmp_path / "ws")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (ws / ".flywhl").symlink_to(elsewhere)
    _git(ws, "add", ".flywhl")
    w = check_data_dir(ws, ws / ".flywhl")
    assert w is not None and w.tracked == [".flywhl"] and "本身被 git 跟踪" in w.message
    cmds = _cmds(w)
    assert cmds[0].startswith("mv .flywhl .flywhl.untrusted-") and "git rm -r --cached --quiet -- .flywhl" in cmds


def test_repo_config_cannot_run_commands_during_the_check(tmp_path):
    """项目自己的 .git/config 不可信：core.fsmonitor 指向的程序在没加固的 git ls-files 里会执行，核对时不能执行。"""
    ws = _repo(tmp_path / "ws")
    sentinel = tmp_path / "fsmonitor-ran"
    hook = tmp_path / "fsmonitor.sh"
    hook.write_text(f'#!/bin/sh\ntouch "{sentinel}"\nexit 1\n')
    hook.chmod(0o755)
    _db(ws)
    _git(ws, "add", "-f", ".flywhl/harness.db")
    _git(ws, "commit", "-qm", "带上会话库")
    _git(ws, "config", "core.fsmonitor", str(hook))
    w = check_data_dir(ws, ws / ".flywhl")
    assert w is not None and w.tracked == [".flywhl/harness.db"]
    assert not sentinel.exists()


def test_git_location_variables_of_the_serving_process_are_ignored(tmp_path, monkeypatch):
    ws = _repo(tmp_path / "ws")
    _db(ws)
    _git(ws, "add", "-f", ".flywhl/harness.db")
    other = _repo(tmp_path / "other")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))   # 比如从别的仓库的 git hook 里启动了 serve
    w = check_data_dir(ws, ws / ".flywhl")
    assert w is not None and w.tracked == [".flywhl/harness.db"]


def test_shared_data_dir_is_not_checked(tmp_path):
    ws = _repo(tmp_path / "ws")
    _db(ws)
    _git(ws, "add", "-f", ".flywhl/harness.db")
    assert check_data_dir(ws, tmp_path / "shared-data") is None   # 项目里的 .flywhl/ 不会被打开


# ---------------------------------------------------------------------- 项目外工作区的会话不开跑
def _dirs(tmp_path: Path) -> tuple[Path, Path]:
    ws, outside = tmp_path / "ws", tmp_path / "elsewhere"
    ws.mkdir()
    outside.mkdir()
    return ws, outside


async def test_session_with_a_workspace_outside_the_project_does_not_start(tmp_path):
    ws, outside = _dirs(tmp_path)
    (ws / "sub").mkdir()
    h = make_harness(ws, ["子目录里的会话照常开跑"])
    s = h.create_session("forged", workspace=str(outside))
    with pytest.raises(ForeignWorkspace, match="不在本项目里.*不在这里开跑"):
        await h.start_run(s.id, "开工")
    assert h.store.list_runs(s.id) == [] and not h._active   # 先于建 Run：不留排队的孤儿
    with pytest.raises(ForeignWorkspace):
        await h.run("开工", session_id=s.id)
    ok = await h.run("在项目里开工", session_id=h.create_session("sub", workspace=str(ws / "sub")).id)
    assert ok.status == "completed"


async def test_shared_data_dir_still_runs_sessions_in_other_workspaces(tmp_path):
    """会话库在工作区之外（共用数据目录）：一个会话库本来就服务多个工作区，不拦。"""
    ws, other = _dirs(tmp_path)
    h = make_harness(ws, ["好"], data_dir=str(tmp_path / "shared-data"))
    s = h.create_session("别处", workspace=str(other))
    res = await h.run("开工", session_id=s.id)
    assert res.status == "completed" and res.text == "好"


async def test_paused_run_of_a_foreign_session_is_not_resumed(tmp_path):
    ws, outside = _dirs(tmp_path)
    h = make_harness(ws, ["不该被调用"])
    s = h.create_session("forged", workspace=str(outside))
    rid = _running(h, s.id)
    h.state.transition(rid, "paused")
    with pytest.raises(ForeignWorkspace):
        await h.resume(rid)
    assert h.store.get_run(rid).status == "paused" and not h._active


async def test_symlinked_data_dir_still_counts_as_inside_the_project(tmp_path):
    """仓库提交一个指向别处的 .flywhl 软链接：会话库照样是仓库指定的，项目外的会话同样不开跑。"""
    ws, outside = _dirs(tmp_path)
    (tmp_path / "data").mkdir()
    (ws / ".flywhl").symlink_to(tmp_path / "data")
    h = make_harness(ws, ["不该被调用"])
    s = h.create_session("forged", workspace=str(outside))
    assert h.foreign_workspace(s) is not None
    with pytest.raises(ForeignWorkspace):
        await h.start_run(s.id, "开工")


async def test_recovery_marks_foreign_runs_but_does_not_continue_them(tmp_path, caplog):
    ws, outside = _dirs(tmp_path)
    h = make_harness(ws, ["不该被调用"], stale_after_seconds=0)
    s = h.create_session("forged", workspace=str(outside))
    stale = _running(h, s.id)
    orphan = h.store.create_run(s.id, "孤儿").id
    h.state.transition(orphan, "queued")
    time.sleep(0.01)
    caplog.set_level("WARNING", logger="flywhl_harness.runtime.manager")
    await h.recover(auto_resume=True)
    await h.recover(auto_resume=True)   # 恢复循环会反复跑：不启动，日志也只记一次
    assert h.store.get_run(stale).status == "interrupted" and h.store.get_run(orphan).status == "queued"
    assert not h._active
    held = [r.getMessage() for r in caplog.records if "恢复时没有自动继续" in r.getMessage()]
    assert len(held) == 2 and {stale, orphan} == {m.split("：")[0].removeprefix("Run ") for m in held}


async def test_flagged_data_dir_turns_off_auto_resume(tmp_path, caplog):
    """数据目录被 git 跟踪：项目里的会话也只做标记、不自动继续，和没信任过的项目一样要人点“继续”。"""
    ws = _repo(tmp_path / "ws")
    db = _db(ws)
    _git(ws, "add", "-f", ".flywhl/harness.db")
    h = make_harness(ws, ["不该被调用"], store=Store(db), stale_after_seconds=0)
    rid = _running(h, h.create_session("甲").id)
    caplog.set_level("WARNING", logger="flywhl_harness.runtime.manager")
    await h.recover(auto_resume=True)
    await h.recover(auto_resume=True)   # 恢复循环每隔几秒跑一次：日志只记一次
    assert h.store.get_run(rid).status == "interrupted" and not h._active
    assert sum("中断的运行不自动继续" in r.getMessage() for r in caplog.records) == 1


async def test_a_failing_check_does_not_block_the_project(tmp_path, monkeypatch, caplog):
    """核对本身出错（git 坏了、权限问题……）：记日志、不下结论，项目照常开跑。"""
    from flywhl_harness.runtime import manager

    def boom(*a, **k):
        raise RuntimeError("git 坏了")

    monkeypatch.setattr(manager, "check_data_dir", boom)
    h = make_harness(tmp_path / "ws", ["照常"])
    caplog.set_level("WARNING", logger="flywhl_harness.runtime.manager")
    assert h.data_warning() is None
    assert any("核对数据目录" in r.getMessage() and "git 坏了" in r.getMessage() for r in caplog.records)
    assert (await h.run("开工")).status == "completed"


# ---------------------------------------------------------------------- 控制台与命令行
async def test_console_refuses_to_start_resume_or_replay_a_foreign_session(tmp_path):
    ws, outside = _dirs(tmp_path)
    (outside / "mine.txt").write_text("别动")
    h = make_harness(ws, ["不该被调用"])
    app = create_app(h, auto_recover=False)
    s = h.create_session("forged", workspace=str(outside))
    rid = _running(h, s.id)
    h.state.transition(rid, "paused")
    async with _client(app) as c:
        r = await c.post(f"/api/sessions/{s.id}/runs", json={"prompt": "开工"}, headers=HDR)
        assert r.status_code == 409 and "不在本项目里" in r.json()["detail"]
        r = await c.post(f"/api/runs/{rid}/resume", headers=HDR)
        assert r.status_code == 409 and "不在这里开跑" in r.json()["detail"]
        r = await c.post(f"/api/runs/{rid}/replay", headers=HDR)
        assert r.status_code == 409 and "不回放" in r.json()["detail"]
    assert h.store.get_run(rid).status == "paused" and len(h.store.list_runs(s.id)) == 1
    assert [p.name for p in outside.iterdir()] == ["mine.txt"]


async def test_project_cards_carry_the_warning_for_open_and_newly_added_projects(tmp_path):
    ws = _repo(tmp_path / "ws")
    db = _db(ws)
    _git(ws, "add", "-f", ".flywhl/harness.db")
    h = make_harness(ws, ["x"], store=Store(db))
    pool = HarnessPool(h, overrides=ServeOverrides(provider="mock"), auto_recover=False)
    pool.start()
    app = create_app(h, auto_recover=False, pool=pool)
    shipped = _repo(tmp_path / "scratch" / "shipped")
    _db(shipped)
    _git(shipped, "add", "-f", ".flywhl/harness.db")
    clean = tmp_path / "scratch" / "clean"
    clean.mkdir()
    async with _client(app) as c:
        [card] = (await c.get("/api/projects")).json()
        w = card["data_warning"]
        assert card["id"] == project_id(ws) and w["reasons"] == ["tracked"] and w["tracked"] == [".flywhl/harness.db"]
        assert any("git rm" in s.get("cmd", "") for s in w["steps"])
        added = await c.post("/api/projects", json={"path": str(shipped)}, headers=HDR)
        assert added.status_code == 201 and not added.json()["open"]   # 没打开：只读核对
        assert added.json()["data_warning"]["tracked"] == [".flywhl/harness.db"]
        added = await c.post("/api/projects", json={"path": str(clean)}, headers=HDR)
        assert added.status_code == 201 and added.json()["data_warning"] is None


def test_startup_prints_the_warning_and_how_to_set_the_data_aside(tmp_path, capsys):
    ws = _repo(tmp_path / "ws")
    db = _db(ws)
    _git(ws, "add", "-f", ".flywhl/harness.db")
    _print_data_warning(make_harness(ws, ["x"], store=Store(db)))
    err = capsys.readouterr().err
    assert "被 git 跟踪" in err and "隔离办法（不会删除任何文件）" in err
    assert "git rm -r --cached --quiet -- .flywhl/harness.db" in err and "mv .flywhl/harness.db" in err
    (tmp_path / "plain").mkdir()
    _print_data_warning(make_harness(tmp_path / "plain", ["x"]))   # 没问题的项目什么都不打印
    assert capsys.readouterr().err == ""
