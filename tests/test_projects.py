"""多项目底座：按项目根加载配置、项目注册表、按项目建 Harness 的池。

这些用例不执行任何命令：hook 只看配置里有没有，不触发；Harness 用脚本化模型，会话库在用例自己的临时目录里。"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import warnings
from pathlib import Path

import pytest

from flywhl_harness import Harness, ScriptedProvider
from flywhl_harness.config import (HarnessConfig, UntrustedConfigWarning, flywhl_home, record_trust,
                                   record_workspace_trust)
from flywhl_harness.runtime.projects import (HarnessPool, PoolFull, ProjectBusy, ProjectError, ProjectExists,
                                             ProjectRegistry, ServeOverrides, check_project_root, list_dirs,
                                             project_id)

from .conftest import make_harness

HOOK = '[[hooks]]\nevent = "stop"\ncommand = "python3 check.py"\n'


def _proj(root: Path, toml: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "flywhl.toml").write_text(toml, encoding="utf-8")
    return root


# ---------------------------------------------------------------------- HarnessConfig.load(project_root=)
def test_project_root_reads_config_under_that_root_not_the_cwd(tmp_path, monkeypatch):
    proj = _proj(tmp_path / "proj", "max_tokens = 1234\n")
    _proj(tmp_path / "cwd", "max_tokens = 999\n")
    monkeypatch.chdir(tmp_path / "cwd")
    cfg = HarnessConfig.load(project_root=proj)
    assert cfg.max_tokens == 1234
    assert Path(cfg.workspace) == proj.resolve()
    assert cfg.data_path() == proj.resolve() / ".flywhl"


def test_project_root_also_finds_dot_flywhl_config(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    (proj / ".flywhl").mkdir(parents=True)
    (proj / ".flywhl" / "config.toml").write_text("max_tokens = 4321\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert HarnessConfig.load(project_root=proj).max_tokens == 4321


def test_project_root_config_is_filtered_like_the_cwd_one(tmp_path, monkeypatch):
    """未信任的项目配置：hook 被丢掉并发出警告，与从启动目录找到的项目配置一样；绝不当作显式 path 加载。"""
    proj = _proj(tmp_path / "proj", "max_tokens = 1234\n" + HOOK)
    monkeypatch.chdir(tmp_path)
    with pytest.warns(UntrustedConfigWarning, match="hooks"):
        cfg = HarnessConfig.load(project_root=proj)
    assert cfg.hooks == [] and cfg.max_tokens == 1234
    # 对照：同一份文件用 path= 显式加载就算可信，hook 生效——project_root 不能走这条路
    assert len(HarnessConfig.load(proj / "flywhl.toml").hooks) == 1


def test_project_root_honours_recorded_trust_and_the_trust_callback(tmp_path, monkeypatch):
    proj = _proj(tmp_path / "proj", HOOK)
    monkeypatch.chdir(tmp_path)
    asked = []
    assert HarnessConfig.load(project_root=proj, trust=lambda req: asked.append(req) or False).hooks == []
    assert asked and asked[0].path == (proj / "flywhl.toml").resolve()
    record_trust(asked[0])
    with warnings.catch_warnings():
        warnings.simplefilter("error", UntrustedConfigWarning)
        assert len(HarnessConfig.load(project_root=proj).hooks) == 1
    # 内容变了，信任失效
    (proj / "flywhl.toml").write_text("max_tokens = 1\n" + HOOK, encoding="utf-8")
    with pytest.warns(UntrustedConfigWarning):
        assert HarnessConfig.load(project_root=proj).hooks == []


def test_project_root_cannot_trust_itself_or_reach_out_of_the_root(tmp_path, monkeypatch):
    """项目配置里写 trust_workspace、workspace 都不能把项目带离根目录或给自己放权。"""
    proj = _proj(tmp_path / "proj", 'trust_workspace = true\nworkspace = "/"\ndata_dir = "/tmp/elsewhere"\n')
    monkeypatch.chdir(tmp_path)
    with pytest.warns(UntrustedConfigWarning):
        cfg = HarnessConfig.load(project_root=proj)
    assert cfg.trust_workspace is False
    assert Path(cfg.workspace) == proj.resolve() and cfg.data_dir == ".flywhl"


def test_project_root_wins_over_the_workspace_env(tmp_path, monkeypatch):
    proj = _proj(tmp_path / "proj", "")
    monkeypatch.setenv("FLYWHL_WORKSPACE", str(tmp_path))
    assert Path(HarnessConfig.load(project_root=proj).workspace) == proj.resolve()
    # 显式 workspace 仍然最优先
    assert HarnessConfig.load(project_root=proj, workspace=str(tmp_path)).workspace == str(tmp_path)


def test_default_load_is_unchanged_without_project_root(tmp_path, monkeypatch):
    _proj(tmp_path, "max_tokens = 777\n")
    monkeypatch.chdir(tmp_path)
    cfg = HarnessConfig.load()
    assert cfg.max_tokens == 777 and cfg.workspace == "."


def test_path_and_project_root_are_exclusive(tmp_path):
    proj = _proj(tmp_path / "proj", "")
    with pytest.raises(ValueError, match="project_root"):
        HarnessConfig.load(proj / "flywhl.toml", project_root=proj)


# ---------------------------------------------------------------------- 注册表


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def test_registry_round_trip_with_private_atomic_file(tmp_path):
    reg = ProjectRegistry()
    a = reg.add(_proj(tmp_path / "a", ""), name="  项目\nA  ")
    assert a.name == "项目 A" and a.id == project_id(tmp_path / "a") and a.root == str((tmp_path / "a").resolve())
    assert reg.path == flywhl_home() / "projects.json" and _mode(reg.path) == 0o600
    assert [p.name for p in os.scandir(reg.path.parent)] == ["projects.json"]   # 没有残留的临时文件
    b = reg.add(_proj(tmp_path / "b", ""))
    assert b.name == "b"
    reg.update(a.id, pinned=True)
    reg.touch(b.id)
    assert [p.id for p in reg.list()] == [a.id, b.id]   # 置顶在前
    with pytest.raises(ProjectExists):
        reg.add(tmp_path / "a")
    with pytest.raises(ProjectError, match="名字"):
        reg.update(a.id, name=" \n")
    assert reg.remove(b.id) and not reg.remove(b.id)
    assert [p.id for p in ProjectRegistry().list()] == [a.id]
    assert (tmp_path / "a" / "flywhl.toml").exists()   # 移除不碰文件


def test_registry_rereads_before_each_write(tmp_path):
    """两个实例（相当于两个进程）各加一个：后写的不会冲掉先写的。"""
    r1, r2 = ProjectRegistry(), ProjectRegistry()
    r1.add(_proj(tmp_path / "a", ""))
    r2.add(_proj(tmp_path / "b", ""))
    assert {p.name for p in r1.list()} == {"a", "b"}


def test_registry_keeps_a_corrupt_file_aside(tmp_path):
    reg = ProjectRegistry()
    reg.path.parent.mkdir(parents=True)
    reg.path.write_text("{坏掉了", encoding="utf-8")
    assert reg.list() == []
    reg.add(_proj(tmp_path / "a", ""))
    kept = [p for p in reg.path.parent.iterdir() if ".corrupt-" in p.name]
    assert len(kept) == 1 and kept[0].read_text(encoding="utf-8") == "{坏掉了"
    assert [p.name for p in reg.list()] == ["a"]


def test_registry_derives_ids_from_paths_not_from_the_file(tmp_path):
    reg = ProjectRegistry()
    reg.path.parent.mkdir(parents=True)
    root = _proj(tmp_path / "a", "")
    reg.path.write_text(json.dumps({"version": 1, "projects": [{"id": "p_forged", "name": "a", "root": str(root)}]}),
                        encoding="utf-8")
    assert [p.id for p in reg.list()] == [project_id(root)]


def test_same_directory_through_a_symlink_is_the_same_project(tmp_path):
    root = _proj(tmp_path / "real", "")
    (tmp_path / "link").symlink_to(root)
    assert project_id(tmp_path / "link") == project_id(root)
    ProjectRegistry().add(root)
    with pytest.raises(ProjectExists):
        ProjectRegistry().add(tmp_path / "link")


@pytest.mark.parametrize("where", ["/", "home", "home-parent", "flywhl", "flywhl-sub", "/usr", "/etc", "/private",
                                   "/var", "/System", "missing", "relative", ""])
def test_rejects_dangerous_or_bogus_roots(tmp_path, where):
    home = Path.home()
    (flywhl_home() / "sub").mkdir(parents=True)
    path = {"home": str(home), "home-parent": str(home.parent), "flywhl": str(flywhl_home()),
            "flywhl-sub": str(flywhl_home() / "sub"), "missing": str(tmp_path / "nope"), "relative": "proj"}.get(where, where)
    if where.startswith("/") and not Path(where).exists():
        pytest.skip(f"{where} 在本机不存在")
    with pytest.raises(ProjectError):
        check_project_root(path)
    with pytest.raises(ProjectError):
        ProjectRegistry().add(path)
    assert not ProjectRegistry().path.exists()


def test_tilde_paths_and_subdirectories_of_system_roots_are_fine(tmp_path):
    (Path.home() / "code" / "x").mkdir(parents=True)
    assert check_project_root("~/code/x") == (Path.home() / "code" / "x").resolve()
    assert str(check_project_root(tmp_path / "home" / "code")).startswith(os.path.realpath(tmp_path))


def test_default_project_in_home_stays_in_memory_only(tmp_path):
    reg = ProjectRegistry()
    assert reg.ensure(Path.home()) is None and not reg.path.exists()
    p = reg.ensure(_proj(tmp_path / "a", ""))
    assert p is not None and reg.ensure(tmp_path / "a").id == p.id and len(reg.list()) == 1


def test_list_dirs_stays_in_home_and_hides_credentials(tmp_path):
    home = Path.home()
    for d in ("code", "Docs", ".ssh", ".aws", ".config/gh", ".config/nvim", ".hidden"):
        (home / d).mkdir(parents=True)
    (home / "file.txt").write_text("", encoding="utf-8")
    (home / "out").symlink_to(tmp_path)          # 指到家目录之外
    assert list_dirs("~")["dirs"] == ["code", "Docs"]
    shown = list_dirs("~", hidden=True)["dirs"]
    assert ".config" in shown and ".hidden" in shown and ".ssh" not in shown and ".aws" not in shown
    assert list_dirs("~/.config", hidden=True)["dirs"] == ["nvim"]
    assert list_dirs(None)["parent"] is None
    for bad in ("/", str(tmp_path), "~/out", "~/.ssh", "~/../", str(flywhl_home())):
        with pytest.raises(ProjectError):
            list_dirs(bad, hidden=True)


# ---------------------------------------------------------------------- 命令行覆盖项
def test_serve_overrides_match_the_cli_rules():
    cfg = ServeOverrides(mode="plan", sandbox="auto", net_allow=("pypi.org",)).apply(HarnessConfig())
    assert cfg.permissions.mode == "plan" and cfg.permissions.sandbox_network == "allowlist"
    assert cfg.permissions.network_allow == ["pypi.org"]
    cfg = ServeOverrides(approve=("bash(npm test*)",)).apply(HarnessConfig())
    assert cfg.permissions.on_ask == "deny" and cfg.permissions.auto_approve == ["bash(npm test*)"]
    with pytest.raises(ValueError, match="--yes"):
        ServeOverrides(yes=True, approve=("bash(x)",)).apply(HarnessConfig())
    with pytest.raises(ValueError, match="无法解析"):
        ServeOverrides(approve=("deny:bash(x)",)).apply(HarnessConfig())
    assert ServeOverrides().apply(HarnessConfig()).permissions == HarnessConfig().permissions


# ---------------------------------------------------------------------- Harness 池
def _factory(cfg: HarnessConfig) -> Harness:
    return Harness(cfg, provider=ScriptedProvider([]), model="scripted")


def _pool(tmp_path: Path, **kw) -> HarnessPool:
    default = make_harness(_proj(tmp_path / "ws", ""), [])
    kw.setdefault("factory", _factory)
    kw.setdefault("overrides", ServeOverrides())
    pool = HarnessPool(default, **kw)
    pool.start()
    return pool


async def test_pool_opens_projects_on_demand_with_their_own_data_dir(tmp_path):
    pool = _pool(tmp_path, overrides=ServeOverrides(mode="plan"))
    assert [p.id for p in pool.projects()] == [pool.default_id]
    other = pool.registry.add(_proj(tmp_path / "other", ""))
    assert pool.opened(other.id) is None and not pool.describe(other)["open"]
    h = await pool.get(other.id)
    assert await pool.get(other.id) is h
    assert h.workspace_root == (tmp_path / "other").resolve()
    assert Path(h.data_dir) == (tmp_path / "other").resolve() / ".flywhl" and (Path(h.data_dir) / "harness.db").exists()
    assert h.config.permissions.mode == "plan"        # 命令行覆盖项对每个项目都生效
    assert pool._open[other.id].loop_task is not None
    assert await pool.get(pool.default_id) is pool.default
    with pytest.raises(KeyError):
        await pool.get("p_unknown")
    await pool.aclose()
    assert pool.opened(other.id) is None


async def test_pool_opens_the_same_project_once_under_concurrency(tmp_path):
    pool = _pool(tmp_path)
    p = pool.registry.add(_proj(tmp_path / "other", ""))
    a, b = await asyncio.gather(pool.get(p.id), pool.get(p.id))
    assert a is b and len(pool._open) == 1
    await pool.aclose()


async def test_pool_refuses_a_shared_data_dir(tmp_path, monkeypatch):
    """FLYWHL_DATA_DIR（或用户配置里绝对路径的 data_dir）让所有项目共用一个会话库：第二个打不开。"""
    shared = tmp_path / "shared-data"
    pool = _pool(tmp_path)
    monkeypatch.setenv("FLYWHL_DATA_DIR", str(shared))
    a = pool.registry.add(_proj(tmp_path / "a", ""))
    b = pool.registry.add(_proj(tmp_path / "b", ""))
    await pool.get(a.id)
    with pytest.raises(ProjectError, match="数据目录"):
        await pool.get(b.id)
    assert pool.opened(b.id) is None
    await pool.aclose()


async def test_pool_refuses_the_default_projects_data_dir(tmp_path, monkeypatch):
    pool = _pool(tmp_path)
    monkeypatch.setenv("FLYWHL_DATA_DIR", str(pool.default.data_dir))
    p = pool.registry.add(_proj(tmp_path / "a", ""))
    with pytest.raises(ProjectError, match="ws"):
        await pool.get(p.id)


async def test_pool_evicts_the_least_recently_used_idle_project(tmp_path):
    pool = _pool(tmp_path, max_open=3)   # 默认项目 + 2 个
    ids = [pool.registry.add(_proj(tmp_path / n, "")).id for n in ("a", "b", "c")]
    ha = await pool.get(ids[0])
    await pool.get(ids[1])
    await pool.get(ids[0])               # a 最近用过
    await pool.get(ids[2])
    assert set(pool._open) == {ids[0], ids[2]}
    pool.busy = lambda h: True           # 都在运行：没有能关的
    with pytest.raises(PoolFull):
        await pool.get(ids[1])
    pool.busy = lambda h: h is ha        # 只有 a 在运行：关 c
    await pool.get(ids[1])
    assert set(pool._open) == {ids[0], ids[1]}
    await pool.aclose()


async def test_untrusted_project_config_hooks_do_not_take_effect(tmp_path):
    proj = _proj(tmp_path / "other", HOOK)
    pool = _pool(tmp_path)
    p = pool.registry.add(proj)
    h = await pool.get(p.id)
    assert h.config.hooks == [] and not [hk for hk in h.hooks._hooks if hk.source == "project"]
    info = pool.describe(p)
    assert info["warnings"] and "check.py" in info["warnings"][0]
    assert info["config_trust"]["path"] == str((proj / "flywhl.toml").resolve())
    # 用户确认之后：记下这份内容并重建，hook 才登记进来（这里不触发它）
    _, req = pool.load_config(proj.resolve())
    assert req.digest == info["config_trust"]["digest"]
    record_trust(req)
    h2 = await pool.reload(p.id)
    assert h2 is not h and len(h2.config.hooks) == 1 and pool.describe(p)["warnings"] == []
    await pool.aclose()


async def test_pool_remove_and_reload_respect_running_work(tmp_path):
    pool = _pool(tmp_path)
    p = pool.registry.add(_proj(tmp_path / "a", ""))
    with pytest.raises(ProjectError, match="默认项目"):
        await pool.remove(pool.default_id)
    await pool.get(p.id)
    pool.busy = lambda h: True
    with pytest.raises(ProjectBusy):
        await pool.remove(p.id)
    with pytest.raises(ProjectBusy):
        await pool.reload(p.id)
    pool.busy = lambda h: False
    assert await pool.remove(p.id) and pool.opened(p.id) is None and pool.registry.get(p.id) is None
    assert (tmp_path / "a" / ".flywhl" / "harness.db").exists()


async def test_workspace_trust_decides_the_taint_of_new_sessions(tmp_path):
    proj = _proj(tmp_path / "other", "")
    (proj / "AGENTS.md").write_text("用中文回答\n", encoding="utf-8")
    pool = _pool(tmp_path)
    p = pool.registry.add(proj)
    h = await pool.get(p.id)
    assert not pool.describe(p)["trusted"]
    assert h.create_session("before").meta.get("tainted") is True
    record_workspace_trust(proj)
    assert pool.describe(p)["trusted"]
    assert "tainted" not in h.create_session("after").meta
    await pool.aclose()


async def test_pool_without_overrides_serves_only_the_default_project(tmp_path):
    """没拿到命令行覆盖项的池不打开别的项目：否则 --mode plan、--network deny 只管得住默认项目。"""
    pool = _pool(tmp_path, overrides=None)
    p = pool.registry.add(_proj(tmp_path / "a", ""))
    assert await pool.get(pool.default_id) is pool.default
    with pytest.raises(ProjectError, match="命令行覆盖项"):
        await pool.get(p.id)


class _SpyHarness(Harness):
    resumes: list[bool] = []

    async def recover(self, auto_resume: bool = True) -> list[str]:
        type(self).resumes.append(auto_resume)
        return []


async def test_untrusted_projects_do_not_auto_resume_runs_from_their_own_db(tmp_path):
    """会话库就在项目目录里，克隆来的仓库可以自带一份：没信任过的项目只标记中断，不自动继续。"""
    _SpyHarness.resumes = []
    pool = _pool(tmp_path, factory=lambda cfg: _SpyHarness(cfg, provider=ScriptedProvider([]), model="scripted"))
    a = pool.registry.add(_proj(tmp_path / "a", ""))
    b = pool.registry.add(_proj(tmp_path / "b", ""))
    record_workspace_trust(tmp_path / "b")
    ha = await pool.get(a.id)
    await pool.get(b.id)
    assert _SpyHarness.resumes == [False, True]
    assert not pool.may_resume(ha)
    record_workspace_trust(tmp_path / "a")     # 信任之后，下一轮恢复循环就会自动继续
    assert pool.may_resume(ha)
    await pool.aclose()


async def test_nested_project_data_dirs_are_read_only_for_the_outer_project(tmp_path):
    outer = _proj(tmp_path / "outer", "")
    inner = _proj(outer / "libs" / "inner", "")
    pool = _pool(tmp_path)
    po = pool.add(outer)
    h = await pool.get(po.id)
    inner_data = str(inner.resolve() / ".flywhl")
    assert inner_data not in h.confinement.protected
    pool.add(inner)                      # 登记即生效，不用等内层项目打开
    boxes = [h.confinement, h.tools.get("bash").confinement, h.tools.get("write").confinement]
    assert all(inner_data in b.protected for b in boxes)
    assert str(Path(h.data_dir).resolve()) not in h.confinement.protected[1:]   # 自己的数据目录本来就在，不重复加
    hi = await pool.get(pool.registry.get(project_id(inner)).id)
    assert str(Path(h.data_dir).resolve()) not in hi.confinement.protected   # 外层的数据目录不在内层的工作区里
    await pool.aclose()


async def test_nested_project_with_a_custom_data_dir_is_protected_before_it_opens(tmp_path):
    outer = _proj(tmp_path / "outer", "")
    inner = _proj(outer / "inner", 'data_dir = "state"\n')
    pool = _pool(tmp_path)
    h = await pool.get(pool.add(outer).id)
    _, req = pool.load_config(inner.resolve())
    record_trust(req)                    # data_dir 要信任才生效
    pool.add(inner)
    assert {str(inner.resolve() / ".flywhl"), str(inner.resolve() / "state")} <= set(h.confinement.protected)
    await pool.aclose()
