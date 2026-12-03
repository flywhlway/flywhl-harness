// 工作台与会话联动里的纯逻辑（web/ide/agentlink.js）：活动标记、路径归一、@引用、选区代码块、粘贴检查。
// 计时器用假的，不真等。
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  AgentActivity, EDITED_FOR, EDITING_MAX, agentBadge, agentEvent, codePoint, formatMention, mentionAt, pasteRefusal, relPath, revealNonAscii,
  selectionBlock,
} from "../../src/flywhl_harness/web/ide/agentlink.js";

/** 假计时器：advance(ms) 依次触发到期的回调 */
function fakeTimers() {
  let now = 0, seq = 0;
  const due = new Map();
  return {
    now: () => now,
    setTimeout: (fn, ms) => { const id = ++seq; due.set(id, { at: now + ms, fn }); return id; },
    clearTimeout: (id) => { due.delete(id); },
    advance(ms) {
      now += ms;
      for (const [id, t] of [...due].sort((a, b) => a[1].at - b[1].at)) if (t.at <= now) { due.delete(id); t.fn(); }
    },
  };
}

const ROOT = "/work/proj";
const start = (pid, call, path, name = "write") => agentEvent(pid, "s1", "start", { name, call_id: call, args: { path } });
const end = (pid, call, path, ok = true, name = "write") => agentEvent(pid, "s1", "end", { name, call_id: call, is_error: !ok, details: { path } });

test("路径归一：相对、./、绝对路径在项目内的才算，越界和 ~ 不标", () => {
  assert.equal(relPath(ROOT, "src/a.py"), "src/a.py");
  assert.equal(relPath(ROOT, "./src//b/../a.py"), "src/a.py");
  assert.equal(relPath(ROOT, "/work/proj/src/a.py"), "src/a.py");
  assert.equal(relPath(ROOT + "/", "/work/proj/x"), "x");
  for (const bad of ["/work/project2/a", "/etc/passwd", "../a", "a/../../b", "~/a", "", ".", null, 3, "a\0b"]) assert.equal(relPath(ROOT, bad), null, String(bad));
});

test("活动标记：开始是正在修改，结束后变成刚修改过，到期清掉；目录看得出下面有", () => {
  const T = fakeTimers();
  const a = new AgentActivity("p1", ROOT, { now: T.now, timers: T });
  const seen = [];
  a.onChange((p) => seen.push([p, a.markOf(p)]));
  start("p1", "c1", "./src/app/main.py");
  assert.equal(a.markOf("src/app/main.py"), "editing");
  assert.equal(a.markOf("src"), "inside");
  assert.equal(a.markOf("src/app"), "inside");
  end("p1", "c1", "src/app/main.py");
  assert.equal(a.markOf("src/app/main.py"), "edited");
  T.advance(EDITED_FOR + 1);
  assert.equal(a.markOf("src/app/main.py"), null);
  assert.equal(a.markOf("src"), null, "最后一个标记清掉后目录也不再标");
  assert.deepEqual(seen.map((x) => x[1]), ["editing", "edited", null]);
  a.dispose();
});

test("别的项目、读工具、项目外的路径都不标", () => {
  const T = fakeTimers();
  const a = new AgentActivity("p1", ROOT, { now: T.now, timers: T });
  start("p2", "c1", "a.py");
  start("p1", "c2", "a.py", "read");
  start("p1", "c3", "/etc/hosts");
  agentEvent(null, "s1", "start", { name: "write", call_id: "c4", args: { path: "a.py" } });
  assert.equal(a.marks.size, 0);
  a.dispose();
});

test("失败的修改：恢复成之前的“刚修改过”，没有就清掉", () => {
  const T = fakeTimers();
  const a = new AgentActivity("p1", ROOT, { now: T.now, timers: T });
  start("p1", "c1", "a.py"); end("p1", "c1", "a.py");
  T.advance(1000);
  start("p1", "c2", "a.py");
  assert.equal(a.markOf("a.py"), "editing");
  end("p1", "c2", "a.py", false);
  assert.equal(a.markOf("a.py"), "edited");
  T.advance(EDITED_FOR - 1000 + 1);
  assert.equal(a.markOf("a.py"), null, "恢复的标记按原来的到期时间清");
  start("p1", "c3", "b.py"); end("p1", "c3", "b.py", false);
  assert.equal(a.markOf("b.py"), null);
  a.dispose();
});

test("收不到结束事件时“正在修改”到时清掉；运行结束清掉这个会话还挂着的", () => {
  const T = fakeTimers();
  const a = new AgentActivity("p1", ROOT, { now: T.now, timers: T });
  start("p1", "c1", "a.py");
  T.advance(EDITING_MAX + 1);
  assert.equal(a.markOf("a.py"), null);
  start("p1", "c2", "b.py");
  agentEvent("p1", "s1", "run_end");
  assert.equal(a.markOf("b.py"), null);
  a.dispose();
});

