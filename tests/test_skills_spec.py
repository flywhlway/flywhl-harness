"""SKILL.md 的 frontmatter 解析、字段校验与正文渲染。"""

from __future__ import annotations

from pathlib import Path

import pytest

from flywhl_harness.skills.spec import (
    FrontmatterError, parse_skill, parse_yaml, render, split_frontmatter, strip_invisible, tool_list,
)


def _skill(text: str, *, d: str = "demo", kind: str = "skill", ns: str | None = None):
    p = Path("/x") / d / "SKILL.md"
    return parse_skill(text.encode(), path=p, root=p.parent, source="user", trusted=True, kind=kind, dir_name=d,
                       namespace=ns)


# ---------------------------------------------------------------------- YAML 子集
def test_scalars_and_quotes():
    y = parse_yaml('a: plain text  # 注释\nb: "q \\"x\\" \\u4e2d"\nc: \'it\'\'s # 不是注释\'\nd:\ne: 12\n')
    assert y == {"a": "plain text", "b": 'q "x" 中', "c": "it's # 不是注释", "d": "", "e": "12"}


def test_block_scalars_and_chomping():
    y = parse_yaml("a: |\n  第一行\n    缩进\n\n  末行\nb: >-\n  折叠\n  成一行\n\n  新段\nc: |+\n  保留\n\nd: x\n")
    assert y["a"] == "第一行\n  缩进\n\n末行\n"
    assert y["b"] == "折叠 成一行\n新段"
    assert y["c"] == "保留\n\n"
    assert y["d"] == "x"


def test_multiline_plain_scalar():
    y = parse_yaml("description: 第一行\n  第二行\n  第三行\nname: n\n")
    assert y == {"description": "第一行 第二行 第三行", "name": "n"}


def test_sequences_and_mappings():
    y = parse_yaml("t: [Read, 'Bash(git *)', \"x, y\"]\nl:\n  - a\n  - b c\nm:\n- k: 1\n  v: 2\n- k: 3\nn:\n  x: 1\n  y:\n    z: 2\n"
                   "f: {a: 1, b: 'c'}\n")
    assert y["t"] == ["Read", "Bash(git *)", "x, y"]
    assert y["l"] == ["a", "b c"]
    assert y["m"] == [{"k": "1", "v": "2"}, {"k": "3"}]
    assert y["n"] == {"x": "1", "y": {"z": "2"}}
    assert y["f"] == {"a": "1", "b": "c"}


def test_multiline_flow_and_quotes():
    y = parse_yaml('t: [a,\n  b]\ns: "跨\n  行"\n')
    assert y == {"t": ["a", "b"], "s": "跨 行"}


@pytest.mark.parametrize("text,msg", [
    ("a: 1\na: 2\n", "重复"),
    ("a: &x 1\n", "锚点"),
    ("a: *x\n", "锚点"),
    ("a: !!str 1\n", "标签"),
    ("a: 'abc\n", "闭合"),
    ("a: [1, 2\n", "闭合"),
    ("just text\n", "键: 值"),
    ("a: 1\n\tb: 2\n", "tab"),
    ('a: "x\\q"\n', "转义"),
    ('a: "x" y\n', "后面还有"),
])
def test_yaml_errors(text, msg):
    with pytest.raises(FrontmatterError, match=msg):
        parse_yaml(text)


def test_yaml_size_limit():
    with pytest.raises(FrontmatterError, match="超过"):
        parse_yaml("a: " + "x" * 17000)


def test_split_frontmatter():
    assert split_frontmatter("\ufeff---\r\nname: a\r\n---\r\n正文\r\n") == ("name: a", "正文\n", 4)
    assert split_frontmatter("没有 frontmatter")[0] is None
    with pytest.raises(FrontmatterError):
        split_frontmatter("---\nname: a\n")


