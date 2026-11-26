"""控制台删除的文件进项目自己的回收站：``<项目>/.flywhl/trash/<YYYYmmdd-HHMMSS>-<4位随机>/``。

- 每次删除一个条目目录：``items/<原相对路径>`` 放文件本身，``manifest.json`` 记 ``[{orig, kind, size, deleted_at}]``；
- 移动用 ``os.rename``（同一文件系统，大目录也是瞬间完成）。跨设备（EXDEV，比如项目里挂了别的盘）时，200MB 以内改为
  复制后删除，更大的直接报错，不在请求里搬几个 GB；
- 软链接移动的是链接本身，指向的文件不受影响；
- 回收站在 ``.flywhl/`` 里：快照、文件列表、索引、搜索天然都看不到它；里面的敏感文件权限改成 0600；
- 清理：项目打开时和之后每小时一次，删掉超过 7 天的条目，总量超过 2GB 时从最旧的删起；
- 恢复时 manifest 里的路径照样走路径规则校验：配置把数据目录放到项目外时，回收站不在 agent 的保护范围里，
  不能让一份被改过的 manifest 把文件“恢复”到项目外。
"""

from __future__ import annotations

import errno
import json
import os
import re
import secrets
import shutil
import stat as stat_mod
import time
from pathlib import Path
from typing import Any, Callable

TRASH_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{4}")
MAX_AGE = 7 * 24 * 3600
MAX_BYTES = 2 * 1024 ** 3
EXDEV_LIMIT = 200 * 1024 ** 2
CLEAN_EVERY = 3600.0


class TrashError(Exception):
    def __init__(self, status: int, code: str, detail: str):
        super().__init__(detail)
        self.status, self.code, self.detail = status, code, detail


def du(p: Path) -> int:
    """占用字节数（不跟随软链接）。"""
    try:
        st = p.lstat()
    except OSError:
        return 0
    if not stat_mod.S_ISDIR(st.st_mode):
        return st.st_size
    total = 0
    for dirpath, _dirs, files in os.walk(p):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


def _kind(p: Path) -> str:
    st = p.lstat()
    return "link" if stat_mod.S_ISLNK(st.st_mode) else "dir" if stat_mod.S_ISDIR(st.st_mode) else "file"


def move(src: Path, dst: Path, *, limit: int = EXDEV_LIMIT, rename: Callable[[Path, Path], None] = os.rename) -> None:
    """rename；跨设备时在上限内复制后删除。软链接按链接本身处理。"""
    try:
        rename(src, dst)
        return
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
    size = du(src)
    if size > limit:
        raise TrashError(413, "exdev_too_large",
                         f"{src.name} 在另一个磁盘上，超过 {limit // 1024 // 1024}MB，不能移进回收站：请在终端里处理")
    if src.is_symlink() or not src.is_dir():
        shutil.copy2(src, dst, follow_symlinks=False)
        src.unlink()
    else:
        shutil.copytree(src, dst, symlinks=True)
        shutil.rmtree(src)