test("开始时的写法和落盘路径不同：以落盘的为准", () => {
  const T = fakeTimers();
  const a = new AgentActivity("p1", ROOT, { now: T.now, timers: T });
  start("p1", "c1", "docs/../README.md");
  assert.equal(a.markOf("README.md"), "editing");
  end("p1", "c1", "readme.md");
  assert.equal(a.markOf("README.md"), null);
  assert.equal(a.markOf("readme.md"), "edited");
  a.dispose();
});

test("标记片段：文字固定，未知值不输出", () => {
  assert.match(agentBadge("editing"), /role="img" aria-label="agent 正在修改"/);
  // 编辑器标签自己的 aria-label 已经带上说明：标记对读屏隐藏，悬停提示还在
  const deco = agentBadge("edited", { decorative: true });
  assert.match(deco, /aria-hidden="true" data-tip="agent 刚修改过"/);
  assert.doesNotMatch(deco, /role=|aria-label=/);
  assert.equal(agentBadge(null), "");
  assert.equal(agentBadge("<x>"), "");
});

test("@引用：只在开头或空白、标点后触发；查询里有空白就结束", () => {
  assert.deepEqual(mentionAt("@", 1), { start: 0, query: "" });
  assert.deepEqual(mentionAt("看看 @src/ma", 10), { start: 3, query: "src/ma" });
  assert.deepEqual(mentionAt("（@a", 3), { start: 1, query: "a" });
  assert.equal(mentionAt("me@example.com", 14), null, "邮箱不触发");
  assert.equal(mentionAt("@a b", 4), null);
  assert.equal(mentionAt("没有", 2), null);
  assert.deepEqual(mentionAt("@abc def", 2), { start: 0, query: "a" }, "按光标位置算");
  assert.equal(formatMention("src/a.py"), "@src/a.py ");
  assert.equal(formatMention("docs/my notes.md"), "@`docs/my notes.md` ");
});

test("选区代码块：语言、行号范围；正文里有 ``` 时围栏加长", () => {
  assert.equal(selectionBlock({ path: "a.py", lang: "python", text: "x = 1\ny = 2", from: 3, to: 4 }), "```python a.py:L3-L4\nx = 1\ny = 2\n```\n");
  assert.equal(selectionBlock({ path: "Makefile", text: "all:\n", from: 7, to: 7 }), "```Makefile:L7\nall:\n```\n");
  const md = selectionBlock({ path: "r.md", lang: "markdown", text: "```js\nx\n```", from: 1, to: 3 });
  assert.ok(md.startsWith("````markdown r.md:L1-L3\n") && md.endsWith("\n````\n"));
});

test("粘贴到终端：多行、控制字符（含 Tab）、怪空白、看不见的字符都拒绝", () => {
  assert.equal(pasteRefusal("ls -la"), "");
  assert.equal(pasteRefusal("printf 'a\\tb'"), "", "转义写法的 \\t 是普通字符");
  assert.equal(pasteRefusal('touch "$TMPDIR/s"'), "");
  assert.equal(pasteRefusal('git commit -m "中文说明"'), "", "普通的非 ASCII 字符可以");
  const bad = {
    多行: ["echo a\necho b", "echo a\r"],
    控制: ["echo \u001b[31m", "a\u0007", "a\u007f", "a\u0085b", "a\tb"],
    空白: ["rm\u00a0a", "ls\u3000-la", "a\u2009b"],
    看不见: ["ls \u202e txt", "a\u200bb", "\ufeffls", "a\u00adb", "a\u061cb", "a\u2066b\u2069", "a\u{E0041}b",
      "a\ufe0fb", "a\u3164b", "a\u2028b", "a\u2029b", "a\ue000b", "a\ud800b", "a\u0378b"],
    空: ["", "   ", null],
  };
  for (const [kind, list] of Object.entries(bad)) {
    for (const s of list) assert.notEqual(pasteRefusal(s), "", `${kind}：${JSON.stringify(s)}`);
  }
  assert.match(pasteRefusal("a".repeat(4001)), /太长/);
});

test("确认框的码位核对：全 ASCII 不显示；非 ASCII 字符拆成码位，和命令里写着的 \\u{...} 分得开", () => {
  assert.equal(revealNonAscii("ls -la"), null);
  assert.deepEqual(revealNonAscii("curl exаmple.com"), ["curl ex", 0x430, "mple.com"]);
  assert.deepEqual(revealNonAscii("echo \\u{4F60} 你"), ["echo \\u{4F60} ", 0x4f60]);
  assert.deepEqual(revealNonAscii("echo 😀"), ["echo ", 0x1f600], "按码位，不按 UTF-16 单元");
  assert.equal(codePoint(0x430), "U+0430");
  assert.equal(codePoint(0x1f600), "U+1F600");
});
