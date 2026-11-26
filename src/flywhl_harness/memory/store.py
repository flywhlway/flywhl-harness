"""长期记忆的存储：本地目录里的一组 Markdown 文件，一条记忆一个文件。

目录结构（根目录默认 ``<FLYWHL_HOME>/memory``，配置 ``memory.dir`` 可改）::

    FORMAT                      格式版本。比本程序新时只读：不写、不迁移、不清理，也不放进上下文
    user/<name>.md              用户范围：用户本人的偏好与纠正，所有项目共用
    projects/<键>/<name>.md     项目范围：键 = 项目目录名 + 规范化路径的哈希；同一仓库的 worktree 共用一份
    projects/<键>/project.json  这份记忆属于哪个目录（搬家后据此找回）
    <范围>/.trash/              覆盖、删除前的旧版本，保留 30 天
    <范围>/.lock                写入时的文件锁
    .snapshots/<摘要>.md        会话用的记忆快照（运行记录里只存摘要，正文不进各个项目的会话库）

为什么放在用户目录：pip 重装、升级不碰它；``git clean -fdx`` 和删掉项目的 ``.flywhl/`` 也碰不到。

- **文件格式**：frontmatter（每行 ``键: 值``，字符串值按 JSON 加引号）+ Markdown 正文。不认识的键原样保留，
  以后的版本加字段，旧版本改写时不会丢；手工新建、没有 frontmatter 的文件也能用（按文件名和首行补齐）；
- **写入**：随机名临时文件（``O_EXCL | O_NOFOLLOW``，0600）→ fsync → rename，再 fsync 目录；同一范围的写入用 flock 串行。
  文件系统不支持 flock（部分 SMB、NFS）时拒绝写入，不在没有锁的情况下写；
- **读取**：不跟随软链接、只读普通文件、单个文件不超过 64KB：目录里被放了一个指向 ``~/.ssh/id_rsa`` 的链接，也不会被读进上下文；
- **不可见字符**：零宽字符、双向控制符、Unicode tag 字符能把一段话藏起来，人在审批框和控制台里看不见、模型照样读得到。
  写入时拒绝，读取手工编辑的文件时去掉。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - 只在没有 fcntl 的平台上
    fcntl = None  # type: ignore[assignment]

from ..config import flywhl_home
from ..policy.sensitive import fold

FORMAT_VERSION = 1
SCOPES = ("user", "project")
TYPES = ("user", "feedback", "project", "reference")
USER_SCOPE_TYPES = ("user", "feedback")       # 用户范围只收“用户说过的话”
TYPE_LABEL = {"user": "用户", "feedback": "反馈", "project": "项目", "reference": "参考"}
ORIGINS = ("model", "user")
NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")
MAX_DESCRIPTION = 200           # 字符
MAX_CONTENT = 8 * 1024          # 字节：中文约 2700 字
MAX_EVIDENCE = 300              # 字符
MAX_FILE = 64 * 1024            # 读取单个文件的上限（手工编辑的文件也不会更大）
MAX_ENTRIES = 200               # 每个范围最多多少条
MAX_INSTRUCTIONS = 64 * 1024    # 用户指令文件的读取上限（进上下文时另有截断）
TRASH_DAYS = 30
TRASH_MAX = 100
SNAPSHOT_DAYS = 30              # 快照多久没用就清掉（和回收站一样长：回收站里的内容也还在）
MAX_SNAPSHOT = 256 * 1024
_FIELD_ORDER = ("name", "description", "type", "created", "updated", "origin", "session", "evidence")
_INVISIBLE = re.compile("[​-‏‪-‮⁠-⁤⁦-⁩﻿\U000e0000-\U000e007f]")
_FRONT = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)
_KEY_LINE = re.compile(r"^([A-Za-z_][\w-]*)[ \t]*:[ \t]*(.*)$")
_READ_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
_TMP_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


class MemoryError(ValueError):
    """校验不过、条数满了、格式太新这类可以告诉模型或用户的错误。消息直接给人看。"""


class MemoryConflict(MemoryError):
    """控制台基于的版本已经被别处改过。"""


# ====================================================================== 路径
def memory_root(configured: str | None = None) -> Path:
    """记忆根目录：配置了就用配置的（必须是绝对路径或 ~ 开头），否则 ``<FLYWHL_HOME>/memory``。"""
    if configured:
        p = Path(configured).expanduser()
        if not p.is_absolute():
            raise MemoryError(f"memory.dir 必须是绝对路径或以 ~ 开头：{configured}")
        return p
    return flywhl_home() / "memory"


def _temp_roots() -> list[str]:
    import tempfile

    roots = {"/tmp", "/var/tmp", "/private/tmp", "/private/var/tmp", "/private/var/folders", "/var/folders", "/dev/shm",
             tempfile.gettempdir(), os.environ.get("TMPDIR") or "/tmp"}
    return sorted({os.path.realpath(r) for r in roots if r})


def check_root(configured: str) -> Path:
    """配置里写的 ``memory.dir`` 能不能用，不能用时抛 ``MemoryError``。默认位置不经过这里（不存在时自动建）。

    - 目录必须已经存在：路径写错时悄悄新建一个空目录，用户会以为记忆全丢了；
    - 不能在临时目录里：重启、系统清理就没了；
    - 不是空目录又没有 FORMAT 文件的，拒绝：多半是指错了地方，记忆文件不能和别的文件混在一起。"""
    p = memory_root(configured)
    if not p.is_dir():
        raise MemoryError(f"memory.dir 指向的目录不存在：{p}。先建好目录再配置（路径写错时不会悄悄新建一个空目录）")
    real = os.path.realpath(p)
    for t in _temp_roots():
        if real == t or real.startswith(t.rstrip("/") + "/"):
            raise MemoryError(f"memory.dir 在临时目录 {t} 里：重启或系统清理后记忆就没了，请换到持久的位置")
    if not (p / "FORMAT").exists() and any(not x.name.startswith(".") for x in p.iterdir()):
        raise MemoryError(f"{p} 不是空目录，也不是记忆目录（没有 FORMAT 文件）：请指向一个空目录或已有的记忆目录")
    return p


def instructions_path() -> Path:
    """用户指令文件：用户本人写的全局约定，所有项目的会话都会带上。"""
    return flywhl_home() / "AGENTS.md"


def canonical_root(workspace: str | Path) -> Path:
    """项目记忆按哪个目录归属：所在 git 仓库的根；在 worktree 里时，归到主仓库的根（各 worktree 共用一份记忆）。

    worktree 的 ``.git`` 是一个文件，内容 ``gitdir: <主仓库>/.git/worktrees/<名字>``，那个目录里的 ``commondir``
    指回主仓库的 ``.git``。子模块的 gitdir 里没有 commondir，按它自己的目录算。不在仓库里时就是工作区本身。

    ``.git`` 文件是仓库里的内容，可以伪造：解压出来的项目带一个 ``gitdir: ../../important/.git/worktrees/x``，
    就能读写那个项目的记忆。所以只在主仓库那边也认这个 worktree 时才归并——``<gitdir>/gitdir`` 指回这里的 ``.git``，
    而且 gitdir 就在 commondir 的 ``worktrees/`` 下面。对不上就按工作区自己的目录算。

    家目录本身是仓库（dotfiles）时不往上归并：否则家目录下所有不在仓库里的目录都共用一份项目记忆。"""
    from ..prompts import project_root

    ws = Path(workspace).expanduser().resolve()
    root = project_root(ws).resolve()
    if root == Path.home().resolve() and ws != root:
        return ws
    git = root / ".git"
    with contextlib.suppress(OSError, UnicodeDecodeError):
        if git.is_file():
            m = re.match(r"gitdir:\s*(.+)", git.read_text(encoding="utf-8").strip())
            if m:
                gitdir = (root / m.group(1).strip()).resolve()
                common = gitdir / "commondir"
                back = gitdir / "gitdir"
                if common.is_file() and back.is_file():
                    cd = (gitdir / common.read_text(encoding="utf-8").strip()).resolve()
                    points_back = Path(back.read_text(encoding="utf-8").strip()).resolve() == git.resolve()
                    if points_back and gitdir.parent == cd / "worktrees":
                        return cd.parent if cd.name == ".git" else cd
    return root


def project_key(root: str | Path) -> str:
    """``<目录名>-<哈希>``：目录名给人看，哈希区分同名目录。目录所在的卷不区分大小写时（macOS 默认），哈希前先折叠：
    ``/Users/x/Repo`` 和 ``/users/x/repo`` 是同一个目录，也就是同一份记忆。区分大小写的卷上它们是两个目录，不折叠。"""
    real = os.path.realpath(os.path.expanduser(str(root)))
    slug = re.sub(r"[^a-z0-9]+", "-", unicodedata.normalize("NFKD", Path(real).name).encode("ascii", "ignore")
                  .decode().lower()).strip("-")[:40] or "project"
    ident = fold(real) if _case_insensitive(Path(real)) else unicodedata.normalize("NFC", real)
    return f"{slug}-{hashlib.sha256(ident.encode()).hexdigest()[:10]}"


def _case_insensitive(p: Path) -> bool:
    """这个路径所在的卷是否不区分大小写：找路径上第一个含字母的一级，换大小写后看是不是同一个文件。"""
    for q in (p, *p.parents):
        swapped = q.name.swapcase()
        if swapped != q.name:
            try:
                return os.path.samefile(q, q.with_name(swapped))
            except OSError:
                return False
    return False


# ====================================================================== 数据
@dataclass
class Memory:
    scope: str
    name: str
    type: str
    description: str
    content: str
    created: str = ""
    updated: str = ""
    origin: str = "model"
    session: str | None = None
    evidence: str | None = None
    extra: dict[str, str] = field(default_factory=dict)   # 不认识的 frontmatter 键：改写时原样保留
    path: Path | None = None
    etag: str = ""
    error: str | None = None   # 手工编辑的文件读不懂时的原因；这样的条目不进上下文

    @property
    def ref(self) -> str:
        return f"{self.scope}/{self.name}"

    @property
    def tainted(self) -> bool:
        """写入时会话读过不可信内容（写入经过了人当场确认）。"""
        return self.extra.get("taint") == "true"

    def to_dict(self, *, content: bool = True) -> dict[str, Any]:
        d = {"scope": self.scope, "name": self.name, "type": self.type, "description": self.description,
             "created": self.created, "updated": self.updated, "origin": self.origin, "session": self.session,
             "evidence": self.evidence, "etag": self.etag, "error": self.error, "bytes": len(self.content.encode()),
             "tainted": self.tainted}
        if content:
            d["content"] = self.content
        return d


@dataclass
class TrashItem:
    scope: str
    id: str          # 回收站里的文件名（不含 .md）
    name: str
    deleted: str     # 进回收站的时间
    reason: str      # delete | overwrite
    memory: Memory

    def to_dict(self) -> dict[str, Any]:
        return {"scope": self.scope, "id": self.id, "name": self.name, "deleted": self.deleted, "reason": self.reason,
                "description": self.memory.description, "type": self.memory.type}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def etag_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def invisible(text: str) -> bool:
    return bool(_INVISIBLE.search(text))


def strip_invisible(text: str) -> str:
    return _INVISIBLE.sub("", text)


def _quote(v: str) -> str:
    """frontmatter 的值：时间、名字这类原样写；其余一律 JSON 引号，冒号、井号、引号、首尾空白都不会读歪。"""
    if re.fullmatch(r"[A-Za-z0-9_.:+-]+", v) and not v.startswith(('"', "'")):
        return v
    return json.dumps(v, ensure_ascii=False)


def _unquote(v: str) -> str:
    v = v.strip()
    if v.startswith('"'):
        try:
            out = json.loads(v)
            return out if isinstance(out, str) else str(out)
        except json.JSONDecodeError:
            return v.strip('"')
    if len(v) >= 2 and v[0] == v[-1] == "'":
        return v[1:-1].replace("''", "'")
    return v


def render(m: Memory) -> bytes:
    values = {"name": m.name, "description": m.description, "type": m.type, "created": m.created,
              "updated": m.updated, "origin": m.origin, "session": m.session or "", "evidence": m.evidence or ""}
    lines = ["---"]
    for k in _FIELD_ORDER:
        if values[k]:
            lines.append(f"{k}: {_quote(values[k])}")
    for k, v in m.extra.items():
        if k not in _FIELD_ORDER:
            lines.append(f"{k}: {_quote(v)}")
    lines.append("---")
    body = m.content.rstrip("\n")
    return ("\n".join(lines) + "\n" + body + "\n").encode("utf-8")


def parse(scope: str, path: Path, data: bytes) -> Memory:
    """解析一个记忆文件。读不懂的不抛异常，返回带 ``error`` 的条目：控制台要能把它列出来让人修。"""
    stem = path.stem
    m = Memory(scope=scope, name=stem, type="user" if scope == "user" else "project", description="", content="",
               path=path, etag=etag_of(data), origin="user")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        m.error = "不是 UTF-8 编码"
        return m
    text = strip_invisible(text).replace("\r\n", "\n")
    meta: dict[str, str] = {}
    fm = _FRONT.match(text)
    if fm:
        for line in fm.group(1).splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            kv = _KEY_LINE.match(line)
            if kv:
                meta[kv.group(1)] = _unquote(kv.group(2))
        body = text[fm.end():]
    else:
        body = text
    m.content = body.strip("\n")
    name = meta.pop("name", stem)
    if name != stem:
        m.error = f"frontmatter 里的 name（{name}）和文件名（{stem}）不一致"
    if not NAME_RE.fullmatch(stem):
        m.error = "文件名只能用小写字母、数字和短横线（最长 64 个字符）"
    m.type = meta.pop("type", m.type)
    if m.type not in TYPES:
        m.error = f"type 只能是 {' / '.join(TYPES)}，现在是 {m.type!r}"
    elif scope == "user" and m.type not in USER_SCOPE_TYPES:
        m.error = "用户范围只收 user、feedback 两种记忆"
    first = next((ln.strip().lstrip("#").strip() for ln in m.content.splitlines() if ln.strip()), "")
    m.description = " ".join(meta.pop("description", first).split())[:MAX_DESCRIPTION]
    m.created = meta.pop("created", "")
    m.updated = meta.pop("updated", "") or m.created
    origin = meta.pop("origin", "user")
    m.origin = origin if origin in ORIGINS else "user"
    m.session = meta.pop("session", "") or None
    m.evidence = meta.pop("evidence", "") or None
    m.extra = meta
    if not m.updated:   # 手工新建的文件没写时间：用文件的修改时间
        with contextlib.suppress(OSError):
            m.updated = datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec="seconds")
    return m


# ====================================================================== 校验
def check_name(name: str) -> str:
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise MemoryError(f"记忆名只能用小写字母、数字和短横线，1–64 个字符，首尾不能是短横线（例如 commit-style）：{name!r}")
    return name


def check_fields(scope: str, type_: str, description: str, content: str) -> tuple[str, str]:
    if scope not in SCOPES:
        raise MemoryError(f"scope 只能是 user 或 project：{scope!r}")
    if type_ not in TYPES:
        raise MemoryError(f"type 只能是 {' / '.join(TYPES)}：{type_!r}")
    if scope == "user" and type_ not in USER_SCOPE_TYPES:
        raise MemoryError("用户范围只收 user、feedback 两种记忆（用户本人的情况和偏好、对你工作方式的纠正）。"
                          "项目里的事实和外部资源请存到 project 范围")
    description = " ".join(str(description or "").split())
    if not description:
        raise MemoryError("description 不能为空：一行话说清这条记忆是什么，开局的索引里只显示这一行")
    if len(description) > MAX_DESCRIPTION:
        raise MemoryError(f"description 最多 {MAX_DESCRIPTION} 个字符，现在 {len(description)} 个")
    content = str(content or "").strip("\n")
    if not content.strip():
        raise MemoryError("content 不能为空")
    if len(content.encode("utf-8")) > MAX_CONTENT:
        raise MemoryError(f"content 最多 {MAX_CONTENT} 字节，现在 {len(content.encode('utf-8'))} 字节：只记结论，细节留在代码和文档里")
    for label, text in (("description", description), ("content", content)):
        if invisible(text):
            raise MemoryError(f"{label} 里有零宽字符或双向控制符：这类字符人看不见，不能写进记忆")
        if "\x00" in text or re.search(r"[\x01-\x08\x0b\x0c\x0e-\x1f\x7f]", text):
            raise MemoryError(f"{label} 里有控制字符")
    return description, content


# ====================================================================== 存储
class MemoryStore:
    """一个项目视角下的记忆：用户范围 + 这个项目的项目范围。``project_root`` 为 None 时只有用户范围。"""

    def __init__(self, root: str | Path, project_root: str | Path | None = None):
        self.root = Path(root)
        self.project_root = canonical_root(project_root) if project_root is not None else None
        self.key = project_key(self.project_root) if self.project_root is not None else None

    # ------------------------------------------------------------------ 目录
    @property
    def format_version(self) -> int | None:
        """FORMAT 文件里的版本；没有这个文件时返回 None。读不懂按“比现在新”处理：宁可只读，也不要误改。"""
        try:
            return int((self.root / "FORMAT").read_text(encoding="utf-8").strip())
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return FORMAT_VERSION + 1

    @property
    def read_only(self) -> str | None:
        v = self.format_version
        if v is not None and v > FORMAT_VERSION:
            return f"记忆目录的格式版本是 {v}，比这个版本的 flywhl 支持的 {FORMAT_VERSION} 新：只能读，不能写。请升级 flywhl"
        return None

    def scope_dir(self, scope: str) -> Path:
        if scope == "user":
            return self.root / "user"
        if scope == "project":
            if self.key is None:
                raise MemoryError("这个会话不属于任何项目，没有项目范围的记忆")
            return self.root / "projects" / self.key
        raise MemoryError(f"scope 只能是 user 或 project：{scope!r}")

    def scopes(self) -> tuple[str, ...]:
        return SCOPES if self.key is not None else ("user",)

    def _ensure_dir(self, d: Path) -> None:
        """建目录（0700）。根目录本身可以是软链接（用户把记忆挪到了别的盘）；根目录以下任何一级是软链接都拒绝，
        写入不能被引到别处。"""
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        cur = self.root
        for part in d.relative_to(self.root).parts:
            cur = cur / part
            if cur.is_symlink():
                raise MemoryError(f"记忆目录里的 {cur} 是软链接，拒绝写入")
            if not cur.exists():
                cur.mkdir(mode=0o700)
            elif not cur.is_dir():
                raise MemoryError(f"{cur} 不是目录")
        if self.format_version is None:
            _atomic_write(self.root / "FORMAT", f"{FORMAT_VERSION}\n".encode())

    @contextlib.contextmanager
    def _locked(self, scope: str) -> Iterator[Path]:
        if self.read_only:
            raise MemoryError(self.read_only)
        d = self.scope_dir(scope)
        self._ensure_dir(d)
        if scope == "project":
            self._write_manifest(d)
        fd = os.open(d / ".lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0), 0o600)
        try:
            _lock(fd, d)
            yield d
        finally:
            if fcntl is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _write_manifest(self, d: Path) -> None:
        p = d / "project.json"
        want = str(self.project_root)
        with contextlib.suppress(OSError, ValueError):
            if json.loads(_read_regular(p)).get("root") == want:
                return
        data = {"format": FORMAT_VERSION, "root": want, "created": now_iso()}
        _atomic_write(p, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())

    # ------------------------------------------------------------------ 读
    def list(self, scope: str) -> list[Memory]:
        """一个范围里的全部记忆（含读不懂的，带 error）。按更新时间倒序。目录不存在时为空。"""
        try:
            d = self.scope_dir(scope)
        except MemoryError:
            return []
        if not d.is_dir() or d.is_symlink():
            return []
        out = []
        for p in d.iterdir():
            if p.suffix != ".md" or p.name.startswith("."):
                continue
            try:
                data = _read_regular(p)
            except MemoryError as e:
                out.append(Memory(scope, p.stem, "project", "", "", path=p, error=str(e)))
                continue
            except OSError:
                continue
            out.append(parse(scope, p, data))
        out.sort(key=lambda m: (m.updated, m.name), reverse=True)
        return out

    def get(self, scope: str, name: str) -> Memory | None:
        check_name(name)
        p = self.scope_dir(scope) / f"{name}.md"
        try:
            return parse(scope, p, _read_regular(p))
        except FileNotFoundError:
            return None

    def find(self, name: str) -> Memory | None:
        """不指定范围时按名字找：先项目后用户。"""
        for scope in reversed(self.scopes()):
            m = self.get(scope, name)
            if m is not None:
                return m
        return None

    # ------------------------------------------------------------------ 写
    def save(self, scope: str, name: str, *, type: str, description: str, content: str, origin: str = "model",
             session: str | None = None, evidence: str | None = None, base: str | None = None,
             taint: bool = False, keep_old: bool = True) -> tuple[Memory, Memory | None, bool]:
        """新建或覆盖。返回 (写入后的记忆, 覆盖前的旧版本, 是否真的改了)。

        ``base`` 是调用方看到的 etag：给了而当前文件不是这个版本，抛 ``MemoryConflict``；给 ``""`` 表示必须是新建。
        覆盖前旧版本先复制进回收站，复制失败就不写。``keep_old=False`` 时不进回收站：模型改它自己这次会话刚写的那条，
        中间版本没有保留价值，反复改写也不能把回收站里别的东西挤出去（回收站每个范围只留 100 份）。
        ``taint`` 记在 frontmatter 里：写入时会话读过不可信内容（这样的写入要人当场确认过）。
        内容与现有完全一样时什么都不做（崩溃后重做同一次保存也安全）。"""
        check_name(name)
        description, content = check_fields(scope, type, description, content)
        if origin not in ORIGINS:
            raise MemoryError(f"origin 只能是 {' / '.join(ORIGINS)}")
        with self._locked(scope) as d:
            p = d / f"{name}.md"
            old = None
            with contextlib.suppress(FileNotFoundError):
                old = parse(scope, p, _read_regular(p))
            if base is not None and (old.etag if old else "") != base:
                raise MemoryConflict(f"记忆 {scope}/{name} 已经被别处改过，请刷新后再改")
            if old is None and sum(1 for _ in d.glob("*.md")) >= MAX_ENTRIES:
                raise MemoryError(f"{scope} 范围已有 {MAX_ENTRIES} 条记忆：先合并或删除过时的，再存新的")
            if old is not None and not old.error and (old.type, old.description, old.content, old.origin) == \
                    (type, description, content, origin):
                return old, old, False
            t = now_iso()
            extra = dict(old.extra) if old else {}
            extra.pop("taint", None)
            if taint:
                extra["taint"] = "true"
            new = Memory(scope, name, type, description, content, created=(old.created if old and old.created else t),
                         updated=t, origin=origin, session=session, evidence=evidence, extra=extra, path=p)
            data = render(new)
            if old is not None and keep_old:
                self._to_trash(d, p, name, "overwrite")
            _atomic_write(p, data)
            new.etag = etag_of(data)
            self._prune_trash(d)
            return new, old, True

    def delete(self, scope: str, name: str, *, base: str | None = None) -> TrashItem:
        """移进回收站（30 天内可以恢复）。"""
        check_name(name)
        with self._locked(scope) as d:
            p = d / f"{name}.md"
            try:
                old = parse(scope, p, _read_regular(p))
            except FileNotFoundError:
                raise MemoryError(f"没有这条记忆：{scope}/{name}") from None
            if base is not None and old.etag != base:
                raise MemoryConflict(f"记忆 {scope}/{name} 已经被别处改过，请刷新后再删")
            tid = self._to_trash(d, p, name, "delete")
            p.unlink()
            self._prune_trash(d)
            return self._trash_item(scope, d / ".trash" / f"{tid}.md")

    # ------------------------------------------------------------------ 回收站
    def _to_trash(self, d: Path, p: Path, name: str, reason: str) -> str:
        t = d / ".trash"
        if not t.exists():
            t.mkdir(mode=0o700)
        elif t.is_symlink() or not t.is_dir():
            raise MemoryError(f"{t} 不是普通目录，拒绝写入")
        tid = f"{name}.{datetime.now().strftime('%Y%m%dT%H%M%S')}-{reason}-{secrets.token_hex(2)}"
        _atomic_write(t / f"{tid}.md", _read_regular(p))
        return tid

    def _prune_trash(self, d: Path) -> None:
        t = d / ".trash"
        if not t.is_dir():
            return
        items = sorted((p for p in t.glob("*.md") if p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)
        cutoff = time.time() - TRASH_DAYS * 86400
        for i, p in enumerate(items):
            if i >= TRASH_MAX or p.stat().st_mtime < cutoff:
                with contextlib.suppress(OSError):
                    p.unlink()

    def _trash_item(self, scope: str, p: Path) -> TrashItem:
        name, _, rest = p.stem.partition(".")
        stamp, _, tail = rest.partition("-")
        reason = tail.rsplit("-", 1)[0] if "-" in tail else tail
        try:
            deleted = datetime.strptime(stamp, "%Y%m%dT%H%M%S").astimezone().isoformat(timespec="seconds")
        except ValueError:
            deleted = ""
        mem = parse(scope, p.with_name(f"{name}.md"), _read_regular(p))
        mem.path = p
        return TrashItem(scope, p.stem, name, deleted, reason or "delete", mem)

    def trash(self, scope: str) -> list[TrashItem]:
        try:
            t = self.scope_dir(scope) / ".trash"
        except MemoryError:
            return []
        if not t.is_dir() or t.is_symlink():
            return []
        out = []
        for p in t.glob("*.md"):
            with contextlib.suppress(OSError, MemoryError):
                out.append(self._trash_item(scope, p))
        out.sort(key=lambda x: x.deleted, reverse=True)
        return out

    def _trash_path(self, scope: str, tid: str) -> Path:
        if not re.fullmatch(r"[a-z0-9-]+\.[0-9T]+-[a-z]+-[0-9a-f]{4}", tid or ""):
            raise MemoryError(f"回收站里没有这一项：{tid!r}")
        p = self.scope_dir(scope) / ".trash" / f"{tid}.md"
        if not p.is_file() or p.is_symlink():
            raise MemoryError(f"回收站里没有这一项：{tid}")
        return p

    def restore(self, scope: str, tid: str) -> Memory:
        """从回收站放回原处。原处已有同名记忆时，现在的那份先进回收站。"""
        p = self._trash_path(scope, tid)
        item = self._trash_item(scope, p)
        m = item.memory
        if m.error:
            raise MemoryError(f"回收站里的这份读不懂，不能恢复：{m.error}")
        with self._locked(scope) as d:
            target = d / f"{m.name}.md"
            if target.exists():
                self._to_trash(d, target, m.name, "overwrite")
            m.path, m.updated = target, now_iso()
            data = render(m)
            _atomic_write(target, data)
            m.etag = etag_of(data)
            with contextlib.suppress(OSError):
                p.unlink()
            return m

    def purge(self, scope: str, tid: str) -> None:
        """彻底删除回收站里的一项。"""
        p = self._trash_path(scope, tid)
        with self._locked(scope):
            p.unlink()
        self.clear_snapshots()   # 快照里可能还有这一条：彻底删除就连快照一起删（会话历史里模型看过的副本删不掉，见文档）

    # ------------------------------------------------------------------ 快照
    def _snap_dir(self) -> Path:
        return self.root / ".snapshots"

    def put_snapshot(self, text: str) -> str:
        """存一份快照，返回摘要（sha256 前 16 位）。同样的内容只存一份。"""
        if self.read_only:
            raise MemoryError(self.read_only)
        data = text.encode("utf-8")
        digest = etag_of(data)
        d = self._snap_dir()
        self._ensure_dir(d)
        p = d / f"{digest}.md"
        if p.is_file() and not p.is_symlink():
            with contextlib.suppress(OSError):
                os.utime(p)
        else:
            _atomic_write(p, data)
        self._prune_snapshots()
        return digest

    def get_snapshot(self, digest: str) -> str | None:
        """按摘要取快照；没有了（被清理、彻底删除过记忆）时返回 None。取到时顺便刷新修改时间：在用的快照不会被清理。"""
        if not re.fullmatch(r"[0-9a-f]{16}", digest or ""):
            return None
        p = self._snap_dir() / f"{digest}.md"
        try:
            data = _read_regular(p, MAX_SNAPSHOT)
        except (OSError, MemoryError):
            return None
        if etag_of(data) != digest:
            return None
        with contextlib.suppress(OSError):
            os.utime(p)
        return data.decode("utf-8")

    def clear_snapshots(self) -> None:
        d = self._snap_dir()
        if not d.is_dir() or d.is_symlink():
            return
        for p in d.glob("*.md"):
            with contextlib.suppress(OSError):
                p.unlink()

    def _prune_snapshots(self) -> None:
        cutoff = time.time() - SNAPSHOT_DAYS * 86400
        for p in self._snap_dir().glob("*.md"):
            with contextlib.suppress(OSError):
                if p.stat().st_mtime < cutoff:
                    p.unlink()

    # ------------------------------------------------------------------ 用户指令
    def read_instructions(self) -> tuple[str, str]:
        """(内容, etag)。文件不存在时是 ("", "")。"""
        p = instructions_path()
        try:
            data = _read_regular(p, MAX_INSTRUCTIONS)
        except FileNotFoundError:
            return "", ""
        return strip_invisible(data.decode("utf-8", errors="replace")), etag_of(data)

    def write_instructions(self, text: str, *, base: str) -> str:
        """控制台保存用户指令。返回新的 etag。内容为空时删除文件。"""
        if invisible(text):
            raise MemoryError("内容里有零宽字符或双向控制符，不能保存")
        data = text.replace("\r\n", "\n").encode("utf-8")
        if len(data) > MAX_INSTRUCTIONS:
            raise MemoryError(f"用户指令最多 {MAX_INSTRUCTIONS // 1024}KB")
        p = instructions_path()
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = p.parent / ".AGENTS.md.lock"
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            _lock(fd, p.parent)
            if self.read_instructions()[1] != base:
                raise MemoryConflict("用户指令已经被别处改过，请刷新后再改")
            if not text.strip():
                with contextlib.suppress(FileNotFoundError):
                    p.unlink()
                return ""
            _atomic_write(p, data)
            return etag_of(data)
        finally:
            os.close(fd)

    # ------------------------------------------------------------------ 项目目录
    def projects(self) -> list[dict[str, Any]]:
        """记忆目录里的所有项目：键、记录的根目录、目录还在不在、有几条记忆。用来找回搬家后“失联”的记忆。"""
        base = self.root / "projects"
        if not base.is_dir():
            return []
        out = []
        for d in sorted(base.iterdir()):
            if not d.is_dir() or d.is_symlink():
                continue
            root = None
            with contextlib.suppress(OSError, ValueError, MemoryError):
                root = json.loads(_read_regular(d / "project.json")).get("root")
            out.append({"key": d.name, "root": root, "exists": bool(root and Path(root).is_dir()),
                        "count": sum(1 for p in d.glob("*.md") if p.is_file()), "current": d.name == self.key})
        return out

    def adopt(self, key: str) -> list[str]:
        """把另一个项目键下的记忆并进当前项目（仓库搬家后用）。重名的加后缀 -2、-3……；返回并入后的名字。
        并完删掉旧目录里的记忆文件，旧目录的回收站原样保留。"""
        if self.key is None:
            raise MemoryError("这个会话不属于任何项目")
        if key == self.key or not re.fullmatch(r"[a-z0-9-]+-[0-9a-f]{10}", key or ""):
            raise MemoryError(f"不能并入：{key!r}")
        src = self.root / "projects" / key
        if not src.is_dir() or src.is_symlink():
            raise MemoryError(f"没有这个项目的记忆：{key}")
        moved = []
        with self._locked("project") as d:
            for p in sorted(src.glob("*.md")):
                with contextlib.suppress(OSError, MemoryError):
                    data = _read_regular(p)
                    m = parse("project", p, data)
                    if m.error:
                        continue
                    name, i = m.name, 2
                    while (d / f"{name}.md").exists():
                        suffix = f"-{i}"
                        name, i = m.name[:64 - len(suffix)].rstrip("-") + suffix, i + 1
                    m.name, m.path = name, d / f"{name}.md"
                    _atomic_write(m.path, render(m))
                    p.unlink()
                    moved.append(name)
        return moved


# ====================================================================== 工具函数
def _read_regular(p: Path, limit: int = MAX_FILE) -> bytes:
    """只读普通文件、不跟随软链接、有大小上限。不存在时抛 FileNotFoundError。"""
    try:
        fd = os.open(p, _READ_FLAGS)
    except OSError as e:
        if isinstance(e, FileNotFoundError):
            raise
        if p.is_symlink():
            raise MemoryError(f"{p.name} 是软链接，不读") from None
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise MemoryError(f"{p.name} 不是普通文件")
        if st.st_size > limit:
            raise MemoryError(f"{p.name} 超过 {limit // 1024}KB")
        with os.fdopen(fd, "rb", closefd=False) as f:
            return f.read(limit + 1)
    finally:
        os.close(fd)


def _atomic_write(p: Path, data: bytes) -> None:
    for _ in range(16):
        tmp = p.with_name(f".{p.name}.{secrets.token_hex(4)}.tmp")
        try:
            fd = os.open(tmp, _TMP_FLAGS, 0o600)
            break
        except FileExistsError:
            continue
    else:  # pragma: no cover
        raise MemoryError(f"{p.parent} 里建不出临时文件")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if p.is_symlink():   # 目标被换成了软链接：rename 会替换链接本身，不会写到链接指向的地方；这里明确拒绝
            raise MemoryError(f"{p} 是软链接，拒绝覆盖")
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    with contextlib.suppress(OSError):   # 目录项也落盘：断电后不会出现“文件写好了、名字还是旧的”
        dfd = os.open(p.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)


def _lock(fd: int, d: Path) -> None:
    """加排它锁。文件系统不支持（部分 SMB、NFS 报 ENOTSUP / ENOLCK）时拒绝写入：没有锁的并发写会互相覆盖。"""
    if fcntl is None:   # pragma: no cover - 没有 fcntl 的平台
        raise MemoryError("这个平台不支持文件锁，长期记忆只能读")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError as e:
        raise MemoryError(f"记忆目录 {d} 所在的文件系统不支持文件锁（{e.strerror}）：为免并发写坏，拒绝写入。"
                          "请把记忆目录放在本机磁盘上") from None


def export_tree(root: Path, dest: Path) -> int:
    """把记忆目录和用户指令打成 tar.gz（备份用）。返回打进去的文件数。"""
    import tarfile

    n = 0
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz") as tar:
        if root.is_dir():
            for p in sorted(root.rglob("*")):
                if p.is_file() and not p.is_symlink() and p.name != ".lock" and not p.name.endswith(".tmp") \
                        and ".snapshots" not in p.relative_to(root).parts:
                    tar.add(p, arcname=str(Path("memory") / p.relative_to(root)), recursive=False)
                    n += 1
        ins = instructions_path()
        if ins.is_file() and not ins.is_symlink():
            tar.add(ins, arcname="AGENTS.md", recursive=False)
            n += 1
    return n


__all__ = ["FORMAT_VERSION", "MAX_CONTENT", "MAX_DESCRIPTION", "MAX_ENTRIES", "MAX_EVIDENCE", "Memory", "MemoryConflict",
           "MemoryError", "MemoryStore", "SCOPES", "TYPES", "TYPE_LABEL", "TrashItem", "USER_SCOPE_TYPES",
           "canonical_root", "check_fields", "check_name", "check_root", "etag_of", "export_tree", "instructions_path",
           "invisible", "memory_root", "now_iso", "parse", "project_key", "render", "strip_invisible"]
