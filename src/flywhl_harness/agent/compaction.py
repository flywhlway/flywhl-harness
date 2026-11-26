"""上下文压缩（compaction）：把较早的历史改写为结构化摘要。

压缩是上下文管理中 **最后一道、且有损** 的手段（前面还有：工具结果截断外置、旧结果清理、
todo/文件外置记忆、子代理隔离）。所以它必须按“恢复工作所需的最小集”来保留信息。

算法（借鉴 pi 的切点规则）
--------------------------
1. **触发**：估算水位 > min(窗口 × 阈值, 窗口 − 预留)；只在回合边界、所有 tool_call 都已配对时触发；
2. **切点**：从最新消息往回累加 token，直到达到 ``keep_recent_tokens``；然后把切点向后挪到合法边界——
   优先挪到一条用户消息上，其次是 assistant 消息；**绝不在 tool 结果处切**（否则结果会和它的调用分离）；
3. **摘要**：把切点之前的消息序列化为文本，交给模型按固定模板生成摘要；已有摘要时做 **增量更新**
   （避免“摘要的摘要”导致的信息衰减）；
4. **确定性补充**：原始任务原文、读过的文件（最近 50 个）、改过的文件（最近 200 个）、本会话写入的长期记忆由代码直接提取，
   不依赖模型记忆；
5. **落盘**：追加一个 compaction 条目（摘要 + first_kept_entry_id + 前后 token 数）；原始历史保留可回查。

模型调用失败时退化为确定性摘要——压缩失败不应该让整个 Run 失败。
"""

from __future__ import annotations

import json
import posixpath
from dataclasses import dataclass, field
from typing import Any

from .._utils import clip, estimate_tokens
from ..cancel import CancelToken
from ..config import ContextConfig
from ..llm.base import ModelRequest, Provider
from ..llm.mock import deterministic_summary
from ..prompts import COMPACTION_PROMPT, COMPACTION_SOURCES_HINT, COMPACTION_SYSTEM, COMPACTION_UPDATE_HINT
from ..runtime.session import ContextView, SessionLog, render_summary  # noqa: F401（render_summary 供外部复用）
from ..tools.extra import latest_todos
from ..types import Message, MsgKind, ServerBlock, Usage, user_message


def message_tokens(m: Message) -> int:
    n = estimate_tokens(m.text) + estimate_tokens(m.thinking) + 4
    for c in m.tool_calls:
        n += estimate_tokens(c.name) + estimate_tokens(json.dumps(c.arguments, ensure_ascii=False)) + 8
    for c in m.content:
        if isinstance(c, ServerBlock):   # 模型侧联网的搜索结果会原样回传，同样占上下文
            n += estimate_tokens(json.dumps(c.data, ensure_ascii=False)) + 8
    return n


def find_cut_index(messages: list[Message], keep_recent_tokens: int, start: int = 0) -> int | None:
    """返回保留段的起始下标 j（messages[:j] 被压缩）；无可压缩内容时返回 None。纯函数，便于测试。"""
    acc, i = 0, len(messages)
    while i > start:
        acc += message_tokens(messages[i - 1])
        if acc >= keep_recent_tokens:
            break
        i -= 1
    i = max(i - 1, start)
    if i <= start:
        return None

    def is_user_boundary(m: Message) -> bool:
        return m.role == "user" and m.kind not in (MsgKind.REMINDER, MsgKind.COMPACTION, MsgKind.MEMORY_CONTEXT,
                                                   MsgKind.SKILL, MsgKind.SKILLS_CONTEXT)

    # 优先：向后找用户消息边界；其次：向后找 assistant 边界；都不行就向前找
    for pred in (is_user_boundary, lambda m: m.role == "assistant"):
        for j in range(i, len(messages)):
            if pred(messages[j]):
                return j if j > start else None
    for j in range(i - 1, start, -1):
        if messages[j].role != "tool":
            return j
    return None


def serialize_transcript(messages: list[Message], tool_chars: int = 1500) -> str:
    """把消息序列化成给摘要模型看的纯文本（去掉 thinking，工具结果截断）。"""
    lines: list[str] = []
    for m in messages:
        if m.role == "user":
            tag = "[系统提醒]" if m.kind in (MsgKind.REMINDER, MsgKind.MEMORY_CONTEXT, MsgKind.SKILLS_CONTEXT) \
                else "[用户调用的技能]" if m.kind == MsgKind.SKILL else "[用户]"
            lines.append(f"{tag}: {clip(m.text, 4000)}")
        elif m.role == "assistant":
            if m.text:
                lines.append(f"[助手]: {clip(m.text, 3000)}")
            for c in m.tool_calls:
                lines.append(f"[工具调用] {c.name}({clip(json.dumps(c.arguments, ensure_ascii=False), 400)})")
        else:
            mark = "✗" if m.is_error else "✓"
            lines.append(f"[工具结果 {m.tool_name} {mark}]: {clip(m.text, tool_chars)}")
    return "\n".join(lines)


