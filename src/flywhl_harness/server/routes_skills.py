"""「技能」页的接口：技能目录、用户技能的增删改、插件的确认与启停、插件市场。

挂在 ``/api`` 与 ``/api/p/{pid}`` 下。技能目录跟着项目走（项目技能、工作区信任各不相同）；插件与市场是用户级的，
两处看到的一样。插件的安装记录变了，项目池的配置监视会在空闲时重建 Harness，hook 与 MCP 随之生效；停用即时生效。

- **用户技能**写在 ``~/.flywhl/skills/<名字>/SKILL.md``，带版本（etag）防覆盖：新建给 ``base = ""``；
  先按 frontmatter 解析一遍，读不懂的不落盘；不收密钥（技能正文会进上下文发给模型供应商）；
  新增的 ``allowed-tools`` 是预授权，要像配置页的放宽项一样回传摘要确认；删除是移进回收目录；
- **启用插件就是确认**：回传确认页上的摘要，服务端核对一致才启用（与 ``flywhl plugin enable`` 相同）；
- **策略**与配置页一致：``readonly``（``--no-token``）全部只读；``safe``（对外监听且没开终端）不能安装、启用、
  更新插件，不能添加、刷新市场，不能写用户技能（插件的 hook 与 MCP、技能的预授权都等于在本机执行命令）；
  停用、卸载、删除这类收紧的操作照样能做，只有一个例外：停用、卸载启用着且带 hook 的插件会拆掉它的 hook
  （可能是守卫），按放宽处理（见 ``plugins.guards``）；
- 同步的文件操作放进线程；插件与市场的写操作串行执行。
"""

from __future__ import annotations

import asyncio
import os
import secrets
import shutil
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .. import config_edit as ce
from ..memory.tool import secret_reason
from ..runtime.manager import Harness
from ..skills import market as mk
from ..skills import plugins as pl
from ..skills.catalog import discover, state_dir, usage, user_commands_dir, user_skills_dir
from ..skills.plugins import PluginError
from ..skills.spec import MAX_NAME, MAX_SKILL_BYTES, NAME_RE, etag_of, parse_skill, read_regular
from ..skills.tool import support_files

READONLY_TEXT = "控制台没有访问令牌（--no-token）：技能与插件只能查看"
SAFE_TEXT = ("控制台对外监听且没有开集成终端：安装、启用、更新插件，添加市场和编辑用户技能不能在这里做"
             "（插件的 hook 与 MCP、技能的预授权都等于在本机执行命令）。停用和卸载照样可以，"
             "带 hook 的插件除外：停用它就是拆掉它的 hook（可能是守卫），与删除配置里的 hook 一样算放宽")

_OPS = asyncio.Lock()     # 插件与市场的写操作：两个标签页同时装同一个市场，不能交错着写目录


class SkillBody(BaseModel):
    content: str
    base: str                 # 读到时的 etag；新建给 ""
    confirm: str | None = None


class InstallBody(BaseModel):
    source: str               # 本机目录（绝对路径），或 名字@市场


class EnableBody(BaseModel):
    digest: str


class MarketBody(BaseModel):
    source: str
    alias: str | None = None


async def _run(fn: Callable[..., Any], *args: Any, **kw: Any) -> Any:
    try:
        out = fn(*args, **kw)
        if asyncio.iscoroutine(out):
            return await out
        return out
    except PluginError as e:
        raise HTTPException(400, str(e)) from None
    except PermissionError as e:
        raise HTTPException(403, f"没有权限：{e.strerror or e}") from None


async def _thread(fn: Callable[..., Any], *args: Any, **kw: Any) -> Any:
    return await _run(asyncio.to_thread, fn, *args, **kw)


async def _off_loop(coro_fn: Callable[..., Awaitable[Any]], *args: Any, **kw: Any) -> Any:
    """市场的协程整个放进工作线程、用它自己的事件循环跑：里面有复制并哈希插件目录（最多几十 MB）、删目录、阻塞的
    DNS 解析和每 0.5 秒一次的下载量统计，放在服务的事件循环里会卡住所有会话的事件流和审批。git 有超时兜底。"""
    return await _thread(lambda: asyncio.run(coro_fn(*args, **kw)))


