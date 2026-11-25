// 工作台文本缓冲区（web/ide/doc.js）的单测：用内存里的假文件接口，不碰真实文件系统。
// node 里没有 window：草稿只留在内存（drafts.js 拿不到 sessionStorage 时就是这样）。
import assert from "node:assert/strict";
import { test } from "node:test";

import { DocRegistry, eolOf } from "../../src/flywhl_harness/web/ide/doc.js";
import { loadCM } from "../../src/flywhl_harness/web/ide/cm.js";

let seq = 0;
/** 假的文件接口：write 按 ETag 做乐观锁，和服务端一样对不上返回 412、文件不存在时 etag 为 null */
function fakeFs(files) {
  const etagOf = (p) => (files.has(p) ? `"${files.get(p).v}"` : null);
  const fail = (status, data) => Object.assign(new Error(`HTTP ${status}`), { status, data });
  const fs = {
    writes: [],
    async read(path) {
      if (!files.has(path)) throw fail(404, {});
      const { text } = files.get(path);
      return { text, etag: etagOf(path), eol: eolOf(text), bom: false, size: text.length, encoding: "utf-8", binary: false, truncated: false, too_large: false };
    },
    async write(path, text, baseEtag) {
      if (etagOf(path) !== baseEtag) throw fail(412, { etag: etagOf(path) });
      files.set(path, { text, v: ++seq });
      fs.writes.push(text);
      if (fs.onWrite) await fs.onWrite(path);
      return { etag: etagOf(path), size: text.length, created: false };
    },
  };
  return fs;
}

const setup = (initial) => {
  const files = new Map(Object.entries(initial).map(([p, text]) => [p, { text, v: ++seq }]));
  const fs = fakeFs(files);
  const reg = new DocRegistry({ pid: `t${++seq}`, fs });
  return { files, fs, reg };
};

/** 模拟在编辑器里输入：在 pos 处插入 text */
async function type(doc, pos, text) {
  const cm = await loadCM();
  doc.edit(cm.ChangeSet.of([{ from: pos, insert: text }], doc.doc.length), null);
}

/** 模拟外部修改（agent 或终端） */
const external = (files, path, text) => files.set(path, { text, v: ++seq });

test("CRLF 文件编辑后保存：每一行的 \\r\\n 都保留，新插入的换行也是 \\r\\n", async () => {
  const { reg, fs } = setup({ "a.txt": "one\r\ntwo\r\n" });
  const d = reg.get("a.txt");
  await d.init(await fs.read("a.txt"));
  assert.equal(d.lineBreak, "\r\n");
  assert.equal(d.doc.lines, 3);
  await type(d, d.doc.line(2).to, "!\r\nthree");   // 编辑器里按 Enter 插入的就是 state.lineBreak
  assert.equal(d.text, "one\r\ntwo!\r\nthree\r\n");
  assert.ok(d.dirty);
  await d.save();
  assert.equal(fs.writes.at(-1), "one\r\ntwo!\r\nthree\r\n");
  assert.ok(!d.dirty);
});

test("混合行尾按 \\n 分行，\\r 留在行里，原样写回", async () => {
  const src = "a\r\nb\nc\r\n";
  const { reg, fs } = setup({ "m.txt": src });
  const d = reg.get("m.txt");
  await d.init(await fs.read("m.txt"));
  assert.equal(d.eol, "mixed");
  assert.equal(d.text, src);
  await type(d, 0, "x");
  await d.save();
  assert.equal(fs.writes.at(-1), "x" + src);
});

test("改回原样就不算未保存", async () => {
  const { reg, fs } = setup({ "a.txt": "abc\n" });
  const d = reg.get("a.txt");
  await d.init(await fs.read("a.txt"));
  const cm = await loadCM();
  d.edit(cm.ChangeSet.of([{ from: 0, to: 1, insert: "X" }], d.doc.length), null);
  assert.ok(d.dirty);
  d.edit(cm.ChangeSet.of([{ from: 0, to: 1, insert: "a" }], d.doc.length), null);
  assert.ok(!d.dirty);
});

test("干净时磁盘变了：静默换成新内容；有未保存修改时：进入 external 冲突，内容不动", async () => {
  const { reg, fs, files } = setup({ "a.txt": "v1\n" });
  const d = reg.get("a.txt");
  await d.init(await fs.read("a.txt"));
  external(files, "a.txt", "v2\n");
  d.sync(await fs.read("a.txt"));
  assert.equal(d.text, "v2\n");
  assert.equal(d.conflict, null);

  await type(d, 0, "mine ");
  external(files, "a.txt", "v3\n");
  d.sync(await fs.read("a.txt"));
  assert.equal(d.conflict?.reason, "external");
  assert.equal(d.conflict.disk.text, "v3\n");
  assert.equal(d.text, "mine v2\n");
  assert.equal(d.base, "v2\n", "基线是上次加载的内容，三方合并要用");
});

