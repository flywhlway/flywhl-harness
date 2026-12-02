"""SKILL.md：frontmatter 解析、字段校验与正文渲染。

格式遵循 Agent Skills 开放规范，字段按 Claude Code 的扩展理解（调研见 docs/reference/claude-code-skills-plugins.md）：

- **frontmatter 是 YAML 的一个子集**：标量（普通、单引号、双引号）、块标量（``|`` ``>``）、多行普通标量、行内与块列表、
  嵌套映射。不引入 YAML 库：核心包只依赖 httpx、fastapi、uvicorn；常见写法都覆盖到了，解析不了的技能列出错误、不进清单；
- **重复的键直接报错**：``disable-model-invocation: true`` 后面再写一个 ``false``，人看前一个，程序取后一个，正好可以藏东西；
- **取值一律先当字符串**，布尔、列表在字段层按需转换：``on``、``yes`` 这类 YAML 1.1 的布尔写法照样认；
- **正文渲染**：参数按 Claude Code 的规则替换（下标从 0 开始、按 shell 规则切分、参数原样插入不再展开、``\\$1`` 转义）；
  `` !`命令` `` 与 ```` ```! ```` 块 **不执行**，换成一句“需要这条命令的输出就用 bash 运行”：加载技能就执行命令，
  等于绕开 bash 的审批和系统沙箱。
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAX_SKILL_BYTES = 256 * 1024      # SKILL.md 本身的上限（规范建议正文不超过 500 行）
MAX_FRONTMATTER = 16 * 1024
MAX_DESCRIPTION = 1024            # 开放规范的上限；Claude Code 在清单里按 1,536 截断
MAX_NAME = 64
NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

# 认识、并且实现了的字段
KNOWN = frozenset({
    "name", "description", "when_to_use", "argument-hint", "arguments", "disable-model-invocation", "user-invocable",
    "allowed-tools", "disallowed-tools", "context", "agent", "license", "compatibility", "metadata", "version",
})
# 认识、但 flywhl 不支持的字段：页面上标出来，不悄悄当成生效
UNSUPPORTED = {
    "model": "不在技能里切换模型",
    "effort": "不在技能里切换思考强度",
    "hooks": "技能自带的 hooks 不运行：它们常是这个技能的护栏，所以带 hooks 的技能默认停用（skills.ignore_hooks 可以点名放行）",
    "paths": "不按文件路径条件激活，技能一直列在清单里",
    "shell": "不执行 ! 注入，也就用不到 shell",
    "background": "fork 的技能总在前台执行",
}

READ_ONLY_AGENTS = frozenset({"explore", "plan"})   # Claude Code 内置的只读子代理：技能按它们的工具集收紧
# context: fork 能认的 agent：内置的三个。自定义子代理（.claude/agents/）的工具限制在 flywhl 里不存在，
# 配了它的技能停用，不能悄悄换成不受限的执行
KNOWN_AGENTS = READ_ONLY_AGENTS | {"general-purpose"}
_INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\U000e0000-\U000e007f]")


class SkillError(ValueError):
    """技能文件读不了或格式不对。"""


class FrontmatterError(SkillError):
    def __init__(self, line: int, msg: str):
        super().__init__(f"frontmatter 第 {line} 行：{msg}")
        self.line = line


def strip_invisible(text: str) -> str:
    """零宽、双向控制、Unicode tag 字符：人在审批框和页面里看不见，模型照样读得到，能把一段话藏起来。"""
    return _INVISIBLE.sub("", text)


def etag_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


# ====================================================================== frontmatter
def split_frontmatter(text: str) -> tuple[str | None, str, int]:
    """(frontmatter 原文, 正文, 正文起始行号)。没有 frontmatter 时第一项是 None。"""
    text = text.lstrip("\ufeff").replace("\r\n", "\n")
    if not text.startswith("---\n") and text.rstrip() != "---":
        return None, text, 1
    lines = text.split("\n")
    for i in range(1, len(lines)):
        if lines[i].rstrip() in ("---", "..."):
            return "\n".join(lines[1:i]), "\n".join(lines[i + 1:]), i + 2
    raise FrontmatterError(1, "frontmatter 没有结束的 ---")


_KEY = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9_.-]*)[ \t]*:(?:[ \t]+(.*))?$")
_BLOCK = re.compile(r"^([|>])([+-]?)$")
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "0": "\0", "\\": "\\", '"': '"', "/": "/", " ": " ", "e": "\x1b", "a": "\a",
            "b": "\b", "f": "\f", "v": "\v"}


def parse_yaml(text: str) -> dict[str, Any]:
    """YAML 子集。见模块注释；不认识的写法抛 ``FrontmatterError``（带行号）。"""
    if len(text.encode("utf-8")) > MAX_FRONTMATTER:
        raise FrontmatterError(1, f"frontmatter 超过 {MAX_FRONTMATTER // 1024}KB")
    p = _Parser(text)
    out = p.mapping(0)
    p.skip_blank()
    if p.i < len(p.lines):
        raise FrontmatterError(p.i + 1, "缩进不对齐")
    return out


class _Parser:
    def __init__(self, text: str):
        self.lines = text.replace("\r\n", "\n").split("\n")
        self.i = 0

    # ---- 工具
    @staticmethod
    def indent(line: str) -> int:
        n = len(line) - len(line.lstrip(" "))
        if line[n:n + 1] == "\t":
            raise ValueError("tab")
        return n

    def ind(self, j: int) -> int:
        try:
            return self.indent(self.lines[j])
        except ValueError:
            raise FrontmatterError(j + 1, "缩进里不能有 tab") from None

    @staticmethod
    def blank(line: str) -> bool:
        s = line.strip()
        return not s or s.startswith("#")

    def skip_blank(self) -> None:
        while self.i < len(self.lines) and self.blank(self.lines[self.i]):
            self.i += 1

    def next_content(self, j: int) -> int | None:
        while j < len(self.lines):
            if not self.blank(self.lines[j]):
                return j
            j += 1
        return None

    # ---- 结构
    def mapping(self, indent: int) -> dict[str, Any]:
        out: dict[str, Any] = {}
        while True:
            self.skip_blank()
            if self.i >= len(self.lines):
                return out
            ind = self.ind(self.i)
            if ind < indent:
                return out
            if ind > indent:
                raise FrontmatterError(self.i + 1, "缩进不对齐")
            m = _KEY.match(self.lines[self.i][ind:])
            if not m:
                raise FrontmatterError(self.i + 1, "应该是“键: 值”")
            key = m.group(1)
            if key in out:
                raise FrontmatterError(self.i + 1, f"键 {key} 重复了")
            self.i += 1
            out[key] = self.value((m.group(2) or "").strip(), ind, self.i)

    def sequence(self, indent: int) -> list[Any]:
        items: list[Any] = []
        while True:
            self.skip_blank()
            if self.i >= len(self.lines) or self.ind(self.i) != indent:
                return items
            s = self.lines[self.i][indent:]
            if not (s == "-" or s.startswith("- ")):
                return items
            rest = s[1:].lstrip(" ")
            col = indent + len(s) - len(rest)
            if rest and _KEY.match(rest) and not rest.startswith(("'", '"')):
                self.lines[self.i] = " " * col + rest   # "- key: v"：这一项是个映射，第一个键就在这一行
                items.append(self.mapping(col))
                continue
            self.i += 1
            items.append(self.value(rest.strip(), indent, self.i))

    def value(self, rest: str, ind: int, lineno: int) -> Any:
        if rest == "" or rest.startswith("#"):
            j = self.next_content(self.i)
            if j is None:
                return ""
            child = self.ind(j)
            s = self.lines[j].strip()
            if child == ind and (s == "-" or s.startswith("- ")):   # "key:\n- a"：列表可以和键对齐
                self.i = j
                return self.sequence(ind)
            if child <= ind:
                return ""
            self.i = j
            if s == "-" or s.startswith("- "):
                return self.sequence(child)
            if _KEY.match(s):
                return self.mapping(child)
            return self.plain_lines(child, ind)
        if m := _BLOCK.match(rest):
            return self.block(m.group(1), m.group(2), ind)
        if rest[0] == '"':
            return self.double(rest, ind, lineno)
        if rest[0] == "'":
            return self.single(rest, ind, lineno)
        if rest[0] == "[":
            return self.flow_seq(rest, ind, lineno)
        if rest[0] == "{":
            return self.flow_map(rest, lineno)
        if rest[0] in "&*!%@`":
            raise FrontmatterError(lineno, f"不支持以 {rest[0]} 开头的 YAML 写法（锚点、别名、标签），请加引号")
        parts = [_strip_comment(rest)]
        while self.i < len(self.lines):   # 普通标量的续行：比键缩进得更深
            line = self.lines[self.i]
            if not line.strip():
                parts.append("")
                self.i += 1
                continue
            if self.ind(self.i) <= ind or line.strip().startswith("#"):
                break
            parts.append(_strip_comment(line.strip()))
            self.i += 1
        while parts and parts[-1] == "":
            parts.pop()
        return _fold(parts)

    def plain_lines(self, child: int, ind: int) -> str:
        parts: list[str] = []
        while self.i < len(self.lines):
            line = self.lines[self.i]
            if not line.strip():
                parts.append("")
                self.i += 1
                continue
            if self.ind(self.i) <= ind:
                break
            parts.append(_strip_comment(line.strip()))
            self.i += 1
        while parts and parts[-1] == "":
            parts.pop()
        return _fold(parts)

    def block(self, style: str, chomp: str, ind: int) -> str:
        body: list[str] = []
        block_ind: int | None = None
        while self.i < len(self.lines):
            line = self.lines[self.i]
            if not line.strip():
                body.append("")
                self.i += 1
                continue
            n = self.ind(self.i)
            if n <= ind:
                break
            block_ind = n if block_ind is None else block_ind
            if n < block_ind:
                break
            body.append(line[block_ind:])
            self.i += 1
        trailing = 0
        while body and body[-1] == "":
            body.pop()
            trailing += 1
        if style == "|":
            text = "\n".join(body)
        else:   # 折叠：相邻非空行合成一行，空行是换行
            text = _fold(body)
        if chomp == "-" or not body:
            return text
        return text + "\n" + ("\n" * trailing if chomp == "+" else "")

    def _gather(self, rest: str, ind: int, close: str, lineno: int) -> str:
        """引号与流式结构可以跨行：一直读到闭合为止。"""
        text = rest
        while not _closed(text, close) and self.i < len(self.lines):
            nxt = self.lines[self.i]
            if nxt.strip() and self.ind(self.i) <= ind and close in ("]", "}"):
                break
            text += "\n" + nxt.strip()
            self.i += 1
        if not _closed(text, close):
            raise FrontmatterError(lineno, f"没有找到闭合的 {close}")
        return text

    def double(self, rest: str, ind: int, lineno: int) -> str:
        text = self._gather(rest, ind, '"', lineno)
        out, k = [], 1
        while k < len(text):
            c = text[k]
            if c == "\\":
                k += 1
                e = text[k] if k < len(text) else ""
                if e in _ESCAPES:
                    out.append(_ESCAPES[e])
                elif e == "\n":
                    pass   # 行尾的反斜杠：续行，不插空格
                elif e in "xuU":
                    width = {"x": 2, "u": 4, "U": 8}[e]
                    code = text[k + 1:k + 1 + width]
                    try:
                        out.append(chr(int(code, 16)))
                    except ValueError:
                        raise FrontmatterError(lineno, f"双引号里的 \\{e} 转义不对") from None
                    k += width
                else:
                    raise FrontmatterError(lineno, f"双引号里不认识的转义 \\{e}")
            elif c == '"':
                tail = text[k + 1:].strip()
                if tail and not tail.startswith("#"):
                    raise FrontmatterError(lineno, "引号后面还有内容")
                return _fold_newlines("".join(out))
            else:
                out.append(c)
            k += 1
        raise FrontmatterError(lineno, '没有找到闭合的 "')   # pragma: no cover - _gather 已经保证闭合

    def single(self, rest: str, ind: int, lineno: int) -> str:
        text = self._gather(rest, ind, "'", lineno)
        body, k = [], 1
        while k < len(text):
            if text[k] == "'":
                if text[k + 1:k + 2] == "'":
                    body.append("'")
                    k += 2
                    continue
                tail = text[k + 1:].strip()
                if tail and not tail.startswith("#"):
                    raise FrontmatterError(lineno, "引号后面还有内容")
                return _fold_newlines("".join(body))
            body.append(text[k])
            k += 1
        raise FrontmatterError(lineno, "没有找到闭合的 '")   # pragma: no cover

    def flow_seq(self, rest: str, ind: int, lineno: int) -> list[Any]:
        text = self._gather(rest, ind, "]", lineno).strip()
        inner = text[1:text.rindex("]")]
        return [_flow_scalar(x, lineno) for x in _split_flow(inner, lineno) if x.strip()]

    def flow_map(self, rest: str, lineno: int) -> dict[str, Any]:
        if not _closed(rest, "}"):
            raise FrontmatterError(lineno, "行内映射要写在一行里")
        inner = rest.strip()[1:rest.strip().rindex("}")]
        out: dict[str, Any] = {}
        for part in _split_flow(inner, lineno):
            if not part.strip():
                continue
            k, sep, v = part.partition(":")
            if not sep:
                raise FrontmatterError(lineno, "行内映射的每一项都要写成 键: 值")
            out[_flow_scalar(k, lineno)] = _flow_scalar(v, lineno)
        return out


def _closed(text: str, close: str) -> bool:
    """引号、括号是否已经闭合（只看闭合符本身，引号里的括号不算）。"""
    if close in ('"', "'"):
        k, n = 1, len(text)
        while k < n:
            c = text[k]
            if close == '"' and c == "\\":
                k += 2
                continue
            if c == close:
                if close == "'" and text[k + 1:k + 2] == "'":
                    k += 2
                    continue
                return True
            k += 1
        return False
    depth, quote = 0, ""
    for c in text:
        if quote:
            if c == quote:
                quote = ""
        elif c in "\"'":
            quote = c
        elif c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
            if depth == 0:
                return True
    return False


def _split_flow(inner: str, lineno: int) -> list[str]:
    parts, cur, depth, quote = [], [], 0, ""
    for c in inner:
        if quote:
            cur.append(c)
            if c == quote:
                quote = ""
            continue
        if c in "\"'":
            quote = c
        elif c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
        if c == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
            continue
        cur.append(c)
    parts.append("".join(cur))
    if depth or quote:
        raise FrontmatterError(lineno, "行内列表的括号或引号没有闭合")
    return parts


def _flow_scalar(text: str, lineno: int) -> Any:
    s = text.strip().replace("\n", " ")
    if s.startswith("["):
        return [_flow_scalar(x, lineno) for x in _split_flow(s[1:s.rindex("]")], lineno) if x.strip()]
    if len(s) >= 2 and s[0] == s[-1] == '"':
        p = _Parser("")
        return p.double(s, 0, lineno)
    if len(s) >= 2 and s[0] == s[-1] == "'":
        return s[1:-1].replace("''", "'")
    return s


def _strip_comment(s: str) -> str:
    """普通标量里，前面有空白的 # 开始是注释。"""
    m = re.search(r"\s#", s)
    return (s[:m.start()] if m else s).rstrip()


