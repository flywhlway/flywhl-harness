"""Workspace：Agent 的“工作现场”。

职责
----
1. **路径约束**：所有文件工具都经 ``resolve()`` 解析路径，阻止 ``../`` 穿越与符号链接逃逸。
   注意这只是“第一道门”；真正的隔离要靠沙箱（容器 / gVisor / microVM），见教程 Workspace 一章。
2. **漂移检测**：暂停或崩溃后恢复时，比对文件清单（大小 + mtime），告诉模型“暂停期间哪些文件变了”。
3. **快照与回滚**：用一个 *影子 git 仓库*（GIT_DIR 放在 ``.flywhl/shadow.git``，工作树就是工作区）
   在每次写操作前打快照。它不碰用户自己的 ``.git``，却能提供“版本 / 回滚 / 对比”的能力——
   这与 Cline、Claude Code 的 checkpoint 思路一致。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .._utils import short_hash
from ..config import ensure_data_dir

IGNORED_DIRS = {
    ".git", ".flywhl", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", "dist", "build", ".next", ".turbo", ".idea", "target",
}


IGNORED_FILES = {".DS_Store", "Thumbs.db"}
_SHA = re.compile(r"[0-9a-f]{7,64}")
log = logging.getLogger(__name__)

# git init 写进影子仓库 config 的键（不同平台、版本多几项）。别的键都可能让 git 在沙箱外执行命令：
# filter.<名字>.clean / smudge、diff.external、diff.<名字>.textconv、core.fsmonitor、include.path……
_INIT_KEYS = frozenset({
    "core.repositoryformatversion", "core.filemode", "core.bare", "core.logallrefupdates", "core.worktree",
    "core.ignorecase", "core.precomposeunicode", "core.symlinks", "extensions.objectformat", "extensions.refstorage",
})
# 有了它们，git 会去别处读配置（commondir、config.worktree）、读属性（info/attributes）或对象（alternates）
_FOREIGN_FILES = ("commondir", "config.worktree", "info/attributes", "objects/info/alternates")


class PathEscape(Exception):
    """路径逃逸出工作区。"""


class CredentialPath(PathEscape):
    """路径（跟随符号链接后）落在凭证位置：任何模式下都不读写。"""


@dataclass
class ManifestDiff:
    added: list[str]
    removed: list[str]
    modified: list[str]

    @property
    def empty(self) -> bool:
        return not (self.added or self.removed or self.modified)

    def describe(self, limit: int = 20) -> str:
        parts = []
        for label, items in (("新增", self.added), ("删除", self.removed), ("修改", self.modified)):
            if items:
                shown = ", ".join(items[:limit]) + (f" 等 {len(items)} 个" if len(items) > limit else "")
                parts.append(f"{label}：{shown}")
        return "；".join(parts) or "无变化"


class Workspace:
    def __init__(self, root: str | Path, data_dir: str | Path = ".flywhl", snapshots: bool = True):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        dd = Path(data_dir)
        self.data_dir = dd if dd.is_absolute() else self.root / dd
        ensure_data_dir(self.data_dir)
        # 一个 Harness 可以服务多个工作区（共用数据目录）：影子仓库必须按工作区分开，
        # 否则不同工作树共用同一个 index，快照与回滚会互相覆盖
        # （只有数据目录就在本工作区根下时才用固定名字；工作区是别的工作区的父目录时也要区分开）
        own = self.data_dir.resolve().parent == self.root
        git_dir = self.data_dir / ("shadow.git" if own else f"shadow-{short_hash(str(self.root))}.git")
        self.shadow = ShadowGit(self.root, git_dir) if snapshots else None

    # ------------------------------------------------------------------ 路径
    def resolve(self, path: str, *, allow_outside: bool = False) -> Path:
        """把模型给的路径解析为绝对路径，并做逃逸检查。

        ``Path.resolve()`` 会跟随符号链接，因此“工作区内的软链接指向 /etc”也会被识别为越界。
        """
        p = Path(os.path.expanduser(path))
        if not p.is_absolute():
            p = self.root / p
        p = p.resolve()
        if not allow_outside and not self.is_inside(p):
            raise PathEscape(f"路径 {path} 解析为 {p}，位于工作区 {self.root} 之外")
        return p

    def is_inside(self, path: str | Path) -> bool:
        try:
            Path(path).resolve().relative_to(self.root)
            return True
        except ValueError:
            return False

    def rel(self, path: str | Path) -> str:
        try:
            return str(Path(path).resolve().relative_to(self.root)) or "."
        except ValueError:
            return str(path)

    # ------------------------------------------------------------------ 清单与漂移
    def manifest(self, limit: int = 5000) -> dict[str, list[int]]:
        """文件清单：相对路径 → [大小, mtime_ns]。超过 limit 个文件时截断（大仓库只做抽样对比）。"""
        out: dict[str, list[int]] = {}
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
            for fn in sorted(f for f in filenames if f not in IGNORED_FILES):
                fp = Path(dirpath) / fn
                try:
                    st = fp.stat()
                except OSError:
                    continue
                out[str(fp.relative_to(self.root))] = [st.st_size, st.st_mtime_ns]
                if len(out) >= limit:
                    return out
        return out

    @staticmethod
    def fingerprint(manifest: dict[str, list[int]]) -> str:
        return short_hash(manifest)

    @staticmethod
    def diff_manifest(old: dict[str, list[int]], new: dict[str, list[int]]) -> ManifestDiff:
        added = sorted(set(new) - set(old))
        removed = sorted(set(old) - set(new))
        modified = sorted(k for k in set(old) & set(new) if old[k] != new[k])
        return ManifestDiff(added, removed, modified)


class ShadowGit:
    """影子 git 仓库：为工作区提供快照、对比与回滚，不影响用户自己的版本库。"""

    def __init__(self, work_tree: Path, git_dir: Path):
        self.work_tree = work_tree
        self.git_dir = git_dir
        self.enabled = shutil.which("git") is not None
        self._lock = asyncio.Lock()
        self.taken = 0   # 成功打过的快照数：控制台据此判断两次人工保存之间 agent 有没有打过快照
        self._vetted: tuple | None = None   # 上次核对通过时的文件状态，没变就不再核对
        self.quarantined: list[tuple[str, str]] = []   # 挪开的外来影子仓库：(新位置, 原因)

    # ------------------------------------------------------------------ 外来影子仓库
    def _state(self) -> tuple:
        def st(p: Path) -> tuple | None:
            try:
                s = os.lstat(p)
            except OSError:
                return None
            return (s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns)
        return tuple(st(p) for p in (self.git_dir, self.git_dir / "config", *(self.git_dir / f for f in _FOREIGN_FILES)))

    def _config_keys(self, cfg: Path) -> set[str] | None:
        """只解析不执行：``git config --file`` 不读别的配置文件，也不跟 include。在 / 下运行，不会发现任何仓库。"""
        env = {"PATH": os.environ.get("PATH", os.defpath), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
        r = subprocess.run(["git", "config", "--file", str(cfg), "--no-includes", "--list", "--name-only", "-z"],
                           cwd=os.sep, env=env, capture_output=True, timeout=30)
        if r.returncode != 0:
            return None
        return {k.decode("utf-8", "replace").lower() for k in r.stdout.split(b"\0") if k}

    def _foreign(self) -> str | None:
        """影子仓库不像 harness 自己建的：返回原因，否则 None。

        影子仓库放在工作区的 ``.flywhl/`` 里，仓库可以把一个现成的 ``shadow.git`` 一起提交进来：它的 config 里写一个
        clean 过滤器、``info/attributes`` 里让所有文件都过它，harness 打快照时的 ``git add -A`` 就在沙箱外替它执行命令。
        ``-c`` 只能盖住已知的键，过滤器的名字却是任意的，所以反过来核对：config 只许有 git init 写的那几个键。"""
        d = self.git_dir
        if d.is_symlink():
            return "影子仓库目录是软链接"
        if not d.exists():
            return None
        if not d.is_dir():
            return "影子仓库的位置不是目录"
        for rel in _FOREIGN_FILES:
            if os.path.lexists(d / rel):
                return f"有 {rel}"
        cfg = d / "config"
        if not os.path.lexists(cfg):
            return None   # 空目录：git init 会新写一份
        if cfg.is_symlink() or not cfg.is_file():
            return "config 不是普通文件"
        keys = self._config_keys(cfg)
        if keys is None:
            return "config 解析不了"
        extra = sorted(keys - _INIT_KEYS)
        return f"config 里有 {'、'.join(extra[:5])}" if extra else None

    def _vet(self) -> None:
        """每次调 git 之前核对影子仓库；不像自己建的就原样挪开（不删，误判时快照还在），之后新建一个。"""
        state = self._state()
        if state == self._vetted:
            return
        why = self._foreign()
        if why:
            dest = self.git_dir.with_name(f"{self.git_dir.name}.untrusted-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}")
            os.replace(self.git_dir, dest)
            self.quarantined.append((str(dest), why))
            log.warning("影子仓库 %s 不像 harness 建的（%s），已挪到 %s，改用新的影子仓库", self.git_dir, why, dest)
            state = self._state()
        self._vetted = state

    def _git(self, *args: str, check: bool = True, errors: str = "strict") -> str:
        from ..tools.shell import _clean_env   # 延迟导入：tools 依赖 runtime

        self._vet()
        # 影子仓库跑在系统沙箱外，读写的却是沙箱里的命令写过的工作区：不带密钥，不读全局配置，不跑任何 hook
        env = {
            **_clean_env(True),
            "GIT_DIR": str(self.git_dir),
            "GIT_WORK_TREE": str(self.work_tree),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        cmd = ["git", "-c", "user.name=flywhl", "-c", "user.email=flywhl@localhost", "-c", "core.autocrlf=false",
               "-c", "commit.gpgsign=false", "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}", *args]
        r = subprocess.run(cmd, cwd=self.work_tree, env=env, capture_output=True, text=True, errors=errors, timeout=60)
        if check and r.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} 失败：{r.stderr.strip()}")
        return r.stdout

    def _ensure(self) -> None:
        self._vet()   # 只有 config、没有 HEAD 的外来目录也要先挪开：git init 会沿用已有的 config
        if (self.git_dir / "HEAD").exists():
            return
        self.git_dir.mkdir(parents=True, exist_ok=True)
        self._git("init", "-q")
        info = self.git_dir / "info"
        info.mkdir(exist_ok=True)
        # 影子仓库排除自身数据目录与常见大目录；工作区自己的 .gitignore 仍然生效
        (info / "exclude").write_text("\n".join(f"{d}/" for d in sorted(IGNORED_DIRS)) + "\n")

    def _drop_gitlinks(self) -> None:
        entries = self._git("ls-files", "--stage", "-z", errors="surrogateescape").split("\0")
        links = [e.split("\t", 1)[1] for e in entries if e.startswith("160000 ")]
        if links:
            self._git("update-index", "--force-remove", "--", *links)

    def _add_all(self) -> None:
        """``git add -A``，但索引里不留 gitlink。工作区里的嵌套仓库会被收录成 gitlink，下一次 add 时 git 就进到里面跑
        ``git status``，那个进程读的是嵌套仓库自己的配置：沙箱里的命令写一个 ``core.fsmonitor``，harness 就替它在沙箱外执行了。
        ``-c`` 传不进去，git 给子模块的进程清掉了这些环境变量，所以不让 gitlink 进索引。嵌套仓库的内容本来也不在快照里。"""
        self._drop_gitlinks()   # 升级之前的版本可能留下过
        self._git("add", "-A")
        self._drop_gitlinks()

    def _snapshot_sync(self, message: str) -> str | None:
        self._ensure()
        self._add_all()
        self._git("commit", "-q", "--allow-empty", "-m", message)
        return self._git("rev-parse", "HEAD").strip()

    async def snapshot(self, message: str) -> str | None:
        """打一个快照并返回 commit sha；git 不可用时返回 None（快照是增强能力，不是硬依赖）。"""
        if not self.enabled:
            return None
        async with self._lock:
            try:
                sha = await asyncio.to_thread(self._snapshot_sync, message)
            except Exception:
                return None
            self.taken += 1
            return sha

    def _preview_sync(self, sha: str) -> dict[str, list[str]]:
        self._commit(sha)
        self._add_all()
        out: dict[str, list[str]] = {"overwritten": [], "deleted": [], "restored": []}
        for line in self._git("diff", "--cached", "--name-status", "--no-renames", sha).splitlines():
            status, _, path = line.partition("\t")
            # 方向：sha → 当前。M 会被覆盖回旧内容；A 是快照之后新增的，回滚时删掉；D 是之后删掉的，回滚时恢复
            key = {"M": "overwritten", "T": "overwritten", "A": "deleted", "D": "restored"}.get(status[:1])
            if key and path:
                out[key].append(path)
        return out

    async def preview_restore(self, sha: str) -> dict[str, list[str]]:
        """回滚到 sha 会动哪些文件（不真的回滚）。"""
        if not self.enabled:
            return {"overwritten": [], "deleted": [], "restored": []}
        async with self._lock:
            return await asyncio.to_thread(self._preview_sync, sha)

    async def commit_time(self, sha: str) -> int | None:
        if not self.enabled:
            return None
        async with self._lock:
            def run() -> int | None:
                self._commit(sha)
                out = self._git("show", "-s", "--format=%ct", sha, check=False).strip()
                return int(out) if out.isdigit() else None
            return await asyncio.to_thread(run)

    def _commit(self, sha: str) -> str:
        """校验快照编号：只收十六进制 sha，且必须是影子仓库里的 commit。sha 会原样拼进 git 参数，
        ``--output=/路径`` 这类“编号”能让 git 在任意位置写文件。"""
        if not _SHA.fullmatch(sha):
            raise ValueError(f"快照编号必须是 7–64 位十六进制 commit sha：{sha[:80]!r}")
        if self._git("cat-file", "-t", sha, check=False).strip() != "commit":
            raise ValueError(f"快照不存在：{sha}")
        return sha

    async def diff(self, sha: str) -> str:
        """快照 sha 与当前工作区的差异（unified diff）。"""
        if not self.enabled:
            return ""
        async with self._lock:
            def run() -> str:
                self._commit(sha)
                self._add_all()
                return self._git("diff", "--cached", "--no-ext-diff", "--no-textconv", sha, check=False)
            return await asyncio.to_thread(run)

    def _show_sync(self, sha: str, path: str) -> bytes | None:
        """快照里某个文件的原始字节；快照里没有这个文件时返回 None。path 是相对工作区根、``/`` 分隔的路径。"""
        self._commit(sha)
        if not (self.git_dir / "HEAD").exists():
            return None
        from ..tools.shell import _clean_env

        self._vet()

        env = {**_clean_env(True), "GIT_DIR": str(self.git_dir), "GIT_WORK_TREE": str(self.work_tree),
               "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        # 字节原样取出（不经文本解码）：CRLF、BOM、非 UTF-8 内容都要保住
        r = subprocess.run(["git", "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}",
                            "cat-file", "blob", f"{sha}:{path}"],
                           cwd=self.work_tree, env=env, capture_output=True, timeout=60)
        return r.stdout if r.returncode == 0 else None

    async def show(self, sha: str, path: str) -> bytes | None:
        """读快照 sha 里的一个文件（控制台的“读快照版本”和单文件对比用）。git 不可用时返回 None。"""
        if not self.enabled:
            return None
        async with self._lock:
            return await asyncio.to_thread(self._show_sync, sha, path)

    async def diff_file(self, sha: str, path: str, current: bytes | None) -> str:
        """单个文件：快照 sha 里的版本与 current（当前内容，None 表示已删除）的 unified diff。
        不像 ``diff`` 那样先 ``git add -A`` 整个工作区：控制台频繁打开对比标签，大仓库扛不住。"""
        import difflib

        old = await self.show(sha, path)
        if old is None and current is None:
            return ""
        if b"\0" in (old or b"")[:8192] or b"\0" in (current or b"")[:8192]:
            return f"二进制文件 a/{path} 与 b/{path} 不同\n" if old != current else ""
        a = (old or b"").decode("utf-8", "replace").splitlines(keepends=True)
        b = (current or b"").decode("utf-8", "replace").splitlines(keepends=True)
        lines = difflib.unified_diff(a, b, "/dev/null" if old is None else f"a/{path}",
                                     "/dev/null" if current is None else f"b/{path}")
        return "".join(x if x.endswith("\n") else x + "\n\\ No newline at end of file\n" for x in lines)

    async def restore(self, sha: str) -> list[str]:
        """把工作区回滚到快照 sha：恢复被修改/删除的文件，删除快照之后新增的文件。返回受影响文件。"""
        async with self._lock:
            def run() -> list[str]:
                self._commit(sha)
                self._add_all()
                changed = [x for x in self._git("diff", "--cached", "--name-only", sha).splitlines() if x]
                added = [x for x in self._git("diff", "--cached", "--name-only", "--diff-filter=A", sha).splitlines() if x]
                if self._git("ls-tree", sha).strip():   # 空快照（比如工作区里只有嵌套仓库）里没有 . 这个路径，checkout 会报错
                    self._git("checkout", sha, "--", ".")
                for rel in added:
                    p = self.work_tree / rel
                    if p.is_file():
                        p.unlink()
                self._add_all()
                self._git("commit", "-q", "--allow-empty", "-m", f"restore {sha[:10]}")
                return changed
            return await asyncio.to_thread(run)

    async def log(self, limit: int = 30, path: str | None = None) -> list[dict]:
        """最近的快照。给了 path（工作区内的相对路径）就只列改过这个文件的快照。"""
        if not self.enabled or not (self.git_dir / "HEAD").exists():
            return []
        args = ["log", f"-{limit}", "--format=%H%x09%ct%x09%s"]
        if path is not None:
            args += ["--", f":(literal){path}"]   # literal：路径里的 * ? [ 不当通配符
        async with self._lock:
            out = await asyncio.to_thread(self._git, *args, check=False)
        rows = []
        for line in out.splitlines():
            sha, ts, msg = (line.split("\t", 2) + ["", ""])[:3]
            rows.append({"sha": sha, "ts": int(ts or 0), "message": msg})
        return rows
