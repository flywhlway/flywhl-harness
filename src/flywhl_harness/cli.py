"""命令行入口：``flywhl``。

    flywhl serve                 启动 Web UI（默认 http://127.0.0.1:8765）
    flywhl chat                  终端交互（Ctrl-C 取消当前运行，连按两次退出）
    flywhl run "列出目录"         一次性执行；--json 输出 JSONL 事件流（便于脚本/CI 集成）
    flywhl sessions | runs       查看会话与运行
    flywhl resume <run_id>       恢复暂停/中断的运行
    flywhl retry <run_id>        重试失败的运行（从持久化的历史继续，attempt + 1）
    flywhl recover               接管心跳过期（Worker 崩溃）的运行并自动恢复
    flywhl replay <run_id>       确定性回放；--fork-at N 从第 N 次模型调用起换成当前模型（反事实回放）
    flywhl trace <run_id>        导出轨迹（含 OTel GenAI 风格的 span）
    flywhl tools                 列出工具及其副作用等级
    flywhl doctor                模型接入自检：对每个配置了密钥的供应商跑流式文本 + 工具往返

启动时读取当前目录的 ``.env``，但只接受各家密钥与模型选择类变量（见 ``IMPLICIT_ENV_KEYS``）；
地址、代理、权限模式等变量要么写进环境，要么用 ``--env-file`` 显式指定（表示你信任这个文件）。
当前目录的 ``flywhl.toml`` 同理：其中执行命令、改变请求去向、放宽审批的设置要先信任——终端里逐项确认，
或加 ``--trust``；非交互运行时忽略并提示。``-c`` 显式指定的文件视为可信。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import secrets
import signal
import sys
import time
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .config import (PROFILE_NAMES, HarnessConfig, TrustRequest, flywhl_home, is_workspace_trusted, load_dotenv,
                     read_dotenv, record_workspace_trust, trust_root)
from .events import E, Event
from .llm.profiles import PROFILES
from .policy.approvals import ApprovalDecision
from .policy.permissions import outside_rule
from .runtime.manager import AutonomyUnavailable, ForeignWorkspace, Harness
from .runtime.projects import HarnessPool, ServeOverrides
from .tools.confine import OFF_HINT, Confinement
from .tools.mcp import MCPError

C = {"dim": "\033[2m", "red": "\033[31m", "green": "\033[32m", "yellow": "\033[33m", "blue": "\033[34m",
     "cyan": "\033[36m", "bold": "\033[1m", "reset": "\033[0m"}
if not sys.stdout.isatty():
    C = {k: "" for k in C}


def _c(color: str, text: str) -> str:
    return f"{C[color]}{text}{C['reset']}"


def _fmt_tokens(n: int) -> str:
    return f"{n / 1000:.1f}K" if n >= 1000 else str(n)


# 模型输出、工具输出、会话标题都可能夹带终端控制序列：ESC[2J 清屏、\r 回到行首改写已打印的内容、
# OSC 52 写剪贴板、OSC 8 伪装链接——足以把审批提示改写成另一条命令的样子。打印前去掉 C0 / C1 控制字符
# （保留换行与制表符）和 Unicode 双向控制符（让显示顺序与实际顺序不同的 “Trojan Source” 手法）
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")


def _safe(text: Any) -> str:
    return _CONTROL.sub("", str(text))


class TerminalRenderer:
    """把事件流渲染到终端。只依赖事件，不依赖 harness 内部——任何事件消费者都可以这样写。"""

    def __init__(self, show_thinking: bool = False):
        self.show_thinking = show_thinking
        self.in_text = False
        self.in_thinking = False

    def _nl(self) -> None:
        if self.in_text or self.in_thinking:
            print()
        self.in_text = self.in_thinking = False

    def __call__(self, ev: Event) -> None:
        d = ev.data
        t = ev.type
        if t == E.MESSAGE_UPDATE:
            if d["kind"] == "text":
                if self.in_thinking:
                    self._nl()
                print(_safe(d["delta"]), end="", flush=True)
                self.in_text = True
            elif d["kind"] == "thinking" and self.show_thinking:
                print(_c("dim", _safe(d["delta"])), end="", flush=True)
                self.in_thinking = True
        elif t == E.TOOL_START:
            self._nl()
            print(_c("cyan", f"⚙ {_safe(d.get('summary') or d['name'])}") + _c("dim", f"  [{d.get('effect')}]"))
        elif t == E.TOOL_UPDATE:
            up = d.get("update") or {}
            if up.get("output"):
                print(_c("dim", _safe(up["output"].rstrip("\n"))), flush=True)
            elif (sub := up.get("subagent")) and (sub.get("event") or {}).get("type") == E.TOOL_START:
                # 子代理的事件包在父 Run 的 tool_update 里透传：CLI 只显示它调用了哪些工具
                sd = sub["event"].get("data") or {}
                print(_c("dim", _safe(f"    ↳ [{sub.get('description')}] {sd.get('summary') or sd.get('name')}")), flush=True)
        elif t == E.TOOL_END:
            first = _safe(d.get("content") or "").strip().splitlines()[:1]
            mark = _c("red", "  ✗") if d.get("is_error") else _c("green", "  ✓")
            print(f"{mark} {_c('dim', str(d.get('status')))} {_c('dim', (first[0] if first else '')[:120])}"
                  + _c("dim", f"  {d.get('duration_ms', 0)}ms"))
        elif t == E.COMPACTION_START:
            self._nl()
            print(_c("yellow", f"⟲ 上下文压缩：{_fmt_tokens(d['tokens'])} / {_fmt_tokens(d['window'])} tokens"))
        elif t == E.COMPACTION_END and not d.get("skipped"):
            print(_c("yellow", f"  压缩完成：{_fmt_tokens(d['tokens_before'])} → {_fmt_tokens(d['tokens_after'])}"
                                f"（摘要了 {d['summarized']} 条消息）"))
        elif t == E.NOTICE:
            self._nl()
            print(_c("yellow", f"! {_safe(d.get('text'))}"))
        elif t == E.MODEL_RETRY:
            self._nl()
            print(_c("yellow", f"↻ 模型调用重试 #{d.get('attempt')}（{d.get('kind')}），{d.get('delay')}s 后重试"))
        elif t == E.RUN_END:
            self._nl()
            u = d.get("usage") or {}
            color = "green" if d["status"] == "completed" else "yellow"
            tin = u.get("input_tokens", 0) + u.get("cache_read_tokens", 0) + u.get("cache_write_tokens", 0)
            cache = f"（缓存命中 {_fmt_tokens(u['cache_read_tokens'])}）" if u.get("cache_read_tokens") else ""
            print(_c(color, f"■ {d['status']}") + _c("dim", f"  {_safe(d.get('reason', ''))} · {d.get('turns', 0)} 轮 · "
                  f"输入 {_fmt_tokens(tin)}{cache} / 输出 {_fmt_tokens(u.get('output_tokens', 0))} tokens"
                  f" · ${u.get('cost_usd', 0):.4f}"))


async def terminal_approval(rec) -> ApprovalDecision:
    """终端审批：展示真实动作与参数（而不是模型的自我描述）。"""
    print()
    print(_c("bold", f"⚠ 需要审批：{_safe(rec.summary)}") + _c("dim", f"  [风险 {rec.risk}] {_safe(rec.reason)}"))
    print(_c("dim", _safe(json.dumps(rec.args, ensure_ascii=False, indent=2)[:1500])))
    # 人工门每次都问，没有“总是允许”。文件工具只有过这道门时风险才是 critical
    once = bool(rec.args.get("outside_sandbox")) or (rec.tool in ("write", "edit") and rec.risk == "critical")
    prompt = "  [y] 允许  [n] 拒绝 > " if once else "  [y] 允许  [n] 拒绝  [a] 本会话总是允许 > "
    ans = (await asyncio.to_thread(input, prompt)).strip().lower()
    if ans in ("y", "yes", "是") or (ans == "a" and not once):
        return ApprovalDecision(True, by="terminal-user", remember=ans == "a")
    reason = "" if ans in ("n", "no", "") else ans
    return ApprovalDecision(False, by="terminal-user", reason=reason)


# 启动目录的 .env 可能来自不可信仓库（工作区默认就是启动目录），只放行“最多换一家官方端点或多花点钱”的变量。
# 用白名单而不是黑名单：*_BASE_URL、HTTPS_PROXY + SSL_CERT_FILE、权限模式、数据目录……能被滥用的变量列不全。
IMPLICIT_ENV_KEYS = frozenset({k for p in PROFILES.values() for k in p.key_env} | {
    "FLYWHL_MODEL", "FLYWHL_FALLBACK_MODELS", "LLM_PRIMARY_MODEL", "LLM_FALLBACK_MODEL",
    "FLYWHL_THINKING", "FLYWHL_REASONING_EFFORT", "FLYWHL_CNY_PER_USD",
    "BOCHA_API_KEY",   # 联网搜索后端的密钥，与模型密钥同类；端点只认用户配置
})


def load_env(env_file: str | None) -> tuple[list[str], list[str]]:
    """返回 (加载的变量名, 被忽略的变量名)。``--env-file`` 是用户显式信任的文件，全部加载。"""
    if env_file:
        return load_dotenv(env_file), []
    ignored = [k for k in read_dotenv(".env") if k not in IMPLICIT_ENV_KEYS and k not in os.environ]
    return load_dotenv(".env", allow=IMPLICIT_ENV_KEYS.__contains__), ignored


def confirm_trust(args: argparse.Namespace) -> Callable[[TrustRequest], bool]:
    """项目配置的信任确认：``--trust`` 直接信任；终端交互时逐项展示后询问；非交互（``--json``、管道）一律不信任。"""

    def decide(req: TrustRequest) -> bool:
        if getattr(args, "trust", False):
            return True
        print(_c("yellow", f"! {req.path} 中有需要信任才能生效的设置（会执行命令、改变请求去向或放宽审批）："),
              file=sys.stderr)
        for item in req.risky:
            print(f"    {item}", file=sys.stderr)
        if sys.stdin.isatty() and not getattr(args, "json", False) and not _autonomy_requested(args):
            print(f"  信任这份配置吗？确认后记入 {flywhl_home() / 'trusted.json'}，文件内容变化后会再次询问 [y/N] > ",
                  end="", file=sys.stderr, flush=True)
            try:
                if input().strip().lower() in ("y", "yes", "是"):
                    return True
            except EOFError:
                pass
        print(_c("yellow", "  已忽略以上设置；确认可信后加 --trust 重新运行，或用 -c 显式指定该文件"), file=sys.stderr)
        return False

    return decide


def confirm_workspace(args: argparse.Namespace, cfg: HarnessConfig) -> None:
    """工作区信任：``--trust`` 直接信任；终端交互时问一次，确认后记下来；非交互（``--json``、管道）一律不信任，也不停下来问。"""
    ws = Path(cfg.workspace).expanduser()
    if cfg.trust_workspace or is_workspace_trusted(ws):
        return
    if getattr(args, "trust", False):
        record_workspace_trust(ws)
        return
    if cfg.permissions.mode == "autonomous":   # 全自主不停下来问：照不信任处理，横幅里说明
        return
    if not sys.stdin.isatty() or getattr(args, "json", False):
        return
    print(_c("yellow", f"! 这个工作区还没有信任过：{trust_root(ws)}"), file=sys.stderr)
    print("  不信任时，读到的文件算不可信内容，之后的写操作和外部操作都要人确认，allow 规则和会话授权不再自动放行。", file=sys.stderr)
    print(f"  这些文件是你自己或你信得过的人写的吗？确认后记入 {flywhl_home() / 'trusted.json'} [y/N] > ",
          end="", file=sys.stderr, flush=True)
    try:
        if input().strip().lower() in ("y", "yes", "是"):
            record_workspace_trust(ws)
    except EOFError:
        pass


def _autonomy_requested(args: argparse.Namespace) -> bool:
    """这次是不是全自主：信任确认在加载配置的过程中弹出，那时还没有加载结果，按同样的先后自己看一遍——
    命令行 > ``FLYWHL_PERMISSION_MODE`` > ``-c`` 文件 > 用户配置。项目配置选不了全自主，不用看。"""
    if getattr(args, "mode", None):
        return args.mode == "autonomous"
    if os.environ.get("FLYWHL_PERMISSION_MODE"):
        return os.environ["FLYWHL_PERMISSION_MODE"] == "autonomous"
    import tomllib

    for f in (getattr(args, "config", None), flywhl_home() / "config.toml"):
        if not f or not Path(f).is_file():
            continue
        try:
            perms = tomllib.loads(Path(f).read_text(encoding="utf-8")).get("permissions")
        except (OSError, ValueError):
            continue
        if isinstance(perms, dict) and perms.get("mode"):
            return perms["mode"] == "autonomous"
    return False


def _config(args: argparse.Namespace, *, declined: list[TrustRequest] | None = None) -> HarnessConfig:
    """``declined`` 收集没被信任的项目配置请求（serve 把它交给控制台，在页面上确认）。"""
    ov = ServeOverrides.from_args(args)
    ask = confirm_trust(args)
    trust = ask if declined is None else (lambda req: ask(req) or declined.append(req) or False)
    cfg = HarnessConfig.load(getattr(args, "config", None), trust=trust,
                             workspace=getattr(args, "workspace", None), **ov.load_kwargs())
    try:
        return ov.apply(cfg)
    except ValueError as e:
        raise SystemExit(str(e)) from None


def default_loader(args: argparse.Namespace) -> Callable[..., tuple[HarnessConfig, TrustRequest | None]]:
    """serve 的默认项目按启动时同一套参数重新加载配置（控制台热更新用）：不弹交互确认，没信任的项目配置照常过滤，
    等待信任的那一份随结果返回。工作区的信任确认只在启动时问一次，这里不问。"""
    ov = ServeOverrides.from_args(args)

    def load(*, user_data: dict[str, Any] | None = None,
             trace: dict[str, Any] | None = None) -> tuple[HarnessConfig, TrustRequest | None]:
        pending: list[TrustRequest] = []
        cfg = HarnessConfig.load(getattr(args, "config", None), trust=lambda req: pending.append(req) or False,
                                 workspace=getattr(args, "workspace", None), user_data=user_data, trace=trace,
                                 **ov.load_kwargs())
        if trace is not None:
            trace["cli"] = ov.keys() | ({"workspace"} if getattr(args, "workspace", None) else set())
        return ov.apply(cfg), (pending[0] if pending else None)

    return load


def _print_sandbox(h: Harness) -> None:
    """启动时说清楚实际生效的沙箱：配置里写的是 auto，用户要知道它落到了哪一档；用不了时不能等到第一条命令才发现。"""
    box = h.confinement
    print(_c("yellow", box.describe()) if box.problem or box.level == "off" else _c("dim", box.describe()))
    if box.problem:
        print(_c("yellow", OFF_HINT))
    if not h.workspace_trusted(h.workspace_root):
        print(_c("yellow", "工作区没有信任过：读到的文件算不可信内容，写操作和外部操作都要人确认。确认可信后加 --trust"))


def autonomy_gate(cfg: HarnessConfig) -> str:
    """配置要全自主模式时，系统沙箱必须实际生效：不满足就返回原因，调用方不建 Harness、不连模型，直接退出。"""
    if cfg.permissions.mode != "autonomous":
        return ""
    why = Confinement.from_config(cfg.permissions).unenforced()
    return f"全自主模式启动不了：{why}" if why else ""


def _print_autonomy(h: Harness, session_mode: str | None = None) -> None:
    """全自主模式的横幅：写到 stderr（``flywhl run --json`` 的标准输出只能是事件）。"""
    if (session_mode or h.config.permissions.mode) != "autonomous":
        return
    print(_c("yellow", f"全自主模式（{h.confinement.describe()}）：需要确认的操作不再停下来问——沙箱兜得住的放行、"
                       "兜不住的拒绝，每次都记入审批记录"), file=sys.stderr)
    for w in h.autonomy_warnings():
        print(_c("yellow", f"  ! {w}"), file=sys.stderr)
    if not h.workspace_trusted(h.workspace_root):
        print(_c("yellow", "  ! 工作区没有信任过：读到的文件算不可信内容，之后的外部操作、长期记忆写入会被拒绝。确认可信后加 --trust"),
              file=sys.stderr)


def _print_data_warning(h: Harness) -> None:
    """数据目录看起来是随仓库带进来的（被 git 跟踪、会话库不是本机建的）：启动时说清楚，给出隔离办法。只提示，不动文件。
    写到 stderr：``flywhl run --json`` 的标准输出只能是事件。"""
    w = h.data_warning()
    for i, line in enumerate(w.lines() if w is not None else []):
        print(_c("red" if i == 0 else "yellow", line), file=sys.stderr)


async def _stream_run(h: Harness, session_id: str, prompt: str, as_json: bool, show_thinking: bool) -> str:
    render = TerminalRenderer(show_thinking)
    run = await h.start_run(session_id, prompt)
    loop = asyncio.get_running_loop()
    presses: list[float] = []

    def on_sigint() -> None:
        presses.append(time.time())
        if len(presses) >= 2 and presses[-1] - presses[-2] < 1.5:
            raise SystemExit(130)
        print(_c("yellow", "\n⏹ 正在取消（协作式：在途的不可中断操作会先完成）…再按一次 Ctrl-C 强制退出"))
        asyncio.ensure_future(h.cancel(run.id, reason="用户按下 Ctrl-C", by="terminal-user"))

    with _sigint(loop, on_sigint):
        async for ev in h.subscribe(run.id):
            if as_json:
                print(json.dumps(ev.to_dict(), ensure_ascii=False, default=str), flush=True)
            else:
                render(ev)
    rec = await h.wait(run.id)
    return rec.status


class _sigint:
    def __init__(self, loop: asyncio.AbstractEventLoop, cb):
        self.loop, self.cb = loop, cb

    def __enter__(self):
        try:
            self.loop.add_signal_handler(signal.SIGINT, self.cb)
        except (NotImplementedError, RuntimeError):
            pass
        return self

    def __exit__(self, *exc):
        try:
            self.loop.remove_signal_handler(signal.SIGINT)
        except (NotImplementedError, RuntimeError):
            pass


# ====================================================================== 子命令
async def cmd_run(args: argparse.Namespace) -> int:
    cfg = _config(args)
    if refused := autonomy_gate(cfg):
        print(_c("red", refused), file=sys.stderr)
        return 2
    confirm_workspace(args, cfg)
    if args.json and cfg.permissions.on_ask == "wait":
        cfg.permissions.on_ask = "deny"  # 无人值守：需要审批的操作一律拒绝（可用 --yes 改为放行）
    outside = args.approve_outside or []
    if outside and cfg.permissions.on_ask == "allow":
        raise SystemExit("--approve-outside 不能和 --yes（或配置里的 on_ask = \"allow\"）一起用：--yes 放行不了人工门")
    try:
        rules = [outside_rule(p) for p in outside]
    except ValueError as e:
        raise SystemExit(f"--approve-outside：{e}") from None
    if rules and cfg.permissions.on_ask == "wait" and cfg.permissions.mode != "autonomous":
        print(_c("yellow", "--approve-outside 只在无人值守时生效，这次有人在场，沙箱外命令照样问你"), file=sys.stderr)
    async with Harness(cfg, approval_resolver=None if args.json else terminal_approval, approve_outside=outside) as h:
        _print_autonomy(h)
        _print_data_warning(h)
        s = h.create_session(args.prompt[:30])
        status = await _stream_run(h, s.id, args.prompt, args.json, args.thinking)
    return 0 if status == "completed" else 1


async def cmd_chat(args: argparse.Namespace) -> int:
    cfg = _config(args)
    if refused := autonomy_gate(cfg):
        print(_c("red", refused), file=sys.stderr)
        return 2
    confirm_workspace(args, cfg)
    async with Harness(cfg, approval_resolver=terminal_approval) as h:
        s = h.create_session("终端会话")
        print(_c("bold", f"flywhl-harness {__version__}") + _c("dim", f"  {h.provider.name}/{h.model} · 模式 "
              f"{cfg.permissions.mode} · 工作区 {h.workspace_root}"))
        _print_sandbox(h)
        _print_autonomy(h)
        _print_data_warning(h)
        print(_c("dim", "输入任务开始；/help 查看命令；Ctrl-D 退出"))
        while True:
            try:
                line = (await asyncio.to_thread(input, _c("blue", "\n› "))).strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            if not line:
                continue
            if line.startswith("/"):
                cmd, _, rest = line.partition(" ")
                if cmd in ("/exit", "/quit"):
                    return 0
                if cmd == "/help":
                    print("/new 新会话  /mode <default|accept_edits|plan|bypass|autonomous>  /compact 压缩上下文  "
                          "/tree 会话树  /branch <entry_id> 切换分支  /exit 退出")
                elif cmd == "/new":
                    s = h.create_session("终端会话")
                    print(_c("dim", f"新会话 {s.id}"))
                elif cmd == "/mode":
                    try:
                        h.set_mode(s.id, rest.strip())
                    except ValueError as e:
                        print(_c("red", str(e)))
                        continue
                    print(_c("dim", f"权限模式：{rest.strip()}"))
                    _print_autonomy(h, rest.strip())
                elif cmd == "/compact":
                    res = await h.compact(s.id)
                    print(_c("dim", f"压缩：{res['tokens_before']} → {res['tokens_after']} tokens" if res else "没有可压缩的历史"))
                elif cmd == "/tree":
                    for n in h.log(s.id).tree():
                        mark = "●" if n["head"] else ("│" if n["on_path"] else " ")
                        print(_c("dim", f"{mark} {n['id']}  {n['label']}"))
                elif cmd == "/branch":
                    h.branch(s.id, rest.strip() or None)
                    print(_c("dim", "已切换分支，下一条输入将从该处继续"))
                else:
                    print(_c("red", f"未知命令 {cmd}"))
                continue
            await _stream_run(h, s.id, line, False, args.thinking)


async def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .server.app import create_app
    from .server.exposure import (config_policy, console_hosts, console_reachers, console_url, is_wildcard,
                                  no_token_refusal, serve_refusal, terminal_available, terminal_policy)

    allow = args.allow_host or []
    want_terminal = getattr(args, "terminal", False)   # 直接构造 Namespace 的调用方可能没有这一项
    refusal = serve_refusal(args.host, expose=args.expose, no_token=args.no_token, token=args.token, allow_hosts=allow,
                            terminal=want_terminal)
    if refusal:   # 先于加载配置：参数不对时不要弹信任确认，也不要建数据库
        print(_c("red", refusal), file=sys.stderr)
        return 2
    declined: list[TrustRequest] = []   # 没信任的项目配置：控制台的项目信息里给出，可以在页面上确认
    cfg = _config(args, declined=declined)
    if refused := autonomy_gate(cfg):
        print(_c("red", refused), file=sys.stderr)
        return 2
    confirm_workspace(args, cfg)
    h = Harness(cfg)
    reachers = console_reachers(h.confinement, args.port, cfg.hooks, cfg.mcp_servers) if args.no_token else []
    if reachers:
        print(_c("red", no_token_refusal(args.port, reachers)), file=sys.stderr)
        return 2
    token = None if args.no_token else (args.token or server_token())
    # 之后在控制台里打开的项目同样套用这次的命令行覆盖项（--mode、--sandbox、--network、--yes、--approve……）
    pool = HarnessPool(h, overrides=ServeOverrides.from_args(args),
                       default_config_trust=declined[0] if declined else None, default_loader=default_loader(args))
    term = terminal_policy(expose=args.expose, no_token=args.no_token, terminal=want_terminal,
                           available=terminal_available())
    terminals = None
    if term.enabled:
        from .runtime.terminal import TerminalManager

        terminals = TerminalManager()
    app = create_app(h, token=token, allowed_hosts=console_hosts(args.host, allow), pool=pool,
                     terminals=terminals, terminal_off=term.reason,
                     config_policy=config_policy(expose=args.expose, no_token=args.no_token, terminal=term.enabled))
    url = console_url(args.host, args.port, token)
    print(_c("bold", f"flywhl-harness {__version__}") + f"  {url}  "
          + _c("dim", f"({h.provider.name}/{h.model}，工作区 {h.workspace_root})"))
    _print_sandbox(h)
    _print_autonomy(h)
    _print_data_warning(h)
    if is_wildcard(args.host) and not allow:
        print(_c("yellow", "从别的机器访问要加 --allow-host <主机名或IP>"))
    if term.warning:
        print(_c("yellow", term.warning))
    elif want_terminal and not term.enabled:
        print(_c("yellow", f"集成终端没有打开：{term.reason}"))
    server = console_server(uvicorn.Config(app, host=args.host, port=args.port, log_level="warning", **_ws_options()))
    await server.serve()
    return 0


def console_server(config: Any) -> Any:
    """控制台用的 uvicorn 服务：关停一开始先让应用的推送流收尾。

    SSE 推送不会自己结束，而 uvicorn 的优雅关停要等所有连接断开（Python 3.12 起连强制退出也在 ``wait_closed`` 里等），
    页面开着时 Ctrl+C 就退不出来，lifespan 里的收尾（运行在安全点暂停、终端挂断）也不会执行。
    10 秒的优雅关停超时兜底：还有别的长请求时取消掉，照样执行收尾。"""
    import uvicorn

    class ConsoleServer(uvicorn.Server):
        async def shutdown(self, sockets: Any = None) -> None:
            begin = getattr(self.config.app, "state", None) and getattr(self.config.app.state, "begin_shutdown", None)
            if begin:
                begin()
            await super().shutdown(sockets=sockets)

    if config.timeout_graceful_shutdown is None:
        config.timeout_graceful_shutdown = 10
    return ConsoleServer(config)


def _ws_options() -> dict[str, Any]:
    """uvicorn 的 WebSocket 设置：帧上限 1MB（终端输入每帧不超过 64KB），20 秒一次 ping，20 秒没回就断开。
    有 websockets 时用它的 sans-I/O 实现（uvicorn 0.35 起提供），没有就交给 uvicorn 自动选。"""
    import importlib.util

    from uvicorn.config import WS_PROTOCOLS

    ws = "auto"
    if importlib.util.find_spec("websockets") is not None:
        ws = "websockets-sansio" if "websockets-sansio" in WS_PROTOCOLS else "websockets"
    return {"ws": ws, "ws_max_size": 1024 * 1024, "ws_ping_interval": 20.0, "ws_ping_timeout": 20.0}


def server_token() -> str:
    """Web 控制台的访问令牌：持久化在 ``~/.flywhl/server_token``（0600），重启后书签与 cookie 照常可用。
    回环地址也默认启用——同一台机器上的其他用户、其他程序都能连上 127.0.0.1，而这个服务能批准命令、切换权限。
    令牌文件在凭证清单里（``policy/sensitive.py``），Agent 的工具读不到它。"""
    path = flywhl_home() / "server_token"
    try:
        token = path.read_text().strip()
    except FileNotFoundError:
        token = ""
    if len(token) < 16:
        token = secrets.token_urlsafe(24)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.unlink(missing_ok=True)   # 新建而不是覆盖：旧文件的宽松权限不会沿用到新令牌上
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(token + "\n")
    os.chmod(path, 0o600)
    return token


async def cmd_sessions(args: argparse.Namespace) -> int:
    h = Harness(_config(args))
    for s in h.store.list_sessions():
        runs = h.store.list_runs(s.id, limit=1)
        st = runs[0].status if runs else "-"
        print(f"{s.id}  {st:<16} {time.strftime('%m-%d %H:%M', time.localtime(s.updated_at))}  {_safe(s.title)}")
    return 0


async def cmd_runs(args: argparse.Namespace) -> int:
    h = Harness(_config(args))
    for r in h.store.list_runs(args.session, limit=50):
        u = r.usage or {}
        print(f"{r.id}  {r.status:<16} attempt={r.attempt} v={r.version}  tokens={u.get('input_tokens', 0)}+"
              f"{u.get('output_tokens', 0)}  {_safe((r.prompt or '')[:40])}")
    return 0


async def cmd_resume(args: argparse.Namespace) -> int:
    async with Harness(_config(args), approval_resolver=terminal_approval) as h:
        await (h.retry(args.run_id) if args.cmd == "retry" else h.resume(args.run_id))
        render = TerminalRenderer()
        async for ev in h.subscribe(args.run_id, h.store.max_event_seq(args.run_id)):
            render(ev)
        rec = await h.wait(args.run_id)
    return 0 if rec.status == "completed" else 1


async def cmd_recover(args: argparse.Namespace) -> int:
    async with Harness(_config(args), approval_resolver=terminal_approval) as h:
        ids = await h.recover(auto_resume=True)
        print(f"接管并恢复了 {len(ids)} 个运行：{ids}")
        for rid in ids:
            await h.wait(rid)
            print(rid, h.store.get_run(rid).status)  # type: ignore[union-attr]
    return 0


async def cmd_replay(args: argparse.Namespace) -> int:
    from .observe.replay import replay_run

    h = Harness(_config(args))
    run = h.store.get_run(args.run_id)
    if run is not None and (s := h.store.get_session(run.session_id)) is not None:
        h.refuse_foreign(s, "不回放：回放会先把那个目录整个复制一份")
    live = h.provider if args.fork_at is not None else None
    rep = await replay_run(h.store, args.run_id, config=h.config, live=live, live_model=h.model,
                           fork_at=args.fork_at, base_tools=h.tools, allow_web=bool(getattr(args, "allow_web", False)))
    print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2))
    return 0


async def cmd_trace(args: argparse.Namespace) -> int:
    from .observe.trace import dumps, export_trajectory

    cfg = _config(args)
    h = Harness(cfg)
    lookup = h.memory.get_snapshot if args.include_memory and h.memory is not None else None
    text = dumps(export_trajectory(h.store, args.run_id, include_memory=args.include_memory, memory_lookup=lookup))
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"已导出到 {args.output}")
    else:
        print(text)
    return 0


async def cmd_memory(args: argparse.Namespace) -> int:
    """长期记忆的查看、删除、备份。不建 Harness：不连模型、不起 MCP。"""
    from .memory.store import MemoryError, MemoryStore, check_root, export_tree, instructions_path, memory_root

    cfg = _config(args)
    try:
        store = MemoryStore(check_root(cfg.memory.dir) if cfg.memory.dir else memory_root(), cfg.workspace)
    except MemoryError as e:
        print(_c("red", f"✗ {e}"), file=sys.stderr)
        return 1
    act, target = args.action, args.target

    def pick() -> tuple[str | None, str]:
        if not target:
            raise SystemExit(f"flywhl memory {act} 要给记忆名（或 user/名字、project/名字）")
        scope, _, name = target.rpartition("/")
        return (scope or None), name

    try:
        if act == "list":
            if not cfg.memory.enabled:
                print(_c("yellow", "! 配置里关闭了长期记忆：下面的记忆现在不会进上下文"))
            for scope in store.scopes():
                items = store.list(scope)
                print(_c("bold", f"{'用户范围（所有项目共用）' if scope == 'user' else '这个项目'}：{len(items)} 条"))
                for m in items:
                    print(f"  {m.ref:<40} {('读不懂：' + m.error) if m.error else m.description}")
        elif act == "show":
            scope, name = pick()
            m = store.get(scope, name) if scope else store.find(name)
            if m is None or m.path is None:
                print(_c("red", f"✗ 没有这条记忆：{target}"), file=sys.stderr)
                return 1
            print(m.path.read_text(encoding="utf-8"))
        elif act == "path":
            print(f"记忆目录：{store.root}")
            print(f"用户范围：{store.scope_dir('user')}")
            if store.key:
                print(f"这个项目：{store.scope_dir('project')}（{store.project_root}）")
            print(f"用户指令：{instructions_path()}")
        elif act == "rm":
            scope, name = pick()
            m = store.get(scope, name) if scope else store.find(name)
            if m is None:
                print(_c("red", f"✗ 没有这条记忆：{target}"), file=sys.stderr)
                return 1
            store.delete(m.scope, m.name)
            print(f"已删除 {m.ref}，30 天内可以在控制台「记忆」页的回收站恢复")
        elif act == "export":
            if not target:
                raise SystemExit("flywhl memory export 要给输出文件，例如 flywhl memory export ~/flywhl-memory.tar.gz")
            n = export_tree(store.root, Path(target).expanduser())
            print(f"已把 {n} 个文件打包到 {target}（恢复：解压后把 memory/ 放回 {store.root.parent}）")
        elif act == "projects":
            for x in store.projects():
                mark = "（当前）" if x["current"] else ("" if x["exists"] else _c("yellow", "（目录已不在）"))
                print(f"  {x['key']:<36} {x['count']:>3} 条  {x['root'] or '?'} {mark}")
        elif act == "adopt":
            if not target:
                raise SystemExit("flywhl memory adopt 要给项目键（flywhl memory projects 里的第一列）")
            moved = store.adopt(target)
            print(f"已并入 {len(moved)} 条：{', '.join(moved) or '无'}")
    except MemoryError as e:
        print(_c("red", f"✗ {e}"), file=sys.stderr)
        return 1
    return 0


async def cmd_skills(args: argparse.Namespace) -> int:
    """技能的查看。不建 Harness：不连模型、不起 MCP、不跑插件的 hook。"""
    from .skills.cli import cmd_skills as run

    return run(args, _config(args), _c)


async def cmd_plugin(args: argparse.Namespace) -> int:
    """插件与市场。启用前打印确认页；非交互运行必须带 --digest。"""
    from .skills.cli import cmd_plugin as run

    return await run(args, _config(args), _c)


async def cmd_export(args: argparse.Namespace) -> int:
    from .observe.export import session_markdown

    h = Harness(_config(args))
    try:
        text = session_markdown(h.store, args.session_id, include_injected=args.injected)
    except KeyError:
        print(_c("red", f"会话不存在：{args.session_id}"), file=sys.stderr)
        return 1
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print(f"已导出到 {args.output}")
    else:
        print(_safe(text), end="")
    return 0


async def cmd_tools(args: argparse.Namespace) -> int:
    async with Harness(_config(args)) as h:
        for t in h.tools:
            print(f"{t.name:<28} {str(t.effect):<9} {'可中断' if t.interruptible else '不可中断':<5}  {t.description[:60]}")
    return 0


async def cmd_doctor(args: argparse.Namespace) -> int:
    from .llm.doctor import check_all, format_report

    cfg = _config(args)
    specs = args.models or None
    box = Confinement.from_config(cfg.permissions)
    print(_c("yellow", box.describe()) if box.problem or box.level == "off" else box.describe())
    if box.problem:
        print(_c("yellow", OFF_HINT))
    print(_c("dim", "逐个供应商检查：流式文本 → 工具调用往返（每项一两次很小的真实调用）"))
    results = await check_all(cfg, specs, timeout=args.timeout)
    print(format_report(results, color=bool(C["reset"])))
    return 0 if results and all(r.ok for r in results) else 1


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="flywhl", description="flywhl-harness：从零手写的最小 Agent Harness")
    p.add_argument("--version", action="version", version=__version__)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-w", "--workspace", help="工作区目录（默认当前目录）")
    common.add_argument("-c", "--config", help="配置文件，视为可信（默认 ./flywhl.toml，其中的高危设置需要信任）")
    common.add_argument("--trust", action="store_true",
                        help="信任这个工作区和当前目录 flywhl.toml 的这一版内容（含 hook、MCP、放宽审批等设置）并记录下来")
    common.add_argument("--profile", choices=list(PROFILE_NAMES),
                        help="档位：teaching（默认，教学演示的默认值）| productivity（日常使用：自动接受编辑、沙箱里的命令免确认、预算放宽）")
    common.add_argument("--provider", choices=["auto", *PROFILES])
    common.add_argument("--model", help="模型，写成 <供应商>:<模型>（如 deepseek:deepseek-flash）或只写模型名")
    common.add_argument("--env-file", help="启动前加载的 .env 文件（默认当前目录的 .env）")
    common.add_argument("--mode", choices=["default", "accept_edits", "plan", "bypass", "autonomous"], help="权限模式")
    common.add_argument("--autonomous", action="store_true",
                        help="全自主（等于 --mode autonomous）：不再停下来问，系统沙箱兜得住的操作放行、兜不住的拒绝，"
                             "每次都记入审批记录。系统沙箱没有实际生效时拒绝启动")
    common.add_argument("-y", "--yes", action="store_true", help="需要审批的操作自动放行（仅限可信环境）")
    common.add_argument("--sandbox", choices=["auto", "off", "macos", "linux"],
                        help="系统沙箱，默认 auto（探测，用不了时拒绝执行）；macos：sandbox-exec；linux：bubblewrap")
    common.add_argument("--network", choices=["allow", "deny", "allowlist"],
                        help="沙箱里的网络策略，默认 allowlist（白名单为空，等于断网）；deny 与 allowlist 要求开启沙箱")
    common.add_argument("--net-allow", action="append", metavar="HOST",
                        help="出站白名单主机，可重复，如 pypi.org、*.github.com、registry.local:5000")
    common.add_argument("--thinking", action="store_true", help="显示模型的思考过程")
    sub = p.add_subparsers(dest="cmd")

    sp = sub.add_parser("serve", parents=[common], help="启动 Web UI")
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8765)
    sp.add_argument("--expose", action="store_true", help="确认要监听非回环地址：网络上的其他机器会连得到这个控制台")
    sp.add_argument("--token", help="自定义访问令牌（默认使用 ~/.flywhl/server_token，没有就生成）；非回环地址上至少 16 个字符")
    sp.add_argument("--no-token", action="store_true",
                    help="关闭访问令牌（仅限回环地址，沙箱里的命令连得到控制台端口时拒绝启动，并确认本机没有其他用户）")
    sp.add_argument("--allow-host", action="append",
                    help="额外信任的 Host 主机名或 IP（别的机器访问、反向代理、自定义域名），可重复，不接受 *")
    sp.add_argument("--terminal", action="store_true",
                    help="对外监听（--expose）时也提供集成终端；只在本机监听时默认就有。不能和 --no-token 一起用")
    sp.set_defaults(fn=cmd_serve)
    sub.add_parser("chat", parents=[common], help="终端交互").set_defaults(fn=cmd_chat)
    sp = sub.add_parser("run", parents=[common], help="一次性执行")
    sp.add_argument("prompt")
    sp.add_argument("--json", action="store_true", help="输出 JSONL 事件流")
    sp.add_argument("--approve", action="append", metavar="规则",
                    help="无人值守时自动批准的操作，如 'bash(npm test*)'、'write(src/**)'，可重复；其余需要审批的一律拒绝")
    sp.add_argument("--approve-outside", action="append", metavar="模式",
                    help="无人值守时放行命令模式匹配的 outside_sandbox 命令，如 'git push origin*'，可重复；只有命令行能写，"
                         "只在 --json、--approve 这类无人值守运行中生效，有污点、高危、复合命令里有不匹配的段时照样拒绝")
    sp.set_defaults(fn=cmd_run)
    sub.add_parser("sessions", parents=[common], help="列出会话").set_defaults(fn=cmd_sessions)
    sp = sub.add_parser("runs", parents=[common], help="列出运行")
    sp.add_argument("--session")
    sp.set_defaults(fn=cmd_runs)
    sp = sub.add_parser("resume", parents=[common], help="恢复运行")
    sp.add_argument("run_id")
    sp.set_defaults(fn=cmd_resume, cmd="resume")
    sp = sub.add_parser("retry", parents=[common], help="重试失败的运行")
    sp.add_argument("run_id")
    sp.set_defaults(fn=cmd_resume, cmd="retry")
    sub.add_parser("recover", parents=[common], help="接管崩溃的运行").set_defaults(fn=cmd_recover)
    sp = sub.add_parser("replay", parents=[common], help="回放运行")
    sp.add_argument("run_id")
    sp.add_argument("--fork-at", type=int, help="从第 N 次模型调用起改用当前配置的模型")
    sp.add_argument("--allow-web", action="store_true",
                    help="分叉之后录制里没有同参数结果的联网调用真的去联网（默认返回 dry-run）")
    sp.set_defaults(fn=cmd_replay)
    sp = sub.add_parser("trace", parents=[common], help="导出轨迹")
    sp.add_argument("run_id")
    sp.add_argument("-o", "--output")
    sp.add_argument("--include-memory", action="store_true",
                    help="连同长期记忆快照的正文一起导出（默认只导出哈希：记忆里是你的个人偏好和别的项目的事实）")
    sp.set_defaults(fn=cmd_trace)
    sp = sub.add_parser("memory", parents=[common], help="查看、删除、备份长期记忆")
    sp.add_argument("action", nargs="?", default="list", choices=["list", "show", "path", "rm", "export", "projects", "adopt"],
                    help="list：列出；show：看一条；path：存放位置；rm：删除（进回收站）；export：打包备份；"
                         "projects：所有项目的记忆目录；adopt：把搬家前的项目记忆并进当前项目")
    sp.add_argument("target", nargs="?", help="show / rm：记忆名或 范围/名字；export：输出文件；adopt：项目键")
    sp.set_defaults(fn=cmd_memory)
    from .skills.cli import add_parsers as skill_parsers

    skill_parsers(sub, common)
    sub.choices["skills"].set_defaults(fn=cmd_skills)
    sub.choices["plugin"].set_defaults(fn=cmd_plugin)
    sp = sub.add_parser("export", parents=[common], help="把会话导出为 Markdown 对话记录")
    sp.add_argument("session_id")
    sp.add_argument("-o", "--output")
    sp.add_argument("--injected", action="store_true", help="同时导出 harness 注入给模型的提醒与指令")
    sp.set_defaults(fn=cmd_export)
    sub.add_parser("tools", parents=[common], help="列出工具").set_defaults(fn=cmd_tools)
    sp = sub.add_parser("doctor", parents=[common], help="模型接入自检")
    sp.add_argument("models", nargs="*", help="要检查的模型（默认：每个配置了密钥的供应商的默认模型）")
    sp.add_argument("--timeout", type=float, default=90.0, help="单个检查的超时秒数")
    sp.set_defaults(fn=cmd_doctor)

    args = p.parse_args(argv)
    if not getattr(args, "fn", None):
        p.print_help()
        return
    if getattr(args, "autonomous", False):
        if args.mode not in (None, "autonomous"):
            p.error(f"--autonomous 与 --mode {args.mode} 矛盾")
        args.mode = "autonomous"
    if getattr(args, "mode", None) == "autonomous" and getattr(args, "yes", False):
        p.error("--yes 不能和全自主模式一起用：全自主不放行沙箱兜不住的操作，--yes 却要全部放行")
    if args.env_file and not Path(args.env_file).is_file():
        p.error(f"找不到 --env-file 指定的文件：{args.env_file}")
    _, ignored = load_env(args.env_file)
    if ignored:
        print(_c("yellow", f"! 已忽略当前目录 .env 中的 {', '.join(ignored)}：启动目录的 .env 只接受密钥与模型选择；"
                           "地址、代理、权限类变量请写进环境变量，或用 --env-file 显式指定"), file=sys.stderr)
    try:
        code = asyncio.run(args.fn(args))
    except KeyboardInterrupt:
        code = 130
    except (MCPError, ForeignWorkspace, AutonomyUnavailable) as e:   # 原因和办法都写在消息里，不用打调用栈
        print(_c("red", f"✗ {e}"), file=sys.stderr)
        code = 1
    sys.exit(code)


if __name__ == "__main__":
    main()