READ_LIST_MAX = 50        # 摘要里读过的文件列多少个：只留最近的，长会话里清单不能无限增长
MODIFIED_LIST_MAX = 200   # 改过的文件留得多一些：恢复工作、收尾验证都要知道改了哪些
MEMORY_OPS_MAX = 30


def extract_file_ops(messages: list[Message]) -> tuple[list[str], list[str]]:
    """读过、改过的文件，按最后一次用到的先后排列（最近的在最后）。路径先规范化（``./a``、``a//b`` 和 ``a`` 是同一个），
    否则同一个文件按写法算成好几个，截断时把真正最近的挤掉。"""
    read: dict[str, None] = {}
    modified: dict[str, None] = {}
    for m in messages:
        for c in m.tool_calls:
            p = c.arguments.get("path")
            target = read if c.name == "read" else modified if c.name in ("write", "edit") else None
            if not p or target is None:
                continue
            key = posixpath.normpath(str(p))
            target.pop(key, None)
            target[key] = None
    return list(read), list(modified)


def recent(older: list[str], newer: list[str], cap: int) -> tuple[list[str], int]:
    """合并两份按先后排列的清单（newer 更近），去重后只留最近的 cap 个。返回 (清单, 这次丢掉的个数)。"""
    merged: dict[str, None] = dict.fromkeys(older)
    for x in newer:
        merged.pop(x, None)
        merged[x] = None
    items = list(merged)
    return items[-cap:], max(0, len(items) - cap)


def extract_memory_ops(messages: list[Message]) -> list[str]:
    """这一段对话里成功写入长期记忆的操作（“保存 project/x”“删除 user/y”）。压缩之后模型照样知道哪些已经存过，
    不会重复存；本次运行开局的记忆快照里没有它们。"""
    results = {m.tool_call_id: m for m in messages if m.role == "tool" and m.tool_call_id}
    out: list[str] = []
    for m in messages:
        for c in m.tool_calls:
            if c.name != "memory" or c.arguments.get("action") not in ("save", "delete"):
                continue
            r = results.get(c.id)
            info = ((r.details or {}).get("memory") or {}) if r is not None and not r.is_error else {}
            if not info.get("ref") or (info.get("action") == "save" and not info.get("changed", True)):
                continue
            out.append(f"{'删除' if info.get('action') == 'delete' else '保存'} {info['ref']}")
    return out


SKILL_ONE_CAP = 15 * 1024    # 压缩后保留的单个技能正文上限（字节），再按窗口缩放
SKILL_ALL_CAP = 60 * 1024


def extract_skills(messages: list[Message], prev: list[dict[str, Any]] | None, window: int | None) -> list[dict[str, Any]]:
    """被压缩的这一段里加载过的技能（skill 的结果、用户 /名字 调用），每个技能取最近一次，原文取录制下来的结果，
    不现读磁盘：技能文件之后可能改过，模型当时照着做的是这一版。

    预算按窗口缩放：单个不超过 min(15KB, 窗口 2%)，合计不超过 min(60KB, 窗口 6%)（每 token 按 3 字节估），
    从最近调用的开始分。和上一次压缩保留下来的合并：同名的以新的为准。"""
    w = int(window or 0) or 200_000
    one, total = min(SKILL_ONE_CAP, int(w * 0.02 * 3)), min(SKILL_ALL_CAP, int(w * 0.06 * 3))
    found: dict[str, dict[str, Any]] = {e["name"]: e for e in (prev or []) if isinstance(e, dict) and e.get("name")}
    for m in messages:
        d = m.details or {}
        if m.role == "tool" and m.tool_name == "skill" and d.get("skill_block") and not m.is_error:
            name = d.get("skill", "")
        elif m.role == "user" and m.kind == MsgKind.SKILL:
            name = (m.meta or {}).get("skill", "")
        else:
            continue
        if name:
            found.pop(name, None)   # 重新插入：字典的顺序就是“最近调用”的顺序
            found[name] = {"name": name, "text": m.text}
    out: list[dict[str, Any]] = []
    left = total
    for e in reversed(list(found.values())):
        data = e["text"].encode("utf-8")
        cap = min(one, left)
        if cap < 512:
            break
        text = e["text"] if len(data) <= cap else data[:cap].decode("utf-8", errors="ignore") + \
            f"\n[……只保留了前 {cap} 字节，需要全文请重新用 skill 加载]"
        left -= min(len(data), cap)
        out.append({"name": e["name"], "text": text})
    return list(reversed(out))


@dataclass
class CompactionResult:
    entry_id: str
    summary: str
    tokens_before: int
    tokens_after: int
    summarized: int
    first_kept_entry_id: str
    used_fallback: bool = False
    details: dict[str, Any] = field(default_factory=dict)
    usage: Usage | None = None   # 摘要调用本身的用量：同样要计入预算与成本


def _is_summary(text: str) -> bool:
    """模板要求分小节输出。模型偶尔不做摘要、接着对话往下说（“我来读取 log2.txt”），这样的文本存下来，之前的事实就全丢了。"""
    return sum(line.lstrip().startswith("#") for line in text.splitlines()) >= 2


