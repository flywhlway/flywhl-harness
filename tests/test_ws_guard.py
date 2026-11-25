"""WebSocket 握手的访问控制：Host 白名单、同源 Origin、令牌只认 cookie 与 Authorization。"""

from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect

from flywhl_harness.server.app import LOOPBACK_HOSTS, TOKEN_COOKIE
from flywhl_harness.server.ws_guard import WebSocketGuard, ws_denial

TOKEN = "s" * 20
HOSTS = set(LOOPBACK_HOSTS) | {"box.lan"}
WS = "ws://127.0.0.1:8765/ws"   # TestClient 默认的 Host 是 testserver


def scope(**headers: str) -> dict:
    return {"type": "websocket", "headers": [(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()]}


GOOD = {"host": "127.0.0.1:8765", "origin": "http://127.0.0.1:8765", "cookie": f"{TOKEN_COOKIE}={TOKEN}"}


@pytest.mark.parametrize(("headers", "needle"), [
    ({**GOOD, "host": "evil.example:8765", "origin": "http://evil.example:8765"}, "Host"),     # DNS 重绑定
    ({**GOOD, "origin": "http://evil.example"}, "跨站"),                                          # 跨站 WebSocket 劫持
    ({**GOOD, "origin": "http://127.0.0.1:9999"}, "跨站"),                                       # 端口不同也不是同源
    ({**GOOD, "origin": "null"}, "跨站"),                                                         # 沙箱 iframe、file://
    ({**GOOD, "origin": "chrome-extension://abc"}, "跨站"),
    ({"host": "127.0.0.1:8765", "cookie": GOOD["cookie"]}, "Origin"),                           # 没有 Origin 只能用 Bearer
    ({**GOOD, "cookie": f"{TOKEN_COOKIE}=wrong"}, "令牌"),
    ({**GOOD, "cookie": ""}, "令牌"),
    ({**GOOD, "cookie": "garbage;;=\x7f"}, "令牌"),
    ({"host": "127.0.0.1:8765", "authorization": "Bearer nope"}, "令牌"),
])
def test_denied(headers, needle):
    assert needle in ws_denial(scope(**headers), hosts=HOSTS, token=TOKEN, cookie_name=TOKEN_COOKIE)


@pytest.mark.parametrize("headers", [
    GOOD,
    {**GOOD, "host": "localhost:8765", "origin": "http://LOCALHOST:8765"},
    {**GOOD, "host": "[::1]:8765", "origin": "http://[::1]:8765"},
    {**GOOD, "host": "box.lan:8765", "origin": "https://box.lan:8765"},
    {"host": "127.0.0.1:8765", "authorization": f"Bearer {TOKEN}"},                              # 命令行客户端
    {**GOOD, "cookie": "", "authorization": f"bearer {TOKEN}"},
])
def test_allowed(headers):
    assert ws_denial(scope(**headers), hosts=HOSTS, token=TOKEN, cookie_name=TOKEN_COOKIE) is None


def test_without_a_token_only_same_origin_browsers_get_in():
    """--no-token 时没法核对 Bearer：不带 Origin 的连接一律拒绝。"""
    assert ws_denial(scope(host="127.0.0.1:8765", origin="http://127.0.0.1:8765"), hosts=HOSTS, token=None,
                     cookie_name=TOKEN_COOKIE) is None
    assert ws_denial(scope(host="127.0.0.1:8765", authorization="Bearer x"), hosts=HOSTS, token=None,
                     cookie_name=TOKEN_COOKIE)


def test_duplicate_host_headers_use_the_first():
    s = {"type": "websocket", "headers": [(b"host", b"evil.example"), (b"host", b"127.0.0.1:8765"),
                                          (b"origin", b"http://127.0.0.1:8765"), (b"cookie", GOOD["cookie"].encode())]}
    assert "Host" in ws_denial(s, hosts=HOSTS, token=TOKEN, cookie_name=TOKEN_COOKIE)


@pytest.fixture
def client():
    async def echo(ws: WebSocket):
        await ws.accept()
        await ws.send_text("hi")
        await ws.close()

    app = Starlette(routes=[WebSocketRoute("/ws", echo), Route("/x", lambda r: PlainTextResponse("ok"))])
    app.add_middleware(WebSocketGuard, hosts=HOSTS, token=TOKEN, cookie_name=TOKEN_COOKIE)
    return TestClient(app, base_url="http://127.0.0.1:8765")


def test_middleware_rejects_before_accept(client):
    with pytest.raises(WebSocketDisconnect) as e:
        with client.websocket_connect(WS, headers={"origin": "http://evil.example"}):
            pass
    assert e.value.code == 1008
    with pytest.raises(WebSocketDisconnect):   # 令牌放在查询串里不算
        with client.websocket_connect(f"{WS}?token={TOKEN}", headers={"origin": "http://127.0.0.1:8765"}):
            pass


def test_middleware_lets_good_handshakes_and_http_through(client):
    good = {"origin": "http://127.0.0.1:8765", "cookie": f"{TOKEN_COOKIE}={TOKEN}"}
    with client.websocket_connect(WS, headers=good) as ws:
        assert ws.receive_text() == "hi"
    assert client.get("/x").text == "ok", "HTTP 请求不归这一层管"