test("保存时文件已被别人改过：412 → save 冲突，覆盖用磁盘当前的 ETag", async () => {
  const { reg, fs, files } = setup({ "a.txt": "base\n" });
  const d = reg.get("a.txt");
  await d.init(await fs.read("a.txt"));
  await type(d, 0, "mine ");
  external(files, "a.txt", "agent\n");
  assert.equal(await d.save(), null);
  assert.equal(d.conflict?.reason, "save");
  assert.equal(d.conflict.disk.text, "agent\n");
  assert.ok(d.dirty);
  await d.save({ overwrite: true });
  assert.equal(files.get("a.txt").text, "mine base\n");
  assert.equal(d.conflict, null);
  assert.ok(!d.dirty);
});

test("保存过程中先到的变更推送不会被当成外部修改", async () => {
  const { reg, fs } = setup({ "a.txt": "x\n" });
  const d = reg.get("a.txt");
  await d.init(await fs.read("a.txt"));
  await type(d, 0, "y");
  // 写完、响应回来之前，变更推送触发了一次重新读取
  fs.onWrite = async (p) => { d.sync(await fs.read(p)); };
  await d.save();
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(d.conflict, null);
  assert.ok(!d.dirty);
});

test("合并结果保存：以磁盘版本的 ETag 写入，之后缓冲区就是合并结果", async () => {
  const { reg, fs, files } = setup({ "a.txt": "1\n2\n3\n" });
  const d = reg.get("a.txt");
  await d.init(await fs.read("a.txt"));
  await type(d, 0, "m");
  external(files, "a.txt", "1\n2\n3 disk\n");
  d.sync(await fs.read("a.txt"));
  const res = await d.saveMerged("m1\n2\n3 disk\n");
  assert.ok(res);
  assert.equal(files.get("a.txt").text, "m1\n2\n3 disk\n");
  assert.equal(d.text, "m1\n2\n3 disk\n");
  assert.equal(d.conflict, null);
  assert.ok(!d.dirty);
});

test("放弃修改：回到冲突里的磁盘版本", async () => {
  const { reg, fs, files } = setup({ "a.txt": "a\n" });
  const d = reg.get("a.txt");
  await d.init(await fs.read("a.txt"));
  await type(d, 0, "mine ");
  external(files, "a.txt", "disk\n");
  d.sync(await fs.read("a.txt"));
  await d.discard();
  assert.equal(d.text, "disk\n");
  assert.ok(!d.dirty);
  assert.equal(d.conflict, null);
});

test("文件被删了：保存按新文件写（重新创建）", async () => {
  const { reg, fs, files } = setup({ "a.txt": "a\n" });
  const d = reg.get("a.txt");
  await d.init(await fs.read("a.txt"));
  await type(d, 0, "keep ");
  files.delete("a.txt");
  d.markDeleted(true);
  assert.equal(d.conflict, null, "删除本身不算冲突");
  const res = await d.save();
  assert.ok(res);
  assert.equal(files.get("a.txt").text, "keep a\n");
  assert.ok(!d.deleted);
});

test("两个编辑器共用一份缓冲区：一边的修改同步到另一边，不回传给自己", async () => {
  const { reg, fs } = setup({ "a.txt": "abc\n" });
  const d1 = reg.get("a.txt"), d2 = reg.get("a.txt");
  assert.equal(d1, d2);
  await d1.init(await fs.read("a.txt"));
  const got = { e1: 0, e2: 0 };
  const e1 = { applyRemote: () => { got.e1++; } }, e2 = { applyRemote: () => { got.e2++; } };
  d1.attach(e1); d1.attach(e2);
  const cm = await loadCM();
  d1.edit(cm.ChangeSet.of([{ from: 0, insert: "z" }], d1.doc.length), e1);
  assert.deepEqual(got, { e1: 0, e2: 1 });
});

test("引用计数：干净的缓冲区最后一个查看器释放时回收，有未保存修改的留着", async () => {
  const { reg, fs } = setup({ "a.txt": "a\n", "b.txt": "b\n" });
  const a = reg.get("a.txt");
  await a.init(await fs.read("a.txt"));
  reg.release(a);
  assert.equal(reg.find("a.txt"), null);
  const b = reg.get("b.txt");
  await b.init(await fs.read("b.txt"));
  await type(b, 0, "x");
  reg.release(b);
  assert.equal(reg.find("b.txt"), b);
  assert.deepEqual(reg.dirty().map((x) => x.path), ["b.txt"]);
  reg.discard("b.txt");
  assert.equal(reg.find("b.txt"), null);
});

test("改名：缓冲区换路径，目录改名时下面的文件一起换", async () => {
  const { reg, fs } = setup({ "d/a.txt": "a\n" });
  const a = reg.get("d/a.txt");
  await a.init(await fs.read("d/a.txt"));
  reg.rename("d", "e");
  assert.equal(a.path, "e/a.txt");
  assert.equal(reg.find("e/a.txt"), a);
  assert.equal(reg.find("d/a.txt"), null);
});

test("eolOf 与服务端判定一致", () => {
  assert.equal(eolOf("a\r\nb\r\n"), "crlf");
  assert.equal(eolOf("a\nb\r\n"), "mixed");
  assert.equal(eolOf("a\nb"), "lf");
  assert.equal(eolOf(""), "lf");
});
