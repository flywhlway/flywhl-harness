// 订阅回执（web/ide/watchack.js）：订阅生效后才兑现等待，调用方据此核对“先读后订阅”之间可能漏掉的改动。
import assert from "node:assert/strict";
import { test } from "node:test";

import { Acks, added, diskChange } from "../../src/flywhl_harness/web/ide/watchack.js";

const settled = async (p) => Promise.race([p.then((v) => ({ done: true, v })), new Promise((r) => setTimeout(() => r({ done: false }), 10))]);

test("回执只兑现它算进去的声明：之后才声明的继续等", async () => {
  const a = new Acks();
  const first = a.next("p1");
  const second = a.next("p1");
  a.settle("p1", first.seq);
  assert.deepEqual(await settled(first.promise), { done: true, v: true });
  assert.equal((await settled(second.promise)).done, false);
  assert.equal(a.pending("p1"), 1);
  a.settle("p1", second.seq);
  assert.deepEqual(await settled(second.promise), { done: true, v: true });
  assert.equal(a.pending("p1"), 0);
});

test("按项目分开：一个项目的回执不兑现另一个项目的等待", async () => {
  const a = new Acks();
  const one = a.next("p1");
  const two = a.next("p2");
  a.settle("p2", two.seq);
  assert.equal((await settled(one.promise)).done, false);
  assert.equal((await settled(two.promise)).done, true);
});

test("服务端没等到监听就绪时兑现为 false，调用方照样核对", async () => {
  const a = new Acks();
  const w = a.next("p1");
  a.settle("p1", w.seq, false);
  assert.deepEqual(await settled(w.promise), { done: true, v: false });
});

test("订阅一直提交不上去时，等待的人数有上限，最早的先放掉", async () => {
  const a = new Acks();
  const first = a.next("p1");
  for (let i = 0; i < 500; i++) a.next("p1");
  assert.deepEqual(await settled(first.promise), { done: true, v: false });
  assert.equal(a.pending("p1"), 500);
});

test("added：只挑出刚纳入订阅的", () => {
  assert.deepEqual(added(new Set(["", "src"]), ["", "src", "src/a", "docs"]), ["src/a", "docs"]);
  assert.deepEqual(added(new Set(), []), []);
});

test("diskChange：文件没了、大小或修改时间变了才算变更", () => {
  const opened = { size: 3, mtime_ns: 100 };
  assert.equal(diskChange("a.txt", opened, { size: 3, mtime_ns: 100 }), null);
  assert.deepEqual(diskChange("a.txt", opened, { size: 4, mtime_ns: 100 }), { path: "a.txt", kind: "modified", size: 4, mtime_ns: 100 });
  assert.deepEqual(diskChange("a.txt", opened, { size: 3, mtime_ns: 101 }), { path: "a.txt", kind: "modified", size: 3, mtime_ns: 101 });
  assert.deepEqual(diskChange("a.txt", opened, null), { path: "a.txt", kind: "removed" });
});
