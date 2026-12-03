"""控制台的工作区文件服务：路径规则、条目、读取、快速打开索引、全局搜索、单文件对比。纯逻辑，不依赖 HTTP。

给人用的文件管理和 agent 的文件工具是两条通道，规则却要一致，否则一条通道能看见的东西换条通道就看不见、或者反过来：

- **路径**：只收相对项目根、``/`` 分隔的路径；拒绝绝对路径、NUL、越过根的 ``..``、超过 4096 字节的路径。
  读跟随软链接，解析后必须仍在根内（指向 ``/etc`` 的软链接读不了）；结构操作（下一部分的写接口）只解析父目录，
  最后一段不跟随，操作的是链接本身。
- **敏感档**：沿用 agent 的清单（``policy/sensitive.py``）。凭证档（deny）列表里看得到、打不开；可能含密钥的档（ask）
  默认不给内容，要显式带 ``reveal``。两档都不进快速打开索引和全局搜索。名字和软链接指向的真实路径都要查。
- **保护区**：任何一层的 ``.flywhl/`` 都是 harness 自己的数据（会话库、影子仓库、访问令牌、回收站），列表里只露出
  ``config.toml`` 和 ``skills/``，其余既不显示也不给读；``.git/`` 只读。配置里把数据目录放在项目里别的位置时同样处理。
- **忽略**：git 仓库里按目录批量问 ``git check-ignore``，环境照搬影子仓库的加固（清洗环境变量、不读全局配置、
  关掉 fsmonitor 和 hook：项目自己的 ``.git/config`` 是不可信的输入）；不是 git 仓库时用内置的忽略目录清单。
  被忽略的条目照样列出（灰显），但默认不进索引和搜索。
"""

from __future__ import annotations

import asyncio
import errno
import fnmatch
import hashlib
import os
import re
import secrets
import shutil
import stat as stat_mod
import subprocess
import time
import weakref
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable

from ..policy.sensitive import CREDENTIAL_GLOBS, SECRET_HINT_GLOBS, fold
from ..tools import regex_search
from ..tools.fs import _atomic_write, atomic_write_bytes
from .trash import Trash, TrashError
from .workspace import IGNORED_DIRS, IGNORED_FILES, ShadowGit

if TYPE_CHECKING:
    from .manager import Harness

MAX_PATH_BYTES = 4096
LIST_LIMIT = 500
FULL_READ = 5 * 1024 * 1024        # 一次给全的上限；以上分段只读
CHUNK = 1024 * 1024                # 分段读每段的上限
META_ONLY = 50 * 1024 * 1024       # 以上只给元信息与下载
INDEX_LIMIT = 50_000
GIT_STATUS_LIMIT = 5000   # 文件树的 git 标记最多报这么多条；超出的只在结果里标 truncated
SEARCH_TIMEOUT = 10.0
SEARCH_CAP = 2000
HUMAN_WINDOW = 2.0                 # 这么久之内人工写过的路径，变更事件标为 human
UPLOAD_MAX = 8 * 1024 * 1024
ZIP_MAX = 500 * 1024 * 1024
SNAPSHOT_WINDOW = 30.0             # 人工写入的快照合并窗口
SNAPSHOT_SLOW = 2.0
_IGNORE_TTL = 5.0
_FLYWHL = ".flywhl"
_FLYWHL_VISIBLE = ("config.toml", "skills")   # .flywhl/ 里给人看、给人改的两项

# 敏感清单编译成一个正则：列目录、建索引时每个路径都要判一遍，逐条 fnmatch 五万个路径要一两秒
_DENY_RX = re.compile("|".join(fnmatch.translate(g) for g in CREDENTIAL_GLOBS))
_ASK_RX = re.compile("|".join(fnmatch.translate(g) for g in SECRET_HINT_GLOBS))
_NAT = re.compile(r"(\d+)")

IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp", ".avif": "image/avif", ".bmp": "image/bmp", ".ico": "image/x-icon"}
MEDIA_TYPES = {".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg", ".oga": "audio/ogg", ".m4a": "audio/mp4",
               ".flac": "audio/flac", ".aac": "audio/aac", ".opus": "audio/opus", ".mp4": "video/mp4",
               ".m4v": "video/mp4", ".webm": "video/webm", ".ogv": "video/ogg", ".mov": "video/quicktime"}
_BASE_HEADERS = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}


class FileError(Exception):
    """文件接口的业务错误：带 HTTP 状态和机器可读的 code（界面按 code 决定怎么提示）。"""

    def __init__(self, status: int, code: str, detail: str, **extra: Any):
        super().__init__(detail)
        self.status, self.code, self.detail, self.extra = status, code, detail, extra


def sensitivity_fast(path: str) -> str | None:
    """与 ``policy.sensitive.sensitivity`` 结论相同（测试逐条核对），只是编译成了一个正则。path 是绝对路径。"""
    s = fold(path)
    if _DENY_RX.match(s):
        return "deny"
    if _ASK_RX.match(s):
        return "ask"
    return None


def _worse(a: str | None, b: str | None) -> str | None:
    return "deny" if "deny" in (a, b) else "ask" if "ask" in (a, b) else None


def _denied(p: Path) -> bool:
    """凭证档：按文件判，也按目录判（``.aws/`` 本身命中 ``*/.aws/*``）。"""
    s = str(p)
    return sensitivity_fast(s) == "deny" or sensitivity_fast(s + "/") == "deny"


GUARD_LIMIT = 200_000   # 整体移动 / 复制目录前逐项核对的条目上限：超过就拒绝（宁可让人去终端里做）


def guard_subtree(src: Path, dst: Path, label: str) -> None:
    """整体移动、复制或换名恢复一个目录之前：里面命中凭证档的条目，到了新位置必须仍然命中。

    拒绝清单按路径匹配，把 ``.aws`` 改成 ``aws``、把 ``etc`` 改成 ``e``，里面的 ``credentials``、``shadow``
    就不再受保护，可以经读接口拿走。新位置仍命中的（``tests/id_rsa_fixture`` 换个目录名）照常放行。
    不跟随软链接：链接指向的内容读的时候按解析后的路径再判。"""
    if src.is_symlink() or not src.is_dir():
        return
    seen = 0
    for dirpath, dirnames, filenames in os.walk(src):
        for name in (*dirnames, *filenames):
            seen += 1
            if seen > GUARD_LIMIT:
                raise FileError(413, "too_many_to_check",
                                f"{label} 里的条目超过 {GUARD_LIMIT} 个，无法逐个确认没有凭证文件，请在终端里操作")
            p = Path(dirpath) / name
            if _denied(p) and not _denied(dst / p.relative_to(src)):
                inner = p.relative_to(src).as_posix()
                raise FileError(403, "sensitive_inside",
                                f"{label} 里的 {inner} 是凭证位置，换到新位置后就不再受保护，不能整体移动或复制",
                                level="deny")


def norm_rel(path: str | None) -> str:
    """规范化成相对根、``/`` 分隔的路径（根本身是 ``""``）。只做字面处理，不碰文件系统。"""
    if path is None:
        return ""
    if "\0" in path:
        raise FileError(400, "invalid", "路径里不能有 NUL 字符")
    if len(path.encode("utf-8", "surrogateescape")) > MAX_PATH_BYTES:
        raise FileError(400, "invalid", "路径超过 4096 字节")
    if path.startswith("/") or path.startswith("~"):
        raise FileError(400, "outside", "只接受相对项目根的路径")
    parts: list[str] = []
    for seg in path.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if not parts:
                raise FileError(403, "outside", f"路径越过了项目根：{path[:200]}")
            parts.pop()
        else:
            parts.append(seg)
    return "/".join(parts)