def _fold(parts: list[str]) -> str:
    """YAML 折叠：相邻的非空行用空格连起来，空行变成换行。"""
    out: list[str] = []
    for p in parts:
        if p == "":
            out.append("\n")
        elif out and out[-1] != "\n":
            out.append(" " + p)
        else:
            out.append(p)
    return "".join(out).strip()


def _fold_newlines(s: str) -> str:
    return _fold([x.strip() for x in s.split("\n")]) if "\n" in s else s


# ====================================================================== 字段
def as_bool(v: Any, default: Any) -> Any:
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("true", "yes", "on", "1"):
        return True
    if s in ("false", "no", "off", "0"):
        return False
    return default


def tool_list(v: Any) -> list[str]:
    """``allowed-tools``：YAML 列表，或者用空格、逗号分隔的字符串。括号里的空格不算分隔（``Bash(git add *)``）。"""
    if v in (None, ""):
        return []
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    out, cur, depth = [], [], 0
    for c in str(v):
        if c == "(":
            depth += 1
        elif c == ")":
            depth = max(0, depth - 1)
        if depth == 0 and (c.isspace() or c == ","):
            if cur:
                out.append("".join(cur))
                cur = []
            continue
        cur.append(c)
    if cur:
        out.append("".join(cur))
    return out


