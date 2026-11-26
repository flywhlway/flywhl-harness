"""「记忆」页的接口：查看、编辑长期记忆和用户指令，回收站，项目搬家后认领旧记忆。

挂在 ``/api`` 与 ``/api/p/{pid}`` 下：用户范围各项目共用，项目范围跟着项目走。

- **写入都带版本**：``base`` 是读到时的 etag，新建给 ``""``。别处（模型、另一个标签页）先改了就返回 409，不覆盖；
- **控制台写的算用户写的**：``origin = user``、不记会话。模型之后要覆盖它，得经过人工门；
- **不收密钥**：记忆和用户指令每次请求都会发给模型供应商，也会进导出的轨迹。检查与 memory 工具相同（已知密钥、网址里的账号密码、``password=`` 一类），命中返回 400；
- **只读策略**（``--no-token``）下一律不能写：同一台机器上的任何程序都能连上来，能写记忆就能往以后的每个会话里塞指令；
- 同步的文件操作放进线程，不卡事件循环。
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..memory.store import SCOPES, MemoryConflict, MemoryError, MemoryStore, instructions_path
from ..memory.tool import secret_reason
from ..runtime.manager import Harness


class SaveBody(BaseModel):
    type: str
    description: str
    content: str
    base: str            # 读到时的 etag；新建给 ""


class InstructionsBody(BaseModel):
    text: str
    base: str


class AdoptBody(BaseModel):
    key: str


async def _run(fn: Callable[..., Any], *args: Any, **kw: Any) -> Any:
    try:
        return await asyncio.to_thread(fn, *args, **kw)
    except MemoryConflict as e:
        raise HTTPException(409, str(e)) from None
    except MemoryError as e:
        raise HTTPException(400, str(e)) from None
    except PermissionError as e:
        raise HTTPException(403, f"没有权限：{e.strerror or e}") from None


def _no_secret(*texts: str) -> None:
    if why := secret_reason(*texts):
        raise HTTPException(400, f"不能保存：{why}。记忆会随每次请求发给模型，密钥请放进环境变量或 flywhl 的密钥存储，这里只写“在哪个变量里”")


def memory_router(dep: Callable[..., Awaitable[Harness]], *, policy: str = "full") -> APIRouter:
    r = APIRouter()

    def store_of(h: Harness, *, write: bool = False) -> MemoryStore:
        if h.memory is None:
            raise HTTPException(409, h.memory_problem or "长期记忆不可用")
        if write:
            if policy == "readonly":
                raise HTTPException(403, "控制台没有访问令牌（--no-token）：长期记忆只能查看")
            if h.memory.read_only:
                raise HTTPException(409, h.memory.read_only)
        return h.memory

    def scope_of(h: Harness, scope: str) -> str:
        if scope not in SCOPES or scope not in store_of(h).scopes():
            raise HTTPException(404, f"没有这个范围：{scope}")
        return scope

    def overview(h: Harness) -> dict[str, Any]:
        cfg = h.config.memory
        out: dict[str, Any] = {"enabled": cfg.enabled, "auto_save": cfg.auto_save, "user_instructions": cfg.user_instructions,
                               "problem": h.memory_problem, "writable": policy != "readonly",
                               "instructions_path": str(instructions_path())}
        st = h.memory
        if st is None:
            return out
        text, etag = st.read_instructions()
        out.update(root=str(st.root), read_only=st.read_only, instructions={"etag": etag, "bytes": len(text.encode())},
                   scopes={})
        for scope in st.scopes():
            d = st.scope_dir(scope)
            out["scopes"][scope] = {
                "dir": str(d), "items": [m.to_dict(content=False) for m in st.list(scope)],
                **({"root": str(st.project_root), "key": st.key} if scope == "project" else {}),
            }
        return out

    @r.get("/memory")
    async def get_overview(h: Harness = Depends(dep)) -> dict[str, Any]:
        return await _run(overview, h)

    @r.get("/memory/trash")
    async def get_trash(h: Harness = Depends(dep)) -> dict[str, Any]:
        st = store_of(h)
        items = await _run(lambda: [t.to_dict() for s in st.scopes() for t in st.trash(s)])
        return {"items": sorted(items, key=lambda x: x["deleted"], reverse=True)}

    @r.post("/memory/trash/{scope}/{tid}/restore")
    async def restore(scope: str, tid: str, h: Harness = Depends(dep)) -> dict[str, Any]:
        st = store_of(h, write=True)
        m = await _run(st.restore, scope_of(h, scope), tid)
        return m.to_dict()

    @r.delete("/memory/trash/{scope}/{tid}")
    async def purge(scope: str, tid: str, h: Harness = Depends(dep)) -> dict[str, Any]:
        st = store_of(h, write=True)
        await _run(st.purge, scope_of(h, scope), tid)
        return {"ok": True}

    @r.get("/memory/instructions")
    async def get_instructions(h: Harness = Depends(dep)) -> dict[str, Any]:
        text, etag = await _run(store_of(h).read_instructions)
        return {"text": text, "etag": etag, "path": str(instructions_path()), "enabled": h.config.memory.user_instructions}

    @r.put("/memory/instructions")
    async def put_instructions(body: InstructionsBody, h: Harness = Depends(dep)) -> dict[str, Any]:
        st = store_of(h, write=True)
        await asyncio.to_thread(_no_secret, body.text)
        etag = await _run(st.write_instructions, body.text, base=body.base)
        return {"etag": etag}

    @r.get("/memory/projects")
    async def get_projects(h: Harness = Depends(dep)) -> dict[str, Any]:
        return {"items": await _run(store_of(h).projects)}

    @r.post("/memory/adopt")
    async def adopt(body: AdoptBody, h: Harness = Depends(dep)) -> dict[str, Any]:
        st = store_of(h, write=True)
        return {"moved": await _run(st.adopt, body.key)}

    @r.get("/memory/{scope}/{name}")
    async def get_one(scope: str, name: str, h: Harness = Depends(dep)) -> dict[str, Any]:
        m = await _run(store_of(h).get, scope_of(h, scope), name)
        if m is None:
            raise HTTPException(404, f"没有这条记忆：{scope}/{name}")
        return m.to_dict()

    @r.put("/memory/{scope}/{name}")
    async def put_one(scope: str, name: str, body: SaveBody, h: Harness = Depends(dep)) -> dict[str, Any]:
        st = store_of(h, write=True)
        await asyncio.to_thread(_no_secret, body.description, body.content)
        m, old, changed = await _run(st.save, scope_of(h, scope), name, type=body.type, description=body.description,
                                     content=body.content, origin="user", session=None, base=body.base)
        return {**m.to_dict(), "changed": changed, "is_new": old is None}   # 不叫 created：那是记忆自己的创建时间

    @r.delete("/memory/{scope}/{name}")
    async def delete_one(scope: str, name: str, base: str | None = None, h: Harness = Depends(dep)) -> dict[str, Any]:
        st = store_of(h, write=True)
        item = await _run(st.delete, scope_of(h, scope), name, base=base)
        return item.to_dict()

    return r


__all__ = ["memory_router"]