# 指定“用哪个仓库”的环境变量：启动 serve 的环境里带着它们（比如从 git hook 里启动）时，命令会去读别的仓库
_GIT_LOCATION_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
                     "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE")


def project_git(root: str | Path, *args: str, stdin: bytes | None = None,
                timeout: float = 20) -> subprocess.CompletedProcess:
    """在项目自己的 git 仓库里跑只读命令（文件服务的忽略判断、数据目录的跟踪检查共用）。

    仓库配置不可信：命令行 -c 的优先级最高，关掉会执行外部程序的几项；不读全局、系统配置，不弹凭证输入，不顺手写索引。"""
    from ..tools.shell import _clean_env   # 延迟导入：tools 依赖 runtime

    env = {**_clean_env(True), "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_OPTIONAL_LOCKS": "0"}
    for k in _GIT_LOCATION_ENV:
        env.pop(k, None)
    cmd = ["git", "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}",
           "-c", "core.untrackedCache=false", *args]
    return subprocess.run(cmd, cwd=root, env=env, input=stdin, capture_output=True, timeout=timeout)


def _git_code(xy: str) -> str | None:
    """porcelain v1 的两位状态 → 文件树的一个字母：冲突优先，其次未跟踪、新增、删除、修改。"""
    if xy == "??":
        return "U"
    if "U" in xy or xy in ("AA", "DD"):
        return "C"
    if xy[0] == "A":
        return "A"
    if "D" in xy:
        return "D"
    if any(c in "MTRC" for c in xy):
        return "M"
    return None


def natural_key(name: str) -> list:
    """自然顺序、不分大小写：file2 排在 file10 前面。split 带捕获组，奇数位总是数字，同一位置类型一致，可以直接比较。"""
    return [int(t) if i % 2 else t.casefold() for i, t in enumerate(_NAT.split(name))]


def etag_of(st: os.stat_result, data: bytes | None) -> str:
    """``"<大小>-<mtime_ns>-<sha256 前 16 位>"``。超过一次给全上限的文件不算哈希（只读，用不着乐观锁）。"""
    digest = hashlib.sha256(data).hexdigest()[:16] if data is not None else "big"
    return f'"{st.st_size}-{st.st_mtime_ns}-{digest}"'


def _eol(text: str) -> str:
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    return "crlf" if crlf and not lf else "mixed" if crlf and lf else "lf"


def _decode(data: bytes) -> dict[str, Any]:
    """按 UTF-8 严格解码；BOM 去掉并标出来（保存时原样加回）；不是 UTF-8 时按替换字符解码，标为只读。"""
    if b"\0" in data[:8192]:
        return {"text": None, "binary": True, "encoding": None, "bom": False, "readonly": True}
    bom = data.startswith(b"\xef\xbb\xbf")
    try:
        text = data[3 if bom else 0:].decode("utf-8")
        return {"text": text, "binary": False, "encoding": "utf-8", "bom": bom, "readonly": False, "eol": _eol(text)}
    except UnicodeDecodeError:
        text = data.decode("utf-8", "replace")
        return {"text": text, "binary": False, "encoding": None, "bom": False, "readonly": True, "eol": _eol(text)}


# 控制台写入后立刻推送变更：FileEvents 注册在这里，参数是 (项目根, [(相对路径, added|removed|modified), ...])
# 存弱引用：没走 lifespan 就被丢弃的应用（测试里很常见）不会一直挂在这里
_LISTENERS: list[weakref.WeakMethod] = []


def add_listener(fn: Callable[[Path, list[tuple[str, str]]], None]) -> None:
    """fn 必须是绑定方法（FileEvents._service_changed）。"""
    _LISTENERS.append(weakref.WeakMethod(fn))   # type: ignore[arg-type]


def remove_listener(fn: Callable[[Path, list[tuple[str, str]]], None]) -> None:
    _LISTENERS[:] = [r for r in _LISTENERS if r() is not None and r() != fn]


class HumanSnapshots:
    """人工写入前的快照，30 秒窗口内合并成一个：快照是全量 ``git add -A``，大仓库频繁保存扛不住。

    - 距上次人工快照超过窗口，或者这期间 agent 打过快照（影子仓库的计数变了），就先打一个 ``before human edit``；
    - 删除每次都打（``force``）；
    - 快照超过 2 秒只提示一次“快照较慢”；没开快照或没装 git 时照常写，结果里标 ``enabled: false``。
    """

    def __init__(self, shadow: ShadowGit | None, clock: Callable[[], float] = time.monotonic):
        self.shadow = shadow
        self.clock = clock
        self.last_at: float | None = None
        self.last_taken = -1
        self.slow_warned = False

    async def before(self, *, force: bool = False) -> dict[str, Any]:
        if self.shadow is None or not self.shadow.enabled:
            return {"enabled": False, "sha": None}
        now = self.clock()
        agent_since = self.shadow.taken != self.last_taken
        if not force and self.last_at is not None and now - self.last_at < SNAPSHOT_WINDOW and not agent_since:
            return {"enabled": True, "sha": None, "merged": True}
        t0 = time.perf_counter()
        sha = await self.shadow.snapshot("before human edit")
        took = time.perf_counter() - t0
        self.last_at, self.last_taken = now, self.shadow.taken
        slow = took > SNAPSHOT_SLOW and not self.slow_warned
        self.slow_warned = self.slow_warned or slow
        return {"enabled": True, "sha": sha, "merged": False, "seconds": round(took, 3), "slow": slow}


@dataclass
class _IgnoreCache:
    at: float
    names: dict[str, bool]