class Trash:
    def __init__(self, root: str | Path, *, clock: Callable[[], float] = time.time, max_age: float = MAX_AGE,
                 max_bytes: int = MAX_BYTES, exdev_limit: int = EXDEV_LIMIT,
                 sensitive: Callable[[str], str | None] = lambda _p: None,
                 rename: Callable[[Path, Path], None] = os.rename):
        self.root = Path(root).resolve()
        self.dir = self.root / ".flywhl" / "trash"
        self.clock = clock
        self.max_age, self.max_bytes, self.exdev_limit = max_age, max_bytes, exdev_limit
        self.sensitive = sensitive
        self.rename = rename
        self._cleaned_at: float | None = None

    def _check_dir(self) -> None:
        """``.flywhl/`` 和回收站目录都不能是软链接：它们可能是随仓库带进来的，删除的文件会顺着链接挪到项目外。"""
        for p in (self.dir.parent, self.dir):
            if p.is_symlink():
                raise TrashError(409, "unsafe", f"{p.relative_to(self.root).as_posix()} 是软链接，回收站不能用")

    # ------------------------------------------------------------------ 放入
    def put(self, items: list[tuple[str, Path]]) -> tuple[str, list[dict[str, Any]]]:
        """把 (相对路径, 绝对路径) 逐个移进同一个回收站条目，返回 (条目 id, 每项结果)。"""
        self._check_dir()
        now = self.clock()
        tid = time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + "-" + secrets.token_hex(2)
        base = self.dir / tid
        (base / "items").mkdir(parents=True, exist_ok=False)
        os.chmod(base, 0o700)
        manifest: list[dict[str, Any]] = []
        results: list[dict[str, Any]] = []
        for rel, p in items:
            try:
                kind, size = _kind(p), du(p)
                dest = base / "items" / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                move(p, dest, limit=self.exdev_limit, rename=self.rename)
                self._lock_sensitive(dest, rel)
                manifest.append({"orig": rel, "kind": kind, "size": size, "deleted_at": now})
                results.append({"path": rel, "ok": True, "kind": kind, "size": size})
            except TrashError as e:
                results.append({"path": rel, "ok": False, "code": e.code, "detail": e.detail})
            except OSError as e:
                results.append({"path": rel, "ok": False, "code": "os_error", "detail": e.strerror or str(e)})
        if manifest:
            self._write_manifest(base, manifest)
        else:
            shutil.rmtree(base, ignore_errors=True)
        return tid, results

    def _lock_sensitive(self, dest: Path, rel: str) -> None:
        targets = [(dest, rel)]
        if dest.is_dir() and not dest.is_symlink():
            for dirpath, _dirs, files in os.walk(dest):
                for f in files:
                    full = Path(dirpath) / f
                    targets.append((full, f"{rel}/{full.relative_to(dest).as_posix()}"))
        for full, r in targets:
            if not full.is_symlink() and full.is_file() and self.sensitive(r):
                os.chmod(full, 0o600)

    @staticmethod
    def _write_manifest(base: Path, manifest: list[dict[str, Any]]) -> None:
        tmp = base / "manifest.json.tmp"
        tmp.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, base / "manifest.json")

    # ------------------------------------------------------------------ 查看与恢复
    def _entry_dir(self, tid: str) -> Path:
        if not TRASH_ID.fullmatch(tid or ""):
            raise TrashError(400, "invalid", "回收站条目 id 无效")
        d = self.dir / tid
        if not (d / "manifest.json").is_file():
            raise TrashError(404, "not_found", f"回收站里没有 {tid}")
        return d

    def manifest(self, tid: str) -> list[dict[str, Any]]:
        try:
            data = json.loads((self._entry_dir(tid) / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise TrashError(500, "corrupt", f"回收站条目 {tid} 的清单损坏") from None
        return [x for x in data if isinstance(x, dict) and isinstance(x.get("orig"), str)]

    def list(self) -> list[dict[str, Any]]:
        out = []
        self._check_dir()
        if not self.dir.is_dir():
            return out
        for d in sorted(self.dir.iterdir(), reverse=True):
            if not TRASH_ID.fullmatch(d.name):
                continue
            try:
                items = self.manifest(d.name)
            except TrashError:
                continue
            out.append({"id": d.name, "deleted_at": max((x.get("deleted_at", 0) for x in items), default=0),
                        "items": items, "size": sum(int(x.get("size") or 0) for x in items)})
        return out

    def restore(self, tid: str, *, conflict: str, check: Callable[[str], tuple[str, Path]],
                only: list[str] | None = None,
                guard: Callable[[Path, Path, str], None] | None = None) -> list[dict[str, Any]]:
        """按 manifest 放回原处。``check`` 是结构操作的路径校验（返回规范化路径和目标）；同名已存在时按 conflict 处理。

        ``guard(src, dest, label)`` 在换名恢复时核对目录里的凭证文件到了新名字下仍受保护（不通过就抛错，条目留在回收站）。"""
        if conflict not in ("rename", "fail"):
            raise TrashError(400, "invalid", 'conflict 只能是 "rename" 或 "fail"')
        self._check_dir()
        base = self._entry_dir(tid)
        if base.is_symlink() or base.resolve().parent != self.dir.resolve():
            raise TrashError(400, "invalid", "回收站条目不是普通目录")
        items_dir = os.path.realpath(base / "items")
        manifest = self.manifest(tid)
        left, results = [], []
        for item in manifest:
            orig = item["orig"]
            if only is not None and orig not in only:
                left.append(item)
                continue
            src = base / "items" / orig
            try:
                rel, dest = check(orig)
                if not os.path.lexists(src):
                    raise TrashError(404, "not_found", f"回收站里已经没有 {orig}")
                # 条目里路径中间的一段可能被换成了软链接：源头必须真的在这个条目里，不能从项目外挪东西进来
                if not (os.path.realpath(src.parent) + os.sep).startswith(items_dir + os.sep):
                    raise TrashError(400, "invalid", f"回收站里的 {orig} 指向条目之外")
                if os.path.lexists(dest):
                    if conflict == "fail":
                        raise TrashError(409, "exists", f"{rel} 已存在")
                    dest = free_name(dest)
                    if guard is not None:
                        guard(src, dest, rel)
                dest.parent.mkdir(parents=True, exist_ok=True)
                move(src, dest, limit=self.exdev_limit, rename=self.rename)
                results.append({"path": orig, "ok": True, "to": dest.relative_to(self.root).as_posix()})
            except TrashError as e:
                left.append(item)
                results.append({"path": orig, "ok": False, "code": e.code, "detail": e.detail})
            except OSError as e:
                left.append(item)
                results.append({"path": orig, "ok": False, "code": "os_error", "detail": e.strerror or str(e)})
            except Exception as e:   # 路径校验失败（FileError）：照样按条目报告
                left.append(item)
                results.append({"path": orig, "ok": False, "code": getattr(e, "code", "invalid"),
                                "detail": getattr(e, "detail", str(e))})
        if left:
            self._write_manifest(base, left)
        else:
            shutil.rmtree(base, ignore_errors=True)
        return results

    def purge(self, tid: str) -> int:
        """永久删除一个条目（界面上要二次确认）。返回释放的字节数。"""
        self._check_dir()
        base = self._entry_dir(tid)
        if base.resolve().parent != self.dir.resolve():   # 条目目录本身被换成了软链接：不跟着删
            raise TrashError(400, "invalid", "回收站条目不是普通目录")
        size = du(base)
        shutil.rmtree(base)
        return size

    # ------------------------------------------------------------------ 清理
    def maybe_clean(self) -> list[str]:
        now = self.clock()
        if self._cleaned_at is not None and now - self._cleaned_at < CLEAN_EVERY:
            return []
        self._cleaned_at = now
        return self.clean()

    def clean(self) -> list[str]:
        """删掉超过 7 天的条目；总量还超过 2GB 时从最旧的删起。返回删掉的条目 id。"""
        if self.dir.parent.is_symlink() or self.dir.is_symlink() or not self.dir.is_dir():
            return []
        now = self.clock()
        entries = []
        for d in sorted(self.dir.iterdir()):
            if not TRASH_ID.fullmatch(d.name) or d.is_symlink() or not d.is_dir():
                continue
            try:
                items = self.manifest(d.name)
                at = max((x.get("deleted_at", 0) for x in items), default=0)
                size = sum(int(x.get("size") or 0) for x in items)   # 按删除的内容算，不算 manifest 本身
            except TrashError:
                at, size = d.stat().st_mtime, du(d)
            entries.append([d, at, size])
        removed = []
        for e in list(entries):
            if now - e[1] > self.max_age:
                shutil.rmtree(e[0], ignore_errors=True)
                removed.append(e[0].name)
                entries.remove(e)
        total = sum(e[2] for e in entries)
        for e in sorted(entries, key=lambda e: e[1]):
            if total <= self.max_bytes:
                break
            shutil.rmtree(e[0], ignore_errors=True)
            removed.append(e[0].name)
            total -= e[2]
        return removed


def free_name(dest: Path) -> Path:
    """``a.txt`` 已存在时依次试 ``a (restored).txt``、``a (restored 2).txt``……"""
    stem, suffix = dest.stem, dest.suffix   # pathlib 把 .env 整个当作 stem，不会切成空名字加后缀
    for i in range(1, 1000):
        tag = "restored" if i == 1 else f"restored {i}"
        cand = dest.with_name(f"{stem} ({tag}){suffix}")
        if not os.path.lexists(cand):
            return cand
    raise TrashError(409, "exists", f"{dest.name} 的同名文件太多")


__all__ = ["Trash", "TrashError", "TRASH_ID", "du", "free_name", "move"]
