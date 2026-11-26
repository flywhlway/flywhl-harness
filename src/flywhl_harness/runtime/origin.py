"""数据目录的来源核对：会话库是不是本机建的，数据目录里有没有被 git 跟踪的文件。

数据目录默认在项目里（``.flywhl/``），仓库可以把它连同会话库一起提交进来，压缩包、整目录拷贝也能把它带过来。
里面的会话可以把工作区写成项目外的目录，对话历史、审批记录、权限设置都可能是别人预先写好的。这里只负责认出这种
情况、说明怎么隔离，不动任何文件；工作区在项目外的会话不开跑，见 ``Harness.foreign_workspace``。

- **来源记录**：本机新建会话库时，在 ``meta`` 表写一条 ``origin``：随机编号，加上用本机标识算的 HMAC。本机标识在
  flywhl 用户目录（``origin-key.json``，0600），不在任何项目里，别处带来的库算不出本机的签名。打开已有的库时：
  - 签名对得上：本机建的（local）；
  - 有记录、对不上：别处建的（foreign），从另一台机器拷来、清空过用户目录之后也是这样；
  - 没有记录：旧版本建的，或者被人去掉了记录。打开之前的 ctime（改不回去）早于本机标识的生成时间，算旧版本建的
    （legacy），没被 git 跟踪时补写本机记录；晚于它，说明是本机开始记录来源之后才出现的（unknown）。
- **被 git 跟踪的文件**：在项目根跑 ``git ls-files``（只读；仓库配置不可信，加固同文件服务）。``config.toml``、
  ``skills/`` 和 ``.gitignore`` 本来就可以提交（见 ``config.DATA_DIR_IGNORE``），不算。路径按不区分大小写匹配，
  再核对是不是同一个目录：macOS 上仓库里的 ``.FLYWHL/harness.db`` 就是 ``.flywhl/harness.db``。
- **只在数据目录落在项目里时核对**：共用数据目录（绝对路径的 ``data_dir``）不在任何仓库里，项目里的 ``.flywhl/``
  也不会被打开。字面路径或解析后的路径有一个在项目里就算：仓库可以提交一个指向别处的 ``.flywhl`` 软链接。

本机标识不当凭证保护：拿到它只能伪造“本机建的”记录，而没有记录、又早于本机标识的库本来就会被认下。
残留：第一次装上带来源记录的版本时，磁盘上已有的、没被 git 跟踪的库都会被当成旧版本建的（那时还没有本机标识可比）。
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import os
import secrets
import shlex
import sqlite3
import stat as stat_mod
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..config import flywhl_home

log = logging.getLogger(__name__)

KEY_FILE = "origin-key.json"
META_KEY = "origin"
DB_NAME = "harness.db"
COMMITTABLE = ("config.toml", ".gitignore", "skills")   # 数据目录里本来就可以提交的：项目配置、技能、忽略规则
SAMPLE = 20                                            # 说明里最多列出的被跟踪文件
_MAC_LABEL = b"flywhl-db-origin:v1:"
FLAGGED = ("foreign", "unknown")


# ---------------------------------------------------------------------- 本机标识
@dataclass(frozen=True)
class MachineKey:
    secret: bytes
    created_at: float

    def sign(self, db_id: str) -> str:
        return hmac.new(self.secret, _MAC_LABEL + db_id.encode("utf-8", "surrogateescape"), hashlib.sha256).hexdigest()


def _parse_key(raw: bytes) -> MachineKey | None:
    try:
        d = json.loads(raw)
        secret, at = bytes.fromhex(d["key"]), float(d["created_at"])
    except (ValueError, KeyError, TypeError):
        return None
    return MachineKey(secret, at) if len(secret) == 32 else None


def machine_key(*, create: bool = True) -> tuple[str, MachineKey | None]:
    """``("ok", 标识)``、``("absent", None)``（还没生成过，``create=False`` 时）或 ``("broken", None)``。

    没有时按需生成：先写临时文件再硬链接到位，并发的另一个进程要么看到完整的内容，要么看不到。文件坏了不覆盖
    （覆盖会让本机建的库全都对不上），这时既不写记录、也不按记录下结论。"""
    p = flywhl_home() / KEY_FILE
    try:
        key = _parse_key(p.read_bytes())
        return ("ok", key) if key else ("broken", None)
    except FileNotFoundError:
        if not create:
            return "absent", None
    except OSError:
        return "broken", None
    try:
        p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = p.with_name(f".{KEY_FILE}.{secrets.token_hex(4)}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(json.dumps({"key": secrets.token_hex(32), "created_at": time.time()}).encode())
                f.flush()
                os.fsync(f.fileno())
            with contextlib.suppress(FileExistsError):   # 别的进程先建好了：用它的
                os.link(tmp, p)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
        key = _parse_key(p.read_bytes())
    except OSError as e:
        log.debug("生成本机标识失败：%s", e)
        return "broken", None
    return ("ok", key) if key else ("broken", None)


# ---------------------------------------------------------------------- 会话库的来源记录
def _marker(key: MachineKey) -> str:
    db_id = secrets.token_hex(16)
    return json.dumps({"v": 1, "id": db_id, "mac": key.sign(db_id), "at": time.time()})


def _verify(raw: Any, key: MachineKey) -> bool:
    try:
        d = json.loads(raw)
        return hmac.compare_digest(str(d["mac"]), key.sign(str(d["id"])))
    except (ValueError, KeyError, TypeError):
        return False


def stamp(store: Any) -> bool:
    """给本机新建（或认下）的会话库写来源记录，已有记录时不覆盖。写不了（用户目录只读……）就算了，不影响运行。"""
    _, key = machine_key()
    if key is None:
        return False
    try:
        return bool(store.set_meta(META_KEY, _marker(key), replace=False))
    except sqlite3.Error as e:
        log.debug("写会话库来源记录失败：%s", e)
        return False


def _judge(raw: Any, ctime: float | None, state: str, key: MachineKey | None) -> str | None:
    if state == "broken":
        return None
    if raw is not None:   # 本机从没生成过标识，也就从没签过任何库
        return "local" if key is not None and _verify(raw, key) else "foreign"
    if key is None or ctime is None or ctime < key.created_at:
        return "legacy"
    return "unknown"


def settle(store: Any, *, tracked: bool) -> str | None:
    """已经打开的会话库的来源：local / foreign / legacy / unknown，判断不了时 None。

    旧版本建的库（legacy）没被 git 跟踪时就地认下：补写本机记录，之后当作本机建的。被跟踪的不认，保持可疑。"""
    if getattr(store, "db_path", ":memory:") == ":memory:":
        return None
    state, key = machine_key()
    verdict = _judge(store.get_meta(META_KEY), getattr(store, "opened_ctime", None), state, key)
    if verdict == "legacy" and not tracked and stamp(store):
        return "local"
    return verdict


def _read_marker(db: Path) -> tuple[bool, Any]:
    """只读打开，取来源记录：(读得了吗, 记录)。没有 meta 表就是旧版本建的。"""
    try:
        con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=0.5)
    except (sqlite3.Error, OSError, ValueError):
        return False, None
    try:
        row = con.execute("SELECT value FROM meta WHERE key=?", (META_KEY,)).fetchone()
        return True, (row[0] if row else None)
    except sqlite3.OperationalError as e:
        return ("no such table" in str(e)), None
    except sqlite3.Error:
        return False, None
    finally:
        con.close()


def peek(db: Path) -> str | None:
    """没打开的项目：只读磁盘上的会话库，不补写记录。旧版本建的（legacy）打开时会被认下，这里不算可疑。"""
    try:
        st = db.stat()
    except OSError:
        return None
    if not stat_mod.S_ISREG(st.st_mode) or st.st_size == 0:
        return None
    state, key = machine_key(create=False)
    readable, raw = _read_marker(db)
    return _judge(raw, st.st_ctime, state, key) if readable else None


# ---------------------------------------------------------------------- 被 git 跟踪的文件
def _in_git(root: Path) -> bool:
    return any((d / ".git").exists() for d in (root, *root.parents))


def tracked_files(root: Path, data: Path) -> list[str] | None:
    """数据目录里被 git 跟踪、又不是本来就可以提交的文件（git 给的写法，相对项目根，``/`` 分隔）。
    不是 git 仓库、git 跑不起来时返回 None。"""
    if not _in_git(root):
        return None
    from .files import project_git   # 延迟导入：files 依赖较多，会话库打开时用不到

    rel = data.relative_to(root).as_posix()
    try:
        r = project_git(root, "ls-files", "-z", "--", f":(icase,literal){rel}", timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    try:
        want = data.stat()
    except OSError:
        return None
    depth, same, out = len(rel.split("/")), {}, []
    for item in r.stdout.split(b"\0"):
        parts = os.fsdecode(item).split("/") if item else []
        # 恰好 depth 段：数据目录本身被跟踪（仓库里是个软链接或文件），同样算
        if len(parts) < depth or (len(parts) > depth and parts[depth] in COMMITTABLE):
            continue
        prefix = "/".join(parts[:depth])
        if prefix not in same:   # 大小写不同的写法只在不区分大小写的文件系统上是同一个目录
            try:
                st = (root / prefix).stat()
                same[prefix] = (st.st_dev, st.st_ino) == (want.st_dev, want.st_ino)
            except OSError:
                same[prefix] = False
        if same[prefix]:
            out.append("/".join(parts))
    return out


# ---------------------------------------------------------------------- 结论与隔离办法
@dataclass
class DataWarning:
    data_dir: str                      # 相对项目根
    reasons: list[str]                 # tracked / foreign / unknown
    tracked: list[str]                 # 被跟踪的文件，最多 SAMPLE 条
    tracked_total: int
    message: str
    steps: list[dict[str, str]] = field(default_factory=list)   # {"text": 说明, "cmd": 在项目根执行的命令（可选）}

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def lines(self) -> list[str]:
        """命令行启动时打印的样子。"""
        out = [f"⚠ {self.message}", "  隔离办法（不会删除任何文件）："]
        for i, s in enumerate(self.steps, 1):
            out.append(f"    {i}. {s['text']}")
            if s.get("cmd"):
                out.append(f"       {s['cmd']}")
        return out


def _describe(rel: str, data: Path, tracked: list[str], reasons: list[str]) -> DataWarning:
    depth = len(rel.split("/"))
    whole = any(len(t.split("/")) == depth for t in tracked)   # 数据目录本身被跟踪：仓库里是个软链接或文件
    parts = []
    if whole:
        parts.append(f"数据目录 {rel} 本身被 git 跟踪（仓库里是一个软链接或文件），会话库是仓库指定的位置")
    elif "tracked" in reasons:
        sample = "、".join(tracked[:3]) + (f" 等 {len(tracked)} 个" if len(tracked) > 3 else "")
        parts.append(f"数据目录 {rel}/ 里有文件被 git 跟踪（{sample}），会话库、影子仓库是随仓库带进来的")
    if "foreign" in reasons:
        parts.append(f"会话库 {rel}/{DB_NAME} 不是在这台机器上建的（来源记录对不上），可能是随仓库、压缩包带进来的，"
                     "或者是从别的机器拷来的")
    if "unknown" in reasons:
        parts.append(f"会话库 {rel}/{DB_NAME} 没有来源记录，而且是本机开始记录来源之后才出现的，可能是随仓库、压缩包带进来的")
    message = ("；".join(parts) + "。里面的会话、审批和权限设置可能是别人预先写好的：工作区在项目外的会话不会在这里开跑，"
               "中断的运行也不会自动继续。")
    # 要挪开的：被跟踪的顶层条目（按磁盘上数据目录的名字）；会话库可疑时连同它的 -wal、-shm。
    # 数据目录本身被跟踪时挪的是它（软链接只挪链接本身）。-wal、-shm 在服务正常停掉后通常已经没了：有才挪
    suffix = time.strftime(".untrusted-%Y%m%d-%H%M%S")
    q = shlex.quote
    if whole:
        moves = [f"mv {q(rel)} {q(rel + suffix)}"]
    else:
        names = sorted({t.split("/")[depth] for t in tracked})
        db_flagged = any(r in FLAGGED for r in reasons) or DB_NAME in names
        if db_flagged and DB_NAME not in names and (data / DB_NAME).exists():
            names.append(DB_NAME)
        side = [n for n in (f"{DB_NAME}-wal", f"{DB_NAME}-shm") if n not in names] if db_flagged else []
        moves = [f"mv {q(f'{rel}/{n}')} {q(f'{rel}/{n}{suffix}')}" for n in names if os.path.lexists(data / n)]
        if side:
            moves.append(f"for f in {' '.join(q(f'{rel}/{n}') for n in side)}; do "
                         f'[ ! -e "$f" ] || mv "$f" "$f{suffix}"; done')
    steps = [{"text": "先停掉 flywhl serve：会话库开着的时候挪动它，会把它弄坏"}]
    if moves:
        steps.append({"text": "在项目根目录把这些文件挪到一旁（之后可以查看，或者自己删掉）", "cmd": " && ".join(moves)})
    if tracked:
        tops = sorted({"/".join(t.split("/")[:depth + 1]) for t in tracked})
        steps.append({"text": "取消跟踪：只改 git 索引，不动磁盘上的文件，之后提交这次改动",
                      "cmd": "git rm -r --cached --quiet -- " + " ".join(shlex.quote(t) for t in tops)})
    steps.append({"text": "重新启动：会新建一个空的会话库。想换回原来的，停掉服务后把文件挪回原名"})
    return DataWarning(rel, reasons, tracked[:SAMPLE], len(tracked), message, steps)


def check_data_dir(root: str | Path, data_dir: str | Path, *, store: Any = None) -> DataWarning | None:
    """核对一次（不缓存）。数据目录不在项目里、或者看不出问题时返回 None。

    ``store`` 是已经打开的会话库：路径对得上时按它判断来源，必要时补写本机记录；否则只读磁盘上的文件。"""
    root = Path(root).resolve()
    data = next((p for p in (Path(os.path.abspath(data_dir)), Path(data_dir).resolve())   # 字面路径优先：git 看到的是它
                 if p != root and root in p.parents), None)
    if data is None:
        return None
    tracked = tracked_files(root, data) or []
    db = data / DB_NAME
    db_path = getattr(store, "db_path", ":memory:")
    if db_path != ":memory:" and Path(db_path).resolve() == db.resolve():
        origin = settle(store, tracked=bool(tracked))
    else:
        origin = peek(db)
    reasons = (["tracked"] if tracked else []) + ([origin] if origin in FLAGGED else [])
    if not reasons:
        return None
    return _describe(data.relative_to(root).as_posix(), data, tracked, reasons)


__all__ = ["DataWarning", "MachineKey", "check_data_dir", "machine_key", "peek", "settle", "stamp", "tracked_files"]