class FileService:
    """一个项目的文件服务。``shadow`` 必须来自 ``Harness.workspace_at()`` 的缓存实例（与 agent 共用锁）。"""

    def __init__(self, root: str | Path, *, data_dirs: Iterable[str | Path] = (), shadow: ShadowGit | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self.root = Path(root).expanduser().resolve()
        self.shadow = shadow
        self.clock = clock
        # 配置把数据目录放在项目里 .flywhl 以外的位置时，那个目录同样是保护区
        self.data_rels: list[str] = []
        for d in data_dirs:
            r = self.rel_of(Path(d).expanduser().resolve())
            if r and r.split("/")[-1] != _FLYWHL:
                self.data_rels.append(r)
        self._ignore: dict[str, _IgnoreCache] = {}
        self._git: tuple[float, bool] | None = None
        self._human: dict[str, float] = {}
        self.human_edits: dict[str, float] = {}   # 相对路径 → 最近一次人工写入的时间（墙钟），回滚预览用
        self._locks: dict[str, asyncio.Lock] = {}
        self.snapshots = HumanSnapshots(shadow, clock)
        self.trash = Trash(self.root, sensitive=lambda r: self._sensitive(r))

    # ------------------------------------------------------------------ 路径与分区
    def rel_of(self, p: Path) -> str | None:
        """绝对路径 → 相对根的路径；不在根内时返回 None。"""
        try:
            r = p.relative_to(self.root).as_posix()
        except ValueError:
            return None
        return "" if r == "." else r

    def zone(self, rel: str) -> str | None:
        """``"hidden"``（harness 数据，不显示不给读写）、``"git"``（只读）或 None。按字面路径判断，
        但先按 ``fold`` 折叠：macOS 上 ``.FLYWHL/``、``.GIT/config`` 打开的就是 ``.flywhl/``、``.git/config``。"""
        rel = fold(rel)
        parts = rel.split("/") if rel else []
        for i, seg in enumerate(parts):
            if seg == _FLYWHL:
                rest = parts[i + 1:]
                if rest and rest[0] not in _FLYWHL_VISIBLE:
                    return "hidden"
                if len(rest) > 1 and rest[0] == "config.toml":
                    return "hidden"
            if seg == ".git":
                return "git"
        for d in map(fold, self.data_rels):
            if rel == d or rel.startswith(d + "/"):
                return "hidden"
        return None

    def _sensitive(self, rel: str, real: Path | None = None) -> str | None:
        level = sensitivity_fast(str(self.root / rel) if rel else str(self.root))
        return _worse(level, sensitivity_fast(str(real))) if real is not None else level

    def resolve_read(self, path: str | None, *, reveal: bool = False) -> tuple[str, Path]:
        """读类操作的解析：完整 resolve（跟随软链接），必须仍在根内，且不落在保护区、不是没放行的敏感文件。"""
        rel = norm_rel(path)
        real = (self.root / rel).resolve() if rel else self.root
        real_rel = self.rel_of(real)
        if real_rel is None:
            raise FileError(403, "outside", f"{rel} 指向项目之外")
        for r in (rel, real_rel):
            if self.zone(r) == "hidden":
                raise FileError(403, "protected", f"{r} 是 harness 的数据目录，控制台里不能打开")
        level = self._sensitive(rel, real)
        if level == "deny":
            raise FileError(403, "sensitive", f"{rel} 是凭证位置：任何情况下都不能在控制台里打开", level="deny")
        if level == "ask" and not reveal:
            raise FileError(403, "sensitive", f"{rel} 可能含密钥：确认后再打开（reveal=1）", level="ask")
        return rel, real

    # ------------------------------------------------------------------ git 与忽略
    def _user_git(self, *args: str, stdin: bytes | None = None, timeout: float = 20) -> subprocess.CompletedProcess:
        return project_git(self.root, *args, stdin=stdin, timeout=timeout)

    def is_git(self) -> bool:
        now = self.clock()
        if self._git is None or now - self._git[0] > 10:
            try:
                r = self._user_git("rev-parse", "--is-inside-work-tree", timeout=5)
                ok = r.returncode == 0 and r.stdout.strip() == b"true"
            except (OSError, subprocess.SubprocessError):
                ok = False
            self._git = (now, ok)
        return self._git[1]

    def git_status(self) -> dict[str, Any]:
        """项目里有未提交改动的文件，给文件树打标记：``{git, files: {相对路径: 代码}, untracked_dirs, truncated}``。

        代码：M 修改、A 新增（已暂存）、U 未跟踪、D 删除、C 冲突。只看项目根以内，保护区（.flywhl/ 里的数据）不报。

        仓库配置不可信：``git status`` 刷新索引时要给 stat 变了的文件算内容哈希，会跑 ``.gitattributes`` 指定的
        clean / process 过滤器，过滤器命令写在项目自己的 ``.git/config`` 里（agent 在沙箱里也可能改到它）。
        所以先列出配置里定义的过滤器，逐个在命令行上清空（命令行 ``-c`` 的优先级最高）；名字没法安全地写进 ``-c``
        的（带 ``=`` 或换行），宁可不给标记。代价：用 LFS 这类过滤器的文件，stat 变了而内容没变时可能被标成 M。"""
        if not self.is_git():
            return {"git": False, "files": {}, "untracked_dirs": [], "truncated": False}
        try:
            cfg = self._user_git("config", "--null", "--get-regexp", r"^filter\..*\.(clean|smudge|process|required)$", timeout=5)
            names = set()
            for item in cfg.stdout.decode("utf-8", "surrogateescape").split("\0"):
                key = item.split("\n", 1)[0]
                if key.startswith("filter.") and key.count(".") >= 2:
                    names.add(key[len("filter."):key.rfind(".")])
            if any("=" in n or "\n" in n or not n for n in names):
                return {"git": True, "files": {}, "untracked_dirs": [], "truncated": False, "skipped": "过滤器配置无法安全屏蔽"}
            neutral = [x for n in sorted(names) for x in (
                "-c", f"filter.{n}.clean=", "-c", f"filter.{n}.smudge=", "-c", f"filter.{n}.process=", "-c", f"filter.{n}.required=false")]
            prefix = self._user_git("rev-parse", "--show-prefix", timeout=5).stdout.decode("utf-8", "surrogateescape").rstrip("\n")
            r = self._user_git(*neutral, "status", "--porcelain=v1", "-z", "--untracked-files=normal", "--no-renames",
                               "--ignore-submodules=all", "--", ".", timeout=15)
        except (OSError, subprocess.SubprocessError):
            return {"git": True, "files": {}, "untracked_dirs": [], "truncated": False, "skipped": "git status 失败或超时"}
        if r.returncode != 0:
            return {"git": True, "files": {}, "untracked_dirs": [], "truncated": False, "skipped": "git status 失败"}
        files: dict[str, str] = {}
        dirs: list[str] = []
        truncated = False
        for item in r.stdout.decode("utf-8", "surrogateescape").split("\0"):
            if len(item) < 4:
                continue
            xy, path = item[:2], item[3:]
            if not path.startswith(prefix):
                continue
            rel = path[len(prefix):]
            if not rel or self.zone(rel.rstrip("/")) == "hidden":
                continue
            if len(files) + len(dirs) >= GIT_STATUS_LIMIT:
                truncated = True
                break
            code = _git_code(xy)
            if code == "U" and rel.endswith("/"):
                dirs.append(rel.rstrip("/"))
            elif code:
                files[rel] = code
        return {"git": True, "files": files, "untracked_dirs": dirs, "truncated": truncated}

    def invalidate_ignore(self) -> None:
        """``.gitignore`` 之类变了：清掉按目录缓存的结果（变更事件触发）。"""
        self._ignore.clear()
        self._git = None

    def ignored(self, dir_rel: str, names: list[str]) -> set[str]:
        """dir_rel 下这些名字里被忽略的那些。"""
        builtin = {n for n in names if n in IGNORED_DIRS or n in IGNORED_FILES}
        if not self.is_git():
            return builtin
        now = self.clock()
        cache = self._ignore.get(dir_rel)
        if cache is None or now - cache.at > _IGNORE_TTL:
            cache = self._ignore[dir_rel] = _IgnoreCache(now, {})
        todo = [n for n in names if n not in cache.names and n not in (".git", _FLYWHL)]
        if todo:
            paths = [f"{dir_rel}/{n}" if dir_rel else n for n in todo]
            hit: set[str] = set()
            try:
                r = self._user_git("check-ignore", "--stdin", "-z", stdin=b"\0".join(p.encode("utf-8", "surrogateescape")
                                                                                     for p in paths) + b"\0")
                if r.returncode in (0, 1):   # 1 = 一个都没被忽略
                    hit = {x.decode("utf-8", "surrogateescape") for x in r.stdout.split(b"\0") if x}
            except (OSError, subprocess.SubprocessError):
                pass
            for n, p in zip(todo, paths):
                cache.names[n] = p in hit
        return builtin | {n for n in names if cache.names.get(n)} | ({".git", _FLYWHL} & set(names))

    # ------------------------------------------------------------------ 列表与条目
    def _entry(self, dir_rel: str, name: str, st: os.stat_result | None, *, ignored: bool) -> dict[str, Any]:
        rel = f"{dir_rel}/{name}" if dir_rel else name
        full = self.root / rel
        e: dict[str, Any] = {"name": name, "path": rel, "kind": "other", "size": 0, "mtime_ns": 0,
                             "ignored": ignored, "sensitive": None, "readonly": self.zone(rel) == "git"}
        if st is None:
            return e
        real: Path | None = None
        if stat_mod.S_ISLNK(st.st_mode):
            try:
                e["link_target"] = os.readlink(full)
                real = full.resolve()
                tst = real.stat()
            except (OSError, RuntimeError):
                e["kind"] = "link"   # 断链或循环链接
                return e
            if self.rel_of(real) is None:
                e["kind"], e["outside"] = "link", True   # 指向项目外：能看到，打不开
                e["sensitive"] = sensitivity_fast(str(real)) or self._sensitive(rel)
                return e
            st = tst
        e["kind"] = "dir" if stat_mod.S_ISDIR(st.st_mode) else "file" if stat_mod.S_ISREG(st.st_mode) else "other"
        e["size"], e["mtime_ns"] = (st.st_size if e["kind"] == "file" else 0), st.st_mtime_ns
        e["sensitive"] = self._sensitive(rel, real)
        return e

    def list_dir(self, path: str | None, *, cursor: str | None = None, limit: int = LIST_LIMIT,
                 git_dir: bool = True) -> dict[str, Any]:
        """目录在前、自然顺序、不分大小写；一页最多 500 条，只给这一页的条目算 stat、敏感档和忽略。
        ``git_dir=False`` 时不列 ``.git``（文件树默认这样，右键菜单里可以打开）。"""
        rel, real = self.resolve_read(path, reveal=True)   # 列目录不涉及内容：ask 档的目录也能展开
        if not real.exists():
            raise FileError(404, "not_found", f"{rel or '.'} 不存在")
        if not real.is_dir():
            raise FileError(400, "not_dir", f"{rel or '.'} 不是目录")
        limit = max(1, min(int(limit), LIST_LIMIT))
        try:
            start = int(cursor or 0)
        except ValueError:
            raise FileError(400, "invalid", "cursor 无效") from None
        try:
            with os.scandir(real) as it:
                items = [(not _is_dir(d), natural_key(d.name), d.name, d) for d in it]
        except PermissionError:
            raise FileError(403, "denied", f"没有权限读取目录 {rel or '.'}") from None
        # 保护区里的条目不列出：.flywhl/ 里只剩 config.toml 和 skills/
        items = [x for x in items if self.zone(f"{rel}/{x[2]}" if rel else x[2]) != "hidden"]
        if not git_dir:
            items = [x for x in items if x[2] != ".git"]
        items.sort(key=lambda x: (x[0], x[1], x[2]))
        page = items[start:start + limit]
        names = [x[2] for x in page]
        ign = self.ignored(rel, names)
        entries = []
        for _, _, name, d in page:
            try:
                st = d.stat(follow_symlinks=False)
            except OSError:
                st = None
            entries.append(self._entry(rel, name, st, ignored=name in ign))
        nxt = start + limit
        return {"path": rel, "entries": entries, "next_cursor": str(nxt) if nxt < len(items) else None,
                "total": len(items), "git": self.is_git()}

    def stat(self, path: str | None, *, reveal: bool = False) -> dict[str, Any]:
        rel, real = self.resolve_read(path, reveal=reveal)
        try:
            st = (self.root / rel).lstat() if rel else self.root.stat()
        except FileNotFoundError:
            raise FileError(404, "not_found", f"{rel} 不存在") from None
        parent, _, name = rel.rpartition("/")
        e = self._entry(parent, name or ".", st, ignored=bool(rel) and name in self.ignored(parent, [name]))
        if e["kind"] == "file":
            rst = real.stat()
            data = real.read_bytes() if rst.st_size <= FULL_READ else None
            e["etag"] = etag_of(rst, data)
        return e

    # ------------------------------------------------------------------ 读
    def read(self, path: str | None, *, offset: int = 0, length: int | None = None, reveal: bool = False) -> dict:
        """≤5MB 一次给全；5–50MB 分段（每段 ≤1MB，边界对齐到 UTF-8 字符）；>50MB 只给元信息。"""
        rel, real = self.resolve_read(path, reveal=reveal)
        try:
            st = real.stat()
        except FileNotFoundError:
            raise FileError(404, "not_found", f"{rel} 不存在") from None
        if stat_mod.S_ISDIR(st.st_mode):
            raise FileError(400, "is_dir", f"{rel} 是目录")
        if not stat_mod.S_ISREG(st.st_mode):
            raise FileError(400, "invalid", f"{rel} 不是普通文件")
        base = {"path": rel, "size": st.st_size, "mtime_ns": st.st_mtime_ns, "sensitive": self._sensitive(rel, real)}
        if st.st_size > META_ONLY:
            return {**base, "text": None, "etag": etag_of(st, None), "binary": None, "encoding": None,
                    "truncated": True, "too_large": True, "range": None, "readonly": True}
        if st.st_size <= FULL_READ:
            data = real.read_bytes()
            return {**base, **_decode(data), "etag": etag_of(st, data), "truncated": False, "range": [0, len(data)]}
        start = max(0, min(int(offset), st.st_size))
        n = max(1, min(int(length or CHUNK), CHUNK))
        with real.open("rb") as f:
            f.seek(start - 1 if start else 0)   # 多读前一个字节：看段首是不是刚好在行首
            data = f.read(n + 5)
        at_line_start = start == 0 or data[:1] == b"\n"
        if start:
            data = data[1:]
        if start == 0 and b"\0" in data[:8192]:
            return {**base, "text": None, "binary": True, "encoding": None, "etag": etag_of(st, None),
                    "truncated": True, "range": [0, 0], "readonly": True}
        # 段首段尾尽量落在行边界：显示的都是整行，“下一段”从下一行开头接上；一行比一段还长时退回按字符切
        lead = 0
        if not at_line_start and (nl := data.find(b"\n", 0, n)) >= 0:
            lead = nl + 1
        while lead < min(3, len(data)) and data[lead] & 0xC0 == 0x80:   # 段首落在多字节字符中间：跳过续字节
            lead += 1
        end = min(n, len(data))
        if start + end < st.st_size:
            if (nl := data.rfind(b"\n", lead, end)) >= 0:
                end = nl + 1
            else:   # 段尾不能切开多字节字符
                while end > lead and data[end] & 0xC0 == 0x80:
                    end -= 1
        chunk = data[lead:end]
        return {**base, "text": chunk.decode("utf-8", "replace"), "binary": False, "encoding": "utf-8",
                "etag": etag_of(st, None), "truncated": True, "range": [start + lead, start + end], "readonly": True,
                "bom": False}

    async def read_at(self, path: str | None, sha: str, *, reveal: bool = False) -> dict:
        """快照里的版本。路径按字面校验（文件现在可能已经不存在），敏感档照常判断。"""
        rel = norm_rel(path)
        if self.zone(rel) == "hidden":
            raise FileError(403, "protected", f"{rel} 是 harness 的数据目录")
        level = self._sensitive(rel)
        if level == "deny" or (level == "ask" and not reveal):
            raise FileError(403, "sensitive", f"{rel} 是敏感文件", level=level)
        if self.shadow is None or not self.shadow.enabled:
            raise FileError(409, "no_snapshots", "这个项目没有启用快照")
        try:
            data = await self.shadow.show(sha, rel)
        except ValueError as e:
            raise FileError(400, "invalid", str(e)) from None
        if data is None:
            raise FileError(404, "not_found", f"快照 {sha[:10]} 里没有 {rel}")
        if len(data) > FULL_READ:
            return {"path": rel, "at": sha, "size": len(data), "text": None, "too_large": True, "truncated": True,
                    "binary": None, "encoding": None, "readonly": True, "etag": None, "range": None}
        return {"path": rel, "at": sha, "size": len(data), **_decode(data), "readonly": True, "etag": None,
                "truncated": False, "range": [0, len(data)]}

    def raw(self, path: str | None, *, reveal: bool = False, download: bool = False,
            render: bool = False) -> tuple[Path, str, dict[str, str]]:
        """原始字节的响应参数：(真实路径, Content-Type, 响应头)。按扩展名白名单给类型，其余一律不可执行，见模块注释。"""
        rel, real = self.resolve_read(path, reveal=reveal)
        if not real.is_file():
            raise FileError(404 if not real.exists() else 400, "not_found", f"{rel} 不是文件")
        ext = Path(rel).suffix.lower()   # 按请求的名字定类型；白名单以外一律不可执行，所以软链接换名字也绕不过去
        headers = dict(_BASE_HEADERS)
        name = rel.rsplit("/", 1)[-1]
        if download:
            from urllib.parse import quote
            headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(name)}"
            headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
            return real, "application/octet-stream", headers
        if ext == ".pdf":
            # PDF 要能嵌进控制台的 iframe：不能加 sandbox（Chrome 拒绝在沙箱框架里渲染），只许同源嵌入
            headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'self'"
            headers["X-Frame-Options"] = "SAMEORIGIN"
            return real, "application/pdf", headers
        if ext in (".html", ".htm") and render:
            # 渲染预览：沙箱里没有脚本、没有同源身份，Strict cookie 不随子请求发出，所以相对路径的图片显示不出来（有意的代价）
            headers["Content-Security-Policy"] = ("sandbox; default-src 'none'; img-src 'self' data:; "
                                                  "style-src 'unsafe-inline'; frame-ancestors 'self'")
            headers["X-Frame-Options"] = "SAMEORIGIN"
            return real, "text/html; charset=utf-8", headers
        if ext == ".svg":
            headers["Content-Security-Policy"] = "sandbox; default-src 'none'; style-src 'unsafe-inline'"
            return real, "image/svg+xml", headers
        if ext in IMAGE_TYPES or ext in MEDIA_TYPES:
            headers["Content-Security-Policy"] = "sandbox; default-src 'none'; img-src 'self'; media-src 'self'"
            return real, IMAGE_TYPES.get(ext) or MEDIA_TYPES[ext], headers
        headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
        with real.open("rb") as f:
            head = f.read(8192)
        return real, ("application/octet-stream" if b"\0" in head else "text/plain; charset=utf-8"), headers

    # ------------------------------------------------------------------ 索引与搜索
    def _keep(self, rel: str) -> bool:
        """进索引和搜索的条件：不在保护区、不是敏感文件、路径上没有内置忽略目录。"""
        parts = rel.split("/")
        if any(p in IGNORED_DIRS and p != _FLYWHL for p in parts[:-1]) or parts[-1] in IGNORED_FILES:
            return False
        return self.zone(rel) is None and self._sensitive(rel) is None

    def index(self, *, limit: int = INDEX_LIMIT) -> dict[str, Any]:
        """快速打开的候选：git 仓库用 ``ls-files``（已跟踪 + 未跟踪且没被忽略），否则遍历目录（不跟随软链接目录）。"""
        out: list[str] = []
        truncated = False
        git = self.is_git()
        if git:
            r = self._user_git("ls-files", "-z", "--cached", "--others", "--exclude-standard", timeout=30)
            gone = set()
            d = self._user_git("ls-files", "-z", "--deleted", timeout=30)
            if d.returncode == 0:
                gone = {x for x in d.stdout.split(b"\0") if x}
            if r.returncode != 0:
                git = False
            else:
                seen: set[bytes] = set()
                for raw in r.stdout.split(b"\0"):
                    if not raw or raw in gone or raw in seen:
                        continue
                    seen.add(raw)
                    rel = raw.decode("utf-8", "surrogateescape")
                    if rel.endswith("/"):   # 未跟踪的嵌套仓库
                        continue
                    if self._keep(rel):
                        if len(out) >= limit:
                            truncated = True
                            break
                        out.append(rel)
        if not git:
            for dirpath, dirnames, filenames in os.walk(self.root):
                drel = self.rel_of(Path(dirpath)) or ""
                dirnames[:] = sorted(d for d in dirnames if (d not in IGNORED_DIRS or d == _FLYWHL)
                                     and self.zone(f"{drel}/{d}" if drel else d) is None)
                for fn in sorted(filenames):
                    rel = f"{drel}/{fn}" if drel else fn
                    if self._keep(rel):
                        if len(out) >= limit:
                            truncated = True
                            break
                        out.append(rel)
                if truncated:
                    break
        return {"files": out, "truncated": truncated, "git": git}

    async def search(self, q: str, *, regex: bool = False, case: bool = False, word: bool = False,
                     include: str | None = None, exclude: str | None = None, cap: int = SEARCH_CAP,
                     timeout: float = SEARCH_TIMEOUT) -> dict[str, Any]:
        """全局搜索：候选来自索引（已排除忽略和敏感文件），匹配放在子进程里做，超时就杀掉（坏正则不会卡住服务）。"""
        if not q:
            raise FileError(400, "invalid", "搜索内容不能为空")
        pat = q if regex else re.escape(q)
        if word:
            pat = rf"\b(?:{pat})\b"
        flags = 0 if case else re.IGNORECASE
        try:
            re.compile(pat, flags)
        except re.error as e:
            raise FileError(400, "invalid", f"正则写法有误：{e}") from None
        idx = await asyncio.to_thread(self.index)
        inc, exc = _globs(include), _globs(exclude)
        paths = [p for p in idx["files"] if (not inc or _match_any(p, inc)) and not _match_any(p, exc)]
        withhold = (*CREDENTIAL_GLOBS, *SECRET_HINT_GLOBS)
        try:
            res = await regex_search.grep_paths(pat, flags, str(self.root), paths, cap=cap, withhold=withhold,
                                                hidden=(_FLYWHL,), timeout=timeout)
        except regex_search.RegexTimeout as e:
            raise FileError(422, "search_timeout", f"{e}：可能是会灾难性回溯的正则，或者范围太大") from None
        groups: dict[str, list[dict]] = {}
        for rel, line, text, col, ranges in res["hits"]:
            groups.setdefault(rel, []).append({"line": line, "text": text, "col": col, "ranges": ranges})
        return {"files": [{"path": p, "matches": m} for p, m in groups.items()], "total": len(res["hits"]),
                "capped": res["capped"], "scanned": res["scanned"], "candidates": len(paths),
                "index_truncated": idx["truncated"]}

    async def diff(self, path: str | None, against: str) -> dict[str, Any]:
        rel = norm_rel(path)
        if self.zone(rel) == "hidden" or self._sensitive(rel) is not None:
            raise FileError(403, "sensitive", f"{rel} 不能对比")
        if self.shadow is None or not self.shadow.enabled:
            raise FileError(409, "no_snapshots", "这个项目没有启用快照")
        cur: bytes | None = None
        full = self.root / rel
        if full.is_file():
            real_rel = self.rel_of(full.resolve())
            if real_rel is None or self.zone(real_rel) == "hidden" or self._sensitive(rel, full.resolve()) is not None:
                raise FileError(403, "outside", f"{rel} 指向项目之外、harness 数据目录或敏感位置")
            if full.stat().st_size > FULL_READ:
                raise FileError(413, "too_large", f"{rel} 超过 5MB，不做对比")
            cur = full.read_bytes()
        try:
            text = await self.shadow.diff_file(against, rel, cur)
        except ValueError as e:
            raise FileError(400, "invalid", str(e)) from None
        return {"path": rel, "against": against, "diff": text}

    async def history(self, path: str | None, limit: int = 30) -> dict[str, Any]:
        """改过这个文件的快照（新的在前），给编辑器的“与快照对比”用。"""
        rel = norm_rel(path)
        if not rel:
            raise FileError(400, "invalid", "需要文件路径")
        if self.zone(rel) == "hidden" or self._sensitive(rel) is not None:
            raise FileError(403, "sensitive", f"{rel} 不能查看快照")
        if self.shadow is None or not self.shadow.enabled:
            raise FileError(409, "no_snapshots", "这个项目没有启用快照")
        rows = await self.shadow.log(max(1, min(int(limit), 100)), path=rel)
        return {"path": rel, "snapshots": rows}

    # ------------------------------------------------------------------ 写：路径
    def resolve_write(self, path: str | None, *, reveal: bool = False) -> tuple[str, Path]:
        """写内容：跟随软链接（编辑软链接就是编辑它指向的文件），目标必须在根内、不在保护区、不是凭证档。"""
        rel = norm_rel(path)
        if not rel:
            raise FileError(400, "invalid", "要写的是文件，不是项目根")
        real = (self.root / rel).resolve()
        real_rel = self.rel_of(real)
        if real_rel is None:
            raise FileError(403, "outside", f"{rel} 指向项目之外")
        self._check_writable(rel, real_rel)
        level = self._sensitive(rel, real)
        if level == "deny":
            raise FileError(403, "sensitive", f"{rel} 是凭证位置，不能在控制台里修改", level="deny")
        if level == "ask" and not reveal:
            raise FileError(403, "sensitive", f"{rel} 可能含密钥：确认后再保存（reveal）", level="ask")
        return real_rel, real

    def _check_writable(self, *rels: str) -> None:
        for r in rels:
            if fold(r.rsplit("/", 1)[-1]) in (_FLYWHL, ".git"):
                raise FileError(403, "protected", f"{r} 不能在控制台里改动")
            z = self.zone(r)
            if z == "hidden":
                raise FileError(403, "protected", f"{r} 是 harness 的数据目录，只有 .flywhl/config.toml 和 .flywhl/skills/ 能改")
            if z == "git":
                raise FileError(403, "protected", f"{r} 在 .git/ 里：控制台只读")

    def resolve_struct(self, path: str | None) -> tuple[str, Path]:
        """结构操作：父目录完整 resolve，最后一段不跟随（对软链接操作的是链接本身）。"""
        rel = norm_rel(path)
        if not rel:
            raise FileError(400, "invalid", "不能对项目根本身做这个操作")
        parent_rel, _, name = rel.rpartition("/")
        parent = (self.root / parent_rel).resolve() if parent_rel else self.root
        prel = self.rel_of(parent)
        if prel is None:
            raise FileError(403, "outside", f"{rel} 的上级目录指向项目之外")
        trel = f"{prel}/{name}" if prel else name
        self._check_writable(rel, trel)
        target = parent / name
        if _worse(sensitivity_fast(str(target)), self._sensitive(rel)) == "deny":
            raise FileError(403, "sensitive", f"{rel} 是凭证位置", level="deny")
        return trel, target

    def _lock(self, rel: str) -> asyncio.Lock:
        if len(self._locks) > 1000:
            self._locks = {k: v for k, v in self._locks.items() if v.locked()}
        return self._locks.setdefault(rel, asyncio.Lock())

    def _changed(self, changes: list[tuple[str, str]]) -> None:
        now, wall = self.clock(), time.time()
        for rel, kind in changes:
            self._human[rel] = now
            if kind != "removed":
                self.human_edits[rel] = wall
        for ref in list(_LISTENERS):
            fn = ref()
            if fn is None:
                continue
            try:
                fn(self.root, changes)
            except Exception:   # 推送失败不影响写入本身
                pass

    # ------------------------------------------------------------------ 写：内容
    def _current(self, rel: str, real: Path) -> tuple[bool, str | None, bool]:
        """(是否存在, 当前 ETag, 当前有没有 BOM)，并检查能不能按文本改写。"""
        if not os.path.lexists(real):
            return False, None, False
        if not real.is_file():
            raise FileError(400, "invalid", f"{rel} 不是普通文件")
        st = real.stat()
        if st.st_size > FULL_READ:
            raise FileError(413, "too_large", f"{rel} 超过 5MB，只读")
        data = real.read_bytes()
        d = _decode(data)
        if d["binary"]:
            raise FileError(415, "binary", f"{rel} 是二进制文件，不能按文本保存")
        if d["encoding"] is None:
            raise FileError(415, "not_utf8", f"{rel} 不是 UTF-8 编码，为避免损坏内容只读")
        return True, etag_of(st, data), d["bom"]

    async def write(self, path: str | None, text: str, base_etag: str | None, *, bom: bool | None = None,
                    reveal: bool = False) -> dict[str, Any]:
        """乐观锁写入：``base_etag`` 是打开时拿到的 ETag，None 表示必须是新文件；对不上返回 412 和当前 ETag。
        只写 UTF-8；BOM 默认保持原样；行尾不动（文本里是什么就写什么）。"""
        rel, real = self.resolve_write(path, reveal=reveal)
        if len(text.encode("utf-8")) > FULL_READ:
            raise FileError(413, "too_large", "超过 5MB 的文本不能在控制台里保存")
        async with self._lock(rel):
            exists, cur, cur_bom = await asyncio.to_thread(self._current, rel, real)
            if cur != base_etag:
                st = real.stat() if exists else None
                why = ("文件已经存在" if base_etag is None else "文件在你打开之后被改过") if exists else "文件已被删除"
                raise FileError(412, "etag_mismatch", why, etag=cur, size=st.st_size if st else None)
            if not exists and not real.parent.is_dir():
                raise FileError(404, "not_found", f"{rel} 的上级目录不存在")
            snap = await self.snapshots.before()

            def put() -> os.stat_result:
                # 快照期间 agent 可能又改了这个文件：替换前再核对一次
                if self._current(rel, real)[1] != cur:
                    raise FileError(412, "etag_mismatch", "文件在你保存的同时被改过", etag=self._current(rel, real)[1])
                body = ("\ufeff" if (cur_bom if bom is None else bom) else "") + text
                _atomic_write(real, body)
                return real.stat()

            st = await asyncio.to_thread(put)
            data = await asyncio.to_thread(real.read_bytes)
        self._changed([(rel, "modified" if exists else "added")])
        return {"path": rel, "etag": etag_of(st, data), "size": st.st_size, "mtime_ns": st.st_mtime_ns,
                "created": not exists, "snapshot": snap, "config_changed": _is_config(rel)}

    async def upload(self, path: str | None, data: bytes, *, overwrite: bool = False) -> dict[str, Any]:
        """原始字节上传（≤8MB，不用 multipart）。覆盖已有文件时先打快照，再把原文件移进回收站：
        和改名、复制的覆盖一样，没开快照的项目也找得回原来的内容。"""
        if len(data) > UPLOAD_MAX:
            raise FileError(413, "too_large", "上传的单个文件不能超过 8MB")
        rel, target = self.resolve_struct(path)
        async with self._lock(rel):
            exists = os.path.lexists(target)
            if exists and not overwrite:
                raise FileError(409, "exists", f"{rel} 已存在")
            if exists and (target.is_symlink() or not target.is_file()):
                raise FileError(409, "exists", f"{rel} 已存在且不是普通文件，不能覆盖")
            snap = await self.snapshots.before() if exists else {"enabled": self.snapshots.shadow is not None, "sha": None}
            trashed = None
            if exists:
                tid, res = await asyncio.to_thread(self.trash.put, [(rel, target)])
                if not res[0]["ok"]:
                    raise FileError(409, res[0]["code"], res[0]["detail"])
                trashed = tid

            def put() -> os.stat_result:
                target.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(target, data)
                return target.stat()

            st = await asyncio.to_thread(put)
        self._changed([(rel, "modified" if exists else "added")])
        return {"path": rel, "size": st.st_size, "etag": etag_of(st, data if len(data) <= FULL_READ else None),
                "created": not exists, "snapshot": snap, "trashed": trashed}

    # ------------------------------------------------------------------ 写：结构
    async def mkdir(self, path: str | None) -> dict[str, Any]:
        rel, target = self.resolve_struct(path)
        if os.path.lexists(target):
            raise FileError(409, "exists", f"{rel} 已存在")
        await asyncio.to_thread(target.mkdir, parents=True)
        self._changed([(rel, "added")])
        return {"path": rel, "kind": "dir"}

    async def create(self, path: str | None) -> dict[str, Any]:
        rel, target = self.resolve_struct(path)

        def make() -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "x", encoding="utf-8"):
                pass

        try:
            await asyncio.to_thread(make)
        except FileExistsError:
            raise FileError(409, "exists", f"{rel} 已存在") from None
        st = target.stat()
        self._changed([(rel, "added")])
        return {"path": rel, "kind": "file", "etag": etag_of(st, b"")}

    def _same(self, a: Path, b: Path) -> bool:
        try:
            return os.path.samestat(a.lstat(), b.lstat())
        except OSError:
            return False

    async def rename(self, path: str | None, to: str | None, *, overwrite: bool = False) -> dict[str, Any]:
        """重命名或移到别处。目标已存在时 409，overwrite 时先把目标移进回收站。只改大小写分两步走（先改成临时名）。"""
        rel, src = self.resolve_struct(path)
        dst_rel, dst = self.resolve_struct(to)
        if not os.path.lexists(src):
            raise FileError(404, "not_found", f"{rel} 不存在")
        if dst_rel == rel:
            return {"path": rel, "to": dst_rel, "ok": True}
        if src.is_dir() and not src.is_symlink() and (dst_rel + "/").startswith(rel + "/"):
            raise FileError(400, "invalid", "不能把目录移到它自己里面")
        case_only = dst_rel.lower() == rel.lower() and self._same(src, dst)
        if not case_only:   # 只改大小写不影响判定（匹配不区分大小写）
            await asyncio.to_thread(guard_subtree, src, dst, rel)
        async with self._lock(rel):
            trashed = None
            if os.path.lexists(dst) and not case_only:
                if not overwrite:
                    raise FileError(409, "exists", f"{dst_rel} 已存在")
                tid, res = await asyncio.to_thread(self.trash.put, [(dst_rel, dst)])
                if not res[0]["ok"]:
                    raise FileError(409, res[0]["code"], res[0]["detail"])
                trashed = tid
            if not dst.parent.is_dir():
                raise FileError(404, "not_found", f"{dst_rel} 的上级目录不存在")
            snap = await self.snapshots.before()

            def mv() -> None:
                if case_only:
                    tmp = src.with_name(f".{src.name}.flywhl-rename-{secrets.token_hex(3)}")
                    os.rename(src, tmp)
                    os.rename(tmp, dst)
                else:
                    try:
                        os.rename(src, dst)
                    except OSError as e:
                        if e.errno == errno.EXDEV:   # 跨设备：上限内复制后删除
                            try:
                                from .trash import move
                                move(src, dst)
                            except TrashError as te:
                                raise FileError(te.status, te.code, te.detail) from None
                        else:
                            raise

            await asyncio.to_thread(mv)
        self._changed([(rel, "removed"), (dst_rel, "added")])
        return {"path": rel, "to": dst_rel, "ok": True, "trashed": trashed, "snapshot": snap}

    async def move(self, paths: list[str], to_dir: str | None, *, overwrite: bool = False) -> dict[str, Any]:
        return await self._each(paths, to_dir, lambda p, dest: self.rename(p, dest, overwrite=overwrite))

    async def copy(self, paths: list[str], to_dir: str | None, *, overwrite: bool = False) -> dict[str, Any]:
        return await self._each(paths, to_dir, lambda p, dest: self._copy_one(p, dest, overwrite=overwrite))

    async def _each(self, paths: list[str], to_dir: str | None, op: Callable[[str, str], Any]) -> dict[str, Any]:
        """move / copy：按条目分别执行和报告，一个失败不影响其余。"""
        if not paths or len(paths) > 1000:
            raise FileError(400, "invalid", "一次 1–1000 个条目")
        drel, ddir = self.resolve_read(to_dir, reveal=True)
        if not ddir.is_dir():
            raise FileError(400, "not_dir", f"{drel or '.'} 不是目录")
        results = []
        for p in paths:
            try:
                name = norm_rel(p).rsplit("/", 1)[-1]
                out = await op(p, f"{drel}/{name}" if drel else name)
                results.append({"path": norm_rel(p), "ok": True, **{k: v for k, v in out.items() if k != "path"}})
            except FileError as e:
                results.append({"path": p, "ok": False, "code": e.code, "detail": e.detail})
            except OSError as e:
                results.append({"path": p, "ok": False, "code": "os_error", "detail": e.strerror or str(e)})
        return {"to": drel, "results": results, "ok": all(r["ok"] for r in results)}

    async def _copy_one(self, path: str, to: str, *, overwrite: bool) -> dict[str, Any]:
        rel, src = self.resolve_struct(path)
        dst_rel, dst = self.resolve_struct(to)
        if not os.path.lexists(src):
            raise FileError(404, "not_found", f"{rel} 不存在")
        if self._sensitive(rel, src.resolve()) == "deny":
            raise FileError(403, "sensitive", f"{rel} 是凭证位置，不能复制", level="deny")
        if os.path.lexists(dst) and dst.parent == src.parent:   # 复制到同一个目录：自动起名 “a copy.txt”
            dst = _copy_name(dst)
            dst_rel = self.rel_of(dst.parent) or ""
            dst_rel = f"{dst_rel}/{dst.name}" if dst_rel else dst.name
        if src.is_dir() and not src.is_symlink() and (dst_rel + "/").startswith(rel + "/"):
            raise FileError(400, "invalid", "不能把目录复制到它自己里面")
        await asyncio.to_thread(guard_subtree, src, dst, rel)
        if os.path.lexists(dst):   # 校验都过了才动已有的目标
            if not overwrite:
                raise FileError(409, "exists", f"{dst_rel} 已存在")
            tid, res = await asyncio.to_thread(self.trash.put, [(dst_rel, dst)])
            if not res[0]["ok"]:
                raise FileError(409, res[0]["code"], res[0]["detail"])

        def ignore(dirpath: str, names: list[str]) -> list[str]:
            base = self.rel_of(Path(dirpath).resolve()) or ""
            return [n for n in names if self.zone(f"{base}/{n}" if base else n) == "hidden"]

        def cp() -> None:
            if src.is_symlink() or not src.is_dir():
                shutil.copy2(src, dst, follow_symlinks=False)
            else:
                shutil.copytree(src, dst, symlinks=True, ignore=ignore)

        await asyncio.to_thread(cp)
        self._changed([(dst_rel, "added")])
        return {"to": dst_rel}

    async def delete(self, paths: list[str]) -> dict[str, Any]:
        """软删除：移进回收站，每次都先打快照。返回 ``{trash_id, items}``，界面用 trash_id 撤销。"""
        if not paths or len(paths) > 1000:
            raise FileError(400, "invalid", "一次 1–1000 个条目")
        todo: list[tuple[str, Path]] = []
        results: list[dict[str, Any]] = []
        for p in paths:
            try:
                rel, target = self.resolve_struct(p)
                if not os.path.lexists(target):
                    raise FileError(404, "not_found", f"{rel} 不存在")
                todo.append((rel, target))
            except FileError as e:
                results.append({"path": p, "ok": False, "code": e.code, "detail": e.detail})
        tid = None
        snap: dict[str, Any] = {"enabled": False, "sha": None}
        if todo:
            # 父子同时选中时只删父目录（子项随父目录一起进回收站）
            todo.sort(key=lambda x: x[0])
            keep: list[tuple[str, Path]] = []
            for rel, t in todo:
                if not any(rel.startswith(k + "/") for k, _ in keep):
                    keep.append((rel, t))
            snap = await self.snapshots.before(force=True)
            tid, res = await asyncio.to_thread(self._trash_call, self.trash.put, keep)
            await asyncio.to_thread(self.maybe_clean_trash)
            results.extend(res)
            self._changed([(r["path"], "removed") for r in res if r["ok"]])
        return {"trash_id": tid, "items": results, "snapshot": snap}

    # ------------------------------------------------------------------ 回收站
    def _trash_call(self, fn: Callable[..., Any], *a: Any, **kw: Any) -> Any:
        try:
            return fn(*a, **kw)
        except TrashError as e:
            raise FileError(e.status, e.code, e.detail) from None

    def trash_list(self) -> dict[str, Any]:
        self.trash.maybe_clean()
        return {"entries": self._trash_call(self.trash.list)}

    async def trash_restore(self, tid: str, *, conflict: str = "fail", items: list[str] | None = None) -> dict:
        res = await asyncio.to_thread(self._trash_call, self.trash.restore, tid, conflict=conflict,
                                      check=self.resolve_struct, only=items, guard=guard_subtree)
        self._changed([(r["to"], "added") for r in res if r.get("ok")])
        return {"trash_id": tid, "results": res, "ok": all(r["ok"] for r in res)}

    async def trash_purge(self, tid: str) -> dict[str, Any]:
        freed = await asyncio.to_thread(self._trash_call, self.trash.purge, tid)
        return {"trash_id": tid, "freed": freed}

    # ------------------------------------------------------------------ zip
    def zip_plan(self, path: str | None) -> tuple[str, list[tuple[Path, str]]]:
        """要打包的文件：跳过被忽略的、敏感的、软链接和保护区；原始体积超过 500MB 时拒绝（开始传之前就判）。"""
        rel, real = self.resolve_read(path, reveal=True)
        if not real.is_dir():
            raise FileError(400, "not_dir", f"{rel or '.'} 不是目录")
        files: list[tuple[Path, str]] = []
        total = 0
        for dirpath, dirnames, filenames in os.walk(real):
            drel = self.rel_of(Path(dirpath)) or ""
            ign = self.ignored(drel, dirnames + filenames)
            dirnames[:] = sorted(d for d in dirnames if d not in ign and not os.path.islink(os.path.join(dirpath, d))
                                 and self.zone(f"{drel}/{d}" if drel else d) is None)
            for fn in sorted(filenames):
                frel = f"{drel}/{fn}" if drel else fn
                full = Path(dirpath) / fn
                if fn in ign or full.is_symlink() or self.zone(frel) is not None or self._sensitive(frel) is not None:
                    continue
                try:
                    total += full.lstat().st_size
                except OSError:
                    continue
                if total > ZIP_MAX:
                    raise FileError(413, "too_large", f"{rel or '.'} 超过 500MB，请在终端里打包")
                arc = Path(frel).relative_to(rel).as_posix() if rel else frel
                files.append((full, arc))
        return rel, files

    def maybe_clean_trash(self) -> None:
        try:
            self.trash.maybe_clean()
        except OSError:
            pass

    # ------------------------------------------------------------------ 来源标注
    def note_human(self, rel: str) -> None:
        """控制台刚写过这个路径：随后的变更事件标为 human。"""
        now = self.clock()
        self._human[rel] = now
        if len(self._human) > 2000:
            self._human = {k: t for k, t in self._human.items() if now - t < HUMAN_WINDOW}

    def recent_human(self, rel: str) -> bool:
        t = self._human.get(rel)
        return t is not None and self.clock() - t < HUMAN_WINDOW


