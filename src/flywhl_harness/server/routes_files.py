"""文件接口（读、写、回收站、上传、打包、回滚预览）与文件变更推送。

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

from ..runtime.files import FileError, files_for, zip_stream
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
    async def list_dir(path: str = "", cursor: str | None = None, limit: int = 500, git_dir: bool = True,
                       h: Harness = Depends(dep)):
        return await _call(files_for(h).list_dir, path, cursor=cursor, limit=limit, git_dir=git_dir)

    @r.get("/git-status")
    async def git_status(h: Harness = Depends(dep)):
        return await _call(files_for(h).git_status)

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

    @r.get("/history")
    async def history(path: str, limit: int = 30, h: Harness = Depends(dep)):
        return await _acall(files_for(h).history(path, limit))

    # ------------------------------------------------------------------ 写
    @r.put("/write")
    async def write(body: WriteBody, h: Harness = Depends(dep)):
        return await _acall(files_for(h).write(body.path, body.text, body.base_etag, bom=body.bom, reveal=body.reveal))

    @r.post("/mkdir")
    async def mkdir(body: PathBody, h: Harness = Depends(dep)):
        return await _acall(files_for(h).mkdir(body.path))

    @r.post("/create")
    async def create(body: PathBody, h: Harness = Depends(dep)):
        return await _acall(files_for(h).create(body.path))

    @r.post("/rename")
    async def rename(body: RenameBody, h: Harness = Depends(dep)):
        return await _acall(files_for(h).rename(body.path, body.to, overwrite=body.overwrite))

    @r.post("/move")
    async def move(body: ManyBody, h: Harness = Depends(dep)):
        return await _acall(files_for(h).move(body.paths, body.to, overwrite=body.overwrite))

    @r.post("/copy")
    async def copy(body: ManyBody, h: Harness = Depends(dep)):
        return await _acall(files_for(h).copy(body.paths, body.to, overwrite=body.overwrite))

    @r.post("/delete")
    async def delete(body: PathsBody, h: Harness = Depends(dep)):
        return await _acall(files_for(h).delete(body.paths))

    @r.get("/trash")
    async def trash(h: Harness = Depends(dep)):
        return await _call(files_for(h).trash_list)

    @r.post("/trash/restore")
    async def trash_restore(body: RestoreBody, h: Harness = Depends(dep)):
        return await _acall(files_for(h).trash_restore(body.trash_id, conflict=body.conflict, items=body.items))

    @r.post("/trash/purge")
    async def trash_purge(body: PurgeBody, h: Harness = Depends(dep)):
        return await _acall(files_for(h).trash_purge(body.trash_id))

    @r.put("/upload")
    async def upload(request: Request, path: str, overwrite: bool = False, h: Harness = Depends(dep)):
        """原始字节（application/octet-stream），≤8MB：中间件已经拒绝了超长和不带长度的分块请求。"""
        if request.headers.get("content-type", "").split(";")[0].strip() not in ("application/octet-stream", ""):
            return _error(FileError(415, "invalid", "上传请用 application/octet-stream 发送原始字节"))
        data = await request.body()
        return await _acall(files_for(h).upload(path, data, overwrite=overwrite))

    @r.get("/zip")
    async def zip_dir(path: str = "", h: Harness = Depends(dep)):
        svc = files_for(h)
        plan = await _call(svc.zip_plan, path)
        if isinstance(plan, JSONResponse):
            return plan
        rel, files = plan
        from urllib.parse import quote

        name = (rel.rsplit("/", 1)[-1] if rel else svc.root.name or "project") + ".zip"
        return StreamingResponse(zip_stream(files), media_type="application/zip",
                                 headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}",
                                          "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    return r


def session_files_router(dep: Callable[..., Awaitable[Harness]]) -> APIRouter:
    """会话相关的文件接口：回滚预览。和会话接口一样挂在 /api 与 /api/p/{pid}。"""
    r = APIRouter()

    @r.get("/sessions/{sid}/rollback-preview")
    async def rollback_preview(sid: str, sha: str, h: Harness = Depends(dep)):
        s = h.store.get_session(sid)
        if s is None:
            return _error(FileError(404, "not_found", f"会话不存在：{sid}"))
        if why := h.foreign_workspace(s):
            return _error(FileError(409, "foreign_workspace", why))
        ws = h.workspace(s)
        if ws.shadow is None or not ws.shadow.enabled:
            return {"sha": sha, "enabled": False, "overwritten": [], "deleted": [], "restored": [], "human": []}
        try:
            plan = await ws.shadow.preview_restore(sha)
            ct = await ws.shadow.commit_time(sha)
        except ValueError as e:
            return _error(FileError(400, "invalid", str(e)))
        svc = files_for(h)
        edits = svc.human_edits if ws.root == svc.root else {}
        # 快照之后人工改过的文件：回滚会把这些改动一起抹掉，确认框里要单独列出来
        human = sorted(p for p, t in edits.items() if ct is None or t >= ct)
        mark = set(human)
        return {"sha": sha, "enabled": True, "human": [p for p in human if any(p in v for v in plan.values())],
                **{k: [{"path": p, "human": p in mark} for p in v] for k, v in plan.items()}}

    return r


class WriteBody(BaseModel):
    path: str
    text: str
    base_etag: str | None = None
    bom: bool | None = None
    reveal: bool = False


class PathBody(BaseModel):
    path: str


class PathsBody(BaseModel):
    paths: list[str]


class RenameBody(BaseModel):
    path: str
    to: str
    overwrite: bool = False


class ManyBody(BaseModel):
    paths: list[str]
    to: str = ""
    overwrite: bool = False


class RestoreBody(BaseModel):
    trash_id: str
    conflict: str = "fail"
    items: list[str] | None = None


class PurgeBody(BaseModel):
    trash_id: str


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


__all__ = ["events_router", "files_router", "session_files_router"]
