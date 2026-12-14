"""HTTP 接口：REST 控制面 + SSE 事件流 + 静态 Web UI。

SSE 设计要点
------------
- **Run 与连接解耦**：Run 在后台执行；连接只是一个订阅者。用户刷新页面、网络抖动都不影响任务；
- **断线续传**：每个事件带 ``id: <seq>``；浏览器 EventSource 重连时自动带上 ``Last-Event-ID``，
  服务端从事件表补发 seq 之后的事件，再接上实时流（不重不漏）；
- **心跳**：每 15 秒发一行注释，防止代理/负载均衡因空闲断开连接；
- **断开检测**：客户端断开后停止推送（但 **不停止** Run——停止 Run 要显式调用 cancel）。

访问控制
--------
这个服务能切换权限模式、批准审批、发起运行——等于能在本机执行命令，所以“只监听 127.0.0.1”并不够：

- **Host 白名单**：挡住 DNS 重绑定。攻击者的域名解析到 127.0.0.1 后，恶意页面与本服务“同源”，
  但浏览器发来的 ``Host`` 仍是攻击者的域名。这道防线不能关：监听所有网卡时也只认回环地址和 ``--allow-host`` 写的；
- **跨站写请求**：改变状态的请求（非 GET / HEAD / OPTIONS）若带 ``Origin``，必须与本次请求的 ``Host`` 同源——
  主机名 **和端口** 都相同，挡住 CSRF。只比主机名不够：同一台机器上任何 ``http://127.0.0.1:<别的端口>`` 的网页
  （本地开发服务器、别的工具的控制台）都能对本服务发写请求；SameSite cookie 挡的是跨站，同主机不同端口不算跨站；
- **访问令牌**（``flywhl serve`` 默认开启，回环地址也一样；令牌持久化在 ``~/.flywhl/server_token``）：
  首次用 ``/?token=…`` 打开页面后写入 HttpOnly cookie（30 天），之后的 API 与 SSE 请求都带着它；
  也接受 ``Authorization: Bearer …``。查询串里的令牌只在 ``/`` 兑换这一次——其他路径也认的话，
  令牌会跟着链接进访问日志、浏览器历史和 Referer。只监听回环地址时不够：同一台机器上的其他用户、
  其他程序都能连上 127.0.0.1；
- **安全响应头**：CSP 禁止内联脚本与被别的页面嵌入（``frame-ancestors 'none'``，防点击劫持诱导点“批准”），
  ``nosniff``、``Referrer-Policy: no-referrer``；改变状态的请求体限制在 8 MB 以内。
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import html
import json
import re
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterable
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .. import __version__
from .._utils import estimate_tokens
from ..agent.compaction import message_tokens
from ..agent.context import ContextManager
from ..config import WEB_LEVELS, flywhl_home
from ..config_edit import redact_text
from ..observe.export import session_markdown
from ..observe.trace import export_trajectory
from ..policy.bash_analyzer import analyze
from ..policy.fatigue import approval_stats
from ..policy.permissions import MANAGED_BASELINE, grant_for
from ..policy.supply_chain import mcp_argv, mcp_base, referenced_files, unpinned_packages
from ..runtime.capabilities import clamp
from ..runtime.manager import Harness
from ..runtime.projects import HarnessPool, PoolFull
from .routes_config import config_router
from .routes_memory import memory_router
from .routes_skills import skills_router
from .routes_files import events_router, files_router, session_files_router
from .routes_projects import projects_info, projects_router
from .ws_guard import WebSocketGuard
from ..runtime.watch import FileEvents
from ..runtime.state import TERMINAL, RunStatus

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


class RevalidatingStaticFiles(StaticFiles):
    """静态资源每次都向服务端确认（ETag 未变时只回 304）：升级后浏览器不会卡在旧版 UI。"""

    def file_response(self, *args: Any, **kwargs: Any):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


# 运行结束后仍值得在时间线上看到的提示：审批疲劳、新加的会话授权、hook 告警、执行中混入的不可信内容、模型降级与切换、
# 恢复时的重新执行。排队、暂停这类过程性提示不留
KEPT_NOTICES = frozenset({"approval_fatigue", "approve_outside", "grant", "hook_warning", "tainted", "fallback",
                          "server_fallback", "model_switched", "recover_reexecute", "web_exfil", "unpriced_web",
                          "native_web_search"})
# 搜索后端的数据去向，设置页给用户按合规要求选
WEB_REGIONS = {"deepseek": "境内", "bocha": "境内", "searxng": "自建"}


class Capabilities(BaseModel):
    web: str | None = None


class NewSession(BaseModel):
    title: str | None = None
    mode: str | None = None
    capabilities: Capabilities | None = None


class SkillCall(BaseModel):
    name: str
    arguments: str = ""


class Prompt(BaseModel):
    prompt: str
    skill: SkillCall | None = None   # 用户 /名字 调用：只认这个显式参数，prompt 里写的 /名字 不展开


class Steer(BaseModel):
    text: str
    mode: str = "steer"   # steer | follow_up


class ModeBody(BaseModel):
    mode: str


class BranchBody(BaseModel):
    entry_id: str | None = None


class ApprovalBody(BaseModel):
    approved: bool
    reason: str = ""
    edited_args: dict[str, Any] | None = None
    remember: bool = False


class RollbackBody(BaseModel):
    sha: str


class SessionPatch(BaseModel):
    title: str | None = None
    archived: bool | None = None


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_BULKY_META = frozenset({"system_prompt", "project_context", "memory"})   # 上下文检查器单独给，会话列表不带
TOKEN_COOKIE = "flywhl_token"
TOKEN_MAX_AGE = 30 * 24 * 3600
MAX_BODY = 8 * 1024 * 1024
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_SHA = re.compile(r"[0-9a-f]{7,64}")
# 控制台只加载自己的脚本与样式：XSS 拿不到内联脚本的执行权，页面也不能被别的站点嵌进 iframe 诱导点击“批准”
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                               "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; "
                               "form-action 'self'; frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}
# 没带令牌就打开了控制台：给人看的说明页（API 请求照旧拿到 JSON）
_TOKEN_PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>需要访问令牌 · flywhl</title></head>
<body style="font:15px/1.7 system-ui,sans-serif;max-width:34rem;margin:12vh auto;padding:0 1rem;color:#1f2328">
<h1 style="font-size:1.25rem">需要访问令牌</h1>
<p>这个控制台能批准命令、切换权限，所以默认要求访问令牌。请使用启动时终端里打印的完整链接打开（带 <code>?token=</code>），
之后浏览器会记住 30 天。</p>
<p>链接找不到了：令牌保存在 <code>{token_path}</code>，在地址后面加上 <code>/?token=令牌</code> 即可。</p>
</body></html>"""


