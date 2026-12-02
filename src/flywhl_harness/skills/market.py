"""插件市场：添加、更新、移除、浏览，以及从市场装插件。

市场是一个带 ``.claude-plugin/marketplace.json`` 的目录或 git 仓库（Claude Code 的格式）。来源：

- 本地目录：就地引用，不复制；
- ``owner/repo``：GitHub（https）；
- ``https://…`` 的 git 地址；``file://`` 只在用户自己添加时可用（测试、内网镜像）；
- 都可以带 ``#ref``（分支、标签或提交）。

键是本地别名（默认取 marketplace.json 的 name），重名拒绝。``local``、``official``、``anthropic*``、``claude-*`` 是保留名，
只有 GitHub 上 ``anthropics/*`` 的市场能用：第三方市场不能靠起名冒充官方。

条目来源只认：以 ``./`` 开头、不出市场目录的相对路径；``github``；``url``（https）；``git-subdir``（https，子目录不出仓库）。
``sha`` 会锁定并核对。npm、压缩包、命令等来源拒绝。

git 一律加固：不读全局与系统配置、不跑 hook、不检出链接、不弹凭据输入、只放行 https（用户添加的 file://
市场另外放行 file），对象做 fsck；先 ``ls-tree`` 查模式与大小（链接、子模块拒绝）再检出，检出后删掉 ``.git``；
下载过程中每 0.5 秒看一次目录大小，超过上限或超时就终止。
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import plugins as pl
from .plugins import NAME_RE, PluginError, Registry
from .spec import read_regular

FORMAT = 1
MAX_DOWNLOAD = 200 * 1024 * 1024
GIT_TIMEOUT = 120.0
_REPO = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}")
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
_SHA = re.compile(r"[0-9a-f]{40}")
_RESERVED = re.compile(r"local|official|anthropic.*|claude-.*")
_COMMITISH = re.compile(r"[0-9a-fA-F]{7,40}")    # 像提交号的 ref（缩写或完整）


def _upstream_ref(ref: str) -> bool:
    """这个 ref 只能由仓库自己的维护者建：不是提交号，也不落进 GitHub 为每个 PR 建的 refs/pull/*（内容来自任何人）。
    git 取短名时按 refs/%s、refs/tags/%s、refs/heads/%s… 补全，pull/1/head 会补成 refs/pull/1/head。"""
    if _COMMITISH.fullmatch(ref):
        return False
    parts = ref.split("/")
    if parts[0] == "refs":
        return len(parts) > 2 and parts[1] in ("heads", "tags")
    return parts[0] != "pull"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def markets_path() -> Path:
    return pl.plugins_dir() / "marketplaces.json"


def markets_dir() -> Path:
    return pl.plugins_dir() / "marketplaces"


# ====================================================================== 来源解析
def parse_source(text: str) -> dict[str, Any]:
    """用户输入的市场来源 → ``{"type": "dir"|"git", ...}``。"""
    raw = text.strip()
    ref = None
    if "#" in raw and not raw.startswith("/"):
        raw, ref = raw.split("#", 1)
        if not _REF.fullmatch(ref) or ".." in ref:
            raise PluginError(f"ref {ref!r} 不合格")
    if _REPO.fullmatch(raw) and raw.partition("/")[2].strip(".") and not Path(raw).expanduser().exists():
        return {"type": "git", "url": f"https://github.com/{raw}.git", "repo": raw, "ref": ref}
    if raw.startswith(("https://", "file://")):
        _check_url(raw, allow_file=True)
        return {"type": "git", "url": raw, "ref": ref}
    if "://" in raw or raw.startswith("git@"):
        raise PluginError(f"只支持 https:// 与 file:// 的 git 地址：{raw}")
    p = Path(raw).expanduser()
    if not p.is_dir():
        raise PluginError(f"{raw} 不是目录，也不是 owner/repo 或 https 地址")
    return {"type": "dir", "path": str(p.resolve())}


def _check_url(url: str, *, allow_file: bool) -> None:
    """``.``、``..`` 路径段、百分号编码和反斜杠一律拒绝：urlparse 看到的路径和 git 实际访问的路径不能有两种读法
    （``https://github.com/anthropics/../evil/x.git`` 在 urlparse 眼里属于 anthropics，git 访问的却是 evil）。"""
    if any(ch in url for ch in "%\\") or any(ord(ch) < 0x21 or ord(ch) == 0x7f for ch in url):
        raise PluginError(f"地址里不能有百分号编码、反斜杠或空白：{url}")
    u = urlparse(url)
    if any(seg in (".", "..") for seg in u.path.split("/")):
        raise PluginError(f"地址的路径里不能有 . 或 .. 段：{url}")
    if u.scheme == "file" and allow_file:
        return
    if u.scheme != "https" or not u.hostname:
        raise PluginError(f"只接受 https 地址：{url}")
    if u.username or u.password or "@" in (u.netloc or ""):
        raise PluginError("地址里不能带账号密码：私有仓库请先在本机克隆，再按目录添加")


_GITHUB_PATH = re.compile(r"/([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9._-]{1,100}?)(?:\.git)?/?")


def _github_owner(source: dict[str, Any]) -> str | None:
    """来源是不是 GitHub 上某个 owner 的仓库：只认严格的 ``/<owner>/<repo>(.git)`` 形式，用来判定保留名。"""
    if source.get("repo"):
        owner, _, repo = str(source["repo"]).partition("/")
        return owner.lower() if _REPO.fullmatch(str(source["repo"])) and repo.strip(".") else None
    url = str(source.get("url") or "")
    try:
        _check_url(url, allow_file=False)
    except PluginError:
        return None
    u = urlparse(url)
    m = _GITHUB_PATH.fullmatch(u.path)
    if u.hostname != "github.com" or u.port not in (None, 443) or u.query or u.fragment or m is None or not m.group(2).strip("."):
        return None
    return m.group(1).lower()


PIN_MIN_GIT = (2, 37)      # http.curloptResolve 从 2.37 起才有


def git_version(text: str) -> tuple[int, int]:
    m = re.search(r"git version (\d+)\.(\d+)", text)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def public_pin(url: str) -> list[str]:
    """市场条目的地址由市场作者决定：解析主机名，落到回环、私网、链路本地、保留地址就拒绝（不让第三方市场借本机的
    git 去访问内网），并用 ``http.curloptResolve`` 钉住解析结果，防 DNS 重绑定。重定向本来就关着。
    用户自己添加的市场不受这条限制（内网镜像是正当用法）。"""
    u = urlparse(url)
    host, port = u.hostname or "", u.port or 443
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as e:
        raise PluginError(f"解析不了 {host}：{e}") from None
    addrs = sorted({str(i[4][0]) for i in infos})
    for a in addrs:
        ip = ipaddress.ip_address(a.split("%")[0])
        if not ip.is_global:
            raise PluginError(f"市场条目的地址 {host} 解析到内网或保留地址 {a}：条目只能指向公网上的仓库")
    if not addrs:
        raise PluginError(f"解析不了 {host}")
    first = addrs[0]
    return ["-c", f"http.curloptResolve={host}:{port}:{f'[{first}]' if ':' in first else first}"]


def check_alias(alias: str, source: dict[str, Any]) -> None:
    if not NAME_RE.fullmatch(alias):
        raise PluginError(f"市场别名 {alias!r} 不合格：只能用小写字母、数字和短横线")
    if _RESERVED.fullmatch(alias) and _github_owner(source) != "anthropics":
        raise PluginError(f"{alias} 是保留名，只有 GitHub 上 anthropics/* 的市场能用：换个别名（--name）")
    if _RESERVED.fullmatch(alias) and source.get("ref") and not _upstream_ref(str(source["ref"])):
        # GitHub 允许经上游仓库按提交号取到 fork 网络里的提交，PR 的 refs/pull/* 也是别人推的：取到的未必是 anthropics
        # 的内容。分支、标签由上游维护者建，fork 冒充不了
        raise PluginError(f"{alias} 是保留名：保留名的市场只能按分支或标签取，不能按提交号或 PR 引用（pull/…）取"
                          "（换个别名就可以）")


# ====================================================================== git（加固）
def _git_env(tmp: Path) -> dict[str, str]:
    askpass = tmp / "askpass.sh"
    if not askpass.exists():
        askpass.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(askpass, 0o700)
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp), "LANG": "C", "LC_ALL": "C",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
            "GIT_LFS_SKIP_SMUDGE": "1", "GIT_ASKPASS": str(askpass), "SSH_ASKPASS": str(askpass)}


def _git_cfg(allow_file: bool) -> list[str]:
    out = ["-c", "core.hooksPath=/dev/null", "-c", "core.symlinks=false", "-c", "core.fsmonitor=false",
           "-c", "protocol.allow=never", "-c", "protocol.https.allow=always", "-c", "transfer.fsckObjects=true",
           "-c", "credential.helper=", "-c", "http.followRedirects=false", "-c", "submodule.recurse=false",
           "-c", "init.defaultBranch=main"]
    if allow_file:
        out += ["-c", "protocol.file.allow=always"]
    return out


def _du(p: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(p):
        for f in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(dirpath, f)).st_size
    return total


async def _run(args: list[str], *, cwd: Path, env: dict[str, str], watch: Path | None = None,
               deadline: float | None = None) -> str:
    proc = await asyncio.create_subprocess_exec(*args, cwd=cwd, env=env, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                start_new_session=True)
    comm = asyncio.ensure_future(proc.communicate())
    try:
        while not comm.done():
            await asyncio.wait({comm}, timeout=0.5)
            if deadline is not None and time.monotonic() > deadline:
                raise PluginError(f"git 超过 {int(GIT_TIMEOUT)} 秒没完成，已终止")
            if watch is not None and _du(watch) > MAX_DOWNLOAD:
                raise PluginError(f"下载超过 {MAX_DOWNLOAD // (1024 * 1024)}MB，已终止")
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(comm, 5)
        raise
    out, err = comm.result()
    if proc.returncode != 0:
        sub = next((a for a in args[1:] if a in ("init", "fetch", "rev-parse", "ls-tree", "checkout")), "")
        raise PluginError(f"git {sub} 失败：{err.decode('utf-8', 'replace').strip()[:400]}")
    return out.decode("utf-8", "replace")


async def git_fetch(url: str, dest: Path, *, ref: str | None = None, sha: str | None = None,
                    allow_file: bool = False, public_only: bool = False) -> str:
    """把 ``url`` 的一个提交取到 ``dest``（必须不存在），返回提交号。检出之后删掉 ``.git``。
    ``public_only``：市场条目的地址，只许指向公网（见 ``public_pin``）。"""
    _check_url(url, allow_file=allow_file)
    pin = public_pin(url) if public_only else []
    if ref is not None and (not _REF.fullmatch(ref) or ".." in ref):
        raise PluginError(f"ref {ref!r} 不合格")
    if sha is not None and not _SHA.fullmatch(sha):
        raise PluginError(f"sha {sha!r} 必须是 40 位小写十六进制")
    git = shutil.which("git")
    if git is None:
        raise PluginError("没有找到 git")
    work = dest.parent / f".git-{secrets.token_hex(4)}"
    work.mkdir(parents=True, mode=0o700)
    env = _git_env(work)
    cfg = [*_git_cfg(allow_file), *pin]
    deadline = time.monotonic() + GIT_TIMEOUT
    made = False
    try:
        if pin and git_version(await _run([git, "--version"], cwd=work, env=env, deadline=deadline)) < PIN_MIN_GIT:
            # 旧 git 不认 http.curloptResolve，会悄悄忽略它：钉不住解析结果就不拉
            raise PluginError(f"git 低于 {'.'.join(map(str, PIN_MIN_GIT))}，钉不住市场条目地址的解析结果（防 DNS 重绑定）："
                              "升级 git 后再装这个条目")
        dest.mkdir(mode=0o700)       # 已存在就报错：不往别人的目录里拉，出错时也只删自己建的
        made = True
        await _run([git, *cfg, "init", "-q", str(dest)], cwd=work, env=env, deadline=deadline)
        target = sha or ref or "HEAD"
        await _run([git, *cfg, "-C", str(dest), "fetch", "-q", "--depth", "1", "--no-tags", "--no-recurse-submodules",
                    "--", url, target], cwd=work, env=env, watch=dest, deadline=deadline)
        commit = (await _run([git, *cfg, "-C", str(dest), "rev-parse", "FETCH_HEAD^{commit}"], cwd=work, env=env,
                             deadline=deadline)).strip()
        if sha is not None and commit != sha:
            raise PluginError(f"取到的提交是 {commit}，和锁定的 sha {sha} 对不上")
        listing = await _run([git, *cfg, "-C", str(dest), "ls-tree", "-r", "-l", "-z", "FETCH_HEAD"], cwd=work, env=env,
                             deadline=deadline)
        _check_listing(listing)
        await _run([git, *cfg, "-C", str(dest), "checkout", "-q", "--detach", "FETCH_HEAD"], cwd=work, env=env,
                   deadline=deadline)
        shutil.rmtree(dest / ".git")
        return commit
    except BaseException:
        if made:
            shutil.rmtree(dest, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _check_listing(listing: str) -> None:
    total = count = 0
    for line in filter(None, listing.split("\0")):
        meta, _, path = line.partition("\t")
        parts = meta.split()
        if len(parts) < 4:
            continue
        mode, size = parts[0], parts[3]
        if mode == "120000":
            raise PluginError(f"仓库里有链接：{path}")
        if mode == "160000":
            raise PluginError(f"仓库里有子模块：{path}（不支持）")
        if size.isdigit():
            if int(size) > pl.MAX_FILE:
                raise PluginError(f"{path} 超过 {pl.MAX_FILE // (1024 * 1024)}MB")
            total += int(size)
        count += 1
    if count > 5 * pl.MAX_FILES or total > MAX_DOWNLOAD:
        raise PluginError("仓库太大：文件数或总大小超过上限")


# ====================================================================== 市场记录
def _load() -> dict[str, dict[str, Any]]:
    p = markets_path()
    if not p.exists():
        return {}
    raw = json.loads(read_regular(p, pl.MAX_JSON).decode("utf-8"))
    if not isinstance(raw, dict) or raw.get("format") != FORMAT or not isinstance(raw.get("marketplaces"), dict):
        raise PluginError(f"{p} 格式不对")
    return raw["marketplaces"]


def _save(markets: dict[str, dict[str, Any]]) -> None:
    from ..tools.fs import atomic_write_bytes

    pl.plugins_dir().mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_write_bytes(markets_path(), json.dumps({"format": FORMAT, "marketplaces": markets}, ensure_ascii=False,
                                                  indent=2, sort_keys=True).encode("utf-8"))


def market_root(rec: dict[str, Any]) -> Path:
    if rec["source"]["type"] == "dir":
        return Path(rec["source"]["path"])
    p = (pl.plugins_dir() / rec["path"]).resolve()
    if markets_dir().resolve() not in p.parents:
        raise PluginError(f"市场目录 {rec['path']} 不在 marketplaces 下")
    return p


def read_market(root: Path) -> dict[str, Any]:
    p = root / ".claude-plugin" / "marketplace.json"
    if not p.is_file() or p.is_symlink():
        raise PluginError(f"{root} 里没有 .claude-plugin/marketplace.json")
    try:
        data = json.loads(read_regular(p, 4 * 1024 * 1024).decode("utf-8"))
    except (OSError, ValueError) as e:
        raise PluginError(f"读不了 marketplace.json：{e}") from None
    if not isinstance(data, dict) or not isinstance(data.get("plugins"), list):
        raise PluginError("marketplace.json 缺 plugins 列表")
    if not isinstance(data.get("name"), str) or not NAME_RE.fullmatch(data["name"]):
        raise PluginError(f"marketplace.json 的 name {data.get('name')!r} 不合格")
    return data


async def add(source_text: str, *, alias: str | None = None) -> dict[str, Any]:
    source = parse_source(source_text)
    markets = _load()
    if source["type"] == "dir":
        data = read_market(Path(source["path"]))
        name = alias or data["name"]
        check_alias(name, source)
        if name in markets:
            raise PluginError(f"已经有叫 {name} 的市场：换个别名（--name）")
        markets[name] = {"source": source, "name": data["name"], "added_at": _now(), "updated_at": _now()}
        _save(markets)
        return {"alias": name, **markets[name]}
    tmp_root = markets_dir()
    tmp_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = tmp_root / f".new-{secrets.token_hex(4)}"
    commit = await git_fetch(source["url"], tmp, ref=source.get("ref"), allow_file=True)
    try:
        data = read_market(tmp)
        name = alias or data["name"]
        check_alias(name, source)
        markets = _load()
        if name in markets:
            raise PluginError(f"已经有叫 {name} 的市场：换个别名（--name）")
        final = tmp_root / name
        if final.exists():
            shutil.rmtree(final)
        os.rename(tmp, final)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    markets[name] = {"source": source, "name": data["name"], "path": final.relative_to(pl.plugins_dir()).as_posix(),
                     "commit": commit, "added_at": _now(), "updated_at": _now()}
    _save(markets)
    return {"alias": name, **markets[name]}


async def refresh(alias: str) -> dict[str, Any]:
    """重新取市场（git 来源）；本地目录的市场是就地引用，不用取。"""
    markets = _load()
    rec = markets.get(alias)
    if rec is None:
        raise PluginError(f"没有叫 {alias} 的市场")
    if rec["source"]["type"] == "dir":
        read_market(Path(rec["source"]["path"]))
        return {"alias": alias, "status": "in_place", **rec}
    tmp = markets_dir() / f".new-{secrets.token_hex(4)}"
    commit = await git_fetch(rec["source"]["url"], tmp, ref=rec["source"].get("ref"), allow_file=True)
    try:
        read_market(tmp)
        final = market_root(rec)
        old = final.with_name(f".old-{secrets.token_hex(4)}")
        if final.exists():
            os.rename(final, old)
        os.rename(tmp, final)
        shutil.rmtree(old, ignore_errors=True)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    rec.update(commit=commit, updated_at=_now())
    _save(markets)
    return {"alias": alias, "status": "updated", **rec}


def remove(alias: str, *, registry: Registry | None = None) -> dict[str, Any]:
    markets = _load()
    rec = markets.get(alias)
    if rec is None:
        raise PluginError(f"没有叫 {alias} 的市场")
    used = sorted(pid for pid, r in (registry or Registry()).load().items() if r.get("marketplace") == alias)
    if used:
        raise PluginError(f"还有从 {alias} 装的插件：{'、'.join(used)}。先卸载它们")
    markets.pop(alias)
    _save(markets)
    if rec["source"]["type"] == "git":
        with contextlib.suppress(PluginError, OSError):
            shutil.rmtree(market_root(rec))
    return {"alias": alias, **rec}


def listing() -> list[dict[str, Any]]:
    return [{"alias": a, **r} for a, r in sorted(_load().items())]


def browse(alias: str, *, registry: Registry | None = None) -> list[dict[str, Any]]:
    rec = _load().get(alias)
    if rec is None:
        raise PluginError(f"没有叫 {alias} 的市场")
    data = read_market(market_root(rec))
    installed = (registry or Registry()).load()
    out = []
    for e in data["plugins"]:
        if not isinstance(e, dict) or not isinstance(e.get("name"), str):
            continue
        pid = f"{e['name']}@{alias}"
        r = installed.get(pid)
        out.append({"id": pid, "name": e["name"], "description": str(e.get("description") or "")[:500],
                    "version": e.get("version"), "source": _describe_source(e.get("source")),
                    "installed": r is not None, "enabled": bool(r and r.get("enabled"))})
    return out


def _describe_source(src: Any) -> str:
    if isinstance(src, str):
        return src
    if isinstance(src, dict):
        return f"{src.get('source')}:{src.get('repo') or src.get('url') or ''}{'/' + src['path'] if src.get('path') else ''}"
    return repr(src)


# ====================================================================== 从市场装
def _entry(alias: str, name: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    rec = _load().get(alias)
    if rec is None:
        raise PluginError(f"没有叫 {alias} 的市场")
    data = read_market(market_root(rec))
    for e in data["plugins"]:
        if isinstance(e, dict) and e.get("name") == name:
            return rec, data, e
    raise PluginError(f"市场 {alias} 里没有 {name}")


async def fetch_entry(rec: dict[str, Any], data: dict[str, Any], entry: dict[str, Any], tmp: Path) -> Path:
    """把条目指向的插件放到 ``tmp`` 下（相对路径的就地返回市场里的目录），返回插件根目录。"""
    src = entry.get("source")
    root = market_root(rec)
    if isinstance(src, str):
        base = (data.get("metadata") or {}).get("pluginRoot") or "./"
        if not src.startswith("./") or not str(base).startswith("./"):
            raise PluginError(f"条目 {entry['name']} 的相对路径必须以 ./ 开头")
        p = (root / str(base) / src).resolve()
        if root.resolve() not in p.parents:
            raise PluginError(f"条目 {entry['name']} 的路径出了市场目录")
        return p
    if not isinstance(src, dict):
        raise PluginError(f"条目 {entry['name']} 没有来源")
    kind = src.get("source")
    ref, sha = src.get("ref"), src.get("sha")
    if kind == "github":
        repo = str(src.get("repo") or "")
        if not _REPO.fullmatch(repo) or not repo.partition("/")[2].strip("."):
            raise PluginError(f"条目 {entry['name']} 的 repo {repo!r} 不合格")
        url = f"https://github.com/{repo}.git"
    elif kind in ("url", "git-subdir"):
        url = str(src.get("url") or "")
        _check_url(url, allow_file=False)     # 条目只认 https：市场作者不能指向这台机器上的路径
    else:
        raise PluginError(f"不支持的插件来源 {kind!r}（支持相对路径、github、url、git-subdir）")
    dest = tmp / "repo"
    await git_fetch(url, dest, ref=ref, sha=sha, public_only=True)
    if kind == "git-subdir":
        sub = str(src.get("path") or "").strip("/")
        p = (dest / sub).resolve()
        if not sub or ".." in Path(sub).parts or dest.resolve() not in p.parents:
            raise PluginError(f"条目 {entry['name']} 的 path 不合格")
        return p
    return dest


async def install(alias: str, name: str, *, registry: Registry | None = None) -> dict[str, Any]:
    rec, data, entry = _entry(alias, name)
    with _scratch() as tmp:
        src = await fetch_entry(rec, data, entry, tmp)
        return pl.install(src, alias=alias, entry=entry, registry=registry,
                          source={"type": "marketplace", "marketplace": alias, "entry": _describe_source(entry.get("source"))})


async def update(pid: str, *, registry: Registry | None = None) -> dict[str, Any]:
    """按安装记录里的来源重新取：市场的按市场当前的条目，本地直装的按原目录。"""
    reg = registry or Registry()
    rec = reg.get(pid)
    src = rec.get("source") or {}
    if src.get("type") == "path":
        return pl.update_from(pid, Path(src["path"]), registry=reg)
    mrec, data, entry = _entry(rec["marketplace"], rec["name"])
    with _scratch() as tmp:
        root = await fetch_entry(mrec, data, entry, tmp)
        return pl.update_from(pid, root, entry=entry, registry=reg)


@contextlib.contextmanager
def _scratch():
    base = pl.plugins_dir() / "tmp"
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    d = base / secrets.token_hex(6)
    d.mkdir(mode=0o700)
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


__all__ = ["add", "browse", "check_alias", "fetch_entry", "git_fetch", "install", "listing", "parse_source", "read_market",
           "refresh", "remove", "update"]
