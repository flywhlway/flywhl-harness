"""权限：模式 + 规则 + 命令分析 + 污点感知。

判定顺序（与 Claude Code 一致）
------------------------------
1. **规则**按 deny → ask → allow 的顺序评估，先命中者生效；任何层级的 deny 都不能被别的层级的 allow 推翻；
2. 没有规则命中时，按 **模式** 的默认姿态决定；
3. 再叠加两条“只升不降”的修正：
   - bash 命令被分析为 dangerous → 至少 ask（bypass 模式除外）；
   - 会话读取过不可信内容（污点）→ 非只读操作的 allow 升级为 ask（对抗提示注入）。

例外：命令分析判定为 **灾难性**（删根目录/家目录、格式化磁盘、写块设备、fork 炸弹）或 **碰到凭证位置** 时，
在一切规则与模式之前直接 deny——bypass 模式、会话授权、allow 规则都不能放行。

无人值守（``on_ask="deny"``）时，判定为 ask 的调用默认拒绝；``auto_approve`` 规则命中的改为自动批准，
见 ``PermissionPolicy.auto_approval``。

人工门：工具的 ``human_gate()`` 有说明时（bash 的 ``outside_sandbox``；write、edit 写沙箱里只读的位置），调用不论走到哪一步，只要没被拒绝，最后都变成
ask，bypass 模式也一样，并标上 ``human_only``：规则、会话授权、``auto_approve`` 都放行不了，无人值守时执行层直接拒绝。
系统沙箱是不依赖判定的最后一道防线，能拆掉它的决定只能由人当场做。

bash 与凭证位置
---------------
文件工具对凭证位置（``policy/sensitive.py`` 的 ``CREDENTIAL_GLOBS``）在任何模式下都拒绝；bash 早期只把命中升为 dangerous，
default 模式下要确认，bypass 模式下 ``cat ~/.kube/config`` 照读。现在 bash 命中凭证档同样直接拒绝，理由：

- **没人看的路径不止 bypass**：``--yes`` / ``on_ask="allow"`` 会自动批准所有 ask；有人看时，``cat ~/.kube/config``
  也像是在排查 kubectl，很容易被顺手批准。凭证一旦进了上下文，就留在事件流、轨迹和日志里，快照回滚撤不回来；
- **只在 bypass 下拒绝说不通**：bypass 是最宽松的模式，单独在这里更严，同一条命令在 default 下却能批准执行；
- **同一个位置，各通道结论一致**：read / grep / write / edit / bash 对凭证位置给出同一个答案。

代价是误报没有“批准后执行”的出路，所以只拒绝凭证档，并尽量收窄匹配（目录按完整路径段匹配，见 ``CREDENTIAL_HINTS``）。
被误伤的三类命令和出路：命令里只是提到这些字样（``grep '\\.kube/' src``、``git commit -m '... .ssh ...'``）——用 grep 工具
（它只检查路径、不检查搜索词）或 ``git commit -F``；显式使用凭证（``ssh -i ~/.ssh/k``、``kubectl --kubeconfig ~/.kube/x``）——
改用默认位置或 ``~/.ssh/config`` 里的 Host 别名，命令里就不必出现路径；管理凭证（``ssh-keygen``、``chmod 600 ~/.ssh/config``）——
由用户自己执行。关掉托管基线（``baseline=False``）时这条拒绝一并关掉，退回“高危要确认”。

线索档（``.env``、``credentials`` 字样、shell 历史）维持高危要确认，bypass 下不升级：
``cp .env.example .env``、``pytest tests/test_credentials.py`` 都会命中，硬拒绝会误伤日常命令。

字符串匹配挡得住顺手的读取和引号拼接、花括号展开这类简单变形，挡不住刻意混淆（运行时才拼出来的
``D=$(echo $HOME/.ku); cat ${D}be/config``、glob、编码）。后者要靠系统沙箱：
默认开启的 ``permissions.sandbox`` 让 bash 跑在 sandbox-exec / bubblewrap 里，由内核按真实路径拒绝。

四种模式
--------
==============  ===================================================
default         只读放行；写文件、执行命令、外部操作都需确认
accept_edits    额外放行工作区内的文件编辑；命令与外部操作仍需确认
plan            只允许只读工具；其它一律拒绝（工具定义仍然保留，只在执行层拒绝）
bypass          全部放行（deny 规则、灾难性命令、凭证位置仍然拒绝）——只应在隔离沙箱中使用
autonomous      全自主：按 default 判定，判成 ask 的不挂起等人，由 ``autonomous_verdict`` 按沙箱能否兜住
                自动放行或拒绝，每次都留审批记录。只在系统沙箱实际生效时可用（见 ``runtime/manager.py``）
==============  ===================================================

规则语法：``决策:工具(模式)``，模式为 glob，例如::

    allow:bash(git status*)      ask:write(src/**)      deny:read(**/.ssh/**)      deny:send_notification
"""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Iterable

