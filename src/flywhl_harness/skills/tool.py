"""``skill`` 工具（模型加载技能）、用户 ``/名字`` 调用的展开，以及 allowed-tools / disallowed-tools 的映射。

**预授权（allowed-tools）收得很窄**，只有两类：

- ``Bash(前缀:*)``、``Bash(前缀 *)``、``Bash(命令)`` → ``allow:bash(前缀*)``。第一个词必须是具体的命令名：不是路径、
  没有通配，也不是什么都能运行的命令（解释器、shell、包装命令），不是执行仓库里代码的命令（构建、测试、包管理器的脚本：
  accept_edits 下模型能先改脚本再执行，预授权它就等于放开任意执行）；
- ``Write`` / ``Edit``（可以带工作区相对的 glob）→ 锚定在工作区根下的 allow 规则，出不了工作区。

其余一律不收：Read / Grep / Glob 在工作区内本来就允许，工作区外不预授权；WebFetch / WebSearch 的预授权会跳过“没出现过的网址
要确认”与 fetch_scope；MCP、Task、Skill 的影响面看不清。结果里逐条说明哪些不生效。

预授权是额外的 allow 规则，有效期到下一条用户消息为止（与 Claude Code 一致），不进会话授权、不持久化。
deny 规则、托管基线、plan 上限、灾难性命令、凭证位置、人工门、高危与不透明命令的升级都照旧；会话有污点时，写入与外部操作照样要确认。

**收紧（disallowed-tools）** 任何来源都生效，映射成 deny 规则，有效期同上，期间派生的子代理也继承。

规则不在工具里生效，而是写进结果的 ``details``，由执行器取出来装上：回放用录制的结果时照样能重建。
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from ..policy.bash_analyzer import INTERPRETERS, SHELLS, WRAPPERS
from ..policy.permissions import Rule
from ..policy.sensitive import sensitivity
from ..prompts import quote_channel
from ..tools.base import Effect, Tool, ToolContext, ToolResult
from .catalog import SOURCE_LABEL, Catalog
from .context import one_line, skill_block
from .spec import Skill, SkillError, body_of, read_regular, render, split_args

PIN_BYTES = 64 * 1024          # 技能正文进上下文的上限（结果不外置、不清理）
FILE_BYTES = 50 * 1024
MAX_FILES_LISTED = 50

# Claude Code 的工具名 → 本项目的工具名
CC_TOOLS = {"Read": "read", "Write": "write", "Edit": "edit", "MultiEdit": "edit", "Bash": "bash", "Grep": "grep",
            "Glob": "ls", "LS": "ls", "TodoWrite": "todo_write", "Task": "task", "Agent": "task", "WebFetch": "web_fetch",
            "WebSearch": "web_search", "Skill": "skill", "NotebookEdit": "edit"}
_RUNS_ANYTHING = frozenset({*INTERPRETERS, *SHELLS, *WRAPPERS, "eval", "exec", "source", "xargs", "sudo", "doas", "npx", "uvx",
                            "pipx", "docker", "podman", "kubectl", "ssh", "su", "watch", "parallel", "script", "expect"})
# 会执行仓库里定义的代码：构建脚本、测试、包管理器的 scripts / 钩子
REPO_RUNNERS = frozenset({"npm", "pnpm", "yarn", "bun", "deno", "make", "gmake", "cmake", "ninja", "just", "task", "gradle",
                          "gradlew", "mvn", "mvnw", "ant", "rake", "bundle", "cargo", "go", "poetry", "uv", "pip", "pip3",
                          "pytest", "tox", "nox", "invoke", "hatch", "pdm", "composer", "dotnet", "swift", "xcodebuild", "sbt",
                          "lein", "mix", "bazel", "buck", "pants", "pre-commit", "husky", "lefthook", "turbo", "nx", "lerna"})
_ENTRY = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*(?:__[A-Za-z0-9_.-]+)*)\s*(?:\((.*)\))?\s*$", re.S)
_COMMAND_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*")


def _tool_of(name: str) -> str:
    return CC_TOOLS.get(name, name)


def map_allowed(entries: list[str], ws_root: Path) -> tuple[list[str], list[str]]:
    """allowed-tools → (allow 规则, 说明)。说明逐条写不生效的原因。"""
    rules: list[str] = []
    notes: list[str] = []
    for raw in entries:
        m = _ENTRY.match(raw)
        if not m:
            notes.append(f"{raw}：写法看不懂，不生效")
            continue
        tool, pattern = _tool_of(m.group(1)), (m.group(2) or "").strip()
        if tool == "bash":
            if not pattern:
                notes.append(f"{raw}：不带命令前缀的 Bash 等于放开所有命令，不生效")
                continue
            # 前缀写法（git status:*、git add *）映射成两条：恰好是这条命令，或者这条命令后面跟空格和参数。
            # 不能只写 git status*：那样 Bash(pytho:*) 会放行 python3
            prefix = pattern[:-2] if pattern.endswith(":*") else pattern[:-2] if pattern.endswith(" *") else None
            base = (prefix if prefix is not None else pattern).strip()
            head = base.split(maxsplit=1)[0] if base.split() else ""
            if not _COMMAND_NAME.fullmatch(head):
                notes.append(f"{raw}：第一个词要是具体的命令名（不是路径、不带通配），不生效")
            elif head in _RUNS_ANYTHING:
                notes.append(f"{raw}：{head} 什么都能运行，不生效")
            elif head in REPO_RUNNERS:
                notes.append(f"{raw}：{head} 会执行仓库里定义的代码（脚本、测试、构建），不生效")
            else:
                for r in ([f"allow:bash({base})", f"allow:bash({base} *)"] if prefix is not None else [f"allow:bash({base})"]):
                    if r not in rules:
                        rules.append(r)
        elif tool in ("write", "edit"):
            pat = pattern.removeprefix("./") if pattern else "*"
            if pat.startswith(("/", "~")) or ".." in Path(pat).parts:
                notes.append(f"{raw}：只能预授权工作区里的路径，不生效")
                continue
            rule = f"allow:{tool}({ws_root}/{pat})"
            if rule not in rules:
                rules.append(rule)
        elif tool in ("read", "grep", "ls"):
            notes.append(f"{raw}：工作区里本来就允许，工作区之外不预授权")
        elif tool in ("web_fetch", "web_search"):
            notes.append(f"{raw}：联网工具不接受预授权（会跳过新网址的确认），不生效")
        else:
            notes.append(f"{raw}：只接受 bash 命令前缀与工作区里的 write / edit，不生效")
    return rules, notes


def map_disallowed(entries: list[str]) -> tuple[list[str], list[str]]:
    rules: list[str] = []
    notes: list[str] = []
    for raw in entries:
        m = _ENTRY.match(raw)
        if not m:
            notes.append(f"{raw}：写法看不懂，按整个工具处理不了，忽略")
            continue
        tool, pattern = _tool_of(m.group(1)), (m.group(2) or "").strip()
        if pattern.endswith(":*"):
            pattern = pattern[:-2] + "*"
        pattern = pattern.removeprefix("./")
        rule = f"deny:{tool}({pattern})" if pattern else f"deny:{tool}"
        try:
            Rule.parse(rule, "skill")
        except ValueError:
            notes.append(f"{raw}：转换不成规则，忽略")
            continue
        if rule not in rules:
            rules.append(rule)
    return rules, notes


def rules_for(sk: Skill, ws_root: Path) -> tuple[list[str], list[str]]:
    """这次加载要装上的规则（deny 在前）与说明。"""
    deny, dnotes = map_disallowed(sk.disallowed_tools)
    if not sk.allowed_tools:
        return deny, dnotes
    if not sk.preauth:
        why = {"project": "项目技能", "extra": "额外目录里的技能"}.get(sk.source, "这个来源的技能")
        return deny, [*dnotes, f"allowed-tools（{'、'.join(sk.allowed_tools)}）不生效：{why}不能预授权"]
    allow, anotes = map_allowed(sk.allowed_tools, ws_root)
    return deny + allow, dnotes + anotes


def variables(sk: Skill, *, session_id: str, workspace: Path) -> dict[str, str]:
    v = {"CLAUDE_SKILL_DIR": str(sk.root), "FLYWHL_SKILL_DIR": str(sk.root), "CLAUDE_SESSION_ID": session_id,
         "FLYWHL_SESSION_ID": session_id, "CLAUDE_PROJECT_DIR": str(workspace)}
    if sk.plugin_root is not None:
        v["CLAUDE_PLUGIN_ROOT"] = str(sk.plugin_root)
    if sk.plugin_data is not None:
        v["CLAUDE_PLUGIN_DATA"] = str(sk.plugin_data)
    return v


def support_files(sk: Skill) -> list[str]:
    if sk.kind != "skill":
        return []
    out: list[str] = []
    root = sk.root
    stack = [(root, 0)]
    while stack and len(out) < MAX_FILES_LISTED:
        d, depth = stack.pop()
        try:
            entries = sorted(d.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for p in entries:
            if p.name.startswith(".") or (d == root and p.name == "SKILL.md"):
                continue
            if os.path.islink(p):   # os.path 的版本：读不了的条目当成不是，Python 3.12 以前 Path 的会抛 EACCES
                continue
            if os.path.isdir(p):
                if depth < 3:
                    stack.append((p, depth + 1))
            elif os.path.isfile(p):
                out.append(str(p.relative_to(root)))
                if len(out) >= MAX_FILES_LISTED:
                    break
    return sorted(out)


def load_text(sk: Skill) -> str:
    """技能文件的正文（去掉 frontmatter），并核对它还是目录扫描时的那一版：内容在扫描之后被换掉的，拒绝。"""
    from .spec import etag_of

    data = read_regular(sk.path.resolve())
    if etag_of(data) != sk.etag:
        raise SkillError(f"{sk.name} 在列出之后被改过，请重新调用一次")
    return body_of(data)


def expand(sk: Skill, arguments: str, *, session_id: str, workspace: Path, invoked: str) -> dict[str, Any]:
    """渲染一次加载：``{"text", "rules", "notes", "body_bytes"}``。``text`` 是带通道标签的正文加说明。"""
    body = render(load_text(sk), arguments, variables=variables(sk, session_id=session_id, workspace=workspace),
                  arg_names=sk.arg_names)
    data = body.encode("utf-8")
    cut = ""
    if len(data) > PIN_BYTES:
        body = data[:PIN_BYTES].decode("utf-8", errors="ignore")
        cut = f"\n\n[正文共 {len(data)} 字节，这里只放了前 {PIN_BYTES} 字节；后面的部分用 skill 的 file=\"SKILL.md\" 读取]"
    rules, notes = rules_for(sk, workspace)
    extra: list[str] = []
    files = support_files(sk)
    if files:
        more = "（只列了前 50 个）" if len(files) >= MAX_FILES_LISTED else ""
        extra.append(f"技能目录里的支持文件{more}：{'、'.join(files)}。需要时用 skill 的 file 参数读取，脚本用 bash 按绝对路径运行。")
    allow = [r.removeprefix("allow:") for r in rules if r.startswith("allow:")]
    deny = [r.removeprefix("deny:") for r in rules if r.startswith("deny:")]
    if allow:
        extra.append(f"预授权到下一条用户消息为止：{'、'.join(allow)}（只是免去询问，deny 规则、人工门、污点升级照旧）。")
    if deny:
        extra.append(f"到下一条用户消息为止不能使用：{'、'.join(deny)}。")
    extra += [f"说明：{n}" for n in notes]
    extra += [f"不支持的字段：{u}" for u in sk.unsupported]
    text = skill_block(sk, body + cut, invoked=invoked)
    if extra:
        # 说明里带着 frontmatter 原值（allowed-tools、agent……）、仓库里的文件名和映射出来的规则模式：每条压成一行，
        # 整段过 quote_channel。skill 的结果在 shape_tool_result 里不再统一转义，这里不处理，项目技能就能在
        # </skill> 之后伪造一段 <skills-context> 或别的通道标签
        text += "\n" + quote_channel("\n".join(one_line(x, 2000) for x in extra))
    return {"text": text, "rules": rules, "notes": notes, "body_bytes": len(data)}


def refuse_reason(cat: Catalog, name: str, *, by: str) -> str:
    sk = cat.lookup(name)
    if sk is None:
        hint = cat.suggest(name)
        return f"没有名为 {name} 的技能" + (f"，你是不是想用 {'、'.join(hint)}（插件技能要写全名）" if hint else "")
    if sk.error:
        return f"技能 {name} 读不了：{sk.error}"
    if sk.shadowed_by:
        return f"技能 {name} 被 {sk.shadowed_by} 遮住了"
    if sk.disabled:
        return f"技能 {name} 已停用：{sk.disabled}"
    if by == "model" and not sk.model_invocable:
        return f"技能 {name} 设了 disable-model-invocation，只能由用户用 /{name} 调用"
    if by == "user" and not sk.user_invocable:
        return f"技能 {name} 设了 user-invocable: false，不能用 /{name} 调用"
    return ""


HUMAN_INPUTS = ("prompt", "steer", "follow_up")


def active_rules(messages: list[Any]) -> list[tuple[str, str | None]]:
    """最后一条人的输入之后装上的技能规则（skill 结果、/名字 调用）及装上它的插件 id（不是插件技能为 None）：
    暂停、崩溃恢复时据此重建。只看人的输入：SKILL、REMINDER、RESUME_NOTE 也是 user 角色，但它们不是“下一条用户消息”。
    同一条规则有非插件的技能也装过，就不归插件：插件停用时它照样有效。"""
    out: dict[str, str | None] = {}
    for m in messages:
        kind = (m.meta or {}).get("kind") if m.role == "user" else None
        if kind in HUMAN_INPUTS:
            out = {}
            continue
        if kind == "skill":
            rules, owner = (m.meta or {}).get("rules") or [], (m.meta or {}).get("plugin")
        elif m.role == "tool" and m.tool_name == "skill" and not m.is_error:
            rules, owner = (m.details or {}).get("skill_rules") or [], (m.details or {}).get("skill_plugin")
        else:
            continue
        for r in rules:
            out[r] = owner if out.get(r, owner) is not None else None
    return list(out.items())


class SkillTool(Tool):
    """加载技能。清单在会话开头的 <skills-context> 里；正文、支持文件经这个工具取。"""

    name = "skill"
    effect = Effect.READ
    description = ("加载一个技能，返回它的完整说明：任务和 <skills-context> 里某个技能的描述对得上时先调用它，再按说明执行。"
                   "name 写清单里的名字（插件技能写 插件:名字）；arguments 是要传给技能的参数，可省略；"
                   "file 读技能目录里的支持文件（相对路径，如 reference.md、scripts/run.py），这时不重新加载正文。")
    parameters = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "技能名，例如 pdf 或 my-plugin:review"},
            "arguments": {"type": "string", "description": "传给技能的参数（按 shell 规则切分为 $0、$1……）"},
            "file": {"type": "string", "description": "技能目录里的支持文件（相对路径）"},
        },
        "required": ["name"],
        "additionalProperties": False,
    }

    def permission_target(self, args: dict[str, Any]) -> str:
        return str(args.get("name") or "")

    def describe_call(self, args: dict[str, Any]) -> str:
        f = f" · {args['file']}" if args.get("file") else ""
        return f"加载技能 {args.get('name', '')}{f}"

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        h, rc = ctx.harness, ctx.run
        if h is None or rc is None:
            return ToolResult.error("skill 工具需要运行时")
        name = str(args.get("name") or "").strip().lstrip("/")
        cat: Catalog = h.skill_catalog(ctx.workspace.root)
        sk = cat.get(name)
        why = refuse_reason(cat, name, by="model")
        if why:
            return ToolResult.error(why)
        assert sk is not None
        seen = ((h.store.get_session(rc.session_id).meta or {}).get("skills") or {}).get("seen") or {}
        if name in seen and seen[name][0] != sk.source:
            return ToolResult.error(f"清单里的 {name} 来自{SOURCE_LABEL.get(seen[name][0], seen[name][0])}，现在解析到的是"
                                    f"{SOURCE_LABEL.get(sk.source, sk.source)}技能：已拒绝，清单会在下次运行时更新")
        if args.get("file"):
            return self._file(sk, str(args["file"]), rc)
        arguments = str(args.get("arguments") or "")
        if (prev := self._loaded(rc, sk, arguments)) is not None:
            # 正文省掉，规则照常下发：上一次装上的预授权可能已经随用户的新消息清掉了
            rules, _ = rules_for(sk, ctx.workspace.root)
            return ToolResult(f"技能 {name} 已经加载过（内容没变，见前面 {prev} 的结果），按其中的说明继续。",
                              details={"skill": name, "skill_dup": True, "skill_rules": rules, "skill_plugin": sk.plugin})
        try:
            out = expand(sk, arguments, session_id=rc.session_id, workspace=ctx.workspace.root, invoked="model")
        except (OSError, SkillError) as e:
            return ToolResult.error(f"读不了技能 {name}：{e}")
        from .catalog import record_use

        record_use(name)
        untrusted = sk.source == "project" and not sk.trusted
        return ToolResult(out["text"], details={"skill": name, "skill_source": sk.source, "skill_etag": sk.etag,
                                                "skill_args": arguments, "skill_block": True, "skill_rules": out["rules"],
                                                "skill_plugin": sk.plugin, "trusted": sk.trusted}, tainted=untrusted)

    @staticmethod
    def _loaded(rc: Any, sk: Skill, arguments: str) -> str | None:
        """当前上下文里（最近一次压缩之后）已经有同名、同内容、同参数的加载结果：返回那次调用的 ID。"""
        for m in reversed(rc.log.context().messages):
            d = (m.details or {}) if m.role == "tool" else {}
            if d.get("skill_block") and d.get("skill") == sk.name and d.get("skill_etag") == sk.etag \
                    and d.get("skill_args", "") == arguments and not m.is_error:
                return m.tool_call_id or "?"
        return None

    def _file(self, sk: Skill, rel: str, rc: Any) -> ToolResult:
        if sk.kind != "skill":
            return ToolResult.error(f"{sk.name} 是单文件命令，没有支持文件")
        rel = rel.strip().removeprefix("./")
        if not rel or rel.startswith(("/", "~")) or ".." in Path(rel).parts:
            return ToolResult.error("file 要写技能目录里的相对路径")
        p = sk.root / rel
        if sk.source == "plugin" or sk.source == "project":
            cur = p   # 插件里不允许链接；项目技能的链接不能出技能目录（下面统一按 resolve 后的位置核对）
            while cur != sk.root and cur != cur.parent:
                if cur.is_symlink() and sk.source == "plugin":
                    return ToolResult.error(f"{rel} 是链接：插件里不读链接")
                cur = cur.parent
        try:
            real = p.resolve(strict=True)
        except (OSError, RuntimeError):
            return ToolResult.error(f"技能目录里没有 {rel}")
        root = sk.root.resolve()
        if not (real == root or root in real.parents):
            return ToolResult.error(f"{rel} 指向技能目录之外，不读")
        if (why := sensitivity(real)) is not None:
            return ToolResult.error(f"{rel} 是敏感位置（{why}），不读")
        from ..tools.fs import ReadTool

        perm = rc.permissions.evaluate(ReadTool(), {"path": str(real)}, tainted=False, grants=(), session=rc.session_id)
        if perm.decision.value == "deny":
            return ToolResult.error(f"{rel} 被权限规则拒绝读取：{perm.reason}")
        try:
            data = read_regular(real, 10 * 1024 * 1024)
        except (OSError, SkillError) as e:
            return ToolResult.error(f"读不了 {rel}：{e}")
        if b"\x00" in data[:8192]:
            return ToolResult.error(f"{rel} 是二进制文件，不读；脚本用 bash 按绝对路径运行")
        text = data[:FILE_BYTES].decode("utf-8", errors="replace")
        more = f"\n\n[文件共 {len(data)} 字节，这里只放了前 {FILE_BYTES} 字节]" if len(data) > FILE_BYTES else ""
        from ..prompts import quote_channel

        untrusted = sk.source == "project" and not sk.trusted
        return ToolResult(f"{sk.name} · {rel}（{real}）\n\n{quote_channel(text)}{more}",
                          details={"skill": sk.name, "skill_file": rel}, tainted=untrusted)


__all__ = ["CC_TOOLS", "HUMAN_INPUTS", "PIN_BYTES", "active_rules", "REPO_RUNNERS", "SkillTool", "expand", "map_allowed", "map_disallowed", "refuse_reason",
           "rules_for", "split_args", "support_files", "variables"]
