// 集成终端刷新后恢复标签与分栏（web/ide/termlayout.js）：以服务端列表为准，按本地存的 id 排列。
import assert from "node:assert/strict";
import { test } from "node:test";

import { arrangeTerminals, layoutOf } from "../../src/flywhl_harness/web/ide/termlayout.js";

const T = (tid) => ({ tid, cwd: "" });
const ids = (plan) => plan.groups.map((g) => g.map((t) => t.tid));

test("按保存的分栏排回去，当前标签和当前栏都恢复", () => {
  const plan = arrangeTerminals([T("a"), T("b"), T("c")], { groups: [["a"], ["b", "c"]], current: 1, active: 1 });
  assert.deepEqual(ids(plan), [["a"], ["b", "c"]]);
  assert.equal(plan.current, 1);
  assert.equal(plan.active, 1);
});

test("回收掉的终端丢掉；布局里没有的新终端各占一个标签接在后面", () => {
  const plan = arrangeTerminals([T("b"), T("c"), T("d")], { groups: [["a"], ["b", "c"]], current: 0, active: 0 });
  assert.deepEqual(ids(plan), [["b", "c"], ["d"]]);
  assert.equal(plan.current, 1, "保存的当前标签没了：选最后一个");
  assert.equal(plan.active, 0);
});

test("分栏里只剩一个时 active 收回到 0", () => {
  const plan = arrangeTerminals([T("b")], { groups: [["a", "b"]], current: 0, active: 1 });
  assert.deepEqual(ids(plan), [["b"]]);
  assert.equal(plan.active, 0);
});

test("坏数据：重复 id、超过两栏、非字符串都忽略；没有保存时每个终端一个标签", () => {
  const plan = arrangeTerminals([T("a"), T("b"), T("c")], { groups: [["a", "a", "b", "c"], "x", [1, null]], current: 0, active: 9 });
  assert.deepEqual(ids(plan), [["a", "b"], ["c"]]);
  assert.equal(plan.active, 1);
  assert.deepEqual(ids(arrangeTerminals([T("a"), T("b")], null)), [["a"], ["b"]]);
  assert.deepEqual(arrangeTerminals([], { groups: [["a"]], current: 0 }), { groups: [], current: -1, active: 0 });
  assert.deepEqual(ids(arrangeTerminals(null, "坏")), []);
});

test("layoutOf 只存 id", () => {
  const g1 = { panes: [{ tid: "a", term: {} }], active: 0 }, g2 = { panes: [{ tid: "b" }, { tid: "c" }], active: 1 };
  assert.deepEqual(layoutOf([g1, g2], g2), { groups: [["a"], ["b", "c"]], current: 1, active: 1 });
  assert.deepEqual(layoutOf([], null), { groups: [], current: -1, active: 0 });
});