def _is_config(rel: str) -> bool:
    """写了项目配置：内容 digest 变了，配置会回到未信任状态，界面要提示。"""
    return rel in ("flywhl.toml", ".flywhl/config.toml")


def _copy_name(dst: Path) -> Path:
    stem, suffix = dst.stem, dst.suffix
    for i in range(1, 1000):
        cand = dst.with_name(f"{stem} copy{'' if i == 1 else f' {i}'}{suffix}")
        if not os.path.lexists(cand):
            return cand
    raise FileError(409, "exists", f"{dst.name} 的副本太多")


class _Sink:
    """zipfile 往这里写，生成器每写完一块就取走：边打包边发送，不在内存里攒整个压缩包。"""

    def __init__(self) -> None:
        self.buf = bytearray()

    def write(self, b: bytes) -> int:
        self.buf += b
        return len(b)

    def flush(self) -> None:
        pass

    def drain(self) -> bytes:
        out, self.buf = bytes(self.buf), bytearray()
        return out


def zip_stream(files: list[tuple[Path, str]]):
    """同步生成器（StreamingResponse 会放进线程池里迭代）。"""
    sink = _Sink()
    with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
        for full, arc in files:
            try:
                st = full.stat()
                info = zipfile.ZipInfo.from_file(full, arc)
                info.compress_type = zipfile.ZIP_DEFLATED
                with full.open("rb") as src, zf.open(info, "w", force_zip64=st.st_size > 2 ** 31) as dst:
                    while chunk := src.read(256 * 1024):
                        dst.write(chunk)
                        if len(sink.buf) >= 256 * 1024:
                            yield sink.drain()
            except OSError:
                continue
            if sink.buf:
                yield sink.drain()
    if sink.buf:
        yield sink.drain()


