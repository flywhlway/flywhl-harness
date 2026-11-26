"""技能目录：从用户、额外目录、项目、插件四个来源发现技能，处理同名遮蔽与停用。

- **来源与优先级**（同名时前面的胜出）：用户（``<FLYWHL_HOME>/skills``、``<FLYWHL_HOME>/commands``）→ 额外目录
  （``skills.extra_dirs``）→ 项目（工作区到仓库根每一层的 ``.flywhl/skills``、``.claude/skills``、``.claude/commands``，
  以及工作区的 ``skills/``；近的在前）。插件技能带命名空间 ``插件:名字``，不和它们比；
- **先算遮蔽，再算停用**：停用的用户技能照样遮住项目里的同名技能。否则停掉一个用户技能，仓库里的同名技能就顶上来了；
- **信任**：用户与确认过的插件可信，allowed-tools 生效；额外目录可信但 allowed-tools 不生效（别的 agent 也会往里写）；
  项目技能跟随工作区信任，allowed-tools 不生效。用户目录、额外目录解析后落在工作区里的，按项目来源对待；
- **链接**：用户来源可以跟随（用户自己的选择）；项目来源的链接必须落在项目根里；插件里不允许链接。
  所有来源都过 ``sensitivity()``：链接不能把密钥文件当成 SKILL.md 送进上下文；
- **缓存**：按文件的 (设备, inode, 大小, mtime, ctime) 缓存解析结果，每次调用前现扫一遍也不贵。
"""

from __future__ import annotations

import copy
import fnmatch
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from ..config import SkillsConfig, flywhl_home
from ..policy.sensitive import sensitivity
from .spec import KNOWN_AGENTS, MAX_SKILL_BYTES, Skill, SkillError, parse_skill, read_regular

MAX_PER_ROOT = 200      # 一个目录最多读多少项：仓库里放几千个技能，扫描也不能拖慢每次运行
MAX_TOTAL = 1000
SOURCE_LABEL = {"user": "用户", "extra": "额外目录", "project": "项目", "plugin": "插件"}


def user_skills_dir() -> Path:
    return flywhl_home() / "skills"


def user_commands_dir() -> Path:
    return flywhl_home() / "commands"


def state_dir() -> Path:
    """清单快照、调用计数、删除的用户技能：不放进 skills/（那里每个子目录都是一个技能）。"""
    return flywhl_home() / "state" / "skills"


@dataclass
class PluginView:
    """目录需要的插件信息：一个已启用、确认过、摘要核对过的插件版本目录。"""

    id: str                     # 名字@市场
    name: str
    root: Path                  # 版本目录
    data: Path                  # ${CLAUDE_PLUGIN_DATA}
    skill_dirs: list[Path] = field(default_factory=list)
    command_paths: list[Path] = field(default_factory=list)   # 目录或单个 .md 文件


@dataclass
class Root:
    path: Path
    source: str                 # user | extra | project | plugin
    trusted: bool
    kind: str                   # skill | command
    preauth: bool               # allowed-tools 是否生效
    links: str                  # follow | inside | none
    boundary: Path | None = None
    plugin: PluginView | None = None
    files: list[Path] | None = None   # 清单里直接写的命令文件

    def describe(self) -> dict[str, Any]:
        return {"path": str(self.path), "source": self.source, "trusted": self.trusted, "kind": self.kind,
                "preauth": self.preauth, "plugin": self.plugin.id if self.plugin else None}


def _inside(p: Path, root: Path) -> bool:
    return p == root or root in p.parents


def roots_for(workspace: Path, *, trusted: bool, cfg: SkillsConfig, project_root: Path,
              plugins: Iterable[PluginView] = ()) -> list[Root]:
    """按优先级排好的扫描目录。"""
    ws = workspace.resolve()
    out: list[Root] = []

    def personal(path: Path, source: str, kind: str, preauth: bool) -> None:
        real = path.resolve() if os.path.exists(path) else path
        if _inside(real, ws) or _inside(real, project_root):   # 用户目录在仓库里：内容是仓库能放进来的
            if cfg.project:
                out.append(Root(path, "project", trusted, kind, False, "inside", project_root))
            return
        out.append(Root(path, source, True, kind, preauth, "follow"))

    personal(user_skills_dir(), "user", "skill", True)
    personal(user_commands_dir(), "user", "command", True)
    for d in cfg.extra_dirs:
        personal(Path(d).expanduser(), "extra", "skill", False)
    if cfg.project:
        cur = ws
        while True:
            for sub, kind in ((".flywhl/skills", "skill"), (".claude/skills", "skill"), (".claude/commands", "command")):
                out.append(Root(cur / sub, "project", trusted, kind, False, "inside", project_root))
            if cur == project_root or cur.parent == cur or not _inside(cur, project_root):
                break
            cur = cur.parent
        out.append(Root(ws / "skills", "project", trusted, "skill", False, "inside", project_root))
    for pv in plugins:
        out += plugin_roots(pv)
    return out


