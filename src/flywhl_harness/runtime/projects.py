"""多项目：项目注册表与按项目建 Harness 的池。

- **注册表** ``~/.flywhl/projects.json``：只记“有哪些项目”（路径、名字、时间、置顶），不记任何配置。
  权限 0600，原子替换，每次修改前重新读一遍，别的进程刚写进去的不会被覆盖掉；
- **池**：同一进程里每个项目一个 Harness，按需创建，依次 ``start()``、``recover()``、起 ``recovery_loop``。
  配置按项目根查找，未信任的高危项照常过滤（``HarnessConfig.load(project_root=...)``）；命令行覆盖项
  （``ServeOverrides``）对每个项目都生效。同时打开的项目有上限，超过时按 LRU 关闭，只关没有活动 Run 的；
- **数据目录冲突**：用户配置里 ``data_dir`` 写成绝对路径（或设了 ``FLYWHL_DATA_DIR``）时，各项目会共用同一个会话库，
  两个 Harness 的恢复循环会互相接管对方的 Run。所以打开时发现数据目录与已打开的项目相同，直接拒绝；
- **会话库来自项目目录**：克隆来的仓库可以自带一份 ``.flywhl/harness.db``，里面的“运行中”记录一恢复就会接着执行。
  所以没信任过的项目打开时只把中断的运行标成 interrupted，不自动继续，要人在页面上点“继续”。数据目录被 git 跟踪、
  会话库不是本机建的（``runtime/origin.py``）时，项目卡片上给出说明和隔离办法（``data_warning``），信任过也不自动继续；
- **嵌套项目**：项目可以嵌套，外层项目的 Agent 却不能改写内层项目的会话库。已登记项目的数据目录落在别的项目工作区里时，
  加进外层项目的只读清单（bash 沙箱与文件工具的人工门共用这份清单）。

默认项目（``flywhl serve -w`` 指定的目录）的 Harness 由调用方创建，配置从启动目录查找，与以前一样。
池负责它的恢复循环（``start_default``）；给了 ``default_loader`` 时它也能像别的项目一样重建。

**配置热更新**（``apply`` / ``apply_all``）：用磁盘上现在的配置重建项目的 Harness，不在原对象上逐项替换。

- 空闲的项目马上重建：新的 ``start()`` 成功后再看一次是否空闲，在同一个事件循环片段里替换，再关掉旧的；
- 有运行的项目记成“待应用”，每秒看一次，空闲了再重建。正在跑的运行用的是开跑时的配置；
- 重建失败（MCP 起不来、与项目配置冲突、数据目录变了）保留旧的，记下原因；
- 被替换的 Harness 标记退役（``Harness.retired``），拿着旧引用的请求不能在它上面起运行；
- 生效的配置与密钥都没变时不重建；
- 每 2 秒看一次用户配置和密钥文件，被外部修改时走同样的流程。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import threading
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable

from ..config import HarnessConfig, TrustRequest, flywhl_home, is_workspace_trusted
from ..keystore import secrets_path
from ..policy.permissions import auto_approve_rule
from ..policy.sensitive import sensitivity
from .manager import DATA_CHECK_TTL, Harness
from .origin import DataWarning, check_data_dir

MAX_OPEN = 8          # 同时打开的项目上限（含默认项目）
NAME_MAX = 80
DIRS_LIMIT = 300      # /api/dirs 一次最多列出的目录数
# 这些目录本身不能当项目；它们的子目录可以（macOS 的临时目录就在 /private/var 下）
SYSTEM_ROOTS = ("/System", "/usr", "/bin", "/sbin", "/etc", "/private", "/var", "/opt/homebrew",
                "/Library", "/Applications", "/Users", "/home", "/tmp", "/opt", "/dev", "/Volumes", "/root",
                "/usr/local", "/private/tmp", "/private/var", "/private/etc")


class ProjectError(ValueError):
    """添加或打开项目失败（校验不过、目录没了、数据目录冲突）。消息直接给人看。"""


class ProjectExists(ProjectError):
    """同一个目录已经在清单里。"""

    def __init__(self, project: "Project"):
        super().__init__(f"项目已在清单里：{project.name}（{project.root}）")
        self.project = project


class ProjectBusy(RuntimeError):
    """项目里有活动 Run：不能移除，也不能重建。"""


class PoolFull(RuntimeError):
    """已打开的项目到了上限，而且都在运行，没有可以关闭的。"""


def project_id(root: str | Path) -> str:
    """同一目录永远同一个 id：取真实路径的哈希。软链接换个名字还是同一个项目。"""
    real = os.path.realpath(os.path.expanduser(str(root)))
    return "p_" + hashlib.sha256(real.encode()).hexdigest()[:8]


def _system_roots() -> set[str]:
    return {*SYSTEM_ROOTS, *(os.path.realpath(r) for r in SYSTEM_ROOTS)}


def check_project_root(path: str | Path) -> Path:
    """校验能不能当项目，返回真实路径。拒绝 ``/``、家目录本身及其上级、flywhl 自己的数据目录及其子目录、系统目录的根。

    家目录当项目，Agent 的工作区就是整个家目录（凭证、云盘、别的项目都在里面）；``~/.flywhl`` 里是信任记录和访问令牌，
    项目能读写它们就等于能给自己放权。"""
    raw = str(path or "").strip()
    if not raw:
        raise ProjectError("路径不能为空")
    p = Path(raw).expanduser()
    if not p.is_absolute():
        raise ProjectError("请填写绝对路径（可以用 ~ 开头）")
    real = p.resolve()
    if not real.is_dir():
        raise ProjectError(f"目录不存在：{real}")
    home = Path.home().resolve()
    fhome = flywhl_home().resolve()
    if real == Path(real.anchor):
        raise ProjectError("不能把根目录当作项目")
    if real == home or real in home.parents:
        raise ProjectError("不能把家目录（或它的上级目录）当作项目：Agent 的工作区会包含你所有的文件和凭证，请选具体的项目目录")
    if real == fhome or fhome in real.parents or real in fhome.parents:
        raise ProjectError(f"{fhome} 是 flywhl 自己的数据目录（信任记录、访问令牌），不能当作项目或放进项目里")
    if str(real) in _system_roots():
        raise ProjectError(f"{real} 是系统目录，不能当作项目")
    return real


def clean_name(name: str | None) -> str:
    """折叠换行与连续空白：名字只占一行。"""
    return " ".join(str(name or "").split())[:NAME_MAX]


# ====================================================================== 注册表
@dataclass
class Project:
    id: str
    name: str
    root: str
    added_at: float
    last_opened_at: float
    pinned: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ProjectRegistry:
    """``projects.json`` 的读写。单进程内用锁串行；跨进程靠“写前重读 + 原子替换”，最坏丢掉同一时刻的另一次修改。"""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else flywhl_home() / "projects.json"
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- 读写
    def _read(self) -> tuple[list[Project], bool]:
        """返回 (项目列表, 文件是否完好)。缺失算完好；损坏时按空清单处理，写入前先把坏文件挪开，不直接覆盖。"""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return [], True
        except (OSError, ValueError):
            return [], False
        items = data.get("projects") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return [], False
        out: list[Project] = []
        seen: set[str] = set()
        for it in items:
            if not isinstance(it, dict) or not isinstance(it.get("root"), str):
                continue
            root = it["root"]
            pid = project_id(root)   # 不信文件里的 id：id 由路径决定
            if pid in seen:
                continue
            seen.add(pid)
            with contextlib.suppress(TypeError, ValueError):
                out.append(Project(pid, clean_name(it.get("name")) or Path(root).name or root, root,
                                   float(it.get("added_at") or 0), float(it.get("last_opened_at") or 0),
                                   bool(it.get("pinned"))))
        return out, True

    def _write(self, projects: list[Project], *, intact: bool) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not intact and self.path.exists():
            with contextlib.suppress(OSError):
                os.replace(self.path, self.path.with_name(f"{self.path.name}.corrupt-{int(time.time())}"))
        body = json.dumps({"version": 1, "projects": [p.to_dict() for p in projects]}, ensure_ascii=False, indent=2)
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)   # 新建即 0600：不沿用任何旧文件的权限
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(body + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)   # 原子替换：并发写最坏丢一次修改，不会留下半个文件
        except BaseException:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise
        os.chmod(self.path, 0o600)

    def _mutate(self, fn: Callable[[list[Project]], Any]) -> Any:
        with self._lock:
            projects, intact = self._read()
            result = fn(projects)
            self._write(projects, intact=intact)
            return result

    # ---------------------------------------------------------------- 查询
    def list(self) -> list[Project]:
        """置顶的在前，其余按最近打开排序。"""
        return sorted(self._read()[0], key=lambda p: (not p.pinned, -p.last_opened_at, -p.added_at))

    def get(self, pid: str) -> Project | None:
        return next((p for p in self._read()[0] if p.id == pid), None)

    # ---------------------------------------------------------------- 修改
    def add(self, path: str | Path, name: str | None = None) -> Project:
        root = check_project_root(path)
        pid = project_id(root)

        def fn(projects: list[Project]) -> Project:
            for p in projects:
                if p.id == pid:
                    raise ProjectExists(p)
            now = time.time()
            proj = Project(pid, clean_name(name) or root.name, str(root), now, now)
            projects.append(proj)
            return proj

        return self._mutate(fn)

    def ensure(self, path: str | Path) -> Project | None:
        """默认项目：不在清单里就加上，已在的只更新打开时间。目录本身不能当项目（比如在家目录启动）时不写清单，返回 None。"""
        try:
            return self.add(path)
        except ProjectExists as e:
            return self.touch(e.project.id)
        except ProjectError:
            return None

    def update(self, pid: str, *, name: str | None = None, pinned: bool | None = None) -> Project:
        if name is not None and not clean_name(name):
            raise ProjectError("名字不能为空")

        def fn(projects: list[Project]) -> Project:
            for i, p in enumerate(projects):
                if p.id == pid:
                    projects[i] = replace(p, name=clean_name(name) if name is not None else p.name,
                                          pinned=p.pinned if pinned is None else bool(pinned))
                    return projects[i]
            raise KeyError(pid)

        return self._mutate(fn)

    def touch(self, pid: str) -> Project | None:
        def fn(projects: list[Project]) -> Project | None:
            for i, p in enumerate(projects):
                if p.id == pid:
                    projects[i] = replace(p, last_opened_at=time.time())
                    return projects[i]
            return None

        return self._mutate(fn)

    def remove(self, pid: str) -> bool:
        def fn(projects: list[Project]) -> bool:
            n = len(projects)
            projects[:] = [p for p in projects if p.id != pid]
            return len(projects) != n

        return self._mutate(fn)


# ====================================================================== 命令行覆盖项
@dataclass(frozen=True)
class ServeOverrides:
    """命令行上的覆盖项（``--profile`` ``--provider`` ``--model`` ``--mode`` ``--yes`` ``--sandbox`` ``--network`` ``--net-allow``
    ``--approve``）。serve 启动时收集一次，对默认项目和之后打开的每个项目都生效。"""

    provider: str | None = None
    model: str | None = None
    mode: str | None = None
    yes: bool = False
    profile: str | None = None
    sandbox: str | None = None
    net_allow: tuple[str, ...] = ()
    network: str | None = None
    approve: tuple[str, ...] = ()

    @classmethod
    def from_args(cls, args: Any) -> "ServeOverrides":
        return cls(provider=getattr(args, "provider", None), model=getattr(args, "model", None),
                   mode=getattr(args, "mode", None), yes=bool(getattr(args, "yes", False)),
                   profile=getattr(args, "profile", None),
                   sandbox=getattr(args, "sandbox", None), net_allow=tuple(getattr(args, "net_allow", None) or ()),
                   network=getattr(args, "network", None), approve=tuple(getattr(args, "approve", None) or ()))

    def load_kwargs(self) -> dict[str, Any]:
        """在 ``HarnessConfig.load`` 里作为显式参数生效的部分。"""
        return {"provider": self.provider, "model": self.model, "profile": self.profile}

    def keys(self) -> set[str]:
        """被命令行改写的配置项（点分路径）：控制台把它们的来源标成“命令行”。"""
        out = {k for k, v in self.load_kwargs().items() if v}
        if self.mode:
            out.add("permissions.mode")
        if self.yes or self.approve:
            out.add("permissions.on_ask")
        if self.sandbox:
            out.add("permissions.sandbox")
        if self.net_allow:
            out |= {"permissions.network_allow", "permissions.sandbox_network"}
        if self.network:
            out.add("permissions.sandbox_network")
        if self.approve:
            out.add("permissions.auto_approve")
        return out

    def apply(self, cfg: HarnessConfig) -> HarnessConfig:
        """加载之后改写权限相关的设置。参数互相矛盾时抛 ``ValueError``（CLI 转成退出，池转成“打不开”）。"""
        pc = cfg.permissions
        if self.mode:
            pc.mode = self.mode
        if self.yes:
            pc.on_ask = "allow"
        if self.sandbox:
            pc.sandbox = self.sandbox
        if self.net_allow:   # 给了白名单主机就是要白名单：没写 --network 时按 allowlist
            pc.network_allow = [*pc.network_allow, *self.net_allow]
            pc.sandbox_network = "allowlist"
        if self.network:
            pc.sandbox_network = self.network
        if self.approve:
            if pc.on_ask == "allow":
                raise ValueError("--approve 不能和 --yes（或配置里的 on_ask = \"allow\"）一起用：后者已经放行所有需要审批的操作")
            for r in self.approve:
                try:
                    auto_approve_rule(r)
                except ValueError as e:
                    raise ValueError(f"--approve：{e}") from None
            pc.auto_approve = [*pc.auto_approve, *self.approve]
            pc.on_ask = "deny"     # 给了自动批准规则就是无人值守：其余需要审批的一律拒绝
        return cfg


def data_dir_of(cfg: HarnessConfig) -> Path:
    """配置对应的数据目录（与 ``HarnessConfig.data_path`` 的算法相同，但不建目录）。"""
    p = Path(cfg.data_dir)
    if not p.is_absolute():
        p = Path(cfg.workspace).resolve() / p
    return p.resolve()


def list_dirs(path: str | None, *, hidden: bool = False) -> dict[str, Any]:
    """“添加项目”的路径补全：只在家目录下，只列目录名。凭证目录（``~/.ssh`` 这类）和 flywhl 自己的数据目录不列，
    也不能进去列。符号链接指到家目录之外的不列。"""
    home = Path.home().resolve()
    target = Path(str(path or "~").strip() or "~").expanduser()
    if not target.is_absolute():
        target = home / target
    real = target.resolve()
    if real != home and home not in real.parents:
        raise ProjectError("只能浏览家目录下的目录")
    if _hidden_dir(real):
        raise ProjectError("这个目录里是凭证或 flywhl 自己的数据，不能浏览")
    if not real.is_dir():
        raise ProjectError(f"目录不存在：{real}")
    names: list[str] = []
    with contextlib.suppress(OSError):
        for entry in os.scandir(real):
            if entry.name.startswith(".") and not hidden:
                continue
            with contextlib.suppress(OSError):
                if not entry.is_dir():
                    continue
                sub = Path(entry.path).resolve()
                if (sub == home or home in sub.parents) and not _hidden_dir(sub):
                    names.append(entry.name)
    names.sort(key=str.lower)
    return {"path": str(real), "parent": str(real.parent) if real != home else None,
            "dirs": names[:DIRS_LIMIT], "truncated": len(names) > DIRS_LIMIT}


def _protect(h: Harness, path: str) -> None:
    """把 ``path`` 加进 Harness 的只读清单：hook / MCP 用的那份与 bash、write、edit 共用的那份都要加。"""
    for box in (h.confinement, *(getattr(t, "confinement", None) for t in h.tools)):
        if box is not None and path not in box.protected:
            box.protected.append(path)


def _hidden_dir(p: Path) -> bool:
    fhome = flywhl_home().resolve()
    return sensitivity(f"{p}/x") == "deny" or p == fhome or fhome in p.parents


# ====================================================================== Harness 池
RETIRED = "配置刚刚更新，这次请求落在了更新前的设置上：请重试一次"
APPLY_POLL = 1.0       # 待应用的项目多久看一次是否空闲
WATCH_INTERVAL = 2.0   # 多久看一次用户配置、密钥文件有没有被外部修改

Loader = Callable[..., "tuple[HarnessConfig, TrustRequest | None]"]


@dataclass
class ApplyState:
    """一个已打开项目的配置应用状态：applied（与磁盘一致）| pending（等运行结束）| applying | failed。"""

    state: str = "applied"
    error: str = ""
    at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def config_signature(cfg: HarnessConfig) -> str:
    """生效配置加上密钥文件的摘要：都没变就不用重建（密钥变了配置不变，provider 仍要换新的）。"""
    try:
        secrets = hashlib.sha256(secrets_path().read_bytes()).hexdigest()
    except OSError:
        secrets = ""
    body = json.dumps(asdict(cfg), ensure_ascii=False, sort_keys=True, default=str)
    plugins = ""
    if cfg.skills.plugins:   # 启用着的插件：hook、MCP 在 Harness 构建时装上，启停或确认更新之后要重建
        from ..skills.plugins import active_signature

        plugins = active_signature()
    return hashlib.sha256(f"{body}\0{secrets}\0{plugins}".encode()).hexdigest()


def _carry(old: Harness, new: Harness) -> None:
    """替换时带过去的进程内状态：工作区实例（影子仓库的锁）、控制台的文件服务、审批疲劳计数。"""
    if old.workspace_root != new.workspace_root or old.data_dir != new.data_dir:
        return
    if old.config.snapshots == new.config.snapshots:
        new._workspaces = old._workspaces
        from .files import carry_service

        carry_service(old, new)
    new.approvals.fatigue = old.approvals.fatigue


@dataclass
class _Open:
    project: Project
    harness: Harness
    loop_task: asyncio.Task | None
    used_at: float
    config_trust: TrustRequest | None   # 项目配置里等待信任的那一份：None 表示没有配置、没有高危项或已信任


class HarnessPool:
    """``factory`` 用配置建 Harness（测试里换成脚本化模型）。默认项目的 Harness 由调用方管理生命周期，这里只引用。

    ``overrides`` 是 serve 的命令行覆盖项，没有命令行参数时也要显式给一个空的 ``ServeOverrides()``。不给（None）时
    池只服务默认项目，不按需打开别的：否则 ``--mode plan``、``--network deny`` 这类收紧只管得住默认项目。"""

    def __init__(self, default: Harness, registry: ProjectRegistry | None = None, *,
                 overrides: ServeOverrides | None = None, factory: Callable[[HarnessConfig], Harness] | None = None,
                 max_open: int = MAX_OPEN, auto_recover: bool = True, default_config_trust: TrustRequest | None = None,
                 default_loader: Loader | None = None):
        self.registry = registry or ProjectRegistry()
        self.default = default
        self.default_id = project_id(default.workspace_root)
        self.overrides = overrides
        self.factory = factory or Harness
        self.max_open = max(1, max_open)
        self.auto_recover = auto_recover
        self.default_config_trust = default_config_trust
        # 默认项目的配置加载函数：``loader(user_data=None, trace=None) -> (配置, 等待信任的请求)``，与启动时同一套参数、
        # 不弹交互确认。没有它时默认项目不能热更新（改了配置要重启）
        self.default_loader = default_loader
        self._open: dict[str, _Open] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._default_loop: asyncio.Task | None = None
        self._default_recover = False
        default.config_sig = config_signature(default.config)
        self._apply: dict[str, ApplyState] = {}
        self._applier: asyncio.Task | None = None
        self._watcher: asyncio.Task | None = None
        self._stamp = self._config_stamp()
        # 项目事件（open / close / trust / trust-config）的订阅者：控制台的变更推送把它们转给页面
        self.listeners: list[Callable[[str, str], None]] = []
        # 项目里还活着的终端数：开了集成终端时由 create_app 换成终端管理器的计数方法（这里只拿到一个回调，碰不到终端本身）。
        # 终端不依赖 Harness，所以按 LRU 关掉项目不受影响；只有移除项目时要先关终端
        self.terminal_count: Callable[[str], int] = lambda pid: 0
        self._data_checks: dict[str, tuple[float, DataWarning | None]] = {}   # 没打开的项目的来源核对，复用一会儿
        now = time.time()
        root = default.workspace_root
        self._default_record = Project(self.default_id, root.name or str(root), str(root), now, now)

    # ---------------------------------------------------------------- 查询
    def start(self) -> None:
        """serve 启动时：把默认项目登记进清单（目录本身不能当项目时只留在内存里）。"""
        if (p := self.registry.ensure(self.default.workspace_root)) is not None:
            self._default_record = p
        self.refresh_guards()

    def add(self, path: str | Path, name: str | None = None) -> Project:
        """登记一个项目（不打开）。已打开的外层项目马上把它的数据目录设为只读。"""
        project = self.registry.add(path, name)
        self.refresh_guards()
        return project

    def default_project(self) -> Project:
        return self.registry.get(self.default_id) or self._default_record

    def projects(self) -> list[Project]:
        """清单里的项目；默认项目不在清单里（不能写进清单的目录）时放在最前面。"""
        listed = self.registry.list()
        if not any(p.id == self.default_id for p in listed):
            listed.insert(0, self._default_record)
        return listed

    def project(self, pid: str) -> Project | None:
        return self._default_record if pid == self.default_id and self.registry.get(pid) is None else self.registry.get(pid)

    def opened(self, pid: str) -> Harness | None:
        if pid == self.default_id:
            return self.default
        entry = self._open.get(pid)
        return entry.harness if entry else None

    def harnesses(self) -> list[tuple[str, Harness]]:
        return [(self.default_id, self.default), *((pid, e.harness) for pid, e in self._open.items())]

    def config_trust(self, pid: str) -> TrustRequest | None:
        if pid == self.default_id:
            return self.default_config_trust
        entry = self._open.get(pid)
        return entry.config_trust if entry else None

    @staticmethod
    def busy(h: Harness) -> bool:
        """有活动 Run（包括 run_end hook 还在收尾的）。终端不算：它不依赖 Harness，见 ``terminal_count``。"""
        return bool(h._active) or bool(h._winding_down)

    @staticmethod
    def active_runs(h: Harness) -> int:
        return sum(1 for a in h._active.values() if a.rc.role == "main")

    def describe(self, project: Project) -> dict[str, Any]:
        """``GET /api/projects`` 的一项。没打开的项目不读它的会话库：审批数、运行数都是 0，来源只读记录、不补写。"""
        h = self.opened(project.id)
        pending = self.config_trust(project.id)
        trusted = h.workspace_trusted(project.root) if h is not None else is_workspace_trusted(project.root)
        registered = project.id != self.default_id or self.registry.get(project.id) is not None
        data = h.data_warning() if h is not None else self.data_warning_of(project)
        return {**project.to_dict(), "default": project.id == self.default_id, "registered": registered, "open": h is not None,
                "trusted": trusted, "active_runs": self.active_runs(h) if h is not None else 0,
                "pending_approvals": len(h.store.list_approvals("pending")) if h is not None else 0,
                "terminals": self.terminal_count(project.id), "warnings": list(pending.risky) if pending else [],
                "config_trust": {"path": str(pending.path), "digest": pending.digest} if pending else None,
                "data_warning": data.to_dict() if data is not None else None}

    def data_warning_of(self, project: Project) -> DataWarning | None:
        """没打开的项目的数据目录核对（被 git 跟踪的文件、会话库的来源记录），结果复用 ``DATA_CHECK_TTL`` 秒。
        数据目录按它的配置算（信任过的项目配置可以改 ``data_dir``），配置读不了时按默认的 ``<根>/.flywhl``。"""
        t = time.monotonic()
        hit = self._data_checks.get(project.id)
        if hit is not None and t - hit[0] <= DATA_CHECK_TTL:
            return hit[1]
        root = Path(project.root)
        try:
            data = data_dir_of(self.load_config(root)[0])
        except Exception:  # noqa: BLE001 - 配置写坏了：打开时再报错，这里按默认位置核对
            data = root / ".flywhl"
        try:
            w = check_data_dir(root, data)
        except Exception:  # noqa: BLE001 - 核对本身出错不能让项目清单打不开
            w = None
        self._data_checks[project.id] = (t, w)
        return w

    # ---------------------------------------------------------------- 打开与关闭
    async def get(self, pid: str) -> Harness:
        """按需打开。清单里没有抛 ``KeyError``；打不开抛 ``ProjectError``（含数据目录冲突）或 ``PoolFull``。"""
        if pid == self.default_id:
            return self.default
        if (entry := self._open.get(pid)) is not None:
            entry.used_at = time.monotonic()
            return entry.harness
        async with self._locks.setdefault(pid, asyncio.Lock()):   # 同一个项目并发打开时只建一个 Harness
            if (entry := self._open.get(pid)) is not None:
                entry.used_at = time.monotonic()
                return entry.harness
            project = self.registry.get(pid)
            if project is None:
                raise KeyError(pid)
            return (await self._open_project(project)).harness

    def load_config(self, root: Path, *, user_data: dict[str, Any] | None = None,
                    trace: dict[str, Any] | None = None) -> tuple[HarnessConfig, TrustRequest | None]:
        """按项目根加载配置：未信任的高危项被丢掉，等待信任的那一份请求一并返回（不弹确认、不写信任记录）。
        ``user_data`` 代替用户配置文件（保存前的试加载），``trace`` 收集各层内容（见 ``HarnessConfig.load``）。"""
        pending: list[TrustRequest] = []
        ov = self.overrides or ServeOverrides()
        cfg = HarnessConfig.load(project_root=root, trust=lambda req: pending.append(req) or False, user_data=user_data,
                                 trace=trace, **ov.load_kwargs())
        if trace is not None:
            trace["cli"] = ov.keys()
        return ov.apply(cfg), (pending[0] if pending else None)

    def load_for(self, pid: str, *, user_data: dict[str, Any] | None = None,
                 trace: dict[str, Any] | None = None) -> tuple[HarnessConfig, TrustRequest | None]:
        """按这个项目启动时的方式加载它现在的配置。默认项目没有加载函数时抛 ``ProjectError``。"""
        if pid == self.default_id:
            if self.default_loader is None:
                raise ProjectError("这个控制台没有拿到默认项目的加载参数：改了配置要重启服务才生效")
            return self.default_loader(user_data=user_data, trace=trace)
        project = self.project(pid)
        if project is None:
            raise KeyError(pid)
        return self.load_config(check_project_root(project.root), user_data=user_data, trace=trace)

    async def _open_project(self, project: Project) -> _Open:
        if self.overrides is None:
            raise ProjectError("这个控制台只服务启动时 -w 指定的项目：没有拿到命令行覆盖项，不能按需打开别的项目")
        try:
            root = check_project_root(project.root)
        except ProjectError as e:
            raise ProjectError(f"无法打开项目 {project.name}：{e}") from None
        if project_id(root) != project.id:
            raise ProjectError(f"项目 {project.name} 的目录现在指向别的位置（{root}），请移除后重新添加")
        cfg, pending = self.load_config(root)
        data = data_dir_of(cfg)
        for other, h in self.harnesses():
            if Path(h.data_dir).resolve() == data:
                who = (self.project(other) or self._default_record).name
                raise ProjectError(f"数据目录 {data} 已被项目 {who} 使用：共用一个会话库时，两个项目会互相接管对方的运行。"
                                   "请去掉用户配置里绝对路径的 data_dir（或环境变量 FLYWHL_DATA_DIR），让每个项目用自己的 .flywhl/")
        await self._make_room()
        h = self.factory(cfg)
        h.config_sig = config_signature(cfg)
        task: asyncio.Task | None = None
        try:
            await h.start()
            if self.auto_recover:
                await h.recover(auto_resume=self.may_resume(h))
                task = asyncio.create_task(self._recovery_loop(h))   # 之后周期性接管心跳过期的 Run
        except BaseException:
            if task is not None:
                task.cancel()
            with contextlib.suppress(Exception):
                await h.aclose()
            raise
        entry = _Open(project, h, task, time.monotonic(), pending)
        self._open[project.id] = entry
        self.registry.touch(project.id)
        self.refresh_guards()
        self.emit(project.id, "open")
        return entry

    def emit(self, pid: str, event: str) -> None:
        for fn in list(self.listeners):
            with contextlib.suppress(Exception):   # 订阅者出错不能影响项目本身的打开与关闭
                fn(pid, event)

    @staticmethod
    def may_resume(h: Harness) -> bool:
        """中断的运行能不能自动继续：只在项目被信任过时。没信任过的，会话库可能是仓库自带的。"""
        return h.workspace_trusted(h.workspace_root)

    async def _recovery_loop(self, h: Harness) -> None:
        """与 ``Harness.recovery_loop`` 相同，只是每一轮按当前的信任状态决定要不要自动继续。"""
        while True:
            await asyncio.sleep(max(5.0, h.config.stale_after_seconds))
            with contextlib.suppress(Exception):
                await h.recover(auto_resume=self.may_resume(h))

    def refresh_guards(self) -> None:
        """落在某个已打开项目工作区里的、别的项目的数据目录，加进这个项目的只读清单。没打开的项目两处都算：
        默认位置 ``<根>/.flywhl``，以及按它的配置算出的数据目录（信任过的项目配置可以改 ``data_dir``）。
        清单是 bash 沙箱与文件工具人工门共用的同一份列表，原地追加，下一条命令就生效。"""
        dirs = {Path(h.data_dir).resolve() for _, h in self.harnesses()}
        for p in self.registry.list():
            root = Path(p.root).resolve()
            dirs.add(root / ".flywhl")
            if self.opened(p.id) is None:
                with contextlib.suppress(Exception):   # 配置写坏了：打开时再报错，这里只少保护一处自定义位置
                    dirs.add(data_dir_of(self.load_config(root)[0]))
        for _, h in self.harnesses():
            own, ws = Path(h.data_dir).resolve(), h.workspace_root
            for d in dirs:
                if d != own and ws in d.parents:
                    _protect(h, str(d))

    async def _make_room(self) -> None:
        while len(self._open) + 1 >= self.max_open:   # +1 是默认项目
            idle = [e for e in self._open.values() if not self.busy(e.harness)]
            if not idle:
                raise PoolFull(f"已同时打开 {self.max_open} 个项目，而且都有正在运行的任务：等其中一个结束后再打开")
            await self.close(min(idle, key=lambda e: e.used_at).project.id)

    async def close(self, pid: str) -> None:
        """关掉一个已打开的项目（默认项目除外）：活动 Run 在安全点暂停，下次打开时由 recover 继续。"""
        entry = self._open.pop(pid, None)
        if entry is None:
            return
        self._apply.pop(pid, None)
        await _cancel(entry.loop_task)
        await entry.harness.aclose()
        self.emit(pid, "close")

    # ---------------------------------------------------------------- 默认项目的生命周期
    async def start_default(self, *, auto_recover: bool = True) -> list[str]:
        """应用启动时：初始化默认项目，接管中断的运行，起恢复循环。返回恢复了哪些运行。"""
        h = self.default
        await h.start()
        self._default_recover = auto_recover
        recovered: list[str] = []
        if auto_recover:
            recovered = await h.recover(auto_resume=True)
            self._default_loop = asyncio.create_task(h.recovery_loop())   # 之后周期性接管心跳过期的 Run
        return recovered

    async def close_default(self) -> None:
        await _cancel(self._default_loop)
        self._default_loop = None
        await self.default.aclose()   # 活动 Run 在安全点暂停，重启后自动继续

    # ---------------------------------------------------------------- 配置热更新
    def apply_states(self) -> dict[str, dict[str, Any]]:
        """已打开项目的应用状态。没有记录的就是与磁盘一致。"""
        return {pid: self._apply.get(pid, ApplyState()).to_dict() for pid, _ in self.harnesses()}

    def _set_state(self, pid: str, state: str, error: str = "") -> ApplyState:
        st = self._apply[pid] = ApplyState(state, error, time.time())
        self.emit(pid, "config")
        return st

    async def apply_all(self) -> dict[str, dict[str, Any]]:
        """用户配置或密钥变了：每个已打开的项目都按新配置重建（忙的等运行结束）。"""
        for pid, _ in list(self.harnesses()):
            with contextlib.suppress(Exception):   # 单个项目的失败记在它自己的状态里
                await self.apply(pid)
        return self.apply_states()

    async def apply(self, pid: str) -> ApplyState:
        """用磁盘上现在的配置重建这个项目的 Harness。没打开的项目不用管：下次打开时读到的就是新配置。"""
        h = self.opened(pid)
        if h is None:
            return ApplyState()
        if self.busy(h):
            st = self._set_state(pid, "pending")
            self._ensure_applier()
            return st
        async with self._locks.setdefault(pid, asyncio.Lock()):
            h = self.opened(pid)   # 等锁期间可能已被并发的 apply 换掉，或者被关掉了
            if h is None:
                return ApplyState()
            try:
                cfg, pending = self.load_for(pid)
            except Exception as e:   # noqa: BLE001 —— 配置写坏了、与项目配置冲突：保留旧的
                return self._set_state(pid, "failed", f"新配置加载失败，仍在用之前的设置：{e}")
            sig = config_signature(cfg)
            if sig == h.config_sig and pending == self.config_trust(pid):
                self._apply.pop(pid, None)
                return ApplyState()
            if (why := self._unswappable(pid, h, cfg)) is not None:
                return self._set_state(pid, "failed", why)
            self._set_state(pid, "applying")
            try:
                new = self.factory(cfg)   # 构造本身也可能拒绝：require_pinned 下没锁版本的包、沙箱用不了……
            except Exception as e:   # noqa: BLE001
                return self._set_state(pid, "failed", f"按新配置启动失败，仍在用之前的设置：{e}")
            try:
                await new.start()
            except BaseException as e:
                with contextlib.suppress(Exception):
                    await new.aclose()
                if not isinstance(e, Exception):
                    raise
                return self._set_state(pid, "failed", f"按新配置启动失败，仍在用之前的设置：{e}")
            if self.busy(h) or self.opened(pid) is not h:   # 构建期间有人开始了运行，或者项目被关掉了
                with contextlib.suppress(Exception):
                    await new.aclose()
                if self.opened(pid) is not h:
                    return ApplyState()
                st = self._set_state(pid, "pending")
                self._ensure_applier()
                return st
            self._swap(pid, h, new, pending, sig)   # 同一个事件循环片段：与上面的空闲检查之间没有 await
        with contextlib.suppress(Exception):
            await h.aclose()
        self._apply.pop(pid, None)
        self.emit(pid, "config")
        return ApplyState("applied", "", time.time())

    def _unswappable(self, pid: str, h: Harness, cfg: HarnessConfig) -> str | None:
        """换掉会丢东西的改动：工作区或数据目录变了（会话库换了位置），或者与别的项目共用了数据目录。"""
        ws, data = Path(cfg.workspace).expanduser().resolve(), data_dir_of(cfg)
        if ws != h.workspace_root:
            return f"工作区变了（{h.workspace_root} → {ws}）：要重启服务才生效，仍在用之前的设置"
        if data != Path(h.data_dir).resolve():
            return f"数据目录变了（{h.data_dir} → {data}）：要重启服务才生效，仍在用之前的设置"
        for other, x in self.harnesses():
            if other != pid and Path(x.data_dir).resolve() == data:
                return f"数据目录 {data} 与别的项目相同，仍在用之前的设置"
        return None

    def _swap(self, pid: str, old: Harness, new: Harness, pending: TrustRequest | None, sig: str) -> None:
        old.retired = RETIRED
        _carry(old, new)
        new.config_sig = sig
        if pid == self.default_id:
            if self._default_loop is not None:
                self._default_loop.cancel()
                self._default_loop = asyncio.create_task(new.recovery_loop())
            self.default = new
            self.default_config_trust = pending
        else:
            entry = self._open[pid]
            if entry.loop_task is not None:
                entry.loop_task.cancel()
                entry.loop_task = asyncio.create_task(self._recovery_loop(new))
            entry.harness, entry.config_trust = new, pending
        self.refresh_guards()   # 新的沙箱清单里还没有别的项目的数据目录

    def _ensure_applier(self) -> None:
        if self._applier is None or self._applier.done():
            self._applier = asyncio.create_task(self._apply_loop())

    async def _apply_loop(self) -> None:
        while waiting := [pid for pid, st in self._apply.items() if st.state == "pending"]:
            await asyncio.sleep(APPLY_POLL)
            for pid in waiting:
                h = self.opened(pid)
                if h is None:
                    self._apply.pop(pid, None)
                elif not self.busy(h):
                    with contextlib.suppress(Exception):
                        await self.apply(pid)

    @staticmethod
    def _config_stamp() -> tuple[Any, ...]:
        out: list[Any] = []
        for p in (flywhl_home() / "config.toml", secrets_path(), flywhl_home() / "plugins" / "installed.json"):
            try:
                st = os.stat(p)
                out.append((st.st_mtime_ns, st.st_size, st.st_ino))
            except OSError:
                out.append(None)
        return tuple(out)

    def note_saved(self) -> None:
        """控制台自己刚写过配置或密钥：调用方会马上应用，监视循环不必再来一次。"""
        self._stamp = self._config_stamp()

    def start_watch(self, interval: float = WATCH_INTERVAL) -> None:
        if self._watcher is None or self._watcher.done():
            self._watcher = asyncio.create_task(self._watch_loop(interval))

    async def _watch_loop(self, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            stamp = self._config_stamp()
            if stamp != self._stamp:
                self._stamp = stamp
                with contextlib.suppress(Exception):
                    await self.apply_all()

    async def reload(self, pid: str) -> Harness:
        """配置信任之后重建这个项目的 Harness。有活动 Run 时抛 ``ProjectBusy``。"""
        entry = self._open.get(pid)
        if entry is not None and self.busy(entry.harness):
            raise ProjectBusy("项目里有正在运行的任务，结束后再试")
        await self.close(pid)
        return await self.get(pid)

    async def remove(self, pid: str) -> bool:
        """只从清单移除，不碰文件。默认项目不能移除；有活动 Run 时抛 ``ProjectBusy``。"""
        if pid == self.default_id:
            raise ProjectError("默认项目是这次启动时 -w 指定的目录，不能移除")
        entry = self._open.get(pid)
        if entry is not None and self.busy(entry.harness):
            raise ProjectBusy("项目里有正在运行的任务，结束后再移除")
        if n := self.terminal_count(pid):
            raise ProjectBusy(f"项目里还有 {n} 个打开的终端，关掉后再移除")
        await self.close(pid)
        return self.registry.remove(pid)

    async def aclose(self) -> None:
        """关掉按需打开的项目（默认项目由 ``close_default`` 关）。"""
        for t in (self._watcher, self._applier):
            await _cancel(t)
        for pid in list(self._open):
            with contextlib.suppress(Exception):
                await self.close(pid)


async def _cancel(task: asyncio.Task | None) -> None:
    if task is None:
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task


__all__ = ["MAX_OPEN", "RETIRED", "ApplyState", "HarnessPool", "PoolFull", "Project", "ProjectBusy", "ProjectError", "ProjectExists",
           "ProjectRegistry", "ServeOverrides", "check_project_root", "data_dir_of", "list_dirs", "project_id"]
