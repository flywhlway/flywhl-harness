"""文件接口（只读部分）与文件变更推送。

- ``files_router`` 挂在 ``/api/fs``（默认项目）和 ``/api/p/{pid}/fs``；规则全在 ``runtime/files.py``，这里只做参数和错误的转换；
- ``events_router`` 挂在 ``/api``：一个页面一条 SSE，订阅里写明是哪个项目，所以它不分项目前缀；
- 错误统一是 ``{detail, code}``，界面按 code 提示（比如 ``sensitive`` 给出“确认后打开”）；
- 访问控制与其余接口相同：Host 白名单、同源写、令牌都在应用的中间件里。``/raw`` 的安全头由这里设置，
  中间件用的是 ``setdefault``，不会覆盖。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from ..runtime.files import FileError, files_for
from ..runtime.manager import Harness
from ..runtime.watch import _CLOSE, FileEvents


def _error(e: FileError) -> JSONResponse:
    return JSONResponse({"detail": e.detail, "code": e.code, **e.extra}, status_code=e.status)


async def _call(fn: Callable[..., Any], *args: Any, **kw: Any) -> Any:
    """同步的文件操作放进线程：大目录的 scandir、git 子进程都不能卡住事件循环。"""
    try:
        return await asyncio.to_thread(fn, *args, **kw)
    except FileError as e:
        return _error(e)
    except PermissionError as e:
        return _error(FileError(403, "denied", f"没有权限：{e.strerror or e}"))


async def _acall(coro: Awaitable[Any]) -> Any:
    try:
        return await coro
    except FileError as e:
        return _error(e)


def files_router(dep: Callable[..., Awaitable[Harness]]) -> APIRouter:
    r = APIRouter()

    @r.get("/list")
    async def list_dir(path: str = "", cursor: str | None = None, limit: int = 500, h: Harness = Depends(dep)):
        return await _call(files_for(h).list_dir, path, cursor=cursor, limit=limit)

    @r.get("/stat")
    async def stat(path: str = "", reveal: bool = False, h: Harness = Depends(dep)):
        return await _call(files_for(h).stat, path, reveal=reveal)

    @r.get("/read")
    async def read(path: str, offset: int = 0, length: int | None = None, reveal: bool = False,
                   at: str | None = None, h: Harness = Depends(dep)):
        svc = files_for(h)
        if at:
            return await _acall(svc.read_at(path, at, reveal=reveal))
        return await _call(svc.read, path, offset=offset, length=length, reveal=reveal)

    @r.get("/raw")
    async def raw(path: str, download: bool = False, reveal: bool = False, render: bool = False,
                  h: Harness = Depends(dep)):
        out = await _call(files_for(h).raw, path, reveal=reveal, download=download, render=render)
        if isinstance(out, JSONResponse):
            return out
        real, media, headers = out
        # FileResponse 原生支持 Range（206）：音视频拖动进度、大文件分段下载都靠它
        return FileResponse(real, media_type=media, headers=headers)

    @r.get("/files")
    async def files(h: Harness = Depends(dep)):
        return await _call(files_for(h).index)

    @r.get("/search")
    async def search(q: str, regex: bool = False, case: bool = False, word: bool = False, include: str | None = None,
                     exclude: str | None = None, h: Harness = Depends(dep)):
        return await _acall(files_for(h).search(q, regex=regex, case=case, word=word, include=include, exclude=exclude))

    @r.get("/diff")
    async def diff(path: str, against: str, h: Harness = Depends(dep)):
        return await _acall(files_for(h).diff(path, against))

    return r


class SubscribeBody(BaseModel):
    pid: str
    dirs: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)


def events_router(hub: FileEvents) -> APIRouter:
    r = APIRouter()

    @r.get("/events")
    async def events(request: Request, client: str):
        try:
            c, gen = hub.connect(client)
        except FileError as e:
            return _error(e)
        q = c.queue   # 记下这条流自己的队列：同一个 cid 重连时会换新队列，旧流要读到让位标记

        async def stream():
            yield "retry: 2000\n\n"
            yield f"data: {json.dumps({'type': 'hello', 'client': client, 'mode': hub.mode})}\n\n"
            try:
                while True:
                    try:
                        msg = await asyncio.wait_for(q.get(), 15)
                    except asyncio.TimeoutError:
                        if await request.is_disconnected():
                            break
                        yield ": ping\n\n"
                        continue
                    if msg is _CLOSE:
                        break
                    yield f"data: {json.dumps(msg, ensure_ascii=False)}\n\n"
            finally:
                hub.disconnect(c, gen)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @r.post("/events/{cid}/subscribe")
    async def subscribe(cid: str, body: SubscribeBody):
        return await _acall(hub.subscribe(cid, body.pid, body.dirs, body.files))

    return r


__all__ = ["events_router", "files_router"]
