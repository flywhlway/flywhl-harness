"""Harness 运行时：管理会话与 Run 的完整生命周期。

“大脑 / 双手 / 会话”三分（Anthropic Managed Agents 的架构思想）
------------------------------------------------------------
- **会话（Session）**：只追加的条目日志，存在于上下文窗口之外，是唯一的事实源；
- **大脑（Harness + 模型）**：本身无状态——进程崩溃后，新进程从存储中“唤醒”会话即可继续（``recover``）；
- **双手（工具 / 沙箱）**：通过统一的工具接口调用，可以本地执行，也可以换成远程沙箱。

这个模块负责
------------
1. **驱动 Loop**：把 AgentLoop 产出的事件交给 EventHub（分配 seq → 落库 → 扇出给订阅者）；
2. **Run 与连接解耦**：Run 在后台任务中执行，与 HTTP/SSE 连接无关；客户端断线重连只是重新订阅；
3. **生命周期控制**：取消（协作式）、暂停（安全点生效）、恢复（重建上下文 + 漂移说明）、插话、审批；
4. **崩溃恢复**：心跳 + 租约；心跳过期的 Run 经 CAS 标记为 interrupted，再从检查点恢复——
   未配对的工具调用先按幂等键对账，绝不盲目重放副作用；
5. **子代理**：派生隔离的子会话 / 子 Run，事件向父 Run 透传，回传结构化契约。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Iterable

from .._utils import clip, now
from ..agent.budget import Budget, LoopGuard
from ..agent.compaction import Compactor
from ..agent.context import ContextManager
from ..agent.inbox import Inbox
from ..agent.loop import AgentLoop
from ..agent.run_context import RunContext
from ..agent.subagent import check_contract
from ..cancel import CancelToken
from ..config import BudgetConfig, HarnessConfig, is_workspace_trusted, native_web_search, web_rank
from ..events import E, EPHEMERAL_EVENTS, Event
from ..llm import create_provider
from ..llm.base import Provider
from ..llm.native import native_for
from ..policy.approvals import ApprovalBroker, ApprovalDecision, Resolver
from ..policy.hooks import CommandHook, Hook, HookBus, HookEvent, HookInput
from ..policy.permissions import Boundary, Decision, Mode, PermissionPolicy, Rule, outside_rule
from ..policy.supply_chain import unpinned_in
from ..prompts import SUBAGENT_PROMPT, build_project_context, build_system_prompt
from ..tools import default_tools
from ..tools.confine import Confinement
from ..tools.fs import sandbox_protected
from ..tools.registry import ToolRegistry
from ..types import unpaired_tool_calls
from .capabilities import clamp, current_web, session_native, session_web
from .origin import DataWarning, check_data_dir
from .session import SessionLog
from .state import ACTIVE, IllegalTransition, RunStateMachine, RunStatus, TERMINAL, TransitionConflict
from .store import RunRecord, SessionRecord, Store
from .workspace import Workspace

log = logging.getLogger(__name__)

DATA_CHECK_TTL = 30.0   # 数据目录来源核对（git ls-files、来源记录）的结果复用多久
_RUN_HERE = "不在这里开跑：要在那个目录里工作，把它添加为项目（或用 flywhl serve -w 指向它）后新建会话"


class ForeignWorkspace(RuntimeError):
    """会话库在工作区里，会话记录的工作区却在项目外：不在这里开跑、续跑或回放（判定见 ``Harness.foreign_workspace``）。"""


class AutonomyUnavailable(RuntimeError):
    """会话是全自主模式，系统沙箱却没有实际生效：不开跑、不续跑（判定见 ``Harness.autonomy_problem``）。"""


_CLOSED = object()   # 枢纽关闭：Run 结束
_LAGGED = object()   # 订阅者太慢被踢下线：需要从数据库补齐后重新订阅


class EventHub:
    """单个 Run 的事件枢纽：分配单调递增的 seq、批量落库、扇出给订阅者。

    写放大治理：高频增量事件（文本 delta）先进缓冲，每 50ms 或攒够 64 条批量写入；其它事件立即写入。
    **先落库、再扇出**：订阅者只会收到已经持久化的事件。这样进程崩溃后 seq 不会被复用（客户端见过的
    seq 一定在库里），也满足“事件永远不领先于持久化状态”；代价是文本增量最多延迟 50ms。
    慢订阅者的队列满了就把它踢下线——客户端凭 Last-Event-ID 重连，从数据库补齐。
    """

    def __init__(self, store: Store, run_id: str, start_seq: int = 0, queue_size: int = 2000):
        self.store = store
        self.run_id = run_id
        self.seq = start_seq
        self.queue_size = queue_size
        self._buffer: list[Event] = []
        self._subs: list[asyncio.Queue] = []
        self._flusher: asyncio.Task | None = None
        self.closed = False
        self.fenced = False   # 租约已丢失：之后的事件一律丢弃（序号空间已归新主人）

    def fence(self) -> None:
        self.fenced = True
        self._buffer.clear()

    def publish(self, ev: Event) -> Event:
        self.seq += 1
        ev.seq, ev.run_id = self.seq, self.run_id
        self._buffer.append(ev)
        if ev.type not in EPHEMERAL_EVENTS or len(self._buffer) >= 64:
            self.flush()
        elif self._flusher is None or self._flusher.done():
            self._flusher = asyncio.get_running_loop().create_task(self._delayed_flush())
        return ev

    def _fanout(self, batch: list[Event]) -> None:
        for q in list(self._subs):
            for ev in batch:
                try:
                    q.put_nowait(ev)
                except asyncio.QueueFull:  # 背压：慢消费者的积压直接丢弃，改为通知它“从库里补齐”
                    self._subs.remove(q)
                    while not q.empty():
                        q.get_nowait()
                    q.put_nowait(_LAGGED)
                    break

    async def _delayed_flush(self) -> None:
        await asyncio.sleep(0.05)
        self.flush()

    def flush(self) -> None:
        if self.fenced:
            self._buffer.clear()
            return
        if self._buffer:
            batch, self._buffer = self._buffer, []
            self.store.append_events(self.run_id, batch)
            self._fanout(batch)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(self.queue_size)
        self._subs.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        if q in self._subs:
            self._subs.remove(q)

    def close(self) -> None:
        self.flush()
        self.closed = True
        for q in self._subs:
            if q.full():  # 订阅者收到 _CLOSED 后会从库里补齐尾巴，所以清空积压不会丢事件
                while not q.empty():
                    q.get_nowait()
            q.put_nowait(_CLOSED)
        self._subs.clear()


@dataclass
class ActiveRun:
    run_id: str
    session_id: str
    rc: RunContext
    loop: AgentLoop
    hub: EventHub
    task: asyncio.Task | None = None
    wrote: bool = False
    cp: dict[str, Any] = field(default_factory=dict)   # 运行中的检查点（预算、工作区清单、排队消息）
    finishing: bool = False   # 已进入收尾：之后状态离开活动集合是自己造成的，不是租约丢失
    fenced: bool = False      # 租约已丢失：本 Worker 不能再写入这个 Run 的任何状态


@dataclass
class RunResult:
    run_id: str
    session_id: str
    status: str
    reason: str
    text: str
    usage: dict[str, Any]
    events: list[Event] = field(default_factory=list)


class Harness:
    """flywhl-harness 的门面：创建会话、启动/控制 Run、订阅事件、崩溃恢复。"""

    def __init__(
        self, config: HarnessConfig | None = None, *, provider: Provider | None = None, model: str | None = None,
        tools: ToolRegistry | None = None, store: Store | None = None, hooks: HookBus | None = None,
        approval_resolver: Resolver | None = None, worker_id: str | None = None,
        approve_outside: Iterable[str] = (), memory_store: Any = None,
    ):
        """``memory_store`` 给定时用它，不按配置打开用户的记忆目录（回放用：不碰用户真实的长期记忆）。"""
        self.config = config or HarnessConfig.load()
        self.approve_outside = [outside_rule(p) for p in approve_outside]   # 不进配置：配置文件写不了，见 cmd_run
        self.workspace_root = Path(self.config.workspace).expanduser().resolve()
        self.data_dir = self.config.data_path()
        self.store = store or Store(self.data_dir / "harness.db", durability=self.config.durability)
        if provider is None:
            provider, model = create_provider(self.config)
        self.provider = provider
        self.model = model or self.config.model or "flywhl-demo"
        self.model_info = provider.model_info(self.model)
        self.tools = tools if tools is not None else default_tools(self.config, self.data_dir)
        # 长期记忆：存储在用户目录（见 memory/store.py）。工具排在最后：没开记忆的会话，工具名单与以前逐项相同
        self.memory, self.memory_problem = self._open_memory(memory_store)
        if tools is None and self.memory is not None:
            from ..memory.tool import MemoryTool

            self.tools.register(MemoryTool(self.config, self.memory))
        # 技能：skill 工具同样排在最后。关掉 load_skills 时不注册，新会话的工具名单与以前相同
        if tools is None and self.config.load_skills:
            from ..skills.tool import SkillTool

            self.tools.register(SkillTool())
        self.plugins: Any = None   # 插件运行时（skills/plugins.py）：等 hook 总线和沙箱建好之后再建，见下面的 _open_plugins
        # 联网服务：注册了联网工具就用工具身上那一份（熔断、缓存只能有一份）；启用了但没有可用后端时也建一份，
        # 只用来说明“为什么不可用”
        self.web = next((t.service for t in self.tools if t.egress and getattr(t, "service", None) is not None), None)
        if self.web is None and self.config.web.enabled:
            from ..net.search import WebService

            self.web = WebService(self.config.web)
        # 模型侧联网（extra_body 打开的供应商搜索）：结果不经过 harness，新会话开局即置污点
        self.native_search = native_web_search(self.config.extra_body)
        # 声明过的模型侧联网（[web] native = true 且主模型在 llm/native.py 里）：会话开“搜索”时改用它
        self.native_web, self.native_web_reason = native_for(provider, self.model) if self.config.web.native else (None, "")
        loose = unpinned_in([(hc.command, hc.env) for hc in self.config.hooks], self.config.mcp_servers,
                            self.workspace_root)
        if loose and self.config.permissions.require_pinned:
            raise ValueError("permissions.require_pinned 已开启，以下 hook / MCP 服务器临时拉取的包没有锁定确切版本"
                             f"（npm 包写成 名字@1.2.3，Python 包写成 名字==1.2.3，镜像带 @sha256: 摘要），拒绝启动：{'；'.join(loose)}")
        self.confinement = Confinement.from_config(self.config.permissions, sandbox_protected(str(self.data_dir)))
        self.hooks = hooks or HookBus()
        for i, hc in enumerate(self.config.hooks):
            box = self.confinement.scoped("hook", f"{i}-{hc.event}", {"sandbox": hc.sandbox, "sandbox_network": hc.sandbox_network,
                                                                       "network_allow": hc.network_allow})
            cmd = CommandHook(hc.command, str(self.workspace_root), env=hc.env, pass_env=hc.pass_env, confinement=box)
            self.hooks.add(Hook(hc.event, cmd, name=f"cmd:{hc.command[:30]}",
                                matcher=hc.matcher, timeout=hc.timeout, fail_closed=hc.closed, source="project"))
        # 插件：核对已启用插件的摘要，注册它们的 hook（priority 50，排在用户 hook 之前）。MCP 在 start() 里起
        self._open_plugins()
        self.approvals = ApprovalBroker(self.store, on_ask=self.config.permissions.on_ask,
                                        timeout=self.config.permissions.approval_timeout, resolver=approval_resolver)
        self.state = RunStateMachine(self.store)
        self.worker_id = worker_id or f"w{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self._active: dict[str, ActiveRun] = {}
        self._winding_down: dict[str, asyncio.Task] = {}   # 事件流已关闭、run_end hook 还在跑的 Run
        self._workspaces: dict[str, Workspace] = {}
        self._mcp: list[Any] = []
        # 配置热更新时被新 Harness 替换：之后不再接受新的运行。拿着旧引用的请求不能在关掉的对象上起运行
        self.retired: str | None = None
        self.config_sig = ""   # 池算的“生效配置 + 密钥”摘要：没变就不重建
        self._data_checked: tuple[float, DataWarning | None] | None = None
        # 恢复时没有自动继续的 Run（工作区在项目外），空字符串代表“数据目录可疑、都不自动继续”：各记一次日志
        self._held: set[str] = set()

    class Retired(RuntimeError):
        """这个 Harness 已被热更新替换。"""

    def _open_memory(self, given: Any = None) -> tuple[Any, str | None]:
        """(记忆存储, 不可用的原因)。

        - 配置里写的目录要先建好、不在临时目录（``check_root``）：写错路径时不悄悄新建一个空目录；
        - 落在项目目录里时停用：bash 沙箱能写工作区，就能绕过 memory 工具的校验改写记忆；
        - 不在 ``FLYWHL_HOME`` 下时登记为受保护位置：文件工具、沙箱里的 bash 都读写不了（默认位置已在清单里）。"""
        m = self.config.memory
        if not m.enabled:
            return None, "配置里关闭了长期记忆"
        if given is not None:
            return given, None
        from ..memory.store import MemoryError, MemoryStore, check_root, memory_root
        from ..policy.sensitive import protect

        try:
            root = check_root(m.dir) if m.dir else memory_root()
        except MemoryError as e:
            return None, str(e)
        real = Path(os.path.realpath(root))
        if real == self.workspace_root or real.is_relative_to(self.workspace_root):
            return None, (f"记忆目录 {root} 在项目目录 {self.workspace_root} 里：bash 能直接改写它，绕过 memory 工具的校验。"
                          "已停用长期记忆，请在配置里把 memory.dir 改到项目之外")
        if m.dir:
            protect(str(root), f"{root}/*", str(real), f"{real}/*")
        return MemoryStore(root, self.workspace_root), None

    def _memory_for_run(self, s: SessionRecord, path: list[Any]) -> dict[str, Any] | None:
        """这次运行用的记忆：``{"digest", "update"?, 统计…}``，存进运行记录。正文在记忆目录的 ``.snapshots/`` 里，
        不进会话库（会话库默认在工作区的 .flywhl/ 下，用户范围的记忆不该在每个项目里各留一份）。

        快照按会话冻结（见 ``memory/context.py``）：会话元数据 ``memory`` 记着摘要、拍下时每条的版本、用户指令的版本、
        拍下时最近一次压缩的条目 ID。没有任何记忆时返回 None：这样的运行与没有这个功能时一模一样。"""
        cfg = self.config.memory
        if not cfg.enabled:
            return None
        if self.memory is None:
            return {"error": self.memory_problem} if self.memory_problem else None
        from ..memory.context import changes, instructions_version, render_update
        from ..memory.store import MemoryError

        store = self.memory
        if (ro := store.read_only) is not None:
            return {"error": ro}
        meta = dict(s.meta.get("memory") or {})
        comp = next((e.id for e in reversed(path) if e.kind == "compaction"), None)
        untrusted = not self.workspace_trusted(s.workspace)
        try:
            if not meta and path:
                # 升级前就有历史的会话：不在中途往前缀里加东西（打碎缓存），等它下一次压缩再带上记忆
                self._save_memory_meta(s, {"legacy": True, "compaction": comp})
                return None
            if meta.get("legacy") and meta.get("compaction") == comp:
                return None
            stale = (not meta or meta.get("legacy") or meta.get("compaction") != comp
                     or meta.get("untrusted") != untrusted
                     or meta.get("instructions") != instructions_version(store, cfg.user_instructions)
                     or (meta.get("digest") and store.get_snapshot(meta["digest"]) is None))
            ch = None if stale else changes(store, meta.get("seen") or {}, session=s.id, untrusted=untrusted)
            if stale or ch.removed:   # 删掉的记忆不能还留在上下文里：重拍
                return self._rebuild_memory(s, comp, untrusted)
            rec: dict[str, Any] = {"digest": meta.get("digest", ""), **(meta.get("stats") or {})}
            if ch.changed:
                rec["update"] = store.put_snapshot(render_update(ch.changed))
                rec["updates"] = len(ch.changed)
            if ch.seen != meta.get("seen"):
                self._save_memory_meta(s, {**meta, "seen": ch.seen})
            return rec if rec["digest"] or rec.get("update") else None
        except (OSError, MemoryError) as e:   # 记忆目录读不了（权限、磁盘）：这次运行不带记忆，不让它起不来
            return {"error": f"读取长期记忆失败：{e}"}

    def _rebuild_memory(self, s: SessionRecord, comp: str | None, untrusted: bool) -> dict[str, Any] | None:
        from ..memory.context import build

        cfg = self.config.memory
        window = ContextManager(self.config.context, self.model_info).window
        snap = build(self.memory, window=window, instructions=cfg.user_instructions, untrusted=untrusted)
        digest = self.memory.put_snapshot(snap.text) if snap.text else ""
        self._save_memory_meta(s, {"digest": digest, "seen": snap.seen, "instructions": snap.instructions,
                                   "untrusted": untrusted, "compaction": comp, "stats": snap.stats})
        return {"digest": digest, **snap.stats} if digest else None

    def _save_memory_meta(self, s: SessionRecord, meta: dict[str, Any]) -> None:
        s.meta["memory"] = meta   # 同一个对象之后还会被别处整体写回（_note_model_switch），先改它
        self.store.update_session(s.id, meta=s.meta)

    # ================================================================== 技能
    def _open_plugins(self) -> None:
        """插件运行时：读安装记录、核对摘要、建 hook。读不了安装记录时只记日志，不让 Harness 起不来。"""
        if not self.config.skills.plugins:
            return
        try:
            from ..skills.plugins import PluginHost
        except ImportError:   # pragma: no cover - 插件模块是可选的
            return
        try:
            self.plugins = PluginHost(self)
        except Exception as e:  # noqa: BLE001
            log.warning("加载插件失败：%s", e)
            self.plugins = None

    def plugin_views(self) -> list[Any]:
        return self.plugins.views() if self.plugins is not None else []

    def skill_catalog(self, workspace: str | Path | None = None) -> Any:
        """这个工作区现在能用的技能。每次现扫（stat 缓存），不用等 Harness 重建：控制台改了技能、启停了插件马上生效。"""
        from ..skills.catalog import Catalog, discover

        if not self.config.load_skills:
            return Catalog([])
        ws = Path(workspace).expanduser().resolve() if workspace else self.workspace_root
        return discover(ws, trusted=self.workspace_trusted(ws), cfg=self.config.skills, plugins=self.plugin_views())

    def _skills_for_run(self, s: SessionRecord, path: list[Any]) -> dict[str, Any] | None:
        """这次运行用的技能清单：``{"digest", "update"?, 统计…}``，存进运行记录。正文在会话库的 BlobStore 里
        （scope ``skills:<会话>``，不过期），导出轨迹时带上，回放用录制的那份。

        按会话冻结，规则见 ``skills/context.py``。会话的工具名单里没有 skill（老会话、关了技能、子代理）时返回 None。"""
        if not self.config.load_skills or "skill" not in (s.meta.get("tools") or []):
            return None
        from ..skills.context import changes, render_update

        meta = dict(s.meta.get("skills") or {})
        comp = next((e.id for e in reversed(path) if e.kind == "compaction"), None)
        trusted = self.workspace_trusted(s.workspace)
        scope = f"skills:{s.id}"
        try:
            cat = self.skill_catalog(s.workspace)
            stale = (not meta or meta.get("compaction") != comp or meta.get("trusted") != trusted
                     or (meta.get("digest") and self.store.blobs.get(scope, meta["digest"]) is None))
            ch = None if stale else changes(cat, meta.get("seen") or {})
            if stale or ch.removed:   # 删掉、停掉、换了来源的技能不能还留在清单里：重拍
                return self._rebuild_skills(s, cat, comp, trusted)
            rec: dict[str, Any] = {"digest": meta.get("digest", ""), **(meta.get("stats") or {})}
            if ch.changed:
                text = render_update(ch.changed)
                rec["update"] = self.store.blobs.put(scope, text)
                rec["updates"] = len(ch.changed)
                if any(sk.source == "project" and not sk.trusted for sk in ch.changed):
                    self._taint_session(s)
            if ch.seen != meta.get("seen"):
                self._save_skills_meta(s, {**meta, "seen": ch.seen})
            return rec if rec["digest"] or rec.get("update") else None
        except OSError as e:   # 技能目录读不了：这次运行不带清单，不让它起不来
            return {"error": f"读取技能失败：{e}"}

    def _rebuild_skills(self, s: SessionRecord, cat: Any, comp: str | None, trusted: bool) -> dict[str, Any] | None:
        from ..skills.catalog import usage
        from ..skills.context import build

        window = ContextManager(self.config.context, self.model_info).window
        snap = build(cat, window=window, counts=usage())
        digest = self.store.blobs.put(f"skills:{s.id}", snap.text) if snap.text else ""
        self._save_skills_meta(s, {"digest": digest, "seen": snap.seen, "trusted": trusted, "compaction": comp,
                                   "stats": snap.stats})
        if snap.untrusted:
            self._taint_session(s)
        return {"digest": digest, **snap.stats} if digest else None

    def _save_skills_meta(self, s: SessionRecord, meta: dict[str, Any]) -> None:
        s.meta["skills"] = meta
        self.store.update_session(s.id, meta=s.meta)

    def _taint_session(self, s: SessionRecord) -> None:
        """没信任过的仓库的技能进了上下文：和项目指令一样，开局就是污点。"""
        if not s.meta.get("tainted"):
            s.meta["tainted"] = True
            self.store.update_session(s.id, meta=s.meta)

    def _skills_texts(self, run: RunRecord, s: SessionRecord) -> dict[str, Any]:
        """运行记录里只有摘要：正文从会话库取。回放带着 ``text`` / ``update_text``。污点按正文重算，不信元数据：
        清单里有不可信的项目技能（``trust="untrusted"``），这次运行就带着污点。"""
        sk = (run.config or {}).get("skills") or {}
        scope = f"skills:{s.id}"

        def text(key: str, digest_key: str) -> str | None:
            if sk.get(key) is not None:
                return sk[key]
            d = sk.get(digest_key)
            return self.store.blobs.get(scope, d) if d else None

        ctx, upd = text("text", "digest"), text("update_text", "update")
        out: dict[str, Any] = {"skills_context": ctx, "skills_digest": sk.get("digest", "") if ctx else "",
                               "skills_update": upd, "skills_update_digest": sk.get("update", "") if upd else ""}
        inv = (run.config or {}).get("skill") or {}
        if inv.get("text"):
            out.update(skill_invocation=inv["text"], skill_name=inv.get("name", ""), skill_plugin=inv.get("plugin") or "")
        return out

    class SkillRefused(ValueError):
        """用户 /名字 调用的技能不能用：名字不认识、停用、被 deny:skill 拒绝、设了 user-invocable: false。"""

    def expand_invocation(self, s: SessionRecord, skill: dict[str, Any]) -> dict[str, Any]:
        """用户 /名字 调用：渲染正文，返回运行记录里的 ``skill`` 项（``text`` 是追加在 prompt 后面的那条消息）。
        回放传进来的已经带着 ``text``：用录制的，不现读磁盘。"""
        if skill.get("text") is not None:
            return dict(skill)
        from ..skills.tool import expand, refuse_reason

        if not self.config.load_skills:
            raise Harness.SkillRefused("技能已关闭（load_skills = false）")
        name = str(skill.get("name") or "").strip().lstrip("/")
        arguments = str(skill.get("arguments") or "")
        cat = self.skill_catalog(s.workspace)
        if why := refuse_reason(cat, name, by="user"):
            raise Harness.SkillRefused(why)
        sk = cat.get(name)
        policy = PermissionPolicy(s.meta.get("mode", self.config.permissions.mode), self.config.permissions.rules,
                                  workspace=self.workspace(s))
        tool = self.tools.get("skill") if "skill" in self.tools else None
        if tool is not None:
            perm = policy.evaluate(tool, {"name": name}, session=s.id)
            if perm.decision == Decision.DENY:
                raise Harness.SkillRefused(f"技能 {name} 被权限规则拒绝：{perm.reason}")
        try:
            out = expand(sk, arguments, session_id=s.id, workspace=Path(s.workspace).resolve(), invoked="user")
        except (OSError, ValueError) as e:
            raise Harness.SkillRefused(f"读不了技能 {name}：{e}") from None
        from ..skills.catalog import record_use

        record_use(name)
        if sk.source == "project" and not sk.trusted:
            self._taint_session(s)
        return {"name": name, "source": sk.source, "trusted": sk.trusted, "etag": sk.etag, "arguments": arguments,
                "rules": out["rules"], "text": out["text"], "plugin": sk.plugin}

    def _check_live(self) -> None:
        if self.retired:
            raise Harness.Retired(self.retired)

    # ================================================================== 生命周期
    async def start(self) -> "Harness":
        """异步初始化：连接 MCP 服务器、把它们的工具注册进来。可重复调用（只初始化一次）。"""
        if getattr(self, "_started", False):
            return self
        self._started = True
        if self.config.mcp_servers:
            from ..tools.mcp import load_mcp_tools

            clients, mcp_tools = await load_mcp_tools(self.config.mcp_servers, cwd=str(self.workspace_root),
                                                      confinement=self.confinement)
            self._mcp.extend(clients)
            for t in mcp_tools:
                self.tools.register(t, replace=True)
        if self.plugins is not None:   # 插件的 MCP 服务器逐个起，起不来的只记问题；和用户的服务器重名的跳过
            for t in await self.plugins.start_mcp(set(self.config.mcp_servers)):
                if t.name in self.tools:
                    self.plugins.problems.append(f"插件工具 {t.name} 和已有工具重名，跳过")
                    continue
                self.tools.register(t)
        return self

    async def aclose(self, grace: float = 10.0) -> None:
        """优雅关闭：活动 Run 在下一个安全点 **暂停**（而不是取消），重启后由 recover() 自动继续；
        宽限期内停不下来的（例如正在跑一个很长的工具）直接放弃——它们会在下次启动时被当作崩溃接管。"""
        for a in list(self._active.values()):
            if a.rc.role == "main":
                a.rc.state["paused_by"] = "shutdown"
                a.rc.pause_requested = True
        tasks = [a.task for a in self._active.values() if a.task is not None] + list(self._winding_down.values())
        if tasks:
            done, pending = await asyncio.wait(tasks, timeout=grace)
            for t in pending:
                t.cancel()
            with contextlib.suppress(Exception):
                await asyncio.gather(*pending, return_exceptions=True)
        for c in self._mcp:
            with contextlib.suppress(Exception):
                await c.close()
        if self.plugins is not None:
            with contextlib.suppress(Exception):
                await self.plugins.aclose()
        if self.web is not None:
            with contextlib.suppress(Exception):
                await self.web.aclose()
        await self.provider.aclose()

    async def __aenter__(self) -> "Harness":
        return await self.start()

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()

    # ================================================================== 联网能力
    def web_ceiling(self) -> tuple[str, str]:
        """本进程能给会话的最高联网能力与原因：用户配置、可用后端、实际注册了哪些联网工具，取最严的。"""
        if not self.config.web.enabled or (self.web is None and self.native_web is None):
            return "off", "联网工具没有启用（用户配置 [web] enabled = false）"
        if self.native_web is not None:
            return "search", f"{self.native_web.label}只能搜索，读取网页由供应商在搜索时完成"
        level, why = self.web.availability()
        if level != "off" and "web_search" not in self.tools:
            return "off", "web_search 没有注册"
        if level == "fetch" and "web_fetch" not in self.tools:
            return "search", "web_fetch 没有注册"
        return level, why

    def web_capability(self, requested: str | None = None) -> dict[str, Any] | None:
        """建会话时的能力位：请求值（缺省取 ``[web].default``）clamp 到上限。没启用联网时返回 None：会话元数据与以前一样。"""
        if not self.config.web.enabled:
            return None
        ceiling, why = self.web_ceiling()
        want = requested if requested is not None else self.config.web.default
        level, reason = clamp(want, ceiling, why)
        cap = {"web": level, "requested": want, "reason": reason}
        if level != "off" and self.native_web is not None:
            cap.update(via="native", native=self.native_web.name)
        return cap

    def set_capabilities(self, session_id: str, web: str) -> dict[str, Any]:
        """开工后只能收紧。放宽抛 ``PermissionError``：工具名单在建会话时就定了，放宽意味着改写已经进过请求的前缀。"""
        s = self._session(session_id)
        cur = session_web(s.meta)
        if web_rank(web) > web_rank(cur):
            raise PermissionError(f"联网能力只能收紧（当前 {cur}，请求 {web}）：要放宽请新建会话，在开工前选择")
        cap = {**(s.meta.get("capabilities") or {}), "web": web}
        if web != cur:
            cap["reason"] = f"开工后收紧为 {web}"
        self.store.update_session(session_id, meta={**s.meta, "capabilities": cap})
        return cap

    # ================================================================== 会话
    def create_session(self, title: str = "新会话", *, workspace: str | None = None, mode: str | None = None,
                       parent_session_id: str | None = None, system_prompt: str | None = None,
                       project_context: str | None = None, capabilities: dict[str, Any] | None = None) -> SessionRecord:
        """显式给 ``system_prompt`` 的（子代理、回放）用自己带来的内容，不再读工作区。

        ``capabilities`` 由调用方算好（接口层用 ``web_capability`` clamp，子代理继承父会话，回放取录制值），这里照写；
        不给时按 ``[web].default`` 算。联网工具只在能力允许时钉进工具名单。"""
        ws = Path(workspace).expanduser().resolve() if workspace else self.workspace_root
        cfg = self.config
        if (mode or cfg.permissions.mode) == Mode.AUTONOMOUS and system_prompt is None and (why := self.autonomy_problem()):
            # 子代理、回放（自带系统提示）不在这里拦：子代理跟着父会话，父会话开跑前已经查过；回放用 bypass
            raise ValueError(f"不能新建全自主模式的会话：{why}")
        sp = system_prompt or build_system_prompt(ws, override=cfg.system_prompt, append=cfg.append_system_prompt)
        trusted = self.workspace_trusted(ws)
        # 技能清单不再放进项目指令：它有自己的前缀消息（skills/context.py），按会话冻结、变化时追加提醒
        pc = project_context if system_prompt else build_project_context(ws, trusted=trusted, agents_md=cfg.load_agents_md)
        cap = capabilities if capabilities is not None else self.web_capability()
        level = session_web({"capabilities": cap}) if cap is not None else "off"
        native = session_native(cap)
        # 模型侧联网的会话不钉联网工具：搜索在供应商那边发生，两条路并存会让同一次搜索被记两遍
        names = [t.name for t in self.tools
                 if not t.egress or (native is None and web_rank(level) >= web_rank(getattr(t, "web_level", "search")))]
        meta = {
            # 钉住：系统提示与工具集在会话创建时冻结（版本钉住 + 前缀稳定）；
            # 模型以当前 Harness 为准（这里记录创建时的模型，实际服务的模型记录在每条 assistant 消息上）
            "system_prompt": sp, "model": self.model, "provider": self.provider.name, "tools": names,
            "project_context": pc, "mode": mode or cfg.permissions.mode, "grants": [], "clear_watermark": 0,
        }
        if cap is not None:
            meta["capabilities"] = cap
        if pc and not trusted:   # 没信任过的仓库的话已经进了上下文，开局就是污点
            meta["tainted"] = True
        if self.native_search and system_prompt is None:
            # 模型侧联网看不到搜了什么，只能按最坏情况处理：写入与外部操作从第一步起就要审批
            meta["tainted"] = True
        if native is not None and not native.observable:
            meta["tainted"] = True   # 声明里看不到“搜没搜”：同样按最坏情况，开局即置污点
        return self.store.create_session(title, str(ws), parent_session_id=parent_session_id, meta=meta)

    def workspace_trusted(self, workspace: str | Path) -> bool:
        return self.config.trust_workspace or is_workspace_trusted(workspace)

    def workspace(self, session: SessionRecord) -> Workspace:
        return self.workspace_at(session.workspace)

    def data_in_workspace(self) -> bool:
        """数据目录（会话库所在处）落在工作区里。字面路径或解析后的路径有一个在就算：仓库可以提交一个指向别处的
        ``.flywhl`` 软链接，那份会话库照样是仓库指定的。"""
        root = self.workspace_root
        return any(p == root or root in p.parents for p in (Path(os.path.abspath(self.data_dir)), self.data_dir.resolve()))

    def foreign_workspace(self, session: SessionRecord, doing: str = "不对它做快照操作") -> str | None:
        """会话记录的工作区不在本项目里时返回原因（控制台的快照、回滚接口，以及开跑、续跑、回放都用它）。

        会话库放在工作区里（默认的 ``.flywhl/harness.db``）时，它可能是随仓库一起提交进来的，里面的会话可以写任意路径：
        回滚会在那里覆盖、删除文件，开跑时 agent 的工作区就是那个路径。这种情况只认工作区根和它下面的目录；
        会话库在工作区之外（共用数据目录）时不限制。``doing`` 接在原因后面，说明这次拒绝了什么。"""
        if not self.data_in_workspace():
            return None
        root = self.workspace_root
        ws = Path(session.workspace).expanduser().resolve()
        if ws == root or root in ws.parents:
            return None
        return f"这个会话记录的工作区 {ws} 不在本项目里（会话库可能是随仓库带进来的），{doing}"

    def refuse_foreign(self, session: SessionRecord, doing: str = _RUN_HERE) -> None:
        """会话记录的工作区不在本项目里时抛 ``ForeignWorkspace``：开跑、续跑、回放之前调用。"""
        if why := self.foreign_workspace(session, doing):
            raise ForeignWorkspace(why)

    def data_warning(self, *, refresh: bool = False) -> DataWarning | None:
        """数据目录看起来是随仓库带进来的（被 git 跟踪、会话库不是本机建的，见 ``runtime/origin.py``）时返回说明。

        结果复用 ``DATA_CHECK_TTL`` 秒。第一次核对时顺带认下旧版本建的库（补写本机的来源记录）。核对本身出错不挡运行。"""
        t = time.monotonic()
        if refresh or self._data_checked is None or t - self._data_checked[0] > DATA_CHECK_TTL:
            try:
                w = check_data_dir(self.workspace_root, self.data_dir, store=self.store)
            except Exception as e:  # noqa: BLE001
                log.warning("核对数据目录 %s 的来源失败：%s", self.data_dir, e)
                w = None
            self._data_checked = (t, w)
        return self._data_checked[1]

    def workspace_at(self, path: str | Path) -> Workspace:
        """按路径取缓存里的 Workspace。控制台的文件服务也走这里：和 agent 用同一个实例，才共用影子仓库的锁，快照不会互相踩。"""
        key = str(Path(path).expanduser().resolve())
        if key not in self._workspaces:
            self._workspaces[key] = Workspace(key, self.data_dir, snapshots=self.config.snapshots)
        return self._workspaces[key]

    def log(self, session_id: str) -> SessionLog:
        return SessionLog(self.store, session_id)

    def set_mode(self, session_id: str, mode: str) -> None:
        s = self._session(session_id)
        PermissionPolicy(mode)  # 校验
        if mode == Mode.AUTONOMOUS and (why := self.autonomy_problem()):
            raise ValueError(f"不能切换到全自主模式：{why}")
        self.store.update_session(session_id, meta={**s.meta, "mode": mode})

    # ================================================================== 全自主模式
    def autonomy_problem(self) -> str:
        """全自主模式现在用不了的原因，能用时为空串：系统沙箱要实际生效（不是配置里写了）。见 ``Confinement.unenforced``。"""
        return self.confinement.unenforced()

    def autonomy_warnings(self) -> list[str]:
        """全自主模式能用，但沙箱兜不全的地方：启动横幅、控制台给人看。"""
        box, pc, out = self.confinement, self.config.permissions, []
        if box.network == "allow":
            out.append("沙箱网络没有限制（sandbox_network = allow）：命令能连任何主机，外部操作可能真的生效")
        elif box.rules:
            out.append(f"出站白名单里有 {len(box.rules)} 条规则：没有污点的会话可以对这些主机产生外部操作（比如推送）")
        if box.sockets:
            out.append(f"放行了 Unix 套接字 {'、'.join(p for p, _ in box.sockets)}：连着的守护进程（如 docker）能绕开沙箱")
        if not self.config.snapshots:
            out.append("写前快照已关闭（snapshots = false）：工作区里被改坏、删掉的文件没法从快照恢复")
        if pc.on_ask == "allow":
            out.append("on_ask = allow 在全自主模式下不起作用：要问人的操作按沙箱能否兜住放行或拒绝")
        loose = [n for n, spec in self.config.mcp_servers.items() if isinstance(spec, dict) and spec.get("sandbox") == "off"]
        if loose:
            out.append(f"MCP 服务器 {'、'.join(loose)} 不在沙箱里运行：它们的非只读工具在全自主模式下一律拒绝")
        return out

    def refuse_unconfined(self, session: SessionRecord) -> None:
        """会话是全自主模式而沙箱没生效时抛 ``AutonomyUnavailable``：开跑、续跑之前调用。"""
        if session.meta.get("mode") == Mode.AUTONOMOUS and (why := self.autonomy_problem()):
            raise AutonomyUnavailable(f"这个会话是全自主模式，但{why}。换成有人值守的模式（如 default）再运行，或者修好沙箱")

    def _session(self, session_id: str) -> SessionRecord:
        s = self.store.get_session(session_id)
        if s is None:
            raise KeyError(f"会话不存在：{session_id}")
        return s

    # ================================================================== Run：启动
    def active_run_of(self, session_id: str) -> str | None:
        return next((rid for rid, a in self._active.items() if a.session_id == session_id), None)

    async def start_run(self, session_id: str, prompt: str, *, memory: dict[str, Any] | None = None,
                        skills: dict[str, Any] | None = None, skill: dict[str, Any] | None = None) -> RunRecord:
        """``memory`` 是要用的记忆（回放用录制时的那份，可以带 ``text`` / ``update_text``）；不给时按会话的快照算。
        ``skills`` 同理，是技能清单。``skill`` 是用户 /名字 调用（``{"name", "arguments"}``）：只由显式参数触发，
        prompt 里写的 /名字 不展开（接口、计划任务、重试都不是人键入的）。不能用时抛 ``Harness.SkillRefused``。"""
        self._check_live()
        s = self._session(session_id)
        self.refuse_foreign(s)   # 先于建 Run：拒绝时不留下排队的孤儿记录
        self.refuse_unconfined(s)
        if (busy := self.active_run_of(session_id)) is not None:
            raise RuntimeError(f"会话中已有运行中的任务 {busy}：请用 steer / follow_up 追加输入，或等待其结束")
        invocation = self.expand_invocation(s, skill) if skill else None
        warnings: list[str] = []
        path = self.store.path(session_id)
        if not path and self.hooks.has(HookEvent.SESSION_START):
            out = await self.hooks.run(HookEvent.SESSION_START, HookInput(
                event=HookEvent.SESSION_START, run_id="", session_id=session_id, cwd=s.workspace))
            warnings = out.warnings
            if out.additional_context:
                prompt = f"{prompt}\n\n<system-reminder>\n{out.additional_context}\n</system-reminder>"
        config = {"model": self.model, "mode": s.meta.get("mode"), "replay": self._replay_settings(s)}
        snap = memory if memory is not None else self._memory_for_run(s, path)
        if snap:   # 回放传 {} 表示“录制时没有快照”：不现拍
            config["memory"] = snap
        sks = skills if skills is not None else self._skills_for_run(s, path)
        if sks:
            config["skills"] = sks
        if invocation:
            config["skill"] = invocation
        run = self.store.create_run(session_id, prompt, config=config)
        if snap is not None and snap.get("error"):
            self.store.append_event_next(run.id, E.NOTICE, {"level": "warn", "code": "memory_unavailable", "text": snap["error"]})
        if sks is not None and sks.get("error"):
            self.store.append_event_next(run.id, E.NOTICE, {"level": "warn", "code": "skills_unavailable", "text": sks["error"]})
        self._offline_transition(run.id, RunStatus.QUEUED, "已创建，等待执行")
        self._hook_warnings(run.id, warnings)
        self._note_model_switch(run.id, s)
        self._launch(run, s, prompt=prompt)
        return self.store.get_run(run.id)  # type: ignore[return-value]

    def _replay_settings(self, s: SessionRecord) -> dict[str, Any]:
        """回放要用到的设置：水位、预算、循环守卫都会改变 harness 的行为，轨迹不记下来就重现不了。
        只放数字和开关。验收命令只记有没有，命令文本可能带内部信息，回放也不会再执行它。"""
        cfg = self.config
        out = {"context": asdict(cfg.context), "budget": asdict(cfg.budget), "loop_guard": asdict(cfg.loop_guard),
               "context_window": self.model_info.context_window, "clear_watermark": int(s.meta.get("clear_watermark", 0)),
               "max_stop_blocks": cfg.max_stop_blocks, "verify_todos": cfg.verify_todos, "verify": bool(cfg.verify_command),
               "enable_demo_tools": cfg.enable_demo_tools, "sandbox": cfg.permissions.sandbox,
               "sandbox_network": cfg.permissions.sandbox_network}
        if session_web(s.meta) != "off":   # 只有开了联网的会话才记：没开时轨迹与以前一样
            w = cfg.web
            out["web"] = {"capability": session_web(s.meta), "max_searches_per_run": w.max_searches_per_run,
                          "max_fetches_per_run": w.max_fetches_per_run}
            if (spec := session_native(s.meta.get("capabilities"))) is not None:
                out["web"]["native"] = spec.name
        return out

    def _hook_warnings(self, run_id: str, warnings: list[str]) -> None:
        """没有活动事件枢纽时（Run 开始前、结束后）的 hook 警告：同样记成 notice，不能悄悄吞掉。"""
        for w in warnings:
            self.store.append_event_next(run_id, E.NOTICE, {"level": "warn", "code": "hook_warning", "text": w})

    def _note_model_switch(self, run_id: str, s: SessionRecord) -> None:
        """会话记录了创建时的模型；换了模型继续老会话是允许的（例如升级），但必须显式记录：
        行为基线、缓存前缀、费用都会变化，回放与评测时要能看出“这里换过模型”。"""
        old = s.meta.get("model")
        if old and old != self.model:
            self.store.append_event_next(run_id, E.NOTICE, {"level": "warn", "code": "model_switched",
                                                            "text": f"会话模型由 {old} 切换为 {self.model}"})
            s.meta["model"] = self.model
            self.store.update_session(s.id, meta=s.meta)

    def _build_rc(self, run: RunRecord, s: SessionRecord, *, cancel: CancelToken, inbox: Inbox, resume: bool = False,
                  resume_note: str | None = None, role: str = "main", depth: int = 0, tools: ToolRegistry | None = None,
                  budget: Budget | None = None, blob_scope: str = "") -> RunContext:
        cfg = self.config
        ws = self.workspace(s)
        policy = PermissionPolicy(s.meta.get("mode", cfg.permissions.mode), cfg.permissions.rules, workspace=ws,
                                  auto_approve=cfg.permissions.auto_approve, approve_outside=self.approve_outside,
                                  auto_allow_sandboxed=cfg.permissions.auto_allow_sandboxed,
                                  boundary=Boundary.of(self.confinement))
        grants = [Rule.parse(g, "session") for g in s.meta.get("grants", [])]
        ctxm = ContextManager(cfg.context, self.model_info)
        if tools is None:
            # 工具集在会话创建时钉住：之后 Harness 新增的工具不会出现在老会话里（前缀稳定），
            # 已不存在的工具自然被跳过
            pinned = s.meta.get("tools")
            tools = self.tools.subset(pinned) if pinned else self.tools
        if budget is None:
            budget = Budget(cfg.budget)
            if session_web(s.meta) != "off":
                budget.enable_web(cfg.web.max_searches_per_run, cfg.web.max_fetches_per_run)
            if resume:  # 预算跨暂停 / 崩溃延续：从检查点继续计数，而不是从零开始
                budget.restore((run.checkpoint or {}).get("budget"))
        rc = RunContext(
            run_id=run.id, session_id=s.id, log=SessionLog(self.store, s.id), store=self.store, workspace=ws,
            provider=self.provider, model=self.model, model_info=self.model_info, tools=tools, config=cfg,
            permissions=policy, hooks=self.hooks, approvals=self.approvals, context=ctxm,
            compactor=Compactor(self.provider, self.model, cfg.context), budget=budget,
            loop_guard=LoopGuard(cfg.loop_guard), cancel=cancel, inbox=inbox,
            system_prompt=s.meta.get("system_prompt") or build_system_prompt(ws.root), grants=grants,
            project_context=s.meta.get("project_context"), workspace_trusted=self.workspace_trusted(ws.root),
            harness=self, role=role, depth=depth, resume=resume, resume_note=resume_note,
            clear_watermark=int(s.meta.get("clear_watermark", 0)), blob_scope=blob_scope,
            tainted=bool(s.meta.get("tainted")),
            **self._memory_texts(run),
            **(self._skills_texts(run, s) if role == "main" else {}),
        )
        if role == "main":
            rc.skill_rules, rc.skill_rule_plugins = self._skill_rules(run, s, resume)
        return rc

    def _skill_rules(self, run: RunRecord, s: SessionRecord, resume: bool) -> tuple[list[Rule], dict[str, str]]:
        """这次运行开始时就装着的技能规则，以及其中插件技能装上的那些归哪个插件：新运行只有这次 /名字 调用带的；
        恢复（暂停、崩溃）时从历史里最后一条人的输入之后的 skill 结果与 /名字 消息重建。"""
        from ..skills.tool import active_rules

        if resume:
            pairs = active_rules(SessionLog(self.store, s.id).messages())
        else:
            inv = (run.config or {}).get("skill") or {}
            pairs = [(t, inv.get("plugin")) for t in inv.get("rules") or []]
        out: list[Rule] = []
        owners: dict[str, str] = {}
        for t, owner in pairs:
            try:
                r = Rule.parse(t, "skill")
            except ValueError:
                continue
            if r not in out:
                out.append(r)
            if owner:
                owners[str(r)] = owner
        return out, owners

    def _memory_texts(self, run: RunRecord) -> dict[str, Any]:
        """运行记录里只有摘要：正文从快照目录取。回放带着 ``text`` / ``update_text``（录制的正文或占位文本）。
        快照已经没了（彻底删除过记忆、过期清理）时这次运行不带它。"""
        mem = (run.config or {}).get("memory") or {}

        def text(key: str, digest_key: str) -> str | None:
            if mem.get(key) is not None:
                return mem[key]
            d = mem.get(digest_key)
            return self.memory.get_snapshot(d) if d and self.memory is not None else None

        ctx, upd = text("text", "digest"), text("update_text", "update")
        return {"memory_context": ctx, "memory_digest": mem.get("digest", "") if ctx else "",
                "memory_update": upd, "memory_update_digest": mem.get("update", "") if upd else ""}

    def _launch(self, run: RunRecord, s: SessionRecord, *, prompt: str | None, resume: bool = False,
                resume_note: str | None = None) -> ActiveRun:
        self._check_live()
        inbox = Inbox()
        carried = (run.checkpoint or {}).get("inbox") if resume else None
        for text in (carried or {}).get("steer", []):
            inbox.steer(text)       # 暂停前排队、尚未注入的消息随恢复一起带回
        for text in (carried or {}).get("follow_up", []):
            inbox.follow_up(text)
        rc = self._build_rc(run, s, cancel=CancelToken(), inbox=inbox, resume=resume, resume_note=resume_note)
        a = ActiveRun(run.id, s.id, rc, AgentLoop(rc), EventHub(self.store, run.id, self.store.max_event_seq(run.id)),
                      cp={k: v for k, v in (run.checkpoint or {}).items() if k != "inbox"})
        rc.set_status = lambda to, reason: self._set_status(a, to, reason)
        self._active[run.id] = a
        a.task = asyncio.create_task(self._drive(a, prompt), name=f"run:{run.id}")
        return a

    # ================================================================== Run：驱动
    async def _drive(self, a: ActiveRun, prompt: str | None) -> None:
        rc = a.rc
        try:
            # 与状态迁移同一个 CAS 认领租约：之后心跳若发现 worker_id 变了，说明已被别的 Worker 接管
            self._transition(a, RunStatus.RUNNING, "开始执行", expect={RunStatus.QUEUED},
                             worker_id=self.worker_id, heartbeat_at=now())
        except (IllegalTransition, TransitionConflict):
            # 认领失败：别的 Worker 抢先接管了它。安静退出——绝不能把别人正在跑的 Run 标成 failed
            a.hub.close()
            self._active.pop(a.run_id, None)
            return
        hb = asyncio.create_task(self._heartbeat(a))
        try:
            wrote = False
            async for ev in a.loop.run(prompt):
                a.hub.publish(ev)
                if ev.type == E.TOOL_START and ev.data.get("effect") != "read":
                    wrote = True
                elif ev.type == E.TURN_END:
                    # 每轮记录预算状态；有写操作的回合再记录工作区清单（恢复时据此检测“暂停期间的漂移”）
                    self._checkpoint(a, manifest=wrote)
                    wrote = False
            await self._finish(a)
        except Exception as e:  # pragma: no cover - 运行时自身的故障
            a.hub.publish(Event(E.ERROR, {"error": f"{type(e).__name__}: {e}"}))
            with contextlib.suppress(Exception):
                if self._lease_lost(self.store.get_run(a.run_id)):   # 收尾时被接管、迁移撞上别人的状态：不能把它标成 failed
                    self._fence(a, "租约丢失：Run 已被其它 Worker 接管")
                else:
                    self._transition(a, RunStatus.FAILED, f"运行时异常：{e}")
        finally:
            hb.cancel()
            a.hub.close()
            run_end = self.hooks.has(HookEvent.RUN_END) and not a.fenced
            if run_end and a.task is not None:    # wait() 和 aclose() 要等它：CLI 跑完就退出，hook 不能被半路取消
                self._winding_down[a.run_id] = a.task
            self._active.pop(a.run_id, None)
            if run_end:
                try:
                    with contextlib.suppress(Exception):
                        out = await self.hooks.run(HookEvent.RUN_END, HookInput(event=HookEvent.RUN_END, run_id=a.run_id,
                                                                                session_id=a.session_id, context=rc))
                        self._hook_warnings(a.run_id, out.warnings)  # 事件枢纽已关闭：直接追加
                finally:   # 被取消也要摘掉；同一个 Run 已经重新登记（恢复后又跑了一次）时不动别人的
                    if self._winding_down.get(a.run_id) is a.task:
                        del self._winding_down[a.run_id]

    async def _finish(self, a: ActiveRun) -> None:
        run = self.store.get_run(a.run_id)
        # 心跳每隔几秒才查一次，这之间跑完的 Loop 也不能改写新主人的 Run。子 Run 没有自己的任务，也不会被别的 Worker 接管
        if a.task is not None and self._lease_lost(run):
            return self._fence(a, "租约丢失：Run 已被其它 Worker 接管")
        a.finishing = True
        out = a.loop.outcome
        assert out is not None and run is not None
        rc = a.rc
        cur, target = RunStatus(run.status), RunStatus(out.status)
        if cur == RunStatus.CANCELLING and target != RunStatus.CANCELLED:
            # 取消请求已先一步通过 CAS 占位：即使 Loop 恰好完成，最终状态也以取消为准（先到者胜出）
            target, out.reason, out.by = RunStatus.CANCELLED, f"取消请求先于完成到达（Loop 结果：{out.status}）", rc.cancel.by
        pending = rc.inbox.pending()
        if pending["steer"] or pending["follow_up"]:
            if out.status == "paused":
                a.cp["inbox"] = pending  # 恢复时带回
            else:  # 不能静默丢弃用户的输入：明确告知哪些排队消息没有被处理
                a.hub.publish(Event(E.NOTICE, {"level": "warn", "code": "inbox_dropped",
                                               "text": "以下排队消息未被处理：" + "；".join(pending["steer"] + pending["follow_up"])}))
        # 预算计数和轮次一起落进 result：页面在运行结束后才打开时收不到实时 usage 事件，只能读这里
        result = {"text": out.final_text, "reason": out.reason, "turns": rc.budget.turns,
                  "tool_calls": rc.budget.tool_calls, "by": out.by}
        result.update(rc.budget.web_counts())
        self._checkpoint(a, paused=out.status == "paused")
        self.store.update_run(a.run_id, usage=rc.run_usage.to_dict(), result=result, error=out.error)
        if target == RunStatus.CANCELLED:
            if cur in (RunStatus.RUNNING, RunStatus.WAITING_HUMAN):
                self._transition(a, RunStatus.CANCELLING, out.reason)
            self._transition(a, RunStatus.CANCELLED, f"{out.reason}（发起人：{out.by}）")
        elif target == RunStatus.PAUSED:
            self._transition(a, RunStatus.PAUSED, out.reason)
        else:
            if cur == RunStatus.WAITING_HUMAN:
                self._transition(a, RunStatus.RUNNING, "继续")
            self._transition(a, target, out.reason)

    def _transition(self, a: ActiveRun, to: RunStatus, reason: str, expect: set[RunStatus] | None = None,
                    **fields: Any) -> None:
        before, after = self.state.transition(a.run_id, to, expect=expect, reason=reason, **fields)
        a.hub.publish(Event(E.STATUS, {"from": before.status, "to": after.status, "reason": reason, "version": after.version}))

    def _offline_transition(self, run_id: str, to: RunStatus, reason: str, **kw: Any) -> RunRecord:
        """不在活动 EventHub 中的迁移（创建、恢复、离线取消……）：同样写一条 status 事件，保证“每次迁移都有记录”。"""
        before, after = self.state.transition(run_id, to, reason=reason, **kw)
        self.store.append_event_next(run_id, E.STATUS, {"from": before.status, "to": after.status, "reason": reason,
                                                         "version": after.version})
        return after

    async def _set_status(self, a: ActiveRun, to: str, reason: str) -> None:
        cur = self.store.get_run(a.run_id)
        if cur is None or cur.status == to:
            return
        with contextlib.suppress(Exception):  # 取消可能已经抢先迁移到 cancelling：以先到者为准
            self._transition(a, RunStatus(to), reason)

    def _lease_lost(self, run: RunRecord | None) -> bool:
        """心跳和收尾时核对：Run 还是不是本 Worker 的。心跳在认领（QUEUED → RUNNING）之后才启动，
        自己的 Run 之后不会再回到 QUEUED；看到 QUEUED，说明别的进程接管后 resume() 了它，worker_id 要等新 Worker 认领时才换。"""
        return run is None or run.status not in ACTIVE or bool(run.worker_id and run.worker_id != self.worker_id)

    async def _heartbeat(self, a: ActiveRun) -> None:
        while True:
            if a.finishing:
                return
            if self._lease_lost(self.store.get_run(a.run_id)):
                # 例如本进程假死期间被别的 Worker 接管：自我 fencing
                return self._fence(a, "租约丢失：Run 已被其它 Worker 接管")
            if not self.store.heartbeat(a.run_id, self.worker_id):
                return self._fence(a, "租约丢失：续租失败")
            await asyncio.sleep(self.config.heartbeat_seconds)

    def _fence(self, a: ActiveRun, why: str) -> None:
        """失去租约 = 对这个 Run 而言本进程已经“崩溃”：立即中止驱动任务、丢弃之后的一切写入。

        不能走协作式取消——那条路会照常收尾（迁移到 cancelled、写 usage 与检查点、补“已取消”的工具结果），
        而这个 Run 此刻已经属于新主人，旧 Worker 的收尾会把它改坏。新主人会按“结果未知”对账在途的调用。
        """
        if a.finishing:
            return
        a.fenced = True
        a.hub.fence()
        if a.task is not None and not a.task.done():
            a.task.cancel()
        else:  # 子 Run 在父 Run 的任务里执行：只能协作式地停下（子 Run 由本 Worker 独占，收尾不会碰到别人）
            a.rc.cancel.cancel(why, by="system:fencing")

    def _checkpoint(self, a: ActiveRun, *, manifest: bool = False, paused: bool = False) -> None:
        cp = a.cp
        cp["at"] = now()
        cp["budget"] = a.rc.budget.state()
        if manifest or paused or "manifest" not in cp:
            cp["manifest"] = a.rc.workspace.manifest()
        if paused:
            cp["paused_at"] = now()
            cp["paused_by"] = a.rc.state.get("paused_by", "user")
        self.store.update_run(a.run_id, checkpoint=cp)

    # ================================================================== Run：控制
    async def cancel(self, run_id: str, reason: str = "用户取消", by: str = "user") -> bool:
        """协作式取消：先 CAS 迁移到 cancelling（让“取消”与“完成”的竞争有唯一赢家），再发出取消令牌。"""
        a = self._active.get(run_id)
        if a is not None:
            cur = self.store.get_run(run_id)
            if cur is not None and cur.status in (RunStatus.RUNNING, RunStatus.WAITING_HUMAN):
                try:
                    self._transition(a, RunStatus.CANCELLING, f"{reason}（发起人：{by}）")
                except Exception:
                    return False  # 刚好完成了：完成者胜出
            a.rc.cancel.cancel(reason, by)
            return True
        run = self.store.get_run(run_id)
        if run is None or RunStatus(run.status) in TERMINAL:
            return False
        if run.status in (RunStatus.PAUSED, RunStatus.QUEUED, RunStatus.CREATED, RunStatus.INTERRUPTED):
            self._pair_dangling_offline(run, f"已取消：{reason}")
            self._offline_transition(run_id, RunStatus.CANCELLED, f"{reason}（发起人：{by}）")
            return True
        return False

    async def pause(self, run_id: str) -> bool:
        a = self._active.get(run_id)
        if a is None:
            return False
        a.rc.pause_requested = True  # 在下一个安全点生效：在途工具会先执行完
        a.hub.publish(Event(E.NOTICE, {"level": "info", "code": "pause_requested", "text": "已请求暂停，将在下一个安全点生效"}))
        return True

    async def resume(self, run_id: str) -> RunRecord:
        """恢复 paused / interrupted 的 Run：重建上下文 + 告诉模型“暂停期间发生了什么”。"""
        self._check_live()
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        if run_id in self._active:
            raise RuntimeError("该 Run 正在执行中")
        s = self._session(run.session_id)
        self.refuse_foreign(s)
        self.refuse_unconfined(s)
        if (busy := self.active_run_of(s.id)) is not None:
            raise RuntimeError(f"会话中已有运行中的任务 {busy}")
        note = self._resume_note(run, s)
        self._note_model_switch(run_id, s)
        self._offline_transition(run_id, RunStatus.QUEUED,
                                 "恢复执行" if run.status != RunStatus.FAILED else f"重试（第 {run.attempt + 1} 次尝试）",
                                 expect={RunStatus.PAUSED, RunStatus.INTERRUPTED, RunStatus.FAILED})
        self._launch(run, s, prompt=None, resume=True, resume_note=note)
        return self.store.get_run(run_id)  # type: ignore[return-value]

    def _resume_note(self, run: RunRecord, s: SessionRecord) -> str:
        cp = run.checkpoint or {}
        lines = []
        if run.status == RunStatus.FAILED:
            lines.append(f"上一次尝试以失败结束（{run.error or run.status_reason or '原因未知'}）。现在重试：先检查失败原因，"
                         "不要重复已经成功的步骤。")
        elif run.status == RunStatus.PAUSED and cp.get("paused_at"):
            lines.append(f"本次运行曾暂停 {now() - cp['paused_at']:.0f} 秒，现已恢复。")
        else:
            lines.append("运行进程曾意外中断（崩溃或重启），现已从最近的检查点恢复。未完成的工具调用会先按幂等键对账，"
                         "已生效的副作用不会重复执行。")
        if cp.get("manifest") is not None:
            diff = Workspace.diff_manifest(cp["manifest"], self.workspace(s).manifest())
            if not diff.empty:
                lines.append("在此期间工作区发生了变化（" + diff.describe() + "）。继续之前，请重新读取与任务相关的文件。")
        return "\n".join(lines)

    async def retry(self, run_id: str) -> RunRecord:
        """重试失败的 Run：failed → queued（attempt + 1），从持久化的历史继续，而不是从头再来。"""
        run = self.store.get_run(run_id)
        if run is None or run.status != RunStatus.FAILED:
            raise RuntimeError("只有 failed 状态的 Run 可以重试")
        return await self.resume(run_id)

    def steer(self, run_id: str, text: str) -> bool:
        a = self._active.get(run_id)
        if a is None:
            return False
        a.rc.inbox.steer(text)
        a.hub.publish(Event(E.NOTICE, {"level": "info", "code": "steer_queued", "text": f"插话已排队，将在下一个安全点注入：{clip(text, 80)}"}))
        return True

    def follow_up(self, run_id: str, text: str) -> bool:
        a = self._active.get(run_id)
        if a is None:
            return False
        a.rc.inbox.follow_up(text)
        a.hub.publish(Event(E.NOTICE, {"level": "info", "code": "follow_up_queued", "text": f"已排队，将在当前任务结束后处理：{clip(text, 80)}"}))
        return True

    def resolve_approval(self, approval_id: str, approved: bool, *, by: str = "user", reason: str = "",
                         edited_args: dict | None = None, remember: bool = False) -> bool:
        return self.approvals.resolve(approval_id, ApprovalDecision(approved, by, reason, edited_args, remember))

    async def wait(self, run_id: str) -> RunRecord:
        a = self._active.get(run_id)
        task = a.task if a is not None else self._winding_down.get(run_id)
        if task is not None and task is not asyncio.current_task():   # run_end hook 里等自己所在的 Run：等不到，直接返回
            await asyncio.wait({task})  # 不会因为任务被取消（例如 fencing）而抛出
        return self.store.get_run(run_id)  # type: ignore[return-value]

    # ================================================================== 崩溃恢复
    async def recover(self, auto_resume: bool = True) -> list[str]:
        """接管心跳过期的 Run（其 Worker 已崩溃）。CAS 迁移本身就是 fencing：两个 Worker 同时接管只有一个成功。

        数据目录看起来是随仓库带进来的（``data_warning``）时只做标记、不自动继续，和没信任过的项目一样要人点“继续”；
        会话工作区在项目外的 Run 一律不自动继续。"""
        if auto_resume and (w := self.data_warning()) is not None:
            if "" not in self._held:   # 恢复循环每隔几秒跑一次：只记一次
                self._held.add("")
                log.warning("中断的运行不自动继续：数据目录 %s 看起来是随仓库带进来的（项目卡片上有隔离办法）", w.data_dir)
            auto_resume = False
        stale = self.store.stale_runs(tuple(ACTIVE), self.config.stale_after_seconds)
        recovered = []
        for run in stale:
            if run.id in self._active:
                continue
            try:
                if run.parent_run_id:
                    # 子 Run 不单独恢复：父 Run 恢复时 task 调用会重新派生新的子代理。这里只把残留的子 Run 收尾
                    if run.status != RunStatus.CANCELLING:
                        self._offline_transition(run.id, RunStatus.INTERRUPTED, "父 Run 所在进程中断",
                                                 expect_version=run.version)
                    self._offline_transition(run.id, RunStatus.CANCELLED, "子代理由父 Run 重新派生")
                    self._pair_dangling_offline(run, "已取消：父 Run 中断，子代理将重新派生")
                    self._expire_approvals(run.id)
                    continue
                if run.status == RunStatus.CANCELLING:
                    self._offline_transition(run.id, RunStatus.CANCELLED, "恢复时完成取消", expect_version=run.version)
                    self._pair_dangling_offline(run, "已取消（进程在取消过程中中断）")
                    self._expire_approvals(run.id)
                    continue
                # 钉住扫描时看到的版本：扫描之后若已被别的 Worker 接管（版本变了），这里的 CAS 必然失败
                self._offline_transition(run.id, RunStatus.INTERRUPTED, f"Worker {run.worker_id} 心跳超时",
                                         expect_version=run.version)
                self._expire_approvals(run.id)
                if auto_resume and self._runnable(run):
                    await self.resume(run.id)
            except Exception as e:
                # 被别的 Worker 抢先接管（CAS 失败），或者这个会话还有任务在跑：不能让一个 Run 挡住后面的接管。
                # 没恢复起来的 Run 停在 interrupted，可以手动恢复
                log.warning("Run %s 没有接管成功：%s", run.id, e)
                continue
            recovered.append(run.id)
        # queued 孤儿：创建后、开始执行前进程就退出了；关闭服务时被暂停的 Run：重启后自动继续
        for run in self.store.runs_with_status(RunStatus.QUEUED, RunStatus.PAUSED):
            if run.id in self._active or run.parent_run_id or run.id in recovered:
                continue
            idle = now() - (run.updated_at or 0)
            try:
                if run.status == RunStatus.QUEUED and idle > self.config.stale_after_seconds:
                    s = self._session(run.session_id)
                    if self.active_run_of(s.id) is not None:    # 两个 Loop 不能写同一个会话日志：等下一轮
                        continue
                    started = any(e.run_id == run.id for e in self.store.path(s.id))
                    if auto_resume and self._runnable(run, s):
                        self._launch(run, s, prompt=None if started else run.prompt, resume=started,
                                     resume_note=self._resume_note(run, s) if started else None)
                    recovered.append(run.id)
                elif run.status == RunStatus.PAUSED and (run.checkpoint or {}).get("paused_by") == "shutdown":
                    if auto_resume and self._runnable(run):
                        await self.resume(run.id)
                    recovered.append(run.id)
            except Exception as e:
                log.warning("Run %s 没有接管成功：%s", run.id, e)
        return recovered

    def _runnable(self, run: RunRecord, s: SessionRecord | None = None) -> bool:
        """恢复时能不能自动继续：会话的工作区在项目外的不继续（每个 Run 只记一次日志），手动续跑同样会被拒绝。"""
        s = s or self.store.get_session(run.session_id)
        why = self.foreign_workspace(s, "恢复时没有自动继续") if s is not None else None
        if why is None and s is not None and s.meta.get("mode") == Mode.AUTONOMOUS and (bad := self.autonomy_problem()):
            why = f"会话是全自主模式，但{bad}，恢复时没有自动继续"
        if why and run.id not in self._held:
            self._held.add(run.id)
            log.warning("Run %s：%s", run.id, why)
        return why is None

    def _expire_approvals(self, run_id: str) -> None:
        for ap in self.store.list_approvals("pending", run_id):
            self.store.resolve_approval(ap.id, "expired", decided_by="system:recover", reason="进程中断")

    async def recovery_loop(self, interval: float | None = None) -> None:
        """周期性接管：不只在启动时恢复一次——崩溃的 Worker 心跳要等一会儿才会过期。"""
        while True:
            await asyncio.sleep(interval or max(5.0, self.config.stale_after_seconds))
            with contextlib.suppress(Exception):
                await self.recover(auto_resume=True)

    def _pair_dangling_offline(self, run: RunRecord, text: str) -> None:
        from ..types import tool_result_message

        log = SessionLog(self.store, run.session_id)
        for c in unpaired_tool_calls(log.context().messages):
            step = self.store.get_step(run.id, c.id)
            if step is not None and step.status == "started":  # 已发出、结果未知：不能记成“已取消”
                body, status = f"结果未知：该调用已开始执行，但进程在其完成前中断（幂等键 {step.idem_key}），需要对账确认。", "unknown"
            else:
                body, status = text, "cancelled"
            with self.store.tx():
                log.append_message(tool_result_message(c, body, is_error=True, details={"status": status}), run.id)
                self.store.step_finished(run.id, c.id, status, {"content": body})

    # ================================================================== 订阅（断线续传）
    async def subscribe(self, run_id: str, after_seq: int = 0) -> AsyncIterator[Event]:
        """先从库里补齐 seq > after_seq 的事件，再接上实时流；按 seq 去重，保证不重不漏。"""
        a = self._active.get(run_id)
        q = a.hub.subscribe() if a else None
        try:
            if a:
                a.hub.flush()
            last = after_seq
            for ev in self.store.list_events(run_id, after_seq):
                yield ev
                last = ev.seq or last
            if q is None:
                return
            while True:
                ev = await q.get()
                if ev is _LAGGED:
                    # 与正常路径同序：先重新订阅（之后的事件进新队列），再从库里补齐，最后按 seq 去重
                    a2 = self._active.get(run_id)
                    q = a2.hub.subscribe() if a2 is not None else None
                    if a2 is not None:
                        a2.hub.flush()
                    for ev2 in self.store.list_events(run_id, last):
                        yield ev2
                        last = ev2.seq or last
                    if q is None:
                        return
                    continue
                if ev is _CLOSED:
                    for ev2 in self.store.list_events(run_id, last):  # 关闭前可能还有未投递的尾巴
                        yield ev2
                        last = ev2.seq or last
                    return
                if (ev.seq or 0) <= last:
                    continue
                yield ev
                last = ev.seq or last
        finally:
            if a and q is not None:
                a.hub.unsubscribe(q)

    def flush_if_active(self, run_id: str) -> None:
        a = self._active.get(run_id)
        if a is not None:
            a.hub.flush()

    # ================================================================== 便捷 API
    async def run(self, prompt: str, *, session_id: str | None = None, title: str | None = None,
                  on_event: Callable[[Event], Any] | None = None, skill: dict[str, Any] | None = None) -> RunResult:
        """一次性执行：创建（或复用）会话 → 启动 Run → 收集事件直到结束。``skill`` 见 ``start_run``。"""
        if session_id is None:
            session_id = self.create_session(title or clip(prompt, 30)).id
        run = await self.start_run(session_id, prompt, skill=skill)
        events: list[Event] = []
        async for ev in self.subscribe(run.id):
            events.append(ev)
            if on_event is not None:
                r = on_event(ev)
                if asyncio.iscoroutine(r):
                    await r
        rec = await self.wait(run.id)
        res = rec.result or {}
        return RunResult(rec.id, session_id, rec.status, res.get("reason", ""), res.get("text", ""), rec.usage, events)

    async def compact(self, session_id: str) -> dict[str, Any] | None:
        """手动压缩（不在 Run 中）。"""
        self._check_live()
        if self.active_run_of(session_id):
            raise RuntimeError("会话正在运行，请在运行结束后再手动压缩")
        log = self.log(session_id)
        view = log.context()
        ctxm = ContextManager(self.config.context, self.model_info)
        s = self._session(session_id)
        stats = ctxm.estimate(view.messages, s.meta.get("system_prompt", ""), self.tools.specs())
        res = await Compactor(self.provider, self.model, self.config.context).compact(
            log, view, CancelToken(), tokens_before=stats.tokens, force=True, keep_sources=session_web(s.meta) != "off")
        if res:
            self.store.update_session(session_id, meta={**s.meta, "clear_watermark": 0})
        return res.__dict__ if res else None

    def branch(self, session_id: str, entry_id: str | None) -> None:
        """会话内分支：把 head 移到 entry_id，之后的新输入形成新分支（旧分支保留）。"""
        if self.active_run_of(session_id):
            raise RuntimeError("会话正在运行，无法切换分支")
        self.log(session_id).branch(entry_id)
        s = self._session(session_id)
        # 清理水位线是“上下文视图中的消息下标”，换了分支视图就变了，必须归零
        self.store.update_session(session_id, meta={**s.meta, "clear_watermark": 0})

    # ================================================================== 子代理
    async def run_subagent(self, parent: RunContext, *, description: str, prompt: str, tools: list[str] | None,
                           max_turns: int, emit: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        ps = self._session(parent.session_id)
        sp = SUBAGENT_PROMPT.replace("{workspace}", str(parent.workspace.root))
        # 子代理继承父会话当前的联网能力（已收紧的按收紧后的算）；派生时用 tools 参数去掉 web_* 就是再收紧一级
        inherited = current_web(self.store, parent.session_id)
        cap = {"web": inherited, "requested": inherited, "reason": "继承父会话"} \
            if self.config.web.enabled or "capabilities" in ps.meta else None
        if cap is not None and inherited != "off" and (spec := session_native(ps.meta.get("capabilities"))) is not None:
            cap.update(via="native", native=spec.name)   # 父会话用模型侧联网，子代理也一样（它也没有联网工具）
        child_s = self.create_session(f"子代理：{description}", workspace=str(parent.workspace.root),
                                      mode=ps.meta.get("mode"), parent_session_id=parent.session_id, system_prompt=sp,
                                      capabilities=cap)
        if parent.tainted:   # 任务简报是父代理写的：污点不往下传，提示注入就能靠 task 绕开升级
            self.store.update_session(child_s.id, meta={**child_s.meta, "tainted": True})
            child_s = self._session(child_s.id)
        # 子代理没有长期记忆：它看不到用户说的话（用户原话核对不了），任务简报里该带的由父代理带
        # 也没有技能清单和 skill 工具：任务简报里该带的步骤由父代理带。父代理加载的技能收紧了什么，子代理照样受限
        child_tools = parent.tools.subset(tools, exclude=["memory", "skill",
                                                          *(["task"] if parent.depth + 1 >= self.config.subagent_max_depth else [])])
        budget = parent.budget.child(BudgetConfig(max_turns=max_turns, max_tool_calls=max_turns * 4))
        cancel = parent.cancel.child()  # 父取消 → 子取消
        contract, child_runs, attempt_prompt = None, [], prompt
        for attempt in range(2):  # 违约时给一次修正机会
            run = self.store.create_run(child_s.id, attempt_prompt, parent_run_id=parent.run_id,
                                        config={"role": "subagent", "description": description})
            self._offline_transition(run.id, RunStatus.QUEUED, "子代理已创建")
            rc = self._build_rc(run, child_s, cancel=cancel, inbox=Inbox(), role="subagent", depth=parent.depth + 1,
                                tools=child_tools, budget=budget, blob_scope=parent.scope)
            rc.usage_base = budget.usage  # 多次尝试共用一份子预算：每个子 Run 只记自己这次尝试的用量
            rc.skill_rules = [r for r in parent.skill_rules if r.decision == Decision.DENY]
            rc.config = _no_verify(self.config)
            # 事件序号接在离线写入的 status 事件之后，否则第一批事件会和它撞号
            a = ActiveRun(run.id, child_s.id, rc, AgentLoop(rc), EventHub(self.store, run.id, self.store.max_event_seq(run.id)))
            rc.set_status = lambda to, reason, a=a: self._set_status(a, to, reason)
            self._active[run.id] = a
            self._transition(a, RunStatus.RUNNING, "子代理开始", expect={RunStatus.QUEUED},
                             worker_id=self.worker_id, heartbeat_at=now())
            hb = asyncio.create_task(self._heartbeat(a))
            try:
                async for ev in a.loop.run(attempt_prompt):
                    a.hub.publish(ev)
                    if ev.type not in EPHEMERAL_EVENTS:
                        emit({"subagent": {"run_id": run.id, "session_id": child_s.id, "description": description,
                                           "event": ev.to_dict()}})
                await self._finish(a)
            except asyncio.CancelledError:
                # 父 Run 被抢占式终止：子 Run 也必须落到明确的终态，不能永远停在 running
                with contextlib.suppress(Exception):
                    self._pair_dangling_offline(self.store.get_run(run.id), "已取消：父 Run 被终止")  # type: ignore[arg-type]
                    if self.store.get_run(run.id).status in (RunStatus.RUNNING, RunStatus.WAITING_HUMAN):  # type: ignore[union-attr]
                        self._transition(a, RunStatus.CANCELLING, "父 Run 被终止")
                    self._transition(a, RunStatus.CANCELLED, "父 Run 被终止")
                raise
            finally:
                hb.cancel()
                a.hub.close()
                self._active.pop(run.id, None)
            child_runs.append(run.id)
            if a.rc.tainted and not parent.tainted:
                # 子代理读过不可信内容：它的结论同样不可信（注入可以“借”回传契约进入父上下文）
                parent.tainted = True
                ps = self.store.get_session(parent.session_id)
                if ps is not None:
                    self.store.update_session(ps.id, meta={**ps.meta, "tainted": True})
            out = a.loop.outcome
            assert out is not None
            if out.status == "cancelled":
                # 父 Run 被取消：向上传播。只有这个子 Run 被单独取消：作为失败的回传交给父代理，由它决定下一步
                parent.cancel.raise_if_cancelled()
                contract = {"status": "failed", "summary": f"子代理被取消：{out.reason}", "findings": [],
                            "artifacts": [], "open_questions": []}
                break
            text = out.final_text or (a.loop._last.text if a.loop._last else "")
            contract, errors = check_contract(text, parent.workspace)
            if not errors and contract is not None:
                break
            if out.status not in ("completed",):
                contract = {"status": "failed", "summary": f"子代理以 {out.status} 结束：{out.reason}", "findings": [],
                            "artifacts": [], "open_questions": []}
                break
            attempt_prompt = ("你的回传不符合契约：\n" + "\n".join(f"- {e}" for e in errors)
                              + "\n请只输出一个符合契约的 JSON 代码块，不要附加其它文字。")
            contract = {"status": "failed", "summary": "子代理回传两次均不符合契约",
                        "findings": [{"claim": clip(text, 500), "evidence": [], "confidence": 0.2}],
                        "artifacts": [], "open_questions": errors}
        return {"contract": contract, "child_session_id": child_s.id, "child_run_ids": child_runs,
                "usage": budget.usage.to_dict()}


def _no_verify(cfg: HarnessConfig) -> HarnessConfig:
    """子代理不跑父任务的验收命令（验收针对的是整体任务）。"""
    from dataclasses import replace

    return replace(cfg, verify_command=None)