def word_list(v: Any) -> list[str]:
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    return [x for x in re.split(r"[\s,]+", str(v or "")) if x]


@dataclass
class Skill:
    """一个可调用的技能（或旧式命令文件）。``name`` 是调用名：插件技能写作 ``插件:名字``。"""

    name: str
    base: str
    source: str                 # user | extra | project | plugin
    trusted: bool               # 来源可信：用户自己的、确认过的插件；项目技能跟随工作区信任
    path: Path                  # SKILL.md（或 commands/x.md）
    root: Path                  # 技能目录：支持文件只能在它里面
    description: str = ""
    when_to_use: str = ""
    kind: str = "skill"         # skill | command
    plugin: str | None = None   # 插件 id（名字@市场）
    plugin_root: Path | None = None
    plugin_data: Path | None = None
    model_invocable: bool = True
    user_invocable: bool = True
    allowed_tools: list[str] = field(default_factory=list)
    disallowed_tools: list[str] = field(default_factory=list)
    fork: bool = False
    agent: str = ""
    argument_hint: str = ""
    arg_names: list[str] = field(default_factory=list)
    etag: str = ""
    warnings: list[str] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)
    error: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    has_hooks: bool = False
    preauth: bool = False            # allowed-tools 是否生效：用户技能与确认过的插件技能
    shadowed_by: str | None = None   # 被同名的更高优先级技能遮蔽：调用不到
    disabled: str | None = None      # 停用的原因（配置、插件状态）

    @property
    def usable(self) -> bool:
        return self.error is None and self.shadowed_by is None and self.disabled is None

    def summary(self) -> dict[str, Any]:
        return {
            "name": self.name, "base": self.base, "source": self.source, "trusted": self.trusted, "kind": self.kind,
            "path": str(self.path), "root": str(self.root), "description": self.description, "when_to_use": self.when_to_use,
            "plugin": self.plugin, "model_invocable": self.model_invocable, "user_invocable": self.user_invocable,
            "allowed_tools": self.allowed_tools, "disallowed_tools": self.disallowed_tools, "fork": self.fork,
            "agent": self.agent, "argument_hint": self.argument_hint, "etag": self.etag, "warnings": self.warnings,
            "unsupported": self.unsupported,
            "has_hooks": self.has_hooks, "preauth": self.preauth, "error": self.error, "shadowed_by": self.shadowed_by, "disabled": self.disabled,
            "license": str(self.meta.get("license", "")) if self.meta.get("license") else "",
        }