def _is_dir(d: os.DirEntry) -> bool:
    try:
        return d.is_dir()   # 跟随软链接：指向目录的链接和目录排在一起
    except OSError:
        return False


def _globs(spec: str | None) -> list[str]:
    out = []
    for g in (spec or "").split(","):
        g = g.strip()
        while g.startswith("./"):
            g = g[2:]
        while g.startswith("**/"):
            g = g[3:]
        if g:
            out.append(g.rstrip("/"))
    return out


def _match_any(rel: str, globs: list[str]) -> bool:
    """不带 ``/`` 的模式匹配文件名或任意一级目录名（``*.py``、``tests``）；带 ``/`` 的匹配整条路径或它的前缀目录。"""
    parts = rel.split("/")
    for g in globs:
        if "/" not in g:
            if any(fnmatch.fnmatch(p, g) for p in parts):
                return True
        elif fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(rel, g + "/*"):
            return True
    return False


_SERVICES: "weakref.WeakKeyDictionary[Harness, FileService]" = weakref.WeakKeyDictionary()


def files_for(h: Harness) -> FileService:
    """一个 Harness 一个 FileService（随 Harness 回收）。影子仓库取 ``workspace_at`` 缓存里的实例，与 agent 共用锁。"""
    svc = _SERVICES.get(h)
    if svc is None:
        ws = h.workspace_at(h.workspace_root)
        svc = _SERVICES[h] = FileService(h.workspace_root, data_dirs=[h.data_dir], shadow=ws.shadow)
        svc.maybe_clean_trash()   # 项目打开后第一次用到文件服务时清一次回收站，之后每小时最多一次
    return svc


def carry_service(old: Harness, new: Harness) -> None:
    """配置热更新时把文件服务交给新的 Harness：最近的人工编辑记录、忽略规则缓存、回收站清理时间都还在。
    前提是工作区实例也一并交接了（同一个影子仓库的锁）。"""
    svc = _SERVICES.get(old)
    if svc is not None and new not in _SERVICES:
        _SERVICES[new] = svc


__all__ = ["FileError", "FileService", "HumanSnapshots", "add_listener", "carry_service", "remove_listener", "files_for",
           "norm_rel", "natural_key", "etag_of", "project_git", "sensitivity_fast", "zip_stream"]