# ---------------------------------------------------------------------- 字段
def test_fields_full():
    sk = _skill("---\nname: demo\ndescription: >\n  做演示。\n  多行。\nwhen_to_use: 需要演示时\nargument-hint: \"[文件]\"\n"
                "arguments: [path, mode]\ndisable-model-invocation: yes\nuser-invocable: off\n"
                "allowed-tools: Bash(git add *) Bash(git status:*), Read\ndisallowed-tools:\n  - Write\n"
                "context: fork\nagent: Explore\nmodel: opus\nhooks:\n  Stop: x\n---\n正文\n")
    assert sk.error is None
    assert (sk.name, sk.description, sk.when_to_use, sk.argument_hint) == ("demo", "做演示。 多行。", "需要演示时", "[文件]")
    assert sk.arg_names == ["path", "mode"]
    assert sk.model_invocable is False and sk.user_invocable is False
    assert sk.allowed_tools == ["Bash(git add *)", "Bash(git status:*)", "Read"]
    assert sk.disallowed_tools == ["Write", "Edit"]      # Explore 隐含只读：Edit 由 agent 补上，不重复列 Write
    assert sk.fork and sk.agent == "Explore"
    assert any(u.startswith("model") for u in sk.unsupported) and any(u.startswith("hooks") for u in sk.unsupported)
    assert any(u.startswith("agent") for u in sk.unsupported)


def test_name_fallbacks_and_namespace():
    assert _skill("---\nname: Bad Name\ndescription: d\n---\n").name == "demo"
    assert "不合规范" in _skill("---\nname: Bad Name\ndescription: d\n---\n").warnings[0]
    bad = _skill("---\nname: Bad\n---\n", d="Also Bad")
    assert bad.error and "不合规范" in bad.error
    other = _skill("---\nname: other\ndescription: d\n---\n")
    assert other.name == "other" and "不一致" in other.warnings[0]
    assert _skill("---\ndescription: d\n---\n", ns="plug").name == "plug:demo"
    cmd = _skill("---\nname: ignored\ndescription: d\n---\n", d="deploy", kind="command")
    assert cmd.name == "deploy"


def test_description_fallback_and_limits():
    sk = _skill("# 标题行\n\n正文")
    assert sk.description == "标题行" and "第一行" in sk.warnings[0]
    long = _skill("---\ndescription: " + "长" * 1100 + "\n---\n")
    assert len(long.description) == 1024 and "超过" in long.warnings[0]
    hidden = _skill("---\ndescription: 看得见\u200b\u202e藏起来\U000e0041\n---\n")
    assert hidden.description == "看得见藏起来"


def test_parse_errors_are_reported_not_raised():
    assert _skill("---\na: 1\na: 2\n---\n").error.startswith("frontmatter 第 2 行")
    p = Path("/x/demo/SKILL.md")
    assert parse_skill(b"\xff\xfe", path=p, root=p.parent, source="user", trusted=True).error == "不是 UTF-8 文本"


def test_unknown_context_warns():
    sk = _skill("---\ndescription: d\ncontext: inline\n---\n")
    assert not sk.fork and "inline" in sk.warnings[0]


def test_tool_list_forms():
    assert tool_list("Read, Grep  Bash(npm run *)") == ["Read", "Grep", "Bash(npm run *)"]
    assert tool_list(["Read", " "]) == ["Read"]
    assert tool_list("") == [] and tool_list(None) == []


# ---------------------------------------------------------------------- 渲染
def test_render_arguments():
    assert render("修 $ARGUMENTS", "issue 12") == "修 issue 12"
    assert render("从 $0 到 $1，再 $ARGUMENTS[1]", 'a "b c"') == "从 a 到 b c，再 b c"
    assert render("缺 $3。", "a") == "缺 。"
    assert render("原样", "x y") == "原样\n\nARGUMENTS: x y"
    assert render("原样", "") == "原样"


def test_render_escape_and_no_double_expansion():
    assert render(r"价格 \$1，参数 $1", "a b") == "价格 $1，参数 b"
    assert render("参数 $ARGUMENTS", "$1 ${CLAUDE_SKILL_DIR}", variables={"CLAUDE_SKILL_DIR": "/d"}) \
        == "参数 $1 ${CLAUDE_SKILL_DIR}"
    assert render("$PATH 不动 $name", "v", arg_names=["name"]) == "$PATH 不动 v"


def test_render_variables():
    out = render("${CLAUDE_SKILL_DIR}/a ${UNKNOWN}", variables={"CLAUDE_SKILL_DIR": "/s"})
    assert out == "/s/a ${UNKNOWN}"


def test_render_shell_injection_not_executed():
    out = render("状态：!`git status`\n\n```!\nnode -v\nnpm -v\n```\n结束")
    assert "git status" in out and "flywhl 不在加载技能时执行命令" in out
    assert "node -v ; npm -v" in out
    assert "```!" not in out and "!`" not in out
    assert out.endswith("结束")


def test_strip_invisible():
    assert strip_invisible("a\u200bb\u2066c\ufeff") == "abc"