def read_regular(p: Path, limit: int = MAX_SKILL_BYTES) -> bytes:
    """只读普通文件、不跟随软链接、有大小上限。O_NONBLOCK：FIFO 不等写入端、立刻打开，再按不是普通文件拒绝——
    阻塞打开的话，不可信仓库里放一个名叫 SKILL.md 的 FIFO 就能把技能发现连同会话一起卡住。普通文件不受它影响。"""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(p, flags)
    except OSError as e:
        if isinstance(e, FileNotFoundError):
            raise
        if p.is_symlink():
            raise SkillError(f"{p.name} 是软链接，不读") from None
        raise SkillError(f"读不了 {p.name}：{e.strerror}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SkillError(f"{p.name} 不是普通文件")
        if st.st_size > limit:
            raise SkillError(f"{p.name} 超过 {limit // 1024}KB")
        with os.fdopen(fd, "rb", closefd=False) as f:
            return f.read(limit + 1)
    finally:
        os.close(fd)


def _first_line(body: str) -> str:
    for line in body.split("\n"):
        s = line.strip().lstrip("#").strip()
        if s:
            return s
    return ""


def parse_skill(data: bytes, *, path: Path, root: Path, source: str, trusted: bool, kind: str = "skill",
                dir_name: str | None = None, namespace: str | None = None) -> Skill:
    """从文件内容构造 ``Skill``。解析失败时 ``error`` 有说明，别的字段尽量填上（页面上要列出来）。"""
    base_guess = (dir_name or path.stem).lower()
    sk = Skill(name=base_guess, base=base_guess, source=source, trusted=trusted, path=path, root=root, kind=kind,
               etag=etag_of(data))
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        sk.error = "不是 UTF-8 文本"
        return sk
    try:
        fm, body, _ = split_frontmatter(text)
        meta = parse_yaml(fm) if fm is not None else {}
    except FrontmatterError as e:
        sk.error = str(e)
        return sk
    sk.meta = meta
    raw_name = str(meta.get("name") or "").strip()
    if kind == "command" or not raw_name:   # 命令文件的名字就是文件名（Claude Code 的命令不支持 name 字段）
        name = base_guess
    else:
        name = raw_name
    if not (NAME_RE.match(name) and len(name) <= MAX_NAME):
        fallback = base_guess
        if NAME_RE.match(fallback) and len(fallback) <= MAX_NAME:
            sk.warnings.append(f"名字 {name!r} 不合规范（小写字母、数字、短横线，最多 {MAX_NAME} 个字符），改用目录名 {fallback}")
            name = fallback
        else:
            sk.error = f"名字 {name!r} 不合规范：只能用小写字母、数字、短横线，最多 {MAX_NAME} 个字符"
            return sk
    if raw_name and dir_name and raw_name != dir_name and name == raw_name:
        sk.warnings.append(f"名字 {raw_name} 与目录名 {dir_name} 不一致（规范要求一致），按名字调用")
    sk.base = name
    sk.name = f"{namespace}:{name}" if namespace else name
    desc = " ".join(strip_invisible(str(meta.get("description") or "")).split())
    if not desc:
        desc = strip_invisible(_first_line(body))
        if desc:
            sk.warnings.append("没有 description，用正文第一行代替")
    if len(desc) > MAX_DESCRIPTION:
        sk.warnings.append(f"description 超过 {MAX_DESCRIPTION} 个字符，清单里只放前面的部分")
        desc = desc[:MAX_DESCRIPTION]
    sk.description = desc
    sk.when_to_use = " ".join(strip_invisible(str(meta.get("when_to_use") or "")).split())[:MAX_DESCRIPTION]
    # 安全相关的开关取值不认识时往严处走：disable-model-invocation 按 true，user-invocable 按 false
    for key, default in (("disable-model-invocation", True), ("user-invocable", False)):
        if key in meta and as_bool(meta[key], None) is None:
            sk.warnings.append(f"{key}: {meta[key]!r} 不是布尔值，按 {str(default).lower()} 处理")
    sk.model_invocable = not as_bool(meta.get("disable-model-invocation", False), True)
    sk.user_invocable = as_bool(meta.get("user-invocable", True), False)
    sk.allowed_tools = tool_list(meta.get("allowed-tools"))
    sk.disallowed_tools = tool_list(meta.get("disallowed-tools"))
    ctx = str(meta.get("context") or "").strip()
    if ctx == "fork":
        sk.fork = True
    elif ctx:
        sk.warnings.append(f"context: {ctx} 不认识（只支持 fork），按在当前对话里执行处理")
    sk.agent = str(meta.get("agent") or "").strip()
    sk.argument_hint = " ".join(str(meta.get("argument-hint") or "").split())[:200]
    sk.arg_names = [a for a in word_list(meta.get("arguments")) if re.fullmatch(r"[a-z_][a-z0-9_]*", a)]
    sk.unsupported = [f"{k}：{why}" for k, why in UNSUPPORTED.items() if k in meta]
    sk.has_hooks = "hooks" in meta
    if sk.fork:
        sk.unsupported.append("context: fork：不另起子代理，在当前对话里执行")
    if sk.agent:
        ro = sk.agent.lower() in READ_ONLY_AGENTS
        sk.unsupported.append(f"agent: {sk.agent}：没有子代理类型" + ("，按只读执行（本次加载期间不能 write、edit）" if ro else ""))
        if ro:
            sk.disallowed_tools = [*sk.disallowed_tools, *(t for t in ("Write", "Edit") if t not in sk.disallowed_tools)]
    return sk


def body_of(data: bytes) -> str:
    """技能正文（去掉 frontmatter、不可见字符）。"""
    _, body, _ = split_frontmatter(data.decode("utf-8"))
    return strip_invisible(body).strip("\n")


# ====================================================================== 渲染
_SHELL_FENCE = re.compile(r"^```!\s*\n(.*?)^```\s*$", re.M | re.S)
_SHELL_INLINE = re.compile(r"!`([^`\n]+)`")
_ARG = re.compile(r"(\\*)\$(ARGUMENTS\[(\d+)\]|ARGUMENTS|(\d+)|([a-z_][a-z0-9_]*))")
_VAR = re.compile(r"\$\{([A-Z][A-Z0-9_]*)\}")


def _no_shell(cmd: str) -> str:
    """中性的引用：不写“请用 bash 运行”，那等于 harness 替技能作者的命令背书。"""
    return f"[原文此处要在加载技能时插入命令 `{cmd.strip()}` 的输出。flywhl 不在加载技能时执行命令，这里没有输出]"


def split_args(arguments: str) -> list[str]:
    try:
        return shlex.split(arguments)
    except ValueError:   # 引号没配对：退回按空白切
        return arguments.split()


def render(body: str, arguments: str = "", *, variables: dict[str, str] | None = None,
           arg_names: list[str] | None = None) -> str:
    """按 Claude Code 的规则替换参数与变量，处理 ``!`` 注入。参数只替换一次，参数值里的 ``$1`` 原样保留。"""
    text = _SHELL_FENCE.sub(lambda m: _no_shell(" ; ".join(x for x in m.group(1).splitlines() if x.strip())), body)
    text = _SHELL_INLINE.sub(lambda m: _no_shell(m.group(1)), text)
    vars_ = variables or {}
    text = _VAR.sub(lambda m: vars_.get(m.group(1), m.group(0)), text)   # 变量先替换：参数里的 ${…} 不展开
    args = split_args(arguments) if arguments else []
    names = arg_names or []
    used = False

    def sub(m: re.Match[str]) -> str:
        nonlocal used
        slashes, token = m.group(1), m.group(2)
        if m.group(5) is not None and m.group(5) not in names:
            return m.group(0)   # 不是声明过的参数名：$PATH 这类原样保留
        if len(slashes) == 1:
            return f"${token}"   # 单个反斜杠：转义，去掉反斜杠
        used = True
        if token == "ARGUMENTS":
            val = arguments
        elif m.group(3) is not None or m.group(4) is not None:
            k = int(m.group(3) if m.group(3) is not None else m.group(4))
            val = args[k] if k < len(args) else ""
        else:
            k = names.index(m.group(5))
            val = args[k] if k < len(args) else ""
        return slashes + val

    text = _ARG.sub(sub, text)
    if arguments.strip() and not used:
        text = f"{text.rstrip()}\n\nARGUMENTS: {arguments.strip()}"
    return text