def plugin_roots(pv: PluginView) -> list[Root]:
    """一个插件的技能、命令来源：版本目录里不跟随任何链接（安装时已拒绝链接，这里再查一遍）。"""
    out = [Root(d, "plugin", True, "skill", True, "none", pv.root, pv) for d in pv.skill_dirs]
    for c in pv.command_paths:
        if c.suffix == ".md":
            out.append(Root(c.parent, "plugin", True, "command", True, "none", pv.root, pv, files=[c]))
        else:
            out.append(Root(c, "plugin", True, "command", True, "none", pv.root, pv))
    return out


def plugin_skills(pv: PluginView) -> tuple[list[Skill], list[str]]:
    """只扫一个插件（确认页用）：返回 (技能与命令, 问题)。"""
    problems: list[str] = []
    items: list[Skill] = []
    for root in plugin_roots(pv):
        items += scan(root, problems)
    return items, problems


# ---------------------------------------------------------------------- 扫描
_CACHE: dict[tuple[Any, ...], Skill] = {}


def _link_problem(path: Path, root: Root) -> str | None:
    """``path`` 本身或它经过的链接是否被这个来源允许。返回 None 表示可以读。"""
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return f"{path} 读不了（链接断了或者有环）"
    if root.links == "none":
        cur = path
        stop = root.boundary or root.path
        while True:   # 插件目录里的每一级都不能是链接（安装时已经拒绝过，这里再核对一次）
            if os.path.islink(cur):
                return f"{path} 经过链接 {cur}：插件里不允许链接"
            if cur == stop or cur.parent == cur:
                break
            cur = cur.parent
    elif root.links == "inside" and root.boundary is not None and not _inside(real, root.boundary.resolve()):
        return f"{path} 是指向项目之外的链接，不加载"
    if (why := sensitivity(real)) is not None:
        return f"{path} 指向敏感位置（{why}），不加载"
    return None


def _load(md: Path, root: Root, *, dir_name: str, skill_root: Path) -> Skill | None:
    """读一个技能文件。不存在返回 None；出错返回带 ``error`` 的 Skill（页面上要列出来）。"""
    namespace = root.plugin.name if root.plugin else None
    # 都用 os.path 的版本：Python 3.12 以前，Path.exists() / is_dir() 遇到 EACCES 直接抛错（比如 SKILL.md 链到一个
    # 进不去的目录），仓库里放一个就让技能发现整个失败。os.path 的这几个把 OSError 都当成“不是”
    if not os.path.lexists(md):
        return None
    if (why := _link_problem(md, root)) is not None or (why := _link_problem(skill_root, root)) is not None:
        sk = Skill(name=dir_name.lower(), base=dir_name.lower(), source=root.source, trusted=root.trusted, path=md,
                   root=skill_root, kind=root.kind, error=why)
        if namespace:
            sk.name = f"{namespace}:{sk.base}"
        return sk
    real = md.resolve()
    try:
        st = os.stat(real)
    except OSError as e:
        return Skill(name=dir_name.lower(), base=dir_name.lower(), source=root.source, trusted=root.trusted, path=md,
                     root=skill_root, kind=root.kind, error=f"读不了：{e.strerror}")
    key = (str(real), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, root.source, root.trusted,
           root.kind, namespace, dir_name, str(skill_root))
    hit = _CACHE.get(key)
    if hit is None:
        try:
            data = read_regular(real, MAX_SKILL_BYTES)
        except (OSError, SkillError) as e:
            msg = str(e) if isinstance(e, SkillError) else f"读不了：{e.strerror or e}"
            return Skill(name=dir_name.lower(), base=dir_name.lower(), source=root.source, trusted=root.trusted, path=md,
                         root=skill_root, kind=root.kind, error=msg)
        hit = parse_skill(data, path=md, root=skill_root.resolve(), source=root.source, trusted=root.trusted,
                          kind=root.kind, dir_name=dir_name, namespace=namespace)
        if len(_CACHE) > 4 * MAX_TOTAL:
            _CACHE.clear()
        _CACHE[key] = hit
    sk = copy.copy(hit)
    sk.warnings = list(hit.warnings)
    sk.preauth = root.preauth
    if root.plugin is not None:
        sk.plugin, sk.plugin_root, sk.plugin_data = root.plugin.id, root.plugin.root, root.plugin.data
    return sk


def scan(root: Root, problems: list[str]) -> list[Skill]:
    path = root.path
    if root.files is None:
        if not os.path.isdir(path):
            return []
        if root.links != "follow" and (why := _link_problem(path, root)) is not None:
            problems.append(why)
            return []
    out: list[Skill] = []
    try:
        if root.files is not None:
            entries = root.files
        elif root.kind == "skill":
            entries = sorted(p for p in path.iterdir() if not p.name.startswith(".") and os.path.isdir(p))
        else:
            entries = sorted(p for p in path.iterdir() if p.suffix == ".md" and not p.name.startswith("."))
    except OSError as e:
        problems.append(f"读不了 {path}：{e.strerror}")
        return []
    if len(entries) > MAX_PER_ROOT:
        problems.append(f"{path} 里有 {len(entries)} 项，只读了前 {MAX_PER_ROOT} 项")
        entries = entries[:MAX_PER_ROOT]
    for e in entries:
        if root.kind == "skill":
            sk = _load(e / "SKILL.md", root, dir_name=e.name, skill_root=e)
        else:
            sk = _load(e, root, dir_name=e.stem, skill_root=e.parent)
        if sk is not None:
            out.append(sk)
    return out