def _hostname(netloc: str) -> str:
    """从 ``host:port`` / ``[::1]:port`` 中取出主机名（小写）。"""
    return (urlsplit(f"//{netloc}").hostname or "").lower()


def _same_origin(origin: str, host: str) -> bool:
    """``Origin`` 是否就是本次请求的 ``Host``：主机名与端口都相同（``Origin: null``、非 http(s) 一律不算）。"""
    o, h = urlsplit(origin), urlsplit(f"//{host}")
    if o.scheme not in ("http", "https") or not o.hostname:
        return False
    try:
        return o.hostname.lower() == (h.hostname or "").lower() and o.port == h.port
    except ValueError:  # 端口不是合法数字
        return False


CLOSING = object()


async def next_or_closing(q: asyncio.Queue, closing: asyncio.Event, timeout: float) -> Any:
    """队列里的下一条；服务开始关停时返回 ``CLOSING``；超时抛 ``asyncio.TimeoutError``。

    推送流（SSE）永远不会自己结束，uvicorn 的优雅关停又要等所有连接断开（Python 3.12 起强制退出也一样等）：
    不在关停开始时主动收尾，服务就退不出来，lifespan 里的收尾（暂停运行、挂断终端）也不会执行。"""
    if closing.is_set():
        return CLOSING
    if not q.empty():   # 快路径：事件密集时不为每条消息建任务
        return q.get_nowait()
    get, stop = asyncio.ensure_future(q.get()), asyncio.ensure_future(closing.wait())
    try:
        done, _ = await asyncio.wait({get, stop}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in (get, stop):
            if not t.done():
                t.cancel()
    if get in done:
        return get.result()
    if stop in done:
        return CLOSING
    raise asyncio.TimeoutError


def _run_dict(h: Harness, rid: str) -> dict[str, Any]:
    r = h.store.get_run(rid)
    if r is None:
        raise HTTPException(404, f"Run 不存在：{rid}")
    d = r.to_dict()
    d["active"] = rid in h._active
    d["terminal"] = RunStatus(r.status) in TERMINAL
    h.flush_if_active(rid)
    d["last_seq"] = h.store.max_event_seq(rid)
    return d


def _session_or_404(h: Harness, sid: str):
    s = h.store.get_session(sid)
    if s is None:
        raise HTTPException(404, f"会话不存在：{sid}")
    return s


def _grant_key(h: Harness, a: Any) -> str | None:
    """一条审批的“本会话始终允许”规则（工具已不在时算不出）。"""
    if a.tool not in h.tools:
        return None
    with contextlib.suppress(Exception):
        return str(grant_for(h.tools.get(a.tool), a.args))
    return None


def _approval_dict(h: Harness, a: Any) -> dict[str, Any]:
    """审批对象 + 审批人做决定需要的上下文：所属会话、变更预览（diff）、命令分析、“始终允许”会添加的规则。

    预览按 **当前** 工作区内容现算：页面刷新、在审批收件箱里处理时，看到的与实时事件里的一致。
    """
    d = a.to_dict()
    s = h.store.get_session(a.session_id)
    d["session_title"] = s.title if s else None
    if s is not None and a.tool in h.tools:
        ws = h.workspace(s)
        with contextlib.suppress(Exception):
            d["preview"] = h.tools.get(a.tool).preview(a.args, SimpleNamespace(workspace=ws))
        if a.tool == "bash":
            d["analysis"] = analyze(str(a.args.get("command", "")), str(ws.root)).reasons
    d["grant"] = _grant_key(h, a)
    d["approved_before"] = h.approvals.fatigue.approved_before(a.session_id, d["grant"]) if d["grant"] else 0
    return d


def _native_info(h: Harness) -> dict[str, Any] | None:
    """声明过的模型侧联网（主模型对得上时才有）：给人看的名字、地区、看不看得到搜索、单价、未核实的地方。"""
    spec = h.native_web
    if spec is None:
        return None
    return {"name": spec.name, "label": spec.label, "region": spec.region, "observable": spec.observable,
            "citations": spec.citations, "price_per_call": spec.price_per_call, "notes": spec.notes}


def _web_info(h: Harness) -> dict[str, Any]:
    """建会话前的联网选项：只给能力和后端名字，不给端点、密钥变量名。"""
    level, why = h.web_ceiling()
    native = _native_info(h) if level != "off" else None
    names = [b.name for b in h.web.usable()] if h.web is not None and level != "off" and native is None else []
    w = h.config.web
    return {"available": level != "off", "fetch_available": level == "fetch", "backends": names,
            "default": clamp(w.default, level)[0], "reason": why, "via": "native" if native else "tools",
            "native": native, "limits": {"searches": w.max_searches_per_run, "fetches": w.max_fetches_per_run}}


def _web_settings(h: Harness) -> dict[str, Any] | None:
    w = h.config.web
    if not w.enabled and not h.native_search:
        return None
    level, why = h.web_ceiling()
    backends = [{"name": b.name, "region": WEB_REGIONS.get(b.name, ""), "available": b.missing() is None,
                 "reason": b.missing() or "", "priced": bool(b.price) or b.name == "searxng"}
                for b in (h.web.backends if h.web is not None else [])]
    return {"enabled": w.enabled, "level": level, "reason": why, "default": w.default, "backends": backends,
            "fetch_backend": w.fetch_backend, "fetch_scope": w.fetch_scope, "fetch_allow": list(w.fetch_allow),
            "deny_domains": len(w.deny_domains),
            "limits": {"max_searches_per_run": w.max_searches_per_run, "max_fetches_per_run": w.max_fetches_per_run,
                       "max_results": w.max_results, "fetch_chars": w.fetch_chars},
            "unpriced": h.web.unpriced() if h.web is not None and level != "off" else [],
            "native_via_extra_body": bool(h.native_search), "native_keys": list(h.native_search),
            "native": {"configured": w.native, "active": _native_info(h), "reason": h.native_web_reason},
            "sandbox_network": h.config.permissions.sandbox_network,
            "mcp_tools": sum(1 for t in h.tools if t.name.startswith("mcp__"))}


def _api_router(dep: Callable[..., Any], *, token: str | None, hosts: set[str],
                info_extra: Callable[[Harness], dict[str, Any]] | None = None,
                closing: asyncio.Event | None = None) -> APIRouter:
    """会话、运行、审批、快照等接口。同一份路由挂两次：``/api``（默认项目）与 ``/api/p/{pid}``（按项目），
    ``dep`` 决定这次请求落在哪个 Harness 上。``info_extra`` 给 ``/info`` 追加字段（项目概况）。
    ``closing`` 在服务开始关停时置位，推送流据此收尾。"""
    r = APIRouter()
    closing = closing or asyncio.Event()

    # ------------------------------------------------------------------ 信息
    @r.get("/info")
    async def info(h: Harness = Depends(dep)) -> dict[str, Any]:
        mi = h.model_info
        more = info_extra(h) if info_extra is not None else {}
        return {
            "version": __version__, "provider": h.provider.name, "model": h.model,
            "model_info": {"context_window": h.config.context.context_window or mi.context_window,
                           "max_output": mi.max_output, "input_price": mi.input_price, "output_price": mi.output_price,
                           "currency": mi.currency},
            "workspace": str(h.workspace_root), "mode": h.config.permissions.mode, "profile": h.config.profile,
            # 全自主模式能不能用：系统沙箱要实际生效。不能用时控制台把这一项置灰并显示原因
            "autonomy": {"available": not (why := h.autonomy_problem()), "reason": why,
                         "warnings": h.autonomy_warnings() if not why else []},
            "tools": [{"name": t.name, "description": t.description, "effect": str(t.effect)} for t in h.tools],
            "budget": h.config.budget.__dict__, "worker_id": h.worker_id,
            **more,
            "capabilities": {"web": _web_info(h), **more.get("capabilities", {})},
        }

    @r.get("/settings")
    async def settings(h: Harness = Depends(dep)) -> dict[str, Any]:
        """「环境与安全」页：当前生效的配置（只读汇总）。修改走配置页（``routes_config``）：只写用户配置，放宽的设置要逐条确认，
        对外监听时按暴露面限制；项目配置仍然只能经信任确认生效。MCP 只给名字、工具数与注解策略：启动参数里常带密钥。"""
        c, pc = h.config, h.config.permissions
        names = [t.name for t in h.tools]

        def mcp_entry(n: str, spec: dict[str, Any]) -> dict[str, Any]:
            prefix = f"mcp__{n}__"
            tools = [t for t in h.tools if t.name.startswith(prefix)]
            argv = mcp_argv(spec)
            return {"name": n, "transport": "stdio" if spec.get("command") else "http", "tools": len(tools),
                    "trust_annotations": spec.get("trust_annotations") is True,
                    "sandbox": h.confinement.scoped("mcp", n, spec).status(),
                    "read_only": [t.name.removeprefix(prefix) for t in tools if str(t.effect) == "read"],
                    "ignored_hints": sum(1 for t in tools if getattr(t, "ignored_hints", None)),
                    # 供应链：引用的文件只给路径，没锁版本的只给包名（URL 里的账号、查询串去掉）——完整的启动参数里常带密钥
                    "files": [str(f) for f in referenced_files(argv, mcp_base(spec, h.workspace_root), spec.get("env"))],
                    "unpinned": unpinned_packages(argv, mcp_base(spec, h.workspace_root), spec.get("env"))}

        return {
            "workspace": str(h.workspace_root),
            "model": {"provider": h.provider.name, "model": h.model, "fallback": list(c.fallback_models),
                      "context_window": c.context.context_window or h.model_info.context_window,
                      "max_output": h.model_info.max_output,
                      # 单价（每百万 token）：都是 0 时界面说明费用按 0 计，时间线上的费用显示“—”而不是“$0”
                      "price": {"input": h.model_info.input_price, "output": h.model_info.output_price,
                                "currency": h.model_info.currency}},
            "profile": c.profile,
            "permissions": {"mode": pc.mode, "on_ask": pc.on_ask, "approval_timeout": pc.approval_timeout,
                            "auto_allow_sandboxed": pc.auto_allow_sandboxed,
                            "rules": list(pc.rules), "baseline": len(MANAGED_BASELINE),
                            "strip_secret_env": pc.strip_secret_env, "require_pinned": pc.require_pinned,
                            "auto_approve": list(pc.auto_approve)},
            "sandbox": h.confinement.status(),
            "access": {"token": bool(token), "hosts": sorted(hosts), "token_path": str(flywhl_home() / "server_token")},
            "hooks": [{"event": hc.event, "matcher": hc.matcher, "command": redact_text(hc.command), "timeout": hc.timeout,
                       "fail_closed": hc.closed, "env": sorted({*hc.env, *hc.pass_env}),   # 只给变量名
                       "sandbox": h.confinement.scoped("hook", hc.event, {"sandbox": hc.sandbox, "sandbox_network": hc.sandbox_network,
                                                                         "network_allow": hc.network_allow}).status(),
                       "files": [str(f) for f in referenced_files(hc.command, h.workspace_root, hc.env)],
                       "unpinned": unpinned_packages(hc.command, h.workspace_root, hc.env)} for hc in c.hooks],
            "mcp": [mcp_entry(n, spec) for n, spec in c.mcp_servers.items()],
            "budget": dict(c.budget.__dict__), "snapshots": c.snapshots, "verify_command": redact_text(c.verify_command or "") or None,
            "tools": len(names), **({"web": web} if (web := _web_settings(h)) is not None else {}),
        }

    # ------------------------------------------------------------------ 会话
    @r.get("/sessions")
    async def sessions(archived: bool = False, h: Harness = Depends(dep)) -> list[dict[str, Any]]:
        out = []
        for s in h.store.list_sessions(limit=200):
            if bool(s.meta.get("archived")) != archived:
                continue
            runs = h.store.list_runs(s.id, limit=1)
            out.append({"id": s.id, "title": s.title, "updated_at": s.updated_at, "mode": s.meta.get("mode"),
                        "archived": archived, "last_run": runs[0].to_dict() if runs else None,
                        "active_run": h.active_run_of(s.id)})
        return out

    @r.post("/sessions")
    async def new_session(body: NewSession, h: Harness = Depends(dep)) -> dict[str, Any]:
        """``capabilities.web`` 在这里定：clamp 到用户配置的上限，之后只能收紧。开工请求（/runs）不带能力，
        免得每次开工都能放宽。"""
        want = body.capabilities.web if body.capabilities is not None else None
        if want is not None and want not in WEB_LEVELS:
            raise HTTPException(400, f"capabilities.web 只能是 {'、'.join(WEB_LEVELS)}")
        cap = h.web_capability(want)
        try:
            s = h.create_session(body.title or "新会话", mode=body.mode, capabilities=cap)
        except ValueError as e:   # 全自主模式而沙箱没生效、模式名写错
            raise HTTPException(400, str(e))
        out = {**s.to_dict(), "meta": {k: v for k, v in s.meta.items() if k not in _BULKY_META}}
        if cap is not None:
            out["capabilities"] = {"web": cap["web"], "requested": cap["requested"], "reason": cap["reason"]}
        elif want not in (None, "off"):   # 没启用联网时照样回答“为什么没开”，其余字段与以前一样
            out["capabilities"] = {"web": "off", "requested": want, "reason": h.web_ceiling()[1]}
        return out

    @r.patch("/sessions/{sid}/capabilities")
    async def patch_capabilities(sid: str, body: Capabilities, h: Harness = Depends(dep)) -> dict[str, Any]:
        """开工后只能收紧：放宽返回 409。收紧在下一次工具调用时生效（执行层每次都读最新值）。"""
        _session_or_404(h, sid)
        if body.web not in WEB_LEVELS:
            raise HTTPException(400, f"capabilities.web 只能是 {'、'.join(WEB_LEVELS)}")
        try:
            cap = h.set_capabilities(sid, body.web)
        except PermissionError as e:
            raise HTTPException(409, f"{e}") from None
        return {"web": cap["web"], "requested": cap.get("requested"), "reason": cap.get("reason", "")}

    @r.get("/sessions/{sid}")
    async def session_detail(sid: str, h: Harness = Depends(dep)) -> dict[str, Any]:
        s = _session_or_404(h, sid)
        log = h.log(sid)
        view = log.context()
        runs = h.store.list_runs(sid, limit=50)
        return {
            "session": {**s.to_dict(), "meta": {k: v for k, v in s.meta.items() if k not in _BULKY_META}},
            "messages": [m.to_dict() for m in log.messages()],
            # 时间线：当前分支上的条目（消息 + 压缩摘要），UI 按它渲染，压缩点显示为折叠分隔线
            "timeline": [{"id": e.id, "kind": e.kind, "run_id": e.run_id,
                          **({"message": e.payload} if e.kind == "message" else {"payload": e.payload})}
                         for e in log.path()],
            "context_ids": view.entry_ids,
            "compaction": view.compaction.payload if view.compaction else None,
            "runs": [r.to_dict() for r in runs],
            # 时间线按历史重绘时，值得留下的提示按运行补回（实时提示只在运行进行中出现）
            "notices": h.store.list_notices([r.id for r in runs], KEPT_NOTICES),
            "active_run": _run_dict(h, ar) if (ar := h.active_run_of(sid)) else None,
            "approvals": [_approval_dict(h, a) for a in h.store.list_approvals("pending")],
        }

    @r.patch("/sessions/{sid}")
    async def patch_session(sid: str, body: SessionPatch, h: Harness = Depends(dep)) -> dict[str, Any]:
        """重命名、归档。只改元数据：不刷新 updated_at，会话在列表里的位置不变。"""
        s = _session_or_404(h, sid)
        fields: dict[str, Any] = {}
        if body.title is not None:
            title = " ".join(body.title.split())[:80]   # 折叠换行与连续空白：标题只占一行
            if not title:
                raise HTTPException(400, "标题不能为空")
            fields["title"] = title
        if body.archived is not None:
            if body.archived and h.active_run_of(sid):
                raise HTTPException(409, "会话正在运行，结束后再归档")
            fields["meta"] = {**s.meta, "archived": body.archived}
        h.store.update_session(sid, touch=False, **fields)
        s = _session_or_404(h, sid)
        return {"id": s.id, "title": s.title, "archived": bool(s.meta.get("archived"))}

    @r.get("/sessions/{sid}/export")
    async def export_session(sid: str, injected: bool = False, h: Harness = Depends(dep)) -> Response:
        """当前分支的对话记录，Markdown 格式（给人读；可回放的轨迹见 /api/runs/{rid}/trajectory）。"""
        s = _session_or_404(h, sid)
        name = re.sub(r"[\\/:*?\"<>|\s]+", "-", s.title).strip("-.")[:60] or s.id
        return Response(session_markdown(h.store, sid, include_injected=injected),
                        media_type="text/markdown; charset=utf-8",
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}.md"})

    @r.get("/sessions/{sid}/tree")
    async def session_tree(sid: str, h: Harness = Depends(dep)) -> list[dict[str, Any]]:
        _session_or_404(h, sid)
        return h.log(sid).tree()

    @r.get("/sessions/{sid}/context")
    async def context_inspector(sid: str, h: Harness = Depends(dep)) -> dict[str, Any]:
        """上下文检查器：模型此刻会看到什么、每部分占多少 token、离压缩阈值还有多远。"""
        s = _session_or_404(h, sid)
        view = h.log(sid).context()
        cm = ContextManager(h.config.context, h.model_info)
        sp = s.meta.get("system_prompt", "")
        pc = s.meta.get("project_context") or ""   # 不在历史里，但每次请求都带着，水位要算上
        mem_meta = s.meta.get("memory") or {}       # 长期记忆快照同样排在前缀里：正文在记忆目录，按摘要取
        mc = (h.memory.get_snapshot(mem_meta["digest"]) if h.memory is not None and mem_meta.get("digest") else None) or ""
        sk_meta = s.meta.get("skills") or {}        # 技能清单排在项目指令与记忆之间，正文在会话库
        sc = (h.store.blobs.get(f"skills:{sid}", sk_meta["digest"]) if sk_meta.get("digest") else None) or ""
        # 联网工具按会话钉住的名单算，与实际发出的请求一致：没开联网的会话不带它们；开工后收紧只是屏蔽，规格照样发送
        pinned = set(s.meta.get("tools") or ())
        specs = [t.spec() for t in h.tools if not t.egress or t.name in pinned]
        stats = cm.estimate(view.messages, "\n\n".join(x for x in (sp, pc, sc, mc) if x), specs)
        items = [{"id": m.id, "role": m.role, "kind": m.kind, "tool": m.tool_name, "tokens": message_tokens(m),
                  "preview": (m.text or ", ".join(c.name for c in m.tool_calls))[:160]} for m in view.messages]
        if mc:
            items.insert(0, {"id": "memory-context", "role": "user", "kind": "memory_context", "tool": None,
                             "tokens": estimate_tokens(mc), "preview": mc[:160], "digest": mem_meta.get("digest")})
        if sc:
            items.insert(0, {"id": "skills-context", "role": "user", "kind": "skills_context", "tool": None,
                             "tokens": estimate_tokens(sc), "preview": sc[:160], "digest": sk_meta.get("digest")})
        if pc:
            items.insert(0, {"id": "project-context", "role": "user", "kind": "project_context", "tool": None,
                             "tokens": estimate_tokens(pc), "preview": pc[:160]})
        return {"stats": stats.to_dict(), "system_tokens": estimate_tokens(sp),
                "tools_tokens": estimate_tokens(json.dumps(specs, ensure_ascii=False)),
                "messages_tokens": sum(i["tokens"] for i in items), "items": items,
                "system_prompt": sp, "compaction": view.compaction.payload if view.compaction else None,
                "memory": {"digest": mem_meta.get("digest", ""), "stats": mem_meta.get("stats") or {},
                           "legacy": bool(mem_meta.get("legacy")), "text": mc} if mem_meta else None,
                "skills": {"digest": sk_meta.get("digest", ""), "stats": sk_meta.get("stats") or {}, "text": sc}
                if sk_meta else None}

    @r.post("/sessions/{sid}/mode")
    async def set_mode(sid: str, body: ModeBody, h: Harness = Depends(dep)) -> dict[str, Any]:
        _session_or_404(h, sid)
        try:
            h.set_mode(sid, body.mode)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "mode": body.mode}

    @r.post("/sessions/{sid}/runs")
    async def start(sid: str, body: Prompt, h: Harness = Depends(dep)) -> dict[str, Any]:
        _session_or_404(h, sid)
        try:
            run = await h.start_run(sid, body.prompt, skill=body.skill.model_dump() if body.skill else None)
        except Harness.SkillRefused as e:
            raise HTTPException(400, str(e))
        except RuntimeError as e:
            raise HTTPException(409, str(e))
        return _run_dict(h, run.id)

    @r.post("/sessions/{sid}/branch")
    async def branch(sid: str, body: BranchBody, h: Harness = Depends(dep)) -> dict[str, Any]:
        _session_or_404(h, sid)
        try:
            h.branch(sid, body.entry_id)
        except (RuntimeError, KeyError) as e:
            raise HTTPException(409, str(e))
        return {"ok": True}

    @r.post("/sessions/{sid}/compact")
    async def compact(sid: str, h: Harness = Depends(dep)) -> dict[str, Any]:
        _session_or_404(h, sid)
        try:
            res = await h.compact(sid)
        except RuntimeError as e:
            raise HTTPException(409, str(e))
        return {"ok": res is not None, "result": res}

    @r.get("/sessions/{sid}/snapshots")
    async def snapshots(sid: str, h: Harness = Depends(dep)) -> list[dict[str, Any]]:
        s = _session_or_404(h, sid)
        if h.foreign_workspace(s):
            return []
        ws = h.workspace(s)
        rows = await ws.shadow.log() if ws.shadow else []
        # 快照按工作区记：同一工作区的会话看到的是同一串快照。标出每条是谁留下的，前端据此区分“本会话”
        owners = h.store.snapshot_owners([x["sha"] for x in rows])
        for x in rows:
            o = owners.get(x["sha"])
            if o:
                x["owner"] = {**o, "mine": sid in (o["session_id"], o["parent_session_id"])}
            elif x["message"] == "before human edit":
                x["owner"] = {"human": True, "mine": False}
        return rows

    @r.post("/sessions/{sid}/rollback")
    async def rollback(sid: str, body: RollbackBody, h: Harness = Depends(dep)) -> dict[str, Any]:
        s = _session_or_404(h, sid)
        if h.active_run_of(sid):
            raise HTTPException(409, "会话正在运行，无法回滚")
        if why := h.foreign_workspace(s):
            raise HTTPException(409, why)
        ws = h.workspace(s)
        if ws.shadow is None:
            raise HTTPException(400, "未启用快照")
        if not _SHA.fullmatch(body.sha):   # 原样拼进 git 参数：--output=… 这类选项能在任意位置写文件
            raise HTTPException(400, "快照编号必须是 7–64 位十六进制 commit sha")
        try:
            changed = await ws.shadow.restore(body.sha)
        except (RuntimeError, ValueError) as e:
            raise HTTPException(400, f"回滚失败：{e}")
        return {"ok": True, "changed": changed}

    # ------------------------------------------------------------------ Run
    @r.get("/runs")
    async def runs(limit: int = 200, children: bool = False, h: Harness = Depends(dep)) -> list[dict[str, Any]]:
        """跨会话的运行列表（运行记录页）。默认不含子代理的 Run——它们在父 Run 的 task 调用里查看。"""
        titles: dict[str, str] = {}
        out = []
        for r in h.store.list_runs(limit=max(1, min(limit, 1000))):
            if r.parent_run_id and not children:
                continue
            if r.session_id not in titles:
                s = h.store.get_session(r.session_id)
                titles[r.session_id] = s.title if s else ""
            d = {k: v for k, v in r.to_dict().items() if k not in ("checkpoint", "config")}
            d["session_title"] = titles[r.session_id]
            d["active"] = r.id in h._active
            out.append(d)
        return out

    @r.get("/runs/{rid}")
    async def run_detail(rid: str, h: Harness = Depends(dep)) -> dict[str, Any]:
        d = _run_dict(h, rid)
        d["steps"] = [st.__dict__ for st in h.store.list_steps(rid)]
        return d

    @r.post("/runs/{rid}/cancel")
    async def cancel(rid: str, h: Harness = Depends(dep)) -> dict[str, Any]:
        return {"ok": await h.cancel(rid, reason="用户在 Web UI 点击停止", by="web-user")}

    @r.post("/runs/{rid}/pause")
    async def pause(rid: str, h: Harness = Depends(dep)) -> dict[str, Any]:
        return {"ok": await h.pause(rid)}

    @r.post("/runs/{rid}/resume")
    async def resume(rid: str, h: Harness = Depends(dep)) -> dict[str, Any]:
        try:
            await h.resume(rid)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(409, str(e))
        return _run_dict(h, rid)

    @r.post("/runs/{rid}/retry")
    async def retry(rid: str, h: Harness = Depends(dep)) -> dict[str, Any]:
        """失败的 Run 从持久化的历史继续（attempt + 1），而不是从头再来。"""
        try:
            await h.retry(rid)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(409, str(e))
        return _run_dict(h, rid)

    @r.post("/runs/{rid}/steer")
    async def steer(rid: str, body: Steer, h: Harness = Depends(dep)) -> dict[str, Any]:
        fn = h.follow_up if body.mode == "follow_up" else h.steer
        if not fn(rid, body.text):
            raise HTTPException(409, "Run 未在运行")
        return {"ok": True}

    @r.get("/runs/{rid}/trajectory")
    async def trajectory(rid: str, h: Harness = Depends(dep)) -> JSONResponse:
        if h.store.get_run(rid) is None:
            raise HTTPException(404, "Run 不存在")
        return JSONResponse(export_trajectory(h.store, rid), headers={
            "Content-Disposition": f'attachment; filename="trajectory-{rid}.json"'})

    @r.post("/runs/{rid}/replay")
    async def replay(rid: str, h: Harness = Depends(dep)) -> dict[str, Any]:
        from ..observe.replay import replay_run

        run = h.store.get_run(rid)
        s = h.store.get_session(run.session_id) if run is not None else None
        # 回放先把会话记录的工作区整个复制一份再执行：在项目外的（会话库可能是随仓库带进来的）不复制
        if s is not None and (why := h.foreign_workspace(s, "不回放：回放会先把那个目录整个复制一份")):
            raise HTTPException(409, why)
        # 页面上的回放只看报告，用完就删临时副本；要检查副本用 CLI 的 flywhl replay
        rep = await replay_run(h.store, rid, config=h.config, base_tools=h.tools, keep_workspace=False)
        return rep.to_dict()

    @r.get("/runs/{rid}/events")
    async def events(rid: str, request: Request, after: int = 0, h: Harness = Depends(dep)) -> StreamingResponse:
        _run_dict(h, rid)
        try:
            last = int(request.headers.get("last-event-id") or after or 0)
        except ValueError:   # 坏掉的 Last-Event-ID：从头补发，不报 500
            last = 0

        async def gen():
            # 有界队列：客户端读得慢时 pump 阻塞，背压传回 EventHub（其队列满了会触发 _LAGGED → 从库补齐）
            q: asyncio.Queue = asyncio.Queue(256)

            async def pump() -> None:
                try:
                    async for ev in h.subscribe(rid, last):
                        await q.put(ev)
                except asyncio.CancelledError:
                    return  # 消费端已经退出（客户端断开）：不再放结束标记——队列满时阻塞的 put 会让任务永远卡住
                await q.put(None)  # 正常结束：消费端还在读，阻塞式放入即可（背压）

            task = asyncio.create_task(pump())
            yield "retry: 1500\n\n"
            try:
                while True:
                    try:
                        ev = await next_or_closing(q, closing, 15)
                    except asyncio.TimeoutError:
                        if await request.is_disconnected():
                            break
                        yield ": ping\n\n"
                        continue
                    if ev is CLOSING:   # 服务在关停：结束这条流，浏览器稍后自动重连
                        break
                    if ev is None:
                        yield "event: stream_end\ndata: {}\n\n"
                        break
                    yield f"id: {ev.seq}\nevent: {ev.type}\ndata: {json.dumps(ev.to_dict(), ensure_ascii=False, default=str)}\n\n"
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ------------------------------------------------------------------ 审批
    @r.get("/approvals")
    async def approvals(status: str | None = None, by: str | None = None, h: Harness = Depends(dep)) -> list[dict[str, Any]]:
        """不给参数时列待审批的。``by`` 按决定者筛选，如 ``policy:autonomous``（全自主模式的裁决）：这时 ``status`` 默认
        不限，取这个决定者最近的 500 条，不现算预览（已经定了的不用再审）。"""
        if by is None:
            return [_approval_dict(h, a) for a in h.store.list_approvals("pending" if status is None else (status or None))]
        out = []
        for a in h.store.list_approvals(status or None, limit=500, decided_by=by):
            s = h.store.get_session(a.session_id)
            out.append({**a.to_dict(), "session_title": s.title if s else None})
        return out

    @r.get("/approvals/stats")
    async def approvals_stats(h: Harness = Depends(dep)) -> dict[str, Any]:
        """审批疲劳指标：最近 500 条审批记录现算（同类重复批准要逐条生成授权规则，不能无限制地往前翻）。"""
        return approval_stats(h.store.list_approvals(None, limit=500), lambda a: _grant_key(h, a))

    @r.post("/approvals/{aid}")
    async def decide(aid: str, body: ApprovalBody, h: Harness = Depends(dep)) -> dict[str, Any]:
        ok = h.resolve_approval(aid, body.approved, by="web-user", reason=body.reason,
                                edited_args=body.edited_args, remember=body.remember)
        if not ok:
            raise HTTPException(409, "审批已被处理（超时、取消或重复提交）")
        return {"ok": True}

    return r


