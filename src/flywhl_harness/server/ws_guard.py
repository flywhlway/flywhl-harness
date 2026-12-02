"""WebSocket 的访问控制。

应用里的 HTTP 中间件（``@app.middleware("http")``）碰不到 WebSocket 握手，终端的连接又能直接往宿主 shell 里打字，
所以单独加一层纯 ASGI 中间件，只管 ``websocket`` 类型的连接，在 accept 之前判完：

1. Host 在白名单里（DNS 重绑定时 Host 是攻击者的域名）；
2. 带 ``Origin`` 时必须与 Host 同源。浏览器发起的 WebSocket 一定带 Origin，而且不受同源策略限制，
   别的网站能直接连本机端口，靠的就是这一条挡住（跨站 WebSocket 劫持）；不带 Origin 的只能是命令行客户端，
   这时必须用 ``Authorization: Bearer`` 带令牌；
3. 有令牌时只认 cookie 与 ``Authorization``，不认查询串：查询串会进日志和浏览历史。

不通过就在 accept 之前发 ``websocket.close``，uvicorn 把它变成 HTTP 403，握手失败。
"""

from __future__ import annotations

import hmac
from http.cookies import SimpleCookie
from typing import Any, Awaitable, Callable, Iterable

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]


def _headers(scope: Scope) -> dict[str, str]:
    # 同名头只取第一个：Host、Origin 出现两次本身就可疑，后面的 Host 判定会按第一个拒掉
    out: dict[str, str] = {}
    for k, v in scope.get("headers") or []:
        out.setdefault(k.decode("latin-1").lower(), v.decode("latin-1"))
    return out


def _cookie(header: str, name: str) -> str:
    try:
        c = SimpleCookie()
        c.load(header)
    except Exception:   # 畸形的 Cookie 头：当作没带
        return ""
    m = c.get(name)
    return m.value if m else ""


def ws_denial(scope: Scope, *, hosts: Iterable[str], token: str | None, cookie_name: str) -> str | None:
    """这次 WebSocket 握手为什么要拒；``None`` 表示放行。纯函数，测试直接调。"""
    from .app import _hostname, _same_origin

    h = _headers(scope)
    host = h.get("host", "")
    if _hostname(host) not in set(hosts):
        return "Host 不在白名单中"
    origin = h.get("origin")
    auth = h.get("authorization", "")
    bearer = auth[7:] if auth.lower().startswith("bearer ") else ""
    if origin is not None:
        if not _same_origin(origin, host):
            return "拒绝跨站 WebSocket"
    elif not bearer:
        return "不带 Origin 的连接必须用 Authorization: Bearer 带令牌"
    if token:
        supplied = bearer or _cookie(h.get("cookie", ""), cookie_name)
        if not hmac.compare_digest(supplied.encode(), token.encode()):
            return "需要访问令牌"
    elif origin is None:   # 没有令牌（--no-token）时没法验证 Bearer：只接受浏览器的同源连接
        return "没有访问令牌时只接受浏览器的同源连接"
    return None


class WebSocketGuard:
    """``app.add_middleware(WebSocketGuard, hosts=..., token=..., cookie_name=...)``；HTTP 请求原样放过。"""

    def __init__(self, app: Callable[..., Awaitable[None]], *, hosts: Iterable[str], token: str | None, cookie_name: str):
        self.app = app
        self.hosts = frozenset(hosts)
        self.token = token
        self.cookie_name = cookie_name

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "websocket":
            await self.app(scope, receive, send)
            return
        why = ws_denial(scope, hosts=self.hosts, token=self.token, cookie_name=self.cookie_name)
        if why is None:
            await self.app(scope, receive, send)
            return
        msg = await receive()   # 先收下 websocket.connect，再拒绝
        if msg.get("type") == "websocket.connect":
            await send({"type": "websocket.close", "code": 1008, "reason": ""})


__all__ = ["WebSocketGuard", "ws_denial"]