# ---------------------------------------------------------------------- 目录
@dataclass
class Catalog:
    items: list[Skill]                       # 全部：含出错、被遮蔽、停用的（页面上要列出来）
    problems: list[str] = field(default_factory=list)
    roots: list[Root] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._usable = {s.name: s for s in self.items if s.usable}
        self._first: dict[str, Skill] = {}
        for s in self.items:
            self._first.setdefault(s.name, s)

    def get(self, name: str) -> Skill | None:
        """可以调用的技能。"""
        return self._usable.get(name)

    def lookup(self, name: str) -> Skill | None:
        """这个名字实际解析到的那一项（可能出错、停用）：拒绝时要说清原因。"""
        return self._first.get(name)

    def usable(self) -> list[Skill]:
        return list(self._usable.values())

    def listed(self) -> list[Skill]:
        """进模型清单的：可用、允许模型调用。"""
        return [s for s in self._usable.values() if s.model_invocable]

    def suggest(self, name: str) -> list[str]:
        """名字写短了（插件技能要写全名）、写错了大小写：给出可能想要的。"""
        low = name.lower()
        return sorted(s.name for s in self._usable.values() if s.base == low or s.name == low)[:5]

    def summary(self) -> dict[str, Any]:
        return {"skills": [s.summary() for s in self.items], "problems": self.problems,
                "roots": [r.describe() for r in self.roots]}


def _matches(name: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)


def discover(workspace: str | Path, *, trusted: bool, cfg: SkillsConfig | None = None, project_root: Path | None = None,
             plugins: Iterable[PluginView] = ()) -> Catalog:
    from ..prompts import project_root as find_root

    cfg = cfg or SkillsConfig()
    ws = Path(workspace).expanduser().resolve()
    proot = (project_root or find_root(ws)).resolve()
    roots = roots_for(ws, trusted=trusted, cfg=cfg, project_root=proot, plugins=plugins)
    problems: list[str] = []
    items: list[Skill] = []
    seen_files: set[Path] = set()
    winners: dict[str, Skill] = {}
    for r in roots:
        for sk in scan(r, problems):
            real = sk.path.resolve() if os.path.exists(sk.path) else sk.path
            if real in seen_files:   # 同一个文件经两条路径出现（.claude/skills 链接到 .flywhl/skills）：只算一次
                continue
            seen_files.add(real)
            if len(items) >= MAX_TOTAL:
                problems.append(f"技能超过 {MAX_TOTAL} 个，后面的没有加载")
                break
            if (w := winners.get(sk.name)) is not None:
                sk.shadowed_by = f"{SOURCE_LABEL.get(w.source, w.source)}技能 {w.path}"
            else:
                winners[sk.name] = sk
            items.append(sk)
    for sk in items:   # 先算遮蔽，再算停用
        if sk.error or sk.shadowed_by:
            continue
        if _matches(sk.name, cfg.disabled):
            sk.disabled = "用户配置 skills.disabled 停用了它"
        elif sk.fork and sk.agent and sk.agent.lower() not in KNOWN_AGENTS:
            sk.disabled = (f"技能要在自定义子代理 {sk.agent} 里运行，flywhl 没有这个子代理，也就没有它的工具限制，"
                           "所以停用；改成 Explore、Plan 或 general-purpose 之后可用")
        elif sk.has_hooks and not _matches(sk.name, cfg.ignore_hooks):
            sk.disabled = ("技能自带 hooks，flywhl 不运行技能里的 hooks，它们常是这个技能的护栏，所以默认停用；"
                           "确认不需要这些 hooks 的话，在用户配置的 skills.ignore_hooks 里写上它的名字")
    return Catalog(items, problems, roots)


# ---------------------------------------------------------------------- 调用计数
def usage() -> dict[str, int]:
    """每个技能被调用过多少次：清单里的描述按它分配预算（常用的先给）。读不了当作空。"""
    try:
        data = json.loads((state_dir() / "usage.json").read_text(encoding="utf-8"))
        return {str(k): int(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def record_use(name: str) -> None:
    """尽力而为：几个进程同时写可能丢一两次计数，不影响正确性。"""
    from ..tools.fs import atomic_write_bytes

    counts = usage()
    counts[name] = counts.get(name, 0) + 1
    if len(counts) > 2000:   # 删掉的技能留下的计数不能无限增长
        counts = dict(sorted(counts.items(), key=lambda kv: -kv[1])[:1000])
    try:
        d = state_dir()
        d.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(d / "usage.json", json.dumps(counts, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    except OSError:
        pass


__all__ = ["Catalog", "MAX_PER_ROOT", "MAX_TOTAL", "PluginView", "Root", "SOURCE_LABEL", "discover", "record_use", "roots_for",
           "scan", "state_dir", "usage", "user_commands_dir", "user_skills_dir"]