from ..tools.base import Effect, Tool
from .bash_analyzer import _ASSIGN, INTERPRETERS, RESERVED, SHELLS, WRAPPERS, analyze
from .sensitive import CREDENTIAL_GLOBS, SECRET_HINT_GLOBS, flywhl_credentials


class Decision(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


_DRANK = {Decision.ALLOW: 0, Decision.ASK: 1, Decision.DENY: 2}


def strictest(*ds: Decision | str | None) -> Decision | None:
    vals = [Decision(d) for d in ds if d]
    return max(vals, key=lambda d: _DRANK[d]) if vals else None


class Mode(StrEnum):
    DEFAULT = "default"
    ACCEPT_EDITS = "accept_edits"
    PLAN = "plan"
    BYPASS = "bypass"
    AUTONOMOUS = "autonomous"


_RULE_RE = re.compile(r"^\s*(allow|ask|deny)\s*:\s*([\w*?\-\[\]]+)\s*(?:\((.*)\))?\s*$")


@dataclass(frozen=True)
class Rule:
    decision: Decision
    tool: str
    pattern: str | None = None
    source: str = "user"  # managed（企业托管，不可覆盖）| project | user | session（审批时“本会话总是允许”）

    @classmethod
    def parse(cls, text: str, source: str = "user") -> "Rule":
        m = _RULE_RE.match(text)
        if not m:
            raise ValueError(f"无法解析权限规则：{text!r}（格式：allow|ask|deny:工具(模式)）")
        return cls(Decision(m.group(1)), m.group(2), m.group(3) or None, source)

    def matches(self, tool: str, targets: Iterable[str]) -> bool:
        if not fnmatch.fnmatchcase(tool, self.tool):
            return False
        if self.pattern is None:
            return True
        if self.decision == Decision.ALLOW:
            return any(fnmatch.fnmatchcase(t, self.pattern) for t in targets)
        # deny / ask 不区分大小写：macOS、Windows 的默认文件系统不区分大小写，deny:read(*/.ssh/*) 按原样匹配，
        # 读 .SSH/config 就绕过去了。收紧方向的规则宁可多命中；放行方向的 allow 仍按原样匹配，不因此变宽
        pattern = self.pattern.lower()
        return any(fnmatch.fnmatchcase(t.lower(), pattern) for t in targets)

    def __str__(self) -> str:
        return f"{self.decision}:{self.tool}" + (f"({self.pattern})" if self.pattern else "")


# 托管基线（排在所有规则与模式之前，bypass 也不例外）：密钥与凭证默认不可读写，最危险的命令直接拒绝；
# harness 自己的数据目录与项目配置不能被 Agent 改写——.flywhl/ 里是会话库、审批记录、快照与 .flywhl/config.toml，
# flywhl.toml 会在下次启动时被加载（可以定义命令 hook）。放任它们被改写，等于让 Agent 跨重启给自己提权；
# .git/ 同理：写进 .git/config 的 core.fsmonitor 会在下一次 git status 时执行
# 敏感路径清单与 bash 命令分析共用（policy/sensitive.py）；grep 会把匹配行原样带回上下文，和 read 一样要拦
_CONTENT_TOOLS = ("read", "grep", "write", "edit")
MANAGED_BASELINE = [
    *(f"deny:{t}({g})" for g in CREDENTIAL_GLOBS for t in _CONTENT_TOOLS),
    *(f"ask:{t}({g})" for g in SECRET_HINT_GLOBS for t in _CONTENT_TOOLS),
    "deny:write(.flywhl/*)", "deny:edit(.flywhl/*)", "deny:write(*/.flywhl/*)", "deny:edit(*/.flywhl/*)",
    "ask:write(flywhl.toml)", "ask:edit(flywhl.toml)", "ask:write(*/flywhl.toml)", "ask:edit(*/flywhl.toml)",
    # .git/ 里的 config 与 hooks 会被之后的 git 命令执行（core.fsmonitor、pre-commit……）：accept_edits 也不能自动放行
    *(f"ask:{t}({g})" for g in (".git", "*/.git", ".git/*", "*/.git/*") for t in ("write", "edit")),
    # 项目技能：写进去的说明以后每个会话都会读到（还会在清单里自荐），accept_edits 也不能自动放行
    *(f"ask:{t}({g})" for g in (".claude/skills/*", "*/.claude/skills/*", ".claude/commands/*", "*/.claude/commands/*",
                                "skills/*/SKILL.md", "*/skills/*/SKILL.md") for t in ("write", "edit")),
    "ask:bash(*.flywhl*)",
    "deny:bash(rm -rf /)", "deny:bash(rm -rf /*)", "deny:bash(rm -rf ~*)", "deny:bash(mkfs*)", "deny:bash(:(){*)",
]

# bash 写项目技能目录：文件工具有上面的托管 ask，bash 的写操作同样要问人（读不问：ls、cat 是常见操作）。
# 去掉引号、反斜杠，合并重复的斜杠与 /./ 之后，写操作的命令文本里出现 .claude 或 SKILL.md 就算（.claude/ 下的
# settings 同样会被以后的会话加载，一并问人）。变量、通配符拼出来的名字认不出：和 ask:bash(*.flywhl*) 一样只是
# 一道提示，不是沙箱那样的硬边界
_SKILL_DIRS = re.compile(r"\.claude\b|\bskill\.md\b", re.I)
_SKILL_DIRS_REASON = "bash 写项目技能目录"


def _writes_skill_dirs(command: str) -> bool:
    flat = re.sub(r"[\"'\\]", "", command)
    flat = re.sub(r"/(?:\./)+", "/", re.sub(r"/{2,}", "/", flat))
    return bool(_SKILL_DIRS.search(flat))

# 会被工具自动执行的文件：进目录（direnv）、打开编辑器（任务、设置）、建开发容器、提交（pre-commit、husky）、推送（CI）时
# 就会运行，用户不需要决定“运行这个仓库的代码”。全自主模式下，读过不可信内容的会话改它们要人确认（见 autonomous_verdict）。
# 和 _SKILL_DIRS 一样按文本认：变量拼出来的名字认不出，只是一道提示
_AUTORUN = re.compile(r"\.envrc\b|\.vscode\b|\.idea\b|\.devcontainer\b|\.github/workflows\b|\.gitlab-ci\.ya?ml\b|\.circleci\b|"
                      r"\.buildkite\b|\.travis\.ya?ml\b|azure-pipelines\.ya?ml\b|\bJenkinsfile\b|"
                      r"\.pre-commit-config\.ya?ml\b|\.husky\b|\blefthook\.ya?ml\b", re.I)


def _touches_autorun(text: str) -> bool:
    flat = re.sub(r"[\"'\\]", "", text)
    flat = re.sub(r"/(?:\./)+", "/", re.sub(r"/{2,}", "/", flat))
    return bool(_AUTORUN.search(flat))


_FILE_TOOLS = {"read", "write", "edit", "ls", "grep"}
_RISK = {Effect.READ: "low", Effect.WRITE: "medium", Effect.EXTERNAL: "high"}


@dataclass
class PermissionResult:
    decision: Decision
    reason: str
    risk: str = "low"
    effect: Effect = Effect.READ
    rule: str | None = None
    analysis: list[str] | None = None
    source: str | None = None       # 命中规则的来源（managed、session……），没命中规则时为 None
    human_only: bool = False        # 过了人工门：只有人当场确认才能执行


# 这些命令放行之后等于什么都能跑，写它们的模式就是全放开
_RUNS_ANYTHING = frozenset({*INTERPRETERS, *SHELLS, *WRAPPERS, "eval", "exec", "source", "xargs", "sudo", "doas", "npx", "uvx", "pipx"})
_COMMAND_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*")


def outside_rule(text: str) -> Rule:
    """``--approve-outside`` 的命令模式，如 ``git push origin*``。第一个词必须是具体的命令名：没有通配符，不是路径
    （工作区里的脚本沙箱里的命令能改），也不是解释器。"""
    pattern = text.strip()
    head = pattern.split(maxsplit=1)[0] if pattern else ""
    if not _COMMAND_NAME.fullmatch(head):
        raise ValueError(f"命令模式的第一个词要是具体的命令名：{text!r}（格式：git push origin*）")
    if head in _RUNS_ANYTHING:
        raise ValueError(f"{head} 什么都能运行，不能写进命令模式：{text!r}")
    return Rule(Decision.ALLOW, "bash", pattern, "approve_outside")


def auto_approve_rule(text: str) -> Rule:
    """无人值守时自动批准的规则：写成 ``工具(模式)``（如 ``bash(npm test*)``、``write(src/**)``），可以带 ``allow:`` 前缀。"""
    t = text.strip()
    try:
        return Rule.parse(t if t.startswith("allow:") else f"allow:{t}", "auto_approve")
    except ValueError:
        raise ValueError(f"无法解析自动批准规则：{text!r}（格式：工具(模式)，如 bash(npm test*)、write(src/**)）") from None


@dataclass(frozen=True)
class Boundary:
    """系统沙箱实际生效的状态（不是配置里写的）：权限层据此判断哪些调用沙箱兜得住。"""

    active: bool = False            # bash 等子进程实际跑在沙箱里
    closed_network: bool = False    # 沙箱生效且完全连不出去：网络 deny，或白名单为空，且没放行 Unix 套接字
    level: str = "off"
    problem: str = ""               # 配置要沙箱却用不了时的原因

    @classmethod
    def of(cls, box: Any) -> "Boundary":
        """从 ``tools.confine.Confinement`` 算出来。"""
        if box is None:
            return cls()
        active = box.level != "off" and not box.problem
        closed = active and not box.sockets and (box.network == "deny" or (box.network == "allowlist" and not box.rules))
        return cls(active, closed, box.level, box.problem)


class PermissionPolicy:
    def __init__(self, mode: str | Mode = Mode.DEFAULT, rules: Iterable[str | Rule] = (), *, workspace: Any = None,
                 baseline: bool = True, auto_approve: Iterable[str | Rule] = (), approve_outside: Iterable[Rule] = (),
                 auto_allow_sandboxed: bool = False, boundary: Boundary | None = None):
        self.mode = Mode(mode)
        self.workspace = workspace
        self.baseline = baseline
        self.auto_allow_sandboxed = auto_allow_sandboxed
        self.boundary = boundary or Boundary()
        parsed = [r if isinstance(r, Rule) else Rule.parse(r) for r in rules]
        # FLYWHL_HOME 在别处时，令牌与密钥文件不在 */.flywhl/ 下：按实际目录补上同样的拒绝
        # flywhl 自己的令牌、密钥文件，长期记忆目录与用户指令文件（只能经 memory 工具或控制台读写，见 sensitive.py）
        home = [f"deny:{t}({g})" for g in flywhl_credentials() for t in _CONTENT_TOOLS]
        self.rules: list[Rule] = ([Rule.parse(r, "managed") for r in (*MANAGED_BASELINE, *home)] if baseline else []) + parsed
        self.auto_rules = [r if isinstance(r, Rule) else auto_approve_rule(r) for r in auto_approve]
        self.outside_rules = list(approve_outside)

    # ------------------------------------------------------------------ 目标串
    def _targets(self, tool: Tool, args: dict[str, Any]) -> list[str]:
        target = tool.permission_target(args)
        if tool.name == "bash":
            a = analyze(target, self._root())
            return [target, *a.segments]
        if tool.name in _FILE_TOOLS and target and self.workspace is not None:
            try:
                p = self.workspace.resolve(target, allow_outside=True)
                return [target, str(p), self.workspace.rel(p)]
            except Exception:
                return [target]
        return [target]

    def _root(self) -> str | None:
        return str(self.workspace.root) if self.workspace is not None else None

    def _outside(self, tool: Tool, args: dict[str, Any]) -> bool:
        if tool.name not in _FILE_TOOLS or self.workspace is None:
            return False
        target = tool.permission_target(args) or "."
        try:
            return not self.workspace.is_inside(self.workspace.resolve(target, allow_outside=True))
        except Exception:
            return True

    # ------------------------------------------------------------------ 判定
    def evaluate(self, tool: Tool, args: dict[str, Any], *, tainted: bool = False,
                 grants: Iterable[Rule] = (), session: str | None = None) -> PermissionResult:
        """``session`` 是发起调用的会话：memory 这类工具的门控要看“这条是不是这个会话自己写的”。"""
        effect = tool.effect_in(args, self._root())
        targets = self._targets(tool, args)
        analysis = analyze(targets[0], self._root()) if tool.name == "bash" else None
        if analysis is not None:  # bash 的副作用等级以“工作区感知”的命令分析为准
            effect = {"read": Effect.READ, "write": Effect.WRITE}.get(analysis.level, Effect.EXTERNAL)
        risk = _RISK[effect]
        if analysis and analysis.level == "dangerous":
            risk = "critical"
        if analysis and analysis.catastrophic:
            return PermissionResult(Decision.DENY, "灾难性命令，任何模式下都拒绝：" + analysis.catastrophic_reason,
                                    "critical", effect, None, analysis.reasons)
        if analysis and analysis.credential and self.baseline:  # 与文件工具的托管基线同一档、同一结论，见模块注释
            return PermissionResult(Decision.DENY, f"命令涉及凭证位置，任何模式下都拒绝（{analysis.credential_reason}）。"
                                    "只是搜索这段文字请用 grep 工具，它只检查搜索的路径、不检查搜索词；"
                                    "确实要用到凭证的操作（ssh -i、--kubeconfig、ssh-keygen……）请让用户自己执行",
                                    "critical", effect, None, analysis.reasons)
        all_rules = [*self.rules, *grants]

        # 1) 规则：deny → ask → allow，先命中者生效
        decision: Decision | None = None
        reason, hit, source = "", None, None
        for want in (Decision.DENY, Decision.ASK, Decision.ALLOW):
            same = [r for r in all_rules if r.decision == want]
            r = self._allowed_by(tool, targets, same) if want == Decision.ALLOW \
                else next((r for r in same if r.matches(tool.name, targets)), None)
            if r is not None:
                decision, hit, source = want, str(r), r.source
                reason = f"命中{'托管' if r.source == 'managed' else ('会话授权' if r.source == 'session' else '')}规则 {r}"
                break

        # 2) 模式默认姿态
        if decision is None:
            decision, reason = self._mode_default(tool, args, effect, session, analysis)
        elif self.mode == Mode.PLAN and effect != Effect.READ and decision != Decision.DENY:
            # plan 模式是只读的硬上限：allow 规则、会话授权放行不了副作用，托管基线的 ask 也不能变成“批准后执行”——
            # 模型常写 find . -not -path './.flywhl/*' -exec ...，命中 ask:bash(*.flywhl*) 后经自动审批就在规划阶段跑了写操作
            decision, reason = Decision.DENY, f"plan 模式只允许只读操作（{reason}）。请先给出计划，待用户切换到执行模式后再修改。"

        # 3) 只升不降的修正
        if analysis and analysis.level == "dangerous" and decision == Decision.ALLOW and self.mode != Mode.BYPASS:
            decision, reason = Decision.ASK, "命令分析为高危：" + "；".join(analysis.reasons)
        if analysis and analysis.opaque and decision == Decision.ALLOW and self.mode != Mode.BYPASS:
            # allow 规则（含“本会话总是允许”的授权）按命令前缀匹配：git status "$(rm -rf ~)" 会命中 git status*，
            # 但替换里的命令不受规则约束；仓库配置给 git diff 挂的 textconv 同理——这类命令一律交给人确认
            decision, reason = Decision.ASK, "命令实际执行的程序不在命令文本里（命令替换、进程替换、仓库配置或解析不了的命令），不受 allow 规则约束，需要人工确认"
        if analysis and analysis.level != "read" and decision != Decision.DENY and self.baseline \
                and _writes_skill_dirs(targets[0]):
            # 与文件工具的托管 ask 同一档：allow 规则、会话授权、技能预授权、accept_edits、bypass 都不能自动放行；
            # 本来就要问的也标成托管，auto_approve、--approve-outside 不放行
            why = f"（{reason}）" if decision == Decision.ASK and reason else ""
            decision, source, hit = Decision.ASK, "managed", _SKILL_DIRS_REASON
            reason = ("命令会写项目里的 .claude/ 或技能文件（技能、命令、设置）：写进去的内容以后每个会话都会读到，"
                      f"需要人工确认{why}")
        if tainted and effect != Effect.READ and decision == Decision.ALLOW and self.mode != Mode.BYPASS:
            decision, reason = Decision.ASK, "会话读取过不可信内容，副作用操作升级为人工确认（防提示注入）"
        if decision == Decision.ASK and analysis and analysis.reasons and analysis.reasons[0] not in reason:
            reason = f"{reason}（{analysis.reasons[0]}）"  # 让审批人一眼看到“为什么要问”
        gate = tool.human_gate_in(args, self._root())
        if not gate and (sg := getattr(tool, "session_gate", None)) is not None:
            gate = sg(args, session)
        if not gate and tainted and effect != Effect.READ:
            # 工具声明“有污点时写入要人当场确认”（memory：写进去的内容会带到以后的会话里），bypass 模式也一样
            gate = getattr(tool, "tainted_gate", None)
        if gate and self.mode == Mode.PLAN and decision != Decision.DENY:
            decision, reason = Decision.DENY, f"plan 模式只允许只读操作，不能离开沙箱：{gate}"
        human_only = bool(gate) and decision != Decision.DENY
        if human_only:   # 模式、规则、会话授权的放行到这里都作废，见模块注释“人工门”
            why = f"（{reason}）" if decision == Decision.ASK and reason else ""   # 原来为什么要问，审批人同样要看到
            decision, reason, risk = Decision.ASK, f"{gate}{why}", "critical"
        return PermissionResult(decision, reason, risk, effect, hit, analysis.reasons if analysis else None, source, human_only)

    def _allowed_by(self, tool: Tool, targets: list[str], rules: list[Rule]) -> Rule | None:
        """放行这次调用的第一条规则。bash 复合命令每一段都要被其中某条覆盖，防止 "git status && rm -rf x" 搭便车；
        文件工具按实际落点匹配，见 ``_landing``。"""
        targets = self._landing(tool, targets)
        segs = targets[1:] or targets[:1]
        for r in rules:
            if tool.name == "bash" and r.pattern and not all(any(r2.matches(tool.name, [s]) for r2 in rules) for s in segs):
                continue
            if r.matches(tool.name, targets):
                return r
        return None

    def _landing(self, tool: Tool, targets: list[str]) -> list[str]:
        """放行一侧（allow 规则、会话授权、auto_approve）给文件工具匹配的目标串：文件实际落在哪里——解析后的绝对路径与
        工作区相对路径。原始路径只在不含 ``..``、也没经过工作区里的软链接时才算：``src/../../etc/hosts``、
        指向工作区外的 ``src/link/hosts`` 原样能被 ``read(src/**)`` 匹配上，落点却不归这条规则管。
        工作区之外的软链接（macOS 的 ``/tmp``）不是仓库能放进来的，``allow:read(/tmp/**)`` 照常命中。
        deny / ask 是收紧方向，仍对原始路径和落点都匹配，宁可多命中。"""
        if tool.name not in _FILE_TOOLS or self.workspace is None or len(targets) != 3:
            return targets
        raw, resolved, rel = targets
        q = Path(os.path.expanduser(raw))
        q = q if q.is_absolute() else self.workspace.root / q
        if ".." in q.parts or (q.is_relative_to(self.workspace.root) and str(q) != resolved):
            return [resolved, rel]
        return targets

    def auto_approval(self, tool: Tool, args: dict[str, Any], perm: PermissionResult, *,
                      tainted: bool = False) -> tuple[Rule | None, str]:
        """无人值守时，这次需要确认的调用能否按 ``auto_approve`` 规则自动批准：返回 (命中的规则, "")，或者
        (None, 不批准的原因)。规则按 allow 规则的口径匹配，但这几类调用始终不自动批准，照旧拒绝：

        - 命令分析为高危的（risk = critical）；
        - 实际执行的程序不在命令文本里的（命令替换、仓库配置）：规则按文本匹配，担保不了它们；
        - 托管基线要求确认的（密钥线索、.git 内部、flywhl 配置）；
        - 文件工具读写工作区之外的路径：无人值守的运行不出工作区，规则写得再宽也一样；
        - 会话读取过不可信内容之后的外部副作用操作：提示注入要把数据送出去，走的就是这条路。
        """
        if not self.auto_rules:
            return None, ""
        if perm.risk == "critical":
            return None, "高危命令不自动批准"
        if tool.name == "bash" and analyze(tool.permission_target(args), self._root()).opaque:
            return None, "命令实际执行的程序不在命令文本里，不自动批准"
        if perm.source == "managed":
            return None, f"托管基线要求确认（{perm.rule}），不自动批准"
        if self._outside(tool, args):
            return None, "工作区之外的路径不自动批准"
        if tainted and perm.effect == Effect.EXTERNAL:
            return None, "会话读取过不可信内容，外部副作用操作不自动批准"
        r = self._allowed_by(tool, self._targets(tool, args), self.auto_rules)
        return (r, "") if r else (None, "没有匹配的 auto_approve 规则")

    def autonomous_verdict(self, tool: Tool, args: dict[str, Any], perm: PermissionResult, *, tainted: bool = False,
                           hook_asked: bool = False) -> tuple[bool, str, Rule | None]:
        """全自主模式下，这次判成 ask 的调用怎么办：返回 (放不放行, 依据, 命中的 --approve-outside / auto_approve 规则)。

        没有人可问，所以只放行系统沙箱兜得住的；下面这些照旧需要人，一律拒绝（顺序即优先级）：

        1. 人工门（离开沙箱、写沙箱里只读的位置、长期记忆）：只认 ``--approve-outside`` 提前写明的模式；
        2. PreToolUse hook 要求人确认；
        3. 托管基线要求确认（密钥线索、.git 内部、flywhl 配置、技能目录）；
        4. 用户、项目写的 ask 规则：用户明确要问他，``auto_approve`` 规则命中的除外；
        5. 文件工具读写工作区之外：文件工具在进程里运行，不在沙箱里，读也一样（读到的内容会进上下文、发给模型）；
        6. 命令分析为高危（risk = critical，如丢弃未提交的修改、强制推送、下载后直接执行）：沙箱里也可能造成难以恢复的损失；
        7. 工具声明自己不在沙箱里（``Tool.unconfined``，如 ``sandbox = "off"`` 的 MCP 服务器）；
        8. 会话读过不可信内容之后：外部操作；沙箱网络没有完全关闭时执行代码的命令；实际执行的程序不在命令文本里的命令；
           改会被工具自动执行的文件（``.envrc``、编辑器任务、CI、提交钩子……）。提示注入要把数据送出去、或者留下以后在
           沙箱外运行的东西，走的就是这几条路。

        其余的放行：写入受沙箱与快照约束，外部级 bash 受沙箱网络白名单约束。没有污点时，命令替换这类“不透明”的命令
        也放行：系统沙箱包住的是整个进程树，``.flywhl/``、``.git/config`` 这些位置在内核层只读；技能目录与自动执行文件
        只有文本检查，但没有污点就没有注入来源。有污点时，按文本认的检查看不见脚本里写的文件，见文档的残余风险。"""
        if perm.human_only:
            rule, why = self.outside_approval(tool, args, perm, tainted=tainted)
            if rule is not None:
                return True, f"命中 --approve-outside {rule.pattern}", rule
            return False, "要离开沙箱或写沙箱外的位置，只能由人当场确认" + (f"（{why}）" if why else ""), None
        if hook_asked:
            return False, "PreToolUse hook 要求人工确认", None
        if perm.source == "managed":
            return False, f"托管基线要求人工确认（{perm.rule}）", None
        if perm.rule and perm.rule.startswith("ask:") and perm.source not in ("session", "skill"):
            rule, why = self.auto_approval(tool, args, perm, tainted=tainted)
            if rule is not None:
                return True, f"命中自动批准规则 {rule}", rule
            return False, f"规则 {perm.rule} 要求人工确认", None
        if self._outside(tool, args):
            return False, ("文件工具在进程里运行、不在沙箱里：工作区之外的路径（读也一样）要人确认。"
                           "要读命令写到临时目录里的文件，用 bash（cat、head）在沙箱里读"), None
        if perm.risk == "critical":
            return False, "命令分析为高危，沙箱里也可能造成难以恢复的损失，要人确认", None
        if perm.effect != Effect.READ and (why := tool.unconfined(args)):
            return False, why, None
        if tainted and tool.name == "bash" and analyze(tool.permission_target(args), self._root()).opaque:
            # 技能目录、自动执行文件只有按文本的检查，命令替换拼出来的路径看不见。命令分析眼下把它们定为外部级，
            # 下一条也会拒绝；单列出来是为了理由说得准，也不依赖分级
            return False, "会话读取过不可信内容，实际执行的程序不在命令文本里的命令要人确认（防止提示注入借它绕过按文本的检查）", None
        if tainted and perm.effect == Effect.EXTERNAL:
            return False, "会话读取过不可信内容，外部操作要人确认（防止提示注入把数据带出去）", None
        if tainted and tool.name == "bash" and perm.effect != Effect.READ and not self.boundary.closed_network:
            # 写级命令一样能执行任意代码（python3 x.py），沙箱网络白名单里有主机时就能把数据带出去
            return False, "会话读取过不可信内容，沙箱网络没有完全关闭，执行代码的命令要人确认（防止提示注入把数据带出去）", None
        # 文件工具按写的路径和实际落点（工作区相对路径，软链接解析过）各认一次：先 ln -s .envrc notes.txt 再写 notes.txt
        # 一样落进 .envrc。不拿绝对路径认：工作区所在的目录名（如 ~/.idea-projects/）会让每一次写入都命中
        names = [tool.permission_target(args) or ""]
        if tool.name in _FILE_TOOLS:
            names += self._targets(tool, args)[2:]
        if tainted and perm.effect != Effect.READ and any(_touches_autorun(n) for n in names):
            return False, ("会话读取过不可信内容，改会被工具自动执行的文件（.envrc、编辑器任务、CI、提交钩子……）要人确认"
                           "（防止提示注入留下在沙箱外运行的东西）"), None
        return True, "系统沙箱兜得住：写入只到工作区与临时目录，网络按白名单", None

    def outside_approval(self, tool: Tool, args: dict[str, Any], perm: PermissionResult, *,
                         tainted: bool = False) -> tuple[Rule | None, str]:
        """无人值守时，这条过人工门的 bash 命令能否按 ``--approve-outside`` 放行：返回 (命中的规则, "")，或者
        (None, 不放行的原因)。命令要离开沙箱，没有东西兜底，所以比 ``auto_approval`` 严：

        - 只管 bash。write、edit 写 ``.git/hooks`` 的人工门不走这里；
        - 会话读取过不可信内容就拒绝，没信任过的工作区里读过文件也算；
        - 实际执行的程序不在命令文本里、嵌着另一段代码、分析为高危的，都拒绝。人工门把 ``perm.risk`` 一律标成 critical，
          这里只能看命令分析；
        - 重定向到文件的拒绝：``git push > ~/.zshrc`` 能匹配 ``git push*``；
        - 托管基线要求确认的拒绝；
        - 复合命令每一段都要匹配，见 ``_allowed_by``。
        """
        if not self.outside_rules or tool.name != "bash" or not perm.human_only:
            return None, ""
        if tainted:
            return None, "会话读取过不可信内容，沙箱外命令不自动放行"
        a = analyze(tool.permission_target(args), self._root())
        if a.opaque or a.inline:
            return None, "命令实际执行的程序不在命令文本里，不自动放行"
        if a.level == "dangerous":
            return None, "高危命令不自动放行"
        if a.writes_file:
            return None, "重定向到文件的命令不自动放行"
        if perm.source == "managed":
            return None, f"托管基线要求确认（{perm.rule}），不自动放行"
        r = self._allowed_by(tool, self._targets(tool, args), self.outside_rules)
        return (r, "") if r else (None, "没有匹配的 --approve-outside 模式")

    def _mode_default(self, tool: Tool, args: dict[str, Any], effect: Effect,
                      session: str | None = None, analysis: Any = None) -> tuple[Decision, str]:
        if self.mode == Mode.BYPASS:
            return Decision.ALLOW, "bypass 模式：全部放行"
        if self.mode == Mode.PLAN:
            if effect == Effect.READ and not self._outside(tool, args):
                return Decision.ALLOW, "plan 模式：只读放行"
            return Decision.DENY, "plan 模式只允许只读操作。请先给出计划，待用户切换到执行模式后再修改。"
        if effect == Effect.READ:
            if self._outside(tool, args):
                return Decision.ASK, "读取工作区之外的路径"
            return Decision.ALLOW, "只读操作"
        if self.mode == Mode.ACCEPT_EDITS and effect == Effect.WRITE and tool.name in ("write", "edit") \
                and not self._outside(tool, args):
            return Decision.ALLOW, "accept_edits 模式：自动接受工作区内的文件编辑"
        if (auto := getattr(tool, "auto_allow", None)) is not None and (why := auto(args, session)):
            return Decision.ALLOW, why   # 工具自己声明的低风险写入（项目范围的记忆）；污点、人工门照样在后面升级
        if (why := self._sandboxed_allow(tool, args, analysis)) is not None:
            return Decision.ALLOW, why   # 高危、不透明、写技能目录、污点、人工门照样在后面升级
        return Decision.ASK, {Effect.WRITE: "写操作需要确认", Effect.EXTERNAL: "外部副作用操作需要确认"}[effect]

    def _sandboxed_allow(self, tool: Tool, args: dict[str, Any], analysis: Any) -> str | None:
        """``auto_allow_sandboxed``：系统沙箱实际生效、而且沙箱里完全连不出去时（``Boundary.closed_network``），
        写级与外部级 bash 命令不再确认，返回放行理由。

        - 只看网络关没关，不看命令分级：``python3 x.py`` 判为写级，脚本里照样能连白名单里的主机，分级挡不住；
          白名单里有主机时，跑测试也照常确认（可以另写 allow 规则）；
        - 沙箱里只能写工作区与临时目录，写前有快照，所以写操作兜得住；
        - 高危命令不放行：有人在场时值得看一眼。申请沙箱外执行的走人工门，不归这里。"""
        if not self.auto_allow_sandboxed or tool.name != "bash" or analysis is None:
            return None
        if not (self.boundary.active and self.boundary.closed_network) or args.get("outside_sandbox"):
            return None
        if analysis.level in ("write", "external"):
            return f"沙箱里的命令自动放行（系统沙箱 {self.boundary.level}，只能写工作区与临时目录，网络完全关闭）"
        return None


def grant_for(tool: Tool, args: dict[str, Any]) -> Rule:
    """审批时选择“本会话总是允许”所生成的授权规则：粒度尽量窄。

    bash 默认按前两个词授权（``pytest -q*``）。前两个词说明不了实际执行什么的命令只精确授权这一条：
    ``bash -lc '...'``、``python3 -c '...'``、``find . -exec ...`` 的代码在参数里，``timeout 10 ...``、``FOO=1 ...``
    后面跟的才是真正的命令——按前缀授权，批准一次 ``bash -lc 'echo hi'`` 就等于放行之后所有 ``bash -lc``。
    文件工具按字面授权这一个路径：批准写一个名叫 ``*`` 的文件，不能变成放行之后所有写入。
    """
    target = tool.permission_target(args)
    if tool.name == "bash":
        a = analyze(target)
        words = target.split()
        head = words[0].rsplit("/", 1)[-1] if words else ""
        if a.inline or a.opaque or head in WRAPPERS or head in RESERVED or (words and _ASSIGN.fullmatch(words[0])):
            exact = a.segments[0] if len(a.segments) == 1 else target
            return Rule(Decision.ALLOW, "bash", _glob_literal(exact), "session")
        prefix = " ".join(words[:2]) if len(words) > 1 else (words[0] if words else "")
        return Rule(Decision.ALLOW, "bash", f"{prefix}*", "session")
    if (tool.name in _FILE_TOOLS or tool.egress) and target:
        # 联网工具同样按字面授权：批准读一个网址，不能变成放行之后所有网址（fetch_scope 就白设了）
        return Rule(Decision.ALLOW, tool.name, _glob_literal(target), "session")
    return Rule(Decision.ALLOW, tool.name, None, "session")


def _glob_literal(text: str) -> str:
    """把一段文字转成只匹配它自己的 glob。换行换成 ``?``：授权以 ``allow:bash(...)`` 的文本存进会话元数据，
    Rule.parse 读回时不跨行。"""
    return re.sub(r"[*?\[]", lambda m: f"[{m.group(0)}]", text).replace("\r", "?").replace("\n", "?")