class Compactor:
    def __init__(self, provider: Provider, model: str, cfg: ContextConfig, max_summary_tokens: int = 2048):
        self.provider = provider
        self.model = model
        self.cfg = cfg
        self.max_summary_tokens = max_summary_tokens

    async def compact(
        self, log: SessionLog, view: ContextView, cancel: CancelToken, *, tokens_before: int,
        extra_instructions: str | None = None, run_id: str | None = None, force: bool = False,
        window: int | None = None, keep_sources: bool = False,
    ) -> CompactionResult | None:
        msgs = view.messages
        start = 1 if view.compaction else 0
        keep = self.cfg.keep_recent_tokens
        if window:  # 小窗口模型按比例少保留一些原文，否则压缩后立刻又会超阈值
            keep = min(keep, int(window * 0.3))
        if force:
            keep = min(keep, 2000)
        cut = find_cut_index(msgs, keep, start)
        if cut is None:
            return None
        to_sum = msgs[start:cut]
        if not to_sum:
            return None
        prev = view.compaction.payload if view.compaction else {}
        transcript = serialize_transcript(to_sum)
        previous = COMPACTION_UPDATE_HINT.format(summary=prev["summary"]) if prev.get("summary") else ""
        prompt = COMPACTION_PROMPT.format(previous=previous, conversation=transcript)
        if keep_sources:
            prompt += COMPACTION_SOURCES_HINT
        if extra_instructions:
            prompt += f"\n\n额外要求（来自 pre_compact hook）：\n{extra_instructions}"
        req = ModelRequest(model=self.model, system=COMPACTION_SYSTEM, messages=[user_message(prompt)],
                           tools=[], max_tokens=self.max_summary_tokens, purpose="compaction")
        used_fallback = False
        usage = None
        try:
            out = await self.provider.complete(req, cancel)
            usage = out.usage
            summary = out.text.strip()
            if not _is_summary(summary):
                raise ValueError(f"模型输出的不是摘要：{summary[:80]!r}")
        except Exception as e:  # 取消要向上传播；其它失败退化为确定性摘要
            from ..cancel import RunCancelled

            if isinstance(e, RunCancelled):
                raise
            summary, used_fallback = deterministic_summary(req), True
            if prev.get("summary"):   # 确定性摘要只抽取这一段对话，不带上上次的摘要，之前压缩保留下来的事实就丢了
                summary = f"{clip(prev['summary'], self.max_summary_tokens * 4)}\n\n# 这一段的进展（模型摘要不可用，由程序抽取）\n{summary}"

        read_now, modified_now = extract_file_ops(to_sum)
        read, read_cut = recent(list(prev.get("read_files", [])), read_now, READ_LIST_MAX)
        modified, modified_cut = recent(list(prev.get("modified_files", [])), modified_now, MODIFIED_LIST_MAX)
        memory_ops = [*prev.get("memory_ops", []), *extract_memory_ops(to_sum)][-MEMORY_OPS_MAX:]
        # 原始任务原文由代码确定性地保留：取被压缩部分中最近一次用户发起的任务；没有则沿用上次摘要的记录
        prompts = [m.text for m in to_sum if m.role == "user" and m.kind == MsgKind.PROMPT]
        goal = prompts[-1] if prompts else prev.get("goal", "")
        first_kept = view.entry_ids[cut]
        # 压缩后的水位（估算）：摘要 + 保留段；随条目一起落盘，便于事后审计“压缩省了多少”
        tokens_after_est = estimate_tokens(summary) + 200 + sum(message_tokens(m) for m in msgs[cut:])
        payload = {
            "summary": summary,
            "goal": clip(goal, 2000),
            "first_kept_entry_id": first_kept,
            "tokens_before": tokens_before,
            "tokens_after": tokens_after_est,
            "read_files": read,
            "modified_files": modified,
            "summarized_messages": len(to_sum),
            "fallback": used_fallback,
            # 当前计划同样确定性保留：摘要之后模型仍能看到完整的 todo
            "todos": latest_todos(log.messages()) or prev.get("todos"),
        }
        omitted_r = int(prev.get("read_files_omitted", 0)) + read_cut
        omitted_m = int(prev.get("modified_files_omitted", 0)) + modified_cut
        if omitted_r:
            payload["read_files_omitted"] = omitted_r
        if omitted_m:
            payload["modified_files_omitted"] = omitted_m
        if memory_ops:
            payload["memory_ops"] = memory_ops
        if skills := extract_skills(to_sum, prev.get("skills"), window):
            payload["skills"] = skills
        entry = log.append("compaction", payload, run_id=run_id)
        after = log.context()
        tokens_after = sum(message_tokens(m) for m in after.messages)
        return CompactionResult(entry.id, summary, tokens_before, tokens_after, len(to_sum), first_kept, used_fallback,
                                {"read_files": read, "modified_files": modified}, usage)

