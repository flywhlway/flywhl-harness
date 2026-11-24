"""多项目底座：按项目根加载配置、项目注册表、按项目建 Harness 的池。

这些用例不执行任何命令：hook 只看配置里有没有，不触发；Harness 用脚本化模型和内存库。"""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest

from flywhl_harness.config import HarnessConfig, UntrustedConfigWarning, record_trust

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
