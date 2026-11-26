"""Agent Loop：harness 的心脏。

一轮（turn）的阶段
------------------
::

    ┌─► 安全点（取消/暂停检查） ─► 注入插话（steer） ─► 预算检查（软阈值提醒 / 硬阈值收尾）
    │      ─► 上下文整形（水位估算 → 必要时压缩） ─► 注入 system-reminder（计划复述、循环警告…）
    │      ─► 模型调用（流式；重试/降级在接入层完成） ─► assistant 消息落盘（检查点锚点）
    │      ─► 有工具调用？ ──否──► 排队消息（follow-up）？ ─► 没有正文？（追问） ─► Stop 验收（hooks + 验证器）─► 结束
    │              │是
    │              ▼
    │         工具执行（权限 → hooks → 审批 → intent → 执行 → 结果按原序落盘）─► 循环守卫
    └──────────────┘

为什么用 async generator？
--------------------------
- **拉取式控制流**：消费方（CLI / Web / SDK / 父代理）按需拉取事件，天然背压；
- **流式透传**：模型的文本增量直接 ``yield`` 给 UI，不需要回调地狱；
- **可组合**：子代理的 Loop 也是一个 generator，父代理逐层透传它的事件；
- **可测试**：注入 ScriptedProvider，断言产出的事件序列即可。

不变量
------
1. 每条带工具调用的 assistant 消息，之后都有与之一一配对的 tool 结果（含合成的“已取消/未执行”结果）；
2. 每个阶段边界都已落盘：进程在任何时刻被 kill，都能从存储重建并继续（见 runtime/manager.py 的恢复）；
3. 结束状态如实区分：completed / incomplete / budget_exhausted / loop_detected / cancelled / failed ……
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import traceback
from dataclasses import dataclass
from typing import Any, AsyncIterator

from .._utils import clip, new_id, now
from ..cancel import RunCancelled, RunPaused
from ..events import E, Event
from ..llm.base import ErrorKind, ModelRequest, ProviderError, has_payload
from ..llm.native import NATIVE_SPECS
from ..llm.replay import context_fingerprint
from ..policy.hooks import HookEvent, HookInput
from ..policy.permissions import Mode
from ..prompts import WRAP_UP_PROMPT, reminder
from ..tools.confine import Confinement, SandboxUnavailable
from ..tools.extra import latest_todos, render_todos
from ..tools.shell import _clean_env
from ..types import Message, MsgKind, StopReason, TextBlock, tool_result_message, unpaired_tool_calls, user_message
from .executor import ToolExecutor
from .run_context import RunContext


OUTPUT_BOOST_CAP = 65_536   # 截断后自动提高输出上限的天花板：再长的单次输出，该拆成几步写
EMPTY_REPLY_NUDGES = 1      # 回合结束却没有正文时追问几次（每个 Run 合计）：追问过仍然没有，就不是“没注意”了


FLUSH_RATIO = 0.85   # 水位到压缩阈值的这个比例时提醒转存
FLUSH_MARK = "较早的对话会被压缩成摘要"
# 措辞要具体到“回答之前先存”和怎么判断：真实模型对只说“现在存下来”的提醒，会先把眼前的问题答完，回合结束就压缩了
FLUSH_NOTE = ("上下文已用到压缩水位的 {pct}%，这一轮结束后" + FLUSH_MARK + "，对话细节会丢。"
              "继续之前先回看这次会话里用户说过的话：凡是要长期遵守的偏好或纠正（“以后……”“一律……”“别再……”），"
              "或者以后用得上、又不能从代码直接看出来的项目事实，只要开头的 <memory-context> 里还没有，"
              "就先调用 memory 的 save 存下来（偏好的 evidence 逐字摘录用户原话），再接着做手头的事。"
              "确实没有就忽略这条提醒，也不要在回复里提到它。")


@dataclass
class Outcome:
    status: str
    reason: str = ""
    by: str | None = None
    error: str | None = None
    final_text: str = ""


class _ContextOverflow(Exception):
    pass


class AgentLoop:
    def __init__(self, rc: RunContext):
        self.rc = rc
        self.executor = ToolExecutor(rc)
        self.outcome: Outcome | None = None
        self.turn = 0
        self._last: Message | None = None
        self._overflow_retries = 0
        self._stop_note: str | None = None   # Stop hook 不阻止结束时给出的补充信息
        self._hook_warnings: list[str] = []
        self._once_notices: set[str] = set()   # provider 标了 once 的提示：一个 Run 只转发一次

    # ================================================================== 外层：保证一定以明确状态结束
    async def run(self, prompt: str | None = None) -> AsyncIterator[Event]:
        rc = self.rc
        yield self._ev(E.RUN_START, prompt=prompt, resume=rc.resume, model=rc.model, role=rc.role, depth=rc.depth)
        mi = rc.model_info
        if rc.role == "main" and rc.config.budget.max_cost_usd and not (mi.input_price or mi.output_price) \
                and not rc.provider.reports_cost:
            # 未登记价格的模型费用记为 0：费用预算形同虚设，必须明确告诉用户，而不是悄悄失效
            yield self._ev(E.NOTICE, level="warn", code="unpriced_model",
                           text=f"模型 {rc.model} 未登记价格，费用预算 max_cost_usd 不会生效；请改用 max_total_tokens 限额")
        web = getattr(rc.harness, "web", None)
        if rc.role == "main" and rc.budget.web is not None and rc.config.budget.max_cost_usd and web is not None \
                and (free := web.unpriced()):
            # 与未登记价格的模型同一口径：费用记 0 不是“免费”，是费用上限管不到它
            yield self._ev(E.NOTICE, level="warn", code="unpriced_web",
                           text=f"联网后端 {'、'.join(free)} 没有配置 price_per_call，搜索费用按 0 计，不受 max_cost_usd 约束")
        native = getattr(rc.harness, "native_search", None)
        if rc.role == "main" and native and not rc.resume:
            yield self._ev(E.NOTICE, level="warn", code="native_web_search",
                           text=f"模型侧联网已通过 extra_body 打开（{'、'.join(native)}）：搜索结果不经过 harness，不计数、不审计，"
                                "会话按读过不可信内容处理；降级到备用模型时 extra_body 不随行，联网会消失")
        try:
            async for ev in self._body(prompt):
                yield ev
        except RunCancelled as c:
            for ev in self._pair_dangling(f"已取消：{c.reason}"):
                yield ev
            self.outcome = Outcome("cancelled", c.reason, by=c.by)
        except RunPaused:
            self.outcome = Outcome("paused", "已在安全点暂停")
        except ProviderError as e:
            self.outcome = Outcome("failed", f"模型调用失败：{e}", error=str(e))
        except Exception as e:  # 防御性兜底：任何异常都以 failed 结束，并保留现场
            self.outcome = Outcome("failed", f"{type(e).__name__}: {e}", error=traceback.format_exc())
        if self.outcome is None:
            self.outcome = Outcome("failed", "Loop 未给出结束状态")
        if self._last is not None and not self.outcome.final_text:
            self.outcome.final_text = self._last.text
        yield self._ev(E.USAGE, **rc.budget.snapshot())
        yield self._ev(E.RUN_END, status=self.outcome.status, reason=self.outcome.reason, by=self.outcome.by,
                       final_text=clip(self.outcome.final_text, 4000), usage=rc.run_usage.to_dict(), turns=self.turn)

    # ================================================================== 主体
    async def _body(self, prompt: str | None) -> AsyncIterator[Event]:
        rc = self.rc
        if prompt is not None:
            async for ev in self._accept_prompt(prompt):
                yield ev
            if self.outcome is not None:
                return
            if rc.skill_invocation:   # 用户 /名字 调用：技能正文紧跟在 prompt 后面（见 skills/tool.py 的 expand）
                yield self._append(user_message(rc.skill_invocation, kind=MsgKind.SKILL, skill=rc.skill_name,
                                                rules=[str(r) for r in rc.skill_rules], plugin=rc.skill_plugin or None))
                if rc.skill_rules:   # 与模型加载时一样告诉人：这次运行里哪些调用不再逐次审批
                    yield self._ev(E.NOTICE, level="info", code="skill_rules",
                                   text=f"技能 {rc.skill_name} 装上了规则（到下一条用户消息为止）："
                                        f"{'、'.join(str(r) for r in rc.skill_rules)}")
        # 修复/恢复：上一次中断遗留的、尚未得到结果的工具调用（崩溃恢复的关键一步）。
        # 必须先于恢复说明处理：tool 结果要紧跟在它的 assistant 调用之后，中间插入任何 user 消息
        # 都会让 OpenAI 兼容协议拒绝请求，也会让 prepare_history 把真实结果当作孤立结果丢弃。
        pending = unpaired_tool_calls(rc.log.context().messages)
        if pending:
            yield self._ev(E.NOTICE, level="info", code="recover",
                           text=f"发现 {len(pending)} 个未完成的工具调用，开始对账/补执行")
            async for ev in self.executor.run_batch(pending, recovering=True):
                yield ev
        if rc.resume and rc.resume_note:
            yield self._append(user_message(reminder(rc.resume_note), kind=MsgKind.RESUME_NOTE))

        while True:
            self._safe_point()
            for text in rc.inbox.drain_steer():
                rc.skill_rules.clear()   # 技能的预授权与收紧到下一条用户消息为止（与 Claude Code 一致）
                rc.skill_rule_plugins.clear()
                yield self._append(user_message(text, kind=MsgKind.STEER))

            verdict = rc.budget.check()
            if verdict.state == "hard":
                async for ev in self._wrap_up("；".join(verdict.reasons)):
                    yield ev
                self.outcome = Outcome(verdict.status or "budget_exhausted", "达到限额：" + "；".join(verdict.reasons))
                return
            if verdict.state == "soft":
                rc.remind("预算即将用尽（" + "；".join(verdict.reasons) + "）。请优先完成最关键的部分，并为未完成的工作留下清晰的进度说明。")
            if rc.stop_requested:
                self.outcome = Outcome("cancelled", rc.stop_requested, by="hook")
                return

            async for ev in self._maybe_compact():
                yield ev
            async for ev in self._inject_reminders():
                yield ev

            rc.budget.next_turn()
            self.turn += 1
            yield self._ev(E.TURN_START, turn=self.turn)
            try:
                async for ev in self._call_model():
                    yield ev
            except _ContextOverflow:
                # 上下文超长：不能原样重试——先强制压缩，再重试这一轮（每轮最多一次）
                yield self._ev(E.TURN_END, turn=self.turn, aborted="context_overflow")
                self._overflow_retries += 1
                if self._overflow_retries > 1:
                    raise ProviderError(ErrorKind.CONTEXT_OVERFLOW, "压缩后上下文仍然超长")
                async for ev in self._maybe_compact(force=True):
                    yield ev
                continue
            self._overflow_retries = 0
            msg = self._last
            assert msg is not None
            rc.budget.charge_model(msg.usage)
            for ev in self._settle_native(msg):
                yield ev
            yield self._ev(E.USAGE, **rc.budget.snapshot())

            if msg.stop_reason == StopReason.REFUSAL:
                yield self._ev(E.TURN_END, turn=self.turn)
                self.outcome = Outcome("failed", "模型基于安全策略拒绝了该请求（refusal）")
                return
            calls = msg.tool_calls
            if msg.stop_reason == StopReason.MAX_TOKENS and (raised := self._raise_output_limit()):
                yield self._ev(E.NOTICE, level="info", code="max_tokens_raised",
                               text=f"输出在 {raised[0]} token 处被截断，本次运行之后的模型调用输出上限提高到 {raised[1]} token")
            if calls and msg.stop_reason == StopReason.MAX_TOKENS:
                # 输出被截断时，工具参数可能不完整：整批判失败、不执行，让模型分步重来
                for c in calls:
                    yield self._persist_tool_error(c, "输出被 max_tokens 截断，该调用的参数可能不完整，未执行。请减少单次输出（例如分多次写入文件）后重新调用。", "truncated")
                yield self._ev(E.TURN_END, turn=self.turn)
                continue
            if not calls and msg.stop_reason == StopReason.MAX_TOKENS:
                # 被长度上限截断：不能当作“完成”（有上限，防止无限续写）。
                # 只有思考、没有正文时没有“中断处”可接：这条消息不会回传（见 llm/base.py has_payload），要换一句提示
                n = rc.state.get("continuations", 0)
                if n < 3:
                    rc.state["continuations"] = n + 1
                    text = ("你的上一条回复达到输出长度上限被截断。请直接从中断处继续，不要重复已经输出的内容。" if msg.text else
                            "你上一轮的思考用完了单次输出的长度上限，没有输出正文，也没有调用工具，这段思考不会保留。"
                            "请少做推演、直接行动：内容很长时分几步完成，比如大文件先写骨架，再分几次 edit 补全。")
                    yield self._append(user_message(reminder(text), kind=MsgKind.REMINDER))
                    yield self._ev(E.TURN_END, turn=self.turn)
                    continue
                yield self._ev(E.NOTICE, level="warn", code="truncated", text="回复多次被长度上限截断，可能不完整")
                if not msg.text:   # 最后一次仍是只有思考：没有任何产出，不能按“自然完成”收尾
                    self.outcome = Outcome("incomplete", "多次在思考阶段就被输出长度上限截断，没有产出正文")
                    yield self._ev(E.TURN_END, turn=self.turn)
                    return
            if not calls:
                if rc.inbox.pending()["steer"] or rc.inbox.pending()["follow_up"]:
                    for ev in self._drain_inbox():
                        yield ev
                    yield self._ev(E.TURN_END, turn=self.turn)
                    continue
                if not has_payload(msg):
                    # 回合正常结束，却只有思考（或什么都没有）：用户拿不到结果，也不知道卡在哪，不能按“自然完成”收尾。
                    # 先追问；放在验收之前：Stop hook 拿到的 last_message 是空的，验收命令也不该为一条空回复跑一遍。
                    # 这条消息同样不会回传（见 llm/base.py has_payload），提示里要说明那段思考不会保留
                    n = rc.state.get("empty_replies", 0)
                    if n < EMPTY_REPLY_NUDGES:
                        rc.state["empty_replies"] = n + 1
                        text = ("你上一轮只有思考就结束了回合，没有输出正文，也没有调用工具，这段思考不会保留，用户什么也没看到。"
                                if msg.thinking else "你上一轮的回复是空的：没有正文，也没有调用工具，用户什么也没看到。")
                        text += "请用正文说明结果：做完了就给出结论；没做完或做不下去，说清卡在哪一步、原因是什么。还要动手的话直接调用工具。"
                        yield self._append(user_message(reminder(text), kind=MsgKind.REMINDER))
                        yield self._ev(E.TURN_END, turn=self.turn)
                        continue
                    yield self._ev(E.NOTICE, level="warn", code="empty_reply",
                                   text="模型结束回合时没有输出正文，追问后仍然没有，按未完成收尾")
                    self.outcome = Outcome("incomplete", "模型结束回合时没有输出正文，追问后仍然没有")
                    yield self._ev(E.TURN_END, turn=self.turn)
                    return
                gaps = await self._stop_gaps(msg)
                for ev in self._hook_notices():
                    yield ev
                if gaps:
                    if rc.config.verify_command and not rc.workspace_trusted and not rc.tainted:
                        rc.tainted = True     # 验收反馈里是仓库代码的输出，和读文件一样
                        self._save_session_meta(tainted=True)
                    if rc.stop_blocks < rc.config.max_stop_blocks:
                        rc.stop_blocks += 1
                        yield self._ev(E.NOTICE, level="warn", code="stop_blocked",
                                       text=f"验收未通过，第 {rc.stop_blocks} 次阻止结束", gaps=gaps)
                        yield self._append(user_message(reminder(
                            "你准备结束，但验收尚未通过：\n" + "\n".join(f"- {g}" for g in gaps)
                            + "\n请继续完成；如果确实无法完成，请如实说明原因。"), kind=MsgKind.STOP_FEEDBACK))
                        yield self._ev(E.TURN_END, turn=self.turn)
                        continue
                    self.outcome = Outcome("incomplete", "多次验收未通过：" + "；".join(gaps))
                    yield self._ev(E.TURN_END, turn=self.turn)
                    return
                if rc.inbox.pending()["steer"] or rc.inbox.pending()["follow_up"]:
                    # 验收（可能要跑测试）期间又有新输入到达：继续处理，而不是丢掉
                    for ev in self._drain_inbox():
                        yield ev
                    yield self._ev(E.TURN_END, turn=self.turn)
                    continue
                if self._stop_note:
                    yield self._append(user_message(reminder(self._stop_note), kind=MsgKind.REMINDER))
                    self._stop_note = None
                self.outcome = Outcome("completed", "自然完成", final_text=msg.text)
                yield self._ev(E.TURN_END, turn=self.turn)
                return

            async for ev in self.executor.run_batch(calls):
                yield ev
            rc.budget.charge_tool(len(calls))
            # 工具次数在这里才记账：不补发快照，界面要等下一次模型调用结束才更新，长回合里会一直显示旧值
            yield self._ev(E.USAGE, **rc.budget.snapshot())
            stop_msg = None
            for c in calls:
                res = self.executor.last_results.get(c.id)
                if res is None:
                    continue
                v = rc.loop_guard.observe(c.name, c.arguments, res.text, res.is_error)
                if v.action == "stop":
                    stop_msg = v.message
                elif v.action == "warn":
                    rc.remind(v.message)
                    yield self._ev(E.NOTICE, level="warn", code="loop_guard", text=v.message)
            yield self._ev(E.TURN_END, turn=self.turn)
            if stop_msg:
                self.outcome = Outcome("loop_detected", stop_msg)
                return

    # ================================================================== 阶段实现
    async def _accept_prompt(self, prompt: str) -> AsyncIterator[Event]:
        rc = self.rc
        extra = blocked = None
        if rc.hooks.has(HookEvent.USER_PROMPT_SUBMIT):
            out = await self._hook(HookEvent.USER_PROMPT_SUBMIT, HookInput(
                event=HookEvent.USER_PROMPT_SUBMIT, run_id=rc.run_id, session_id=rc.session_id,
                cwd=str(rc.workspace.root), prompt=prompt, context=rc))
            for ev in self._hook_notices():
                yield ev
            if out.decision in ("block", "deny"):
                blocked = out.reason
            else:
                extra = out.additional_context
        # 会话开始之后别处新增、修改的技能与记忆：追加进历史、不动前缀（见 skills/context.py、memory/context.py）。
        # - 排在这条输入前面：人的输入是模型最后看到的那条，否则模型容易只回应提醒；
        # - 等 hook 放行之后再写：恢复时按“这次运行有没有落盘的条目”判断开始没有，hook 跑着时崩溃不能把输入弄丢；
        # - 输入被拦下也照样写：准备运行时已经记成“提醒过”，这次不写，以后就不会再提醒
        if rc.skills_update:
            yield self._append(user_message(rc.skills_update, kind=MsgKind.SKILLS_CONTEXT, digest=rc.skills_update_digest))
        if rc.memory_update:
            yield self._append(user_message(rc.memory_update, kind=MsgKind.MEMORY_CONTEXT, digest=rc.memory_update_digest))
        if blocked is not None:
            self.outcome = Outcome("failed", f"输入被 hook 拦截：{blocked}", by="hook")
            return
        yield self._append(user_message(prompt, kind=MsgKind.PROMPT))
        if extra:
            rc.remind(extra)

    def _safe_point(self) -> None:
        self.rc.cancel.raise_if_cancelled()
        if self.rc.pause_requested:
            raise RunPaused()

    def _memory_flush_nudge(self, view: Any, stats: Any) -> bool:
        """快到压缩水位时提醒一次：用户说过的长期偏好、发现的项目事实，现在存进长期记忆。返回这次是否发了提醒。

        压缩之后较早的对话只剩摘要，这是短期记忆转存到长期记忆的最后时机（Claude API 的 context editing 在清理前
        也这样提醒）。两次压缩之间只提醒一次：提醒是落盘的消息，看上一次压缩之后的历史里有没有，跨运行也不会重复。
        存不了的时候不提醒，白白占一轮：子代理（没有 memory 工具）、plan 模式（写入一律拒绝）、关了 auto_save、
        会话有污点而且没人值守（写入要人当场确认，无人值守时直接拒绝）。"""
        rc = self.rc
        m = rc.config.memory
        if rc.role != "main" or "memory" not in rc.tools or not (m.enabled and m.auto_save):
            return False
        if rc.permissions.mode.value == "plan" or (rc.tainted and getattr(rc.approvals, "on_ask", "wait") != "wait"):
            return False
        if not rc.context.cfg.auto_compact or stats.tokens < int(stats.compact_at * FLUSH_RATIO):
            return False
        for e in reversed(rc.log.path()):   # 按会话路径上的先后找，不比时间戳：回放会重写条目，时间戳不再有先后
            if e.kind == "compaction":
                break
            if e.kind == "message" and (e.payload.get("meta") or {}).get("kind") == MsgKind.REMINDER \
                    and any(FLUSH_MARK in str(b.get("text", "")) for b in e.payload.get("content") or []):
                return False
        rc.remind(FLUSH_NOTE.format(pct=min(99, int(stats.tokens * 100 / max(stats.compact_at, 1)))))
        return True

    async def _maybe_compact(self, force: bool = False) -> AsyncIterator[Event]:
        rc = self.rc
        view = rc.log.context()
        stats = rc.context.estimate(view.messages, self._prefix(), rc.tools.specs())
        nudged = self._memory_flush_nudge(view, stats)
        if not force and not rc.context.should_compact(stats):
            return
        if nudged and not force and stats.tokens < min(stats.window * 0.95, stats.window - rc.context.cfg.reserve_tokens):
            # 一轮并行读就能从八成多跳过压缩线：提醒和压缩撞在同一轮，提醒就白发了。先让模型存一轮，下一轮再压缩
            return
        skipped_at = rc.state.get("compact_skipped_at")
        if not force and skipped_at is not None and stats.tokens < skipped_at * 1.15:
            return  # 上次已确认“没有可压缩的历史”，水位没有明显增长前不再空转
        extra = None
        if rc.hooks.has(HookEvent.PRE_COMPACT):
            out = await self._hook(HookEvent.PRE_COMPACT, HookInput(
                event=HookEvent.PRE_COMPACT, run_id=rc.run_id, session_id=rc.session_id, context=rc))
            extra = out.additional_context
            for ev in self._hook_notices():
                yield ev
        yield self._ev(E.COMPACTION_START, tokens=stats.tokens, window=stats.window, threshold=stats.compact_at, forced=force)
        res = await rc.compactor.compact(rc.log, view, rc.cancel, tokens_before=stats.tokens,
                                         extra_instructions=extra, run_id=rc.run_id, force=force, window=stats.window,
                                         keep_sources=rc.budget.web is not None)
        if res is None:
            rc.state["compact_skipped_at"] = stats.tokens
            yield self._ev(E.COMPACTION_END, skipped=True, reason="没有可压缩的历史（最近的消息本身就很大，压缩无法再降低水位）")
            return
        rc.state.pop("compact_skipped_at", None)
        rc.budget.charge_model(res.usage)  # 摘要调用本身也消耗 token，计入预算
        rc.clear_watermark = 0  # 消息下标在压缩后整体变化，清理水位线随之归零
        self._save_session_meta(clear_watermark=0)
        yield self._ev(E.COMPACTION_END, entry_id=res.entry_id, tokens_before=res.tokens_before,
                       tokens_after=res.tokens_after, summarized=res.summarized, fallback=res.used_fallback,
                       summary=clip(res.summary, 3000), **res.details)

    async def _inject_reminders(self) -> AsyncIterator[Event]:
        rc = self.rc
        # 计划从当前分支的完整历史重建：即使最后一次 todo_write 已被压缩进摘要，计划也不会“消失”
        todo = rc.context.todo_reminder(rc.log.messages())
        if todo:
            rc.remind(todo)
        if rc.pending_reminders:
            text = "\n\n".join(rc.pending_reminders)
            rc.pending_reminders.clear()
            # 提醒作为一条用户消息 **追加并落盘**：历史保持只追加，回放时模型看到的与当时完全一致
            yield self._append(user_message(reminder(text), kind=MsgKind.REMINDER))

    def _prefix(self) -> str:
        """每次请求都带上的固定内容，估算上下文水位时算在一起。"""
        rc = self.rc
        return "\n\n".join(p for p in (rc.system_prompt, rc.project_context, rc.skills_context, rc.memory_context) if p)

    def _prefix_messages(self) -> list[Message]:
        """不进历史、每次请求都排在最前面的消息：项目指令、技能清单、长期记忆快照。压缩碰不到它们，前缀缓存也不受影响。"""
        rc = self.rc
        out = []
        if rc.project_context:
            out.append(user_message(rc.project_context, kind=MsgKind.PROJECT_CONTEXT))
        if rc.skills_context:
            out.append(user_message(rc.skills_context, kind=MsgKind.SKILLS_CONTEXT, digest=rc.skills_digest))
        if rc.memory_context:
            out.append(user_message(rc.memory_context, kind=MsgKind.MEMORY_CONTEXT, digest=rc.memory_digest))
        return out

    async def _call_model(self, *, purpose: str = "turn", tool_choice: str = "auto") -> AsyncIterator[Event]:
        rc = self.rc
        view = rc.log.context()
        specs = rc.tools.specs()
        stats = rc.context.estimate(view.messages, self._prefix(), specs)
        messages, wm = rc.context.apply_clearing(view.messages, stats, rc.clear_watermark)
        if wm != rc.clear_watermark:
            rc.clear_watermark = wm
            self._save_session_meta(clear_watermark=wm)
            yield self._ev(E.NOTICE, level="info", code="clear_tool_results", text=f"已清理第 {wm} 条之前的大工具结果")
        messages = [*self._prefix_messages(), *messages]
        native, native_opts = self._native_request(purpose)
        meta: dict[str, Any] = {"role": rc.role, "run_id": rc.run_id, "session_id": rc.session_id}
        max_tokens = int(rc.state.get("max_tokens") or rc.config.max_tokens)
        if max_tokens != rc.config.max_tokens:
            meta["max_tokens_base"] = rc.config.max_tokens   # 降级到备用模型时按它的输出上限收回提高的部分
        req = ModelRequest(
            model=rc.model, system=rc.system_prompt, messages=messages, tools=specs,
            max_tokens=max_tokens, temperature=rc.config.temperature, tool_choice=tool_choice,
            purpose=purpose, metadata=meta, native_search=native, native_opts=native_opts,
        )
        mid = new_id("m_")
        # 上下文指纹：回放时比对“模型看到的东西”是否与录制时一致，用来定位分叉点
        yield self._ev(E.MESSAGE_START, message_id=mid, role="assistant", context=stats.to_dict(),
                       fingerprint=context_fingerprint(req), purpose=purpose)
        text_acc: list[str] = []
        final: Message | None = None
        try:
            async for sev in rc.cancel.iterate(rc.provider.stream(req, rc.cancel)):
                t = sev.type
                if t == "text_delta":
                    text_acc.append(sev.delta)
                    yield self._ev(E.MESSAGE_UPDATE, message_id=mid, kind="text", delta=sev.delta, index=sev.index)
                elif t == "thinking_delta":
                    yield self._ev(E.MESSAGE_UPDATE, message_id=mid, kind="thinking", delta=sev.delta, index=sev.index)
                elif t == "toolcall_start":
                    yield self._ev(E.MESSAGE_UPDATE, message_id=mid, kind="toolcall_start", index=sev.index, **sev.info)
                elif t == "toolcall_delta":
                    yield self._ev(E.MESSAGE_UPDATE, message_id=mid, kind="toolcall", delta=sev.delta, index=sev.index)
                elif t == "retry":
                    if sev.info.get("discard_partial"):
                        text_acc.clear()
                    yield self._ev(E.MODEL_RETRY, message_id=mid, **sev.info)
                elif t == "notice":
                    info = dict(sev.info)
                    if info.pop("once", False):
                        if info.get("code") in self._once_notices:
                            continue
                        self._once_notices.add(info.get("code"))
                    yield self._ev(E.NOTICE, **{"level": "info", **info})
                    if native and sev.info.get("code") == "fallback" and not sev.info.get("native_kept"):
                        yield self._ev(E.NOTICE, level="warn", code="native_web_lost",
                                       text="已降级到备用模型：模型侧联网只对声明过的模型生效，这次回答没有联网")
                elif t == "done":
                    final = sev.message
        except RunCancelled:
            # 流式中途被取消：保留已生成的文本（标记 aborted），丢弃半截工具调用
            if text_acc:
                partial = Message(role="assistant", content=[TextBlock("".join(text_acc))], id=mid,
                                  stop_reason=StopReason.ABORTED, model=rc.model, provider=rc.provider.name)
                yield self._append(partial)
            raise
        except ProviderError as e:
            if e.kind == ErrorKind.CONTEXT_OVERFLOW:
                raise _ContextOverflow() from e
            err = Message(role="assistant", content=[], id=mid, stop_reason=StopReason.ERROR, error=str(e),
                          model=rc.model, provider=rc.provider.name)
            yield self._append(err)
            raise
        if final is None:
            raise ProviderError(ErrorKind.UNKNOWN, "provider 没有返回最终消息")
        final.id, final.ts = mid, now()
        self._last = final
        yield self._append(final)

    async def _wrap_up(self, reason: str) -> AsyncIterator[Event]:
        """预算耗尽：不直接截断，而是让模型做一次 **无工具** 的总结性收尾，留下可交接的产物。"""
        rc = self.rc
        if not rc.config.budget.wrap_up_on_exhaust:
            return
        yield self._ev(E.NOTICE, level="warn", code="budget_exhausted", text=f"达到限额（{reason}），进入收尾")
        yield self._append(user_message(WRAP_UP_PROMPT.format(reason=reason), kind=MsgKind.WRAP_UP))
        self.turn += 1
        yield self._ev(E.TURN_START, turn=self.turn, wrap_up=True)
        try:
            async for ev in self._call_model(purpose="wrap_up", tool_choice="none"):
                yield ev
        except (ProviderError, _ContextOverflow):
            yield self._ev(E.TURN_END, turn=self.turn, aborted="wrap_up_failed")
            return
        if self._last is not None:
            rc.budget.charge_model(self._last.usage)
            for c in self._last.tool_calls:  # 模型无视了 tool_choice=none：不执行，只补结果保证配对
                yield self._persist_tool_error(c, "未执行：已达到限额，收尾阶段不允许调用工具。", "skipped")
        yield self._ev(E.TURN_END, turn=self.turn)

    async def _stop_gaps(self, msg: Message) -> list[str]:
        """Stop 验收：完成是产物的属性，不是对话的属性。返回未满足的验收项。"""
        rc = self.rc
        gaps: list[str] = []
        # 规划模式的产物就是计划本身：计划项尚未执行、验收命令跑不过都是预期状态。此时再拿它们阻止结束，
        # 只会逼模型反复尝试被禁止的写操作（真实模型上实测：3 次阻止、触发循环守卫、以 incomplete 结束）
        planning = rc.permissions.mode == Mode.PLAN
        if rc.config.verify_todos and not planning:
            # 只验收本次 Run 写下的计划：同一会话里上一个任务遗留的计划不应阻止新任务结束
            mine = [Message.from_dict(e.payload) for e in rc.log.path() if e.kind == "message" and e.run_id == rc.run_id]
            todos = latest_todos(mine)
            if todos and any(t.get("status") in ("pending", "in_progress") for t in todos):
                gaps.append("计划中仍有未完成项：\n" + render_todos([t for t in todos if t.get("status") in ("pending", "in_progress")]))
        if rc.config.verify_command and rc.role == "main" and not planning:
            ok, out = await _run_verify(rc.config.verify_command, str(rc.workspace.root), _verify_box(rc),
                                        rc.config.permissions.strip_secret_env)
            if not ok:
                gaps.append(f"验收命令 `{rc.config.verify_command}` 未通过：\n{out}")
        event = HookEvent.STOP if rc.role == "main" else HookEvent.SUBAGENT_STOP
        if rc.hooks.has(event):
            out = await self._hook(event, HookInput(event=event, run_id=rc.run_id, session_id=rc.session_id,
                                                      cwd=str(rc.workspace.root), stop_blocks=rc.stop_blocks,
                                                      last_message=msg.text, context=rc))
            if out.decision == "block":
                gaps.append(out.reason or "Stop hook 阻止结束")
                if out.additional_context:
                    gaps.append(out.additional_context)
            elif out.additional_context:
                self._stop_note = out.additional_context  # 不阻止结束：作为提醒落盘，留给本会话的下一次 Run
            if out.stop_run:
                rc.stop_requested = out.reason
        return gaps

    # ================================================================== 小工具
    async def _hook(self, event: str, inp: HookInput):
        """运行 hook 并收集警告（fail-open 的失败、无法识别的决策）：警告必须让人看得到，不能只留在返回值里。"""
        out = await self.rc.hooks.run(event, inp)
        self._hook_warnings.extend(out.warnings)
        return out

    def _hook_notices(self) -> list[Event]:
        evs = [self._ev(E.NOTICE, level="warn", code="hook_warning", text=w) for w in self._hook_warnings]
        self._hook_warnings.clear()
        return evs

    def _drain_inbox(self) -> list[Event]:
        """模型准备结束时取出排队的输入：插话（steer）在前，追加任务（follow_up）在后。"""
        evs = [self._append(user_message(t, kind=MsgKind.STEER)) for t in self.rc.inbox.drain_steer()]
        evs += [self._append(user_message(t, kind=MsgKind.FOLLOW_UP)) for t in self.rc.inbox.drain_follow_up()]
        if evs:
            self.rc.skill_rules.clear()   # 技能的预授权与收紧到下一条用户消息为止
            self.rc.skill_rule_plugins.clear()
        return evs

    def _ev(self, type_: str, **data: Any) -> Event:
        return Event(type_, data, run_id=self.rc.run_id)

    def _append(self, msg: Message) -> Event:
        """消息落盘（检查点）后再发 message_end：事件永远不会领先于持久化状态。"""
        self.rc.log.append_message(msg, self.rc.run_id)
        return self._ev(E.MESSAGE_END, message=msg.to_dict())

    def _persist_tool_error(self, call, text: str, status: str) -> Event:
        m = tool_result_message(call, text, is_error=True, details={"status": status})
        self.rc.log.append_message(m, self.rc.run_id)
        return self._ev(E.TOOL_END, call_id=call.id, name=call.name, status=status, is_error=True, content=text,
                        details={"status": status}, message=m.to_dict())

    def _pair_dangling(self, text: str):
        """为未配对的工具调用补合成结果：会话可以继续，下一次请求不会因配对缺失而被 API 拒绝。"""
        for c in unpaired_tool_calls(self.rc.log.context().messages):
            self.rc.store.step_finished(self.rc.run_id, c.id, "cancelled", {"content": text})
            yield self._persist_tool_error(c, text, "cancelled")

    def _raise_output_limit(self) -> tuple[int, int] | None:
        """输出被截断后，本次运行之后的模型调用把 ``max_tokens`` 提高到 4 倍，不超过模型登记的最大输出和 ``OUTPUT_BOOST_CAP``。

        思考模型的思考也算在 ``max_tokens`` 里：默认 8192 时，模型想一想怎么写一份长报告就把预算用完了，
        原样重来只会在同一个地方再被截断。只按登记过最大输出的模型提高：没登记的按默认 8192 算，
        不往上加，免得超出服务端上限变成 400。返回 (原上限, 新上限)，没提高返回 None。"""
        rc = self.rc
        cur = int(rc.state.get("max_tokens") or rc.config.max_tokens)
        new = min(cur * 4, rc.model_info.max_output, OUTPUT_BOOST_CAP)
        if new <= cur:
            return None
        rc.state["max_tokens"] = new
        return cur, new

    def _native_request(self, purpose: str) -> tuple[str | None, dict[str, Any]]:
        """模型侧联网：会话在建立时选了它、当前能力没收紧到 off、本次 Run 的搜索次数没用完，才在请求里带上。
        每次都从存储读能力位：父会话或设置页刚收紧的，下一次请求就生效。"""
        rc = self.rc
        if purpose != "turn" or rc.budget.web is None:
            return None, {}
        from ..runtime.capabilities import current_web, session_native   # 延迟导入：runtime 依赖 agent

        s = rc.store.get_session(rc.session_id)
        spec = session_native((s.meta.get("capabilities") if s else None))
        if spec is None or current_web(rc.store, rc.session_id) == "off":
            return None, {}
        left = rc.budget.web["searches"] - rc.budget.root().web_searches   # 上限按整次运行算，子代理也看顶层计数
        if left <= 0:
            return None, {}
        return spec.name, {"max_uses": left, "deny_domains": list(rc.config.web.deny_domains)}

    def _settle_native(self, msg: Message):
        """模型侧联网的记账：按响应里整理好的 ``meta["native_web"]`` 计次数、按声明单价计费；第一次有搜索结果时置污点。
        回放时消息来自录制，按同样的数据记账，预算走向与录制时一致。"""
        rc = self.rc
        nw = msg.meta.get("native_web")
        if not isinstance(nw, dict):
            return
        spec = NATIVE_SPECS.get(nw.get("spec") or "")
        n = int(nw.get("searches") or 0)
        for _ in range(n):
            rc.budget.charge_web("search", cost_usd=spec.price_per_call if spec else 0.0)
        if (n or nw.get("sources")) and not rc.tainted:
            rc.tainted = True
            self._save_session_meta(tainted=True)
            yield self._ev(E.NOTICE, level="info", code="tainted",
                           text="模型侧联网的搜索结果已进入上下文：之后的副作用操作将需要人工确认")

    def _save_session_meta(self, **kv: Any) -> None:
        s = self.rc.store.get_session(self.rc.session_id)
        if s is not None:
            self.rc.store.update_session(self.rc.session_id, meta={**s.meta, **kv})


def _verify_box(rc: RunContext) -> Confinement:
    """用 harness 那一份：现建的话，每一轮都多留下一个私有 /tmp，也不知道数据目录在哪。"""
    return getattr(rc.harness, "confinement", None) or Confinement.from_config(rc.config.permissions)


async def _run_verify(command: str, cwd: str, box: Confinement, strip_secret_env: bool = True,
                      timeout: float = 300.0) -> tuple[bool, str]:
    """验收命令和 bash 一样进沙箱、剥离密钥：它跑的 pytest、npm test 执行的是 Agent 刚改过的代码，
    放在沙箱外，写一个 conftest.py 就出去了。"""
    try:
        async with box.enter(["/bin/sh", "-c", command], cwd, _clean_env(strip_secret_env)) as run:
            proc = await asyncio.create_subprocess_exec(*run.argv, cwd=cwd, env=run.env, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.STDOUT, start_new_session=True)
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), timeout)
            except (asyncio.TimeoutError, asyncio.CancelledError) as e:   # 它在自己的进程组里，不杀就留在后台继续跑
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()
                if isinstance(e, asyncio.CancelledError):
                    raise
                return False, f"验收命令超时（{timeout:.0f}s）"
    except SandboxUnavailable as e:
        return False, f"沙箱不可用，验收命令未执行：{e}"
    text = out.decode("utf-8", "replace")
    return proc.returncode == 0, "\n".join(text.splitlines()[-30:])