def skills_router(dep: Callable[..., Awaitable[Harness]], *, policy: str = "full") -> APIRouter:
    if policy not in ce.POLICIES:
        raise ValueError(f"未知的配置编辑策略：{policy}")
    r = APIRouter()

    def writable(*, loosen: bool) -> None:
        if policy == "readonly":
            raise HTTPException(403, READONLY_TEXT)
        if loosen and policy == "safe":
            raise HTTPException(403, SAFE_TEXT)

    def catalog(h: Harness) -> Any:
        """关了 load_skills 也照样列出来（页面上标明不会进上下文），所以不用 ``h.skill_catalog``。"""
        ws = h.workspace_root
        return discover(ws, trusted=h.workspace_trusted(ws), cfg=h.config.skills, plugins=h.plugin_views())

    def editable(sk: Any) -> bool:
        return (sk.source == "user" and sk.kind == "skill"
                and sk.path == user_skills_dir() / sk.base / "SKILL.md" and not sk.path.is_symlink())

    def problems(h: Harness) -> list[str]:
        return list(getattr(h.plugins, "problems", None) or [])

    # ------------------------------------------------------------------ 技能
    @r.get("/skills")
    async def overview(h: Harness = Depends(dep)) -> dict[str, Any]:
        cat = await asyncio.to_thread(catalog, h)
        counts = await asyncio.to_thread(usage)
        cfg = h.config
        return {
            "enabled": cfg.load_skills, "project": cfg.skills.project, "plugins_enabled": cfg.skills.plugins,
            "disabled": list(cfg.skills.disabled), "trusted": h.workspace_trusted(h.workspace_root),
            "policy": policy, "policy_reason": {"readonly": READONLY_TEXT, "safe": SAFE_TEXT}.get(policy, ""),
            "user_dir": str(user_skills_dir()), "commands_dir": str(user_commands_dir()),
            "skills": [{**sk.summary(), "usable": sk.usable, "editable": editable(sk), "uses": counts.get(sk.name, 0)}
                       for sk in cat.items],
            "roots": [x.describe() for x in cat.roots], "problems": [*cat.problems, *problems(h)],
        }

    @r.get("/skills/item/{name}")
    async def detail(name: str, h: Harness = Depends(dep)) -> dict[str, Any]:
        cat = await asyncio.to_thread(catalog, h)
        sk = cat.lookup(name)
        if sk is None:
            raise HTTPException(404, f"没有名为 {name} 的技能")
        try:
            text = (await asyncio.to_thread(read_regular, sk.path, MAX_SKILL_BYTES)).decode("utf-8", "replace")
        except (OSError, ValueError) as e:
            text, err = "", str(e)
        else:
            err = None
        files = await asyncio.to_thread(support_files, sk) if sk.usable else []
        return {**sk.summary(), "usable": sk.usable, "editable": editable(sk), "text": text, "read_error": err,
                "files": files}

    def _current(name: str) -> tuple[Path, bytes | None]:
        if not (NAME_RE.match(name) and len(name) <= MAX_NAME):
            raise HTTPException(400, f"名字 {name!r} 不合规范：只能用小写字母、数字、短横线，最多 {MAX_NAME} 个字符")
        d = user_skills_dir() / name
        md = d / "SKILL.md"
        if d.is_symlink() or md.is_symlink():
            raise HTTPException(400, f"{d} 是软链接：控制台不改链接指向的文件，到文件系统里改")
        try:
            return md, read_regular(md, MAX_SKILL_BYTES)
        except FileNotFoundError:
            return md, None
        except (OSError, ValueError) as e:
            raise HTTPException(400, f"读不了 {md}：{e}") from None

    def save_skill(name: str, body: SkillBody) -> dict[str, Any]:
        from ..tools.fs import atomic_write_bytes

        md, old = _current(name)
        if (old is None and body.base) or (old is not None and etag_of(old) != body.base):
            raise HTTPException(409, {"code": "conflict", "message": "这个技能在别处改过（或已经有同名技能）：重新打开再改"})
        data = body.content.encode("utf-8")
        if len(data) > MAX_SKILL_BYTES:
            raise HTTPException(400, f"SKILL.md 超过 {MAX_SKILL_BYTES // 1024}KB：长内容放进技能目录里的支持文件")
        if why := secret_reason(body.content):
            raise HTTPException(400, f"不能保存：{why}。技能正文会随请求发给模型供应商，密钥放进环境变量或 flywhl 的密钥存储")
        sk = parse_skill(data, path=md, root=md.parent, source="user", trusted=True, dir_name=name)
        if sk.error:
            raise HTTPException(400, f"读不懂：{sk.error}")
        if sk.base != name:
            raise HTTPException(400, f"frontmatter 里的 name 是 {sk.base}，要和目录名 {name} 一致")
        before = parse_skill(old, path=md, root=md.parent, source="user", trusted=True, dir_name=name) if old else None
        prior = set(before.allowed_tools) if before is not None and not before.error else set()
        risky = [f"技能 {name} 预授权：{t}（调用这个技能之后，到你下一次输入之前不再逐次审批）"
                 for t in sk.allowed_tools if t not in prior]
        if risky and body.confirm != ce.digest_of(risky):
            raise HTTPException(409, {"code": "confirm", "message": "新增的 allowed-tools 会放宽审批，请逐条确认",
                                      "risky": risky, "digest": ce.digest_of(risky)})
        md.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(md, data)
        return {"name": name, "etag": etag_of(data), "path": str(md), "warnings": [*sk.warnings, *sk.unsupported]}

    @r.put("/skills/user/{name}")
    async def put_skill(name: str, body: SkillBody) -> dict[str, Any]:
        writable(loosen=True)
        return await _thread(save_skill, name, body)

    def delete_skill(name: str, base: str) -> dict[str, Any]:
        md, old = _current(name)
        if old is None:
            raise HTTPException(404, f"没有用户技能 {name}")
        if etag_of(old) != base:
            raise HTTPException(409, {"code": "conflict", "message": "这个技能在别处改过：重新打开再删"})
        trash = state_dir() / "trash"
        trash.mkdir(parents=True, exist_ok=True)
        dest = trash / f"{name}-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
        shutil.move(str(md.parent), str(dest))      # 整个目录（含支持文件）挪走，能找回来
        return {"name": name, "trash": str(dest)}

    @r.delete("/skills/user/{name}")
    async def del_skill(name: str, base: str) -> dict[str, Any]:
        writable(loosen=False)
        return await _thread(delete_skill, name, base)

    # ------------------------------------------------------------------ 插件
    @r.get("/plugins")
    async def plugins(h: Harness = Depends(dep)) -> dict[str, Any]:
        records = await _thread(pl.Registry().load)
        guarding = set(await _thread(pl.guards))
        box = h.confinement
        return {"enabled": h.config.skills.plugins, "network": list(h.config.skills.plugin_network),
                "sandbox": {"level": box.level, "network": box.network, "problem": box.problem},
                "items": [{"id": pid, **rec, "guards": pid in guarding} for pid, rec in sorted(records.items())],
                "problems": problems(h),
                "policy": policy}

    @r.get("/plugins/{plugin}/review")
    async def review(plugin: str, h: Harness = Depends(dep)) -> dict[str, Any]:
        box = h.confinement
        return await _thread(pl.review, plugin, network=h.config.skills.plugin_network,
                             sandbox={"level": box.level, "network": box.network}, user_servers=set(h.config.mcp_servers))

    @r.post("/plugins/install")
    async def install(body: InstallBody) -> dict[str, Any]:
        writable(loosen=True)
        src = body.source.strip()
        async with _OPS:
            if "@" in src and not os.path.isabs(src):
                name, alias = src.split("@", 1)
                return await _off_loop(mk.install, alias, name)
            if not os.path.isabs(src):
                raise HTTPException(400, "本机目录要写绝对路径；从市场装写 名字@市场")
            return await _thread(pl.install, Path(src))

    @r.post("/plugins/{plugin}/enable")
    async def enable(plugin: str, body: EnableBody) -> dict[str, Any]:
        writable(loosen=True)
        async with _OPS:
            return await _thread(pl.enable, plugin, body.digest)

    @r.post("/plugins/{plugin}/disable")
    async def disable(plugin: str) -> dict[str, Any]:
        writable(loosen=bool(await _thread(pl.guards, plugin)))   # 带 hook 的插件：停用就是拆掉它的 hook，与删 hook 一样算放宽
        async with _OPS:
            return await _thread(pl.disable, plugin)

    @r.post("/plugins/{plugin}/update")
    async def update(plugin: str) -> dict[str, Any]:
        writable(loosen=True)
        async with _OPS:
            return await _off_loop(mk.update, plugin)

    @r.delete("/plugins/{plugin}")
    async def uninstall(plugin: str, keep_data: bool = False) -> dict[str, Any]:
        writable(loosen=bool(await _thread(pl.guards, plugin)))
        async with _OPS:
            return await _thread(pl.uninstall, plugin, keep_data=keep_data)

    @r.post("/plugins/prune")
    async def prune() -> dict[str, Any]:
        writable(loosen=False)
        async with _OPS:
            return {"removed": await _thread(pl.prune)}

    # ------------------------------------------------------------------ 市场
    @r.get("/marketplaces")
    async def markets() -> dict[str, Any]:
        return {"items": await _thread(mk.listing)}

    @r.post("/marketplaces")
    async def add_market(body: MarketBody) -> dict[str, Any]:
        writable(loosen=True)
        async with _OPS:
            return await _off_loop(mk.add, body.source.strip(), alias=(body.alias or "").strip() or None)

    @r.post("/marketplaces/{alias}/refresh")
    async def refresh_market(alias: str) -> dict[str, Any]:
        writable(loosen=True)
        async with _OPS:
            return await _off_loop(mk.refresh, alias)

    @r.delete("/marketplaces/{alias}")
    async def remove_market(alias: str) -> dict[str, Any]:
        writable(loosen=False)
        async with _OPS:
            await _thread(mk.remove, alias)
        return {"ok": True}

    @r.get("/marketplaces/{alias}/plugins")
    async def browse(alias: str) -> dict[str, Any]:
        return {"items": await _thread(mk.browse, alias)}

    return r


__all__ = ["READONLY_TEXT", "SAFE_TEXT", "skills_router"]
