"""集成终端的接口：REST 管理终端，WebSocket 传输入输出。挂在 ``/api/p/{pid}``。

协议（``WS /api/p/{pid}/terms/{tid}/ws?from=<偏移>``）：

- 服务端 → 客户端：二进制帧是终端输出；文本帧是 JSON 控制消息——
  ``hello {offset, start, cols, rows, title, alive, exit}``（offset 是接下来第一个字节的偏移）、
  ``lagged {offset}``（要的数据已经被回放缓冲覆盖，从 offset 接着发）、``exit {code, signal}``、``error {message}``；
- 客户端 → 服务端：二进制帧是键盘输入（每帧不超过 64KB）；文本帧是 JSON——
  ``resize {cols, rows}``（1–1000）、``ack {bytes}``（已经显示完的字节数）。

``from`` 是客户端已经收到的字节数，断线重连时从这里补发；不给就从回放缓冲的开头发。访问控制在 ``ws_guard`` 与 HTTP 中间件里。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, Depends, HTTPException, WebSocket
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.websockets import WebSocketDisconnect

from ..runtime.manager import Harness
from ..runtime.projects import project_id
from ..runtime.terminal import FLUSH_BYTES, FLUSH_DELAY, FRAME, MAX_UNACKED, TerminalError, TerminalManager


class NewTerminal(BaseModel):
    cwd: str | None = Field(default=None, max_length=4096)
    cols: int = Field(default=80, ge=1, le=1000)
    rows: int = Field(default=24, ge=1, le=1000)


class TerminalPatch(BaseModel):
    title: str = Field(min_length=1, max_length=200)


def _error(e: TerminalError) -> JSONResponse:
    return JSONResponse({"detail": str(e)}, status_code=e.status)


def terminal_router(dep: Callable[[str], Awaitable[Harness]], mgr: TerminalManager) -> APIRouter:
    """``dep(pid)`` 是按项目取 Harness 的依赖（找不到时抛 HTTPException）。WebSocket 里直接调它，错误换成 error 消息。"""
    r = APIRouter()

    def key(h: Harness) -> str:
        return project_id(h.workspace_root)

    @r.get("/terms")
    async def list_terms(h: Harness = Depends(dep)) -> list[dict[str, Any]]:
        return mgr.list(key(h))

    @r.post("/terms")
    async def create(body: NewTerminal, h: Harness = Depends(dep)):
        try:
            t = await mgr.create(key(h), h.workspace_root, body.cwd, body.cols, body.rows)
        except TerminalError as e:
            return _error(e)
        return t.info()

    @r.patch("/terms/{tid}")
    async def rename(tid: str, body: TerminalPatch, h: Harness = Depends(dep)):
        try:
            t = mgr.get(key(h), tid)
        except TerminalError as e:
            return _error(e)
        t.title = body.title.strip() or t.title
        return t.info()

    @r.delete("/terms/{tid}")
    async def close(tid: str, h: Harness = Depends(dep)):
        try:
            await mgr.close(key(h), tid)
        except TerminalError as e:
            return _error(e)
        return {"ok": True}

    @r.websocket("/terms/{tid}/ws")
    async def stream(ws: WebSocket, pid: str, tid: str) -> None:
        try:
            h = await dep(pid)
            t = mgr.get(key(h), tid)
        except (HTTPException, TerminalError) as e:
            await ws.accept()
            await ws.send_json({"type": "error", "message": getattr(e, "detail", None) or str(e)})
            await ws.close(4404)
            return
        try:
            start = int(ws.query_params["from"]) if "from" in ws.query_params else None
        except ValueError:
            start = None
        await ws.accept()
        sub = t.subscribe(start)
        await ws.send_json({"type": "hello", "offset": sub.pos, "start": t.start, "cols": t.cols, "rows": t.rows,
                            "title": t.title, "alive": t.alive, "exit": t.exit})

        async def pump() -> None:
            exit_sent = False
            while True:
                await sub.wake.wait()
                sub.wake.clear()
                # 攒一小会儿：一次按键的回显不值得单独一帧，大量输出时也不至于每 64KB 唤醒一次
                if 0 < sub.pending() < FLUSH_BYTES and not t.closed:
                    await asyncio.sleep(FLUSH_DELAY)
                while sub.pending() > 0 and sub.unacked < MAX_UNACKED:
                    before = sub.pos
                    data, lagged = sub.take(FRAME)
                    if lagged:
                        await ws.send_json({"type": "lagged", "offset": sub.pos - len(data), "lost": t.start - before})
                    if data:
                        await ws.send_bytes(data)
                if t.closed and not exit_sent and sub.pending() == 0:
                    await ws.send_json({"type": "exit", **(t.exit or {"code": None, "signal": None})})
                    exit_sent = True

        sender = asyncio.create_task(pump())
        try:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if (data := msg.get("bytes")) is not None:
                    if len(data) > FRAME:
                        await ws.close(1009)
                        break
                    try:
                        t.write(data)
                    except TerminalError as e:
                        await ws.send_json({"type": "error", "message": str(e)})
                    continue
                try:
                    m = json.loads(msg.get("text") or "")
                except ValueError:
                    continue
                if not isinstance(m, dict):
                    continue
                if m.get("type") == "resize":
                    t.resize(m.get("cols"), m.get("rows"))
                elif m.get("type") == "ack":
                    sub.ack(m.get("bytes"))
        except WebSocketDisconnect:
            pass
        finally:
            sender.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await sender
            sub.close()

    return r


__all__ = ["terminal_router"]