def create_app(harness: Harness, *, auto_recover: bool = True, token: str | None = None,
               allowed_hosts: Iterable[str] = (), pool: HarnessPool | None = None,
               terminals: Any = None, terminal_off: str = "没有启用集成终端", config_policy: str = "full") -> FastAPI:
    """``allowed_hosts`` 追加到回环地址之外的可信主机名，不接受 ``"*"``。

    ``terminals`` 是 ``runtime.terminal.TerminalManager``：给了才挂终端接口，``terminal_off`` 是没给时界面上显示的原因。
    开不开由 ``exposure.terminal_policy`` 决定（命令行负责），这里默认关。``config_policy`` 是配置界面能改到什么程度
    （full / safe / readonly，见 ``routes_config``），同样由命令行按暴露面算出。

    默认项目的 Harness 会被配置热更新换掉：请求一律经 ``projects.default`` 取当前的那个，不要留着 ``harness`` 的引用。

    ``harness`` 是默认项目，接口挂在 ``/api``；其余项目由 ``pool`` 按需打开，接口挂在 ``/api/p/{pid}``。
    不给 ``pool`` 时只服务默认项目（``/api/p/<默认项目>`` 也能用）：池里没有命令行覆盖项，不能替别的项目套用。"""
    hosts = set(LOOPBACK_HOSTS) | {x.lower() for x in allowed_hosts}
    if "*" in hosts:
        raise ValueError("allowed_hosts 不接受 \"*\"：Host 白名单不能关闭，请写出具体的主机名或 IP")
    if pool is not None and pool.default is not harness:
        raise ValueError("pool 的默认项目必须就是 harness")
    projects = pool or HarnessPool(harness, auto_recover=auto_recover)
    file_events = FileEvents(projects)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        recovered = await projects.start_default(auto_recover=auto_recover)
        if recovered:
            print(f"[flywhl] 已恢复 {len(recovered)} 个中断的运行：{recovered}")
        projects.start()
        projects.start_watch()   # 用户配置、密钥文件被外部修改时热更新
        yield
        await file_events.aclose()   # 先停变更推送：watcher 不再盯着即将关闭的项目
        if terminals is not None:
            await terminals.aclose()   # 终端进程组先 SIGHUP，3 秒后 SIGKILL
        await projects.aclose()   # 按需打开的项目先关：同样在安全点暂停
        await projects.close_default()  # 活动 Run 在安全点暂停，重启后自动继续

    app = FastAPI(title="flywhl-harness", version=__version__, lifespan=lifespan)
    app.state.projects, app.state.file_events, app.state.terminals = projects, file_events, terminals
    if terminals is not None:
        projects.terminal_count = terminals.count
    closing = asyncio.Event()

    def begin_shutdown() -> None:
        """服务开始关停（uvicorn 停止接受新连接之前）：让推送流收尾，优雅关停才等得到所有连接断开"""
        closing.set()
        file_events.end_streams()

    app.state.begin_shutdown = begin_shutdown
    # WebSocket 握手不经过下面的 HTTP 中间件：单独校验 Host、Origin 与令牌
    app.add_middleware(WebSocketGuard, hosts=hosts, token=token, cookie_name=TOKEN_COOKIE)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        resp = await _guard(request, call_next)
        for k, v in SECURITY_HEADERS.items():   # 错误响应也带上：401 页、403 都可能被嵌进别的页面
            resp.headers.setdefault(k, v)
        return resp

    async def _guard(request: Request, call_next):
        # 1) Host 白名单：DNS 重绑定时 Host 是攻击者的域名
        if _hostname(request.headers.get("host", "")) not in hosts:
            return JSONResponse({"detail": "Host 不在白名单中（可用 --allow-host 添加）"}, status_code=403)
        # 2) 跨站写请求：Origin（含 "null"）必须与 Host 同源，端口也要一致（Host 已经过上面的白名单）
        origin = request.headers.get("origin")
        if request.method not in _SAFE_METHODS and origin is not None:
            if not _same_origin(origin, request.headers.get("host", "")):
                return JSONResponse({"detail": "拒绝跨站请求"}, status_code=403)
        # 3) 访问令牌：查询串里的只在 / 兑换（随后 303 去掉），其他路径只认 cookie 与 Authorization
        if token:
            auth = request.headers.get("authorization", "")
            query = request.query_params.get("token") if request.url.path == "/" else None
            supplied = (query or request.cookies.get(TOKEN_COOKIE)
                        or (auth[7:] if auth.lower().startswith("bearer ") else ""))
            if not hmac.compare_digest(supplied.encode(), token.encode()):
                if request.url.path == "/":
                    # 令牌文件跟着 FLYWHL_HOME 走，和“环境与安全”页显示的路径一致
                    page = _TOKEN_PAGE.replace("{token_path}", html.escape(str(flywhl_home() / "server_token")))
                    return HTMLResponse(page, status_code=401)
                return JSONResponse({"detail": "需要访问令牌：请用启动时打印的链接打开"}, status_code=401)
            if query:
                resp = RedirectResponse("/", status_code=303)   # 写入 cookie 后去掉地址栏里的令牌
                resp.set_cookie(TOKEN_COOKIE, token, max_age=TOKEN_MAX_AGE, httponly=True, samesite="strict")
                return resp
        # 4) 请求体上限：会话库与内存都扛不住任意大的请求。分块上传没有 Content-Length，读完之前无从判断大小，
        #    控制台与 CLI 也从不分块：直接要求带长度
        if "transfer-encoding" in request.headers:
            return JSONResponse({"detail": "请求必须带 Content-Length（不接受分块上传）"}, status_code=411)
        try:
            size = int(request.headers.get("content-length") or 0)
        except ValueError:
            size = 0
        if size > MAX_BODY:
            return JSONResponse({"detail": f"请求体超过 {MAX_BODY // 1024 // 1024} MB"}, status_code=413)
        return await call_next(request)

    async def default_harness() -> Harness:
        return projects.default

    async def project_harness(pid: str) -> Harness:
        try:
            return await projects.get(pid)
        except KeyError:
            raise HTTPException(404, f"项目不存在：{pid}") from None
        except PoolFull as e:
            raise HTTPException(503, str(e)) from None
        except ValueError as e:   # 目录没了、数据目录冲突、项目配置自相矛盾
            raise HTTPException(409, str(e)) from None

    def extra(x: Harness) -> dict[str, Any]:
        term = {"enabled": True} if terminals is not None else {"enabled": False, "reason": terminal_off}
        return {"projects": projects_info(projects, x),
                "capabilities": {"files": {"enabled": True, "watch": file_events.mode}, "terminal": term}}

    app.include_router(_api_router(default_harness, token=token, hosts=hosts, info_extra=extra, closing=closing), prefix="/api")
    app.include_router(_api_router(project_harness, token=token, hosts=hosts, info_extra=extra, closing=closing),
                       prefix="/api/p/{pid}")
    app.include_router(projects_router(projects), prefix="/api")
    app.include_router(config_router(projects, policy=config_policy), prefix="/api")
    app.include_router(files_router(default_harness), prefix="/api/fs")
    app.include_router(files_router(project_harness), prefix="/api/p/{pid}/fs")
    app.include_router(events_router(file_events), prefix="/api")
    app.include_router(session_files_router(default_harness), prefix="/api")
    app.include_router(session_files_router(project_harness), prefix="/api/p/{pid}")
    app.include_router(memory_router(default_harness, policy=config_policy), prefix="/api")
    app.include_router(memory_router(project_harness, policy=config_policy), prefix="/api/p/{pid}")
    app.include_router(skills_router(default_harness, policy=config_policy), prefix="/api")
    app.include_router(skills_router(project_harness, policy=config_policy), prefix="/api/p/{pid}")
    if terminals is not None:
        from .routes_terminal import terminal_router

        app.include_router(terminal_router(project_harness, terminals), prefix="/api/p/{pid}")

    # ------------------------------------------------------------------ 静态资源
    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    app.mount("/static", RevalidatingStaticFiles(directory=WEB_DIR), name="static")
    return app
