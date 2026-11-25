// 工作台三方合并（web/ide/merge3.js）的单测：node --test tests/js/
import assert from "node:assert/strict";
import { test } from "node:test";

import { diffLines, merge3, splitLines } from "../../src/flywhl_harness/web/ide/merge3.js";

const L = (...xs) => xs.map((x) => x + "\n").join("");

test("切行保留行尾与末尾没有换行的最后一行", () => {
  assert.deepEqual(splitLines("a\r\nb\nc"), ["a\r\n", "b\n", "c"]);
  assert.deepEqual(splitLines(""), []);
  assert.deepEqual(splitLines("\n"), ["\n"]);
});

test("diff 的改动块能把 a 还原成 b", () => {
  const rnd = (seed) => () => ((seed = (seed * 1103515245 + 12345) & 0x7fffffff) / 0x7fffffff);
  const r = rnd(7);
  for (let round = 0; round < 200; round++) {
    const a = Array.from({ length: Math.floor(r() * 30) }, () => String(Math.floor(r() * 6)));
    const b = a.filter(() => r() > 0.2).flatMap((x) => (r() > 0.85 ? [x, String(Math.floor(r() * 6))] : [x]));
    const hs = diffLines(a, b);
    const out = [];
    let p = 0;
    for (const h of hs) { out.push(...a.slice(p, h.a0), ...b.slice(h.b0, h.b1)); p = h.a1; }
    out.push(...a.slice(p));
    assert.deepEqual(out, b, `第 ${round} 轮`);
  }
});

test("两边改不同的地方：都采纳，没有冲突", () => {
  const base = L("a", "b", "c", "d", "e");
  const mine = L("a", "B", "c", "d", "e");
  const theirs = L("a", "b", "c", "d", "E", "f");
  const r = merge3(base, mine, theirs);
  assert.equal(r.text, L("a", "B", "c", "d", "E", "f"));
  assert.equal(r.conflicts.length, 0);
  assert.equal(r.merged, 1);
});

test("两边改成一样：采纳一份", () => {
  const r = merge3(L("a", "b"), L("a", "x"), L("a", "x"));
  assert.equal(r.text, L("a", "x"));
  assert.equal(r.conflicts.length, 0);
});

test("同一行两边改得不一样：冲突，结果里放我的版本", () => {
  const r = merge3(L("a", "b", "c"), L("a", "mine", "c"), L("a", "theirs", "c"));
  assert.equal(r.text, L("a", "mine", "c"));
  assert.equal(r.conflicts.length, 1);
  assert.deepEqual(r.conflicts[0], { line: 2, base: "b\n", mine: "mine\n", theirs: "theirs\n" });
});

test("紧挨着的改动按冲突处理（不冒险拼接）", () => {
  const r = merge3(L("a", "b", "c"), L("a", "B", "c"), L("a", "b", "C"));
  assert.equal(r.conflicts.length, 1);
  assert.equal(r.text, L("a", "B", "c"));
});

test("只有磁盘改了：结果就是磁盘版本", () => {
  const base = L("x", "y");
  assert.equal(merge3(base, base, L("x", "y", "z")).text, L("x", "y", "z"));
  assert.equal(merge3(base, base, "").text, "");
});

test("CRLF 与文件末尾没有换行都逐字节保留", () => {
  const base = "one\r\ntwo\r\nthree";
  const mine = "ONE\r\ntwo\r\nthree";
  const theirs = "one\r\ntwo\r\nthree\r\nfour";
  const r = merge3(base, mine, theirs);
  assert.equal(r.text, "ONE\r\ntwo\r\nthree\r\nfour");
  assert.equal(r.conflicts.length, 0);
});

test("两边在同一位置插入不同内容：冲突", () => {
  const r = merge3(L("a", "b"), L("a", "m", "b"), L("a", "t", "b"));
  assert.equal(r.conflicts.length, 1);
  assert.equal(r.text, L("a", "m", "b"));
});

test("改动极多时整段当一处改动，仍然给出正确结果或冲突", () => {
  const base = Array.from({ length: 3000 }, (_, i) => `b${i}\n`).join("");
  const theirs = Array.from({ length: 3000 }, (_, i) => `t${i}\n`).join("");
  assert.equal(merge3(base, base, theirs).text, theirs);
  const r = merge3(base, "mine\n" + base.slice(3), theirs);
  assert.equal(r.conflicts.length, 1);
});
