// 并排对比的两种用法：
//   mergeView —— 保存冲突时合并：左边磁盘上的当前版本（只读），右边合并结果（可编辑）。
//                合并结果的初值是 merge3(基线, 我的, 磁盘)：互不重叠的改动已经合好，重叠处先放我的版本并标黄；
//                中间的箭头把磁盘那一块搬到右边（逐块接受），右边也可以直接改。
//   snapshotDiff —— 某个快照里的版本（左）对照磁盘上的当前版本（右），都只读。
import { BIG_TEXT, languageFor, loadCM, theme } from "./cm.js";
import { merge3, splitLines } from "./merge3.js";

/** 文本只有 CRLF 换行时按 "\r\n" 分行，否则按 "\n"（混用时 "\r" 留在行里、显示成特殊字符） */
const sepOf = (text) => (text.includes("\r\n") && !/(^|[^\r])\n/.test(text) ? "\r\n" : "\n");

async function common(cm, path, size) {
  const lang = size > BIG_TEXT ? null : await languageFor(path || "");
  return [cm.lineNumbers(), cm.highlightSpecialChars(), cm.drawSelection(), cm.highlightActiveLine(), cm.highlightSelectionMatches(),
    cm.search({ top: true }), ...(await theme()), ...(lang ? [lang] : [])];
}

const readOnly = (cm) => [cm.EditorState.readOnly.of(true), cm.EditorView.editable.of(true)];

/** 跳到上一处 / 下一处差异（在右边的编辑器里） */
function chunkNav(cm, mv) {
  const run = (cmd) => { cmd({ state: mv.b.state, dispatch: (tr) => mv.b.dispatch(tr) }); mv.b.focus(); };
  return { next: () => run(cm.goToNextChunk), prev: () => run(cm.goToPreviousChunk) };
}

/**
 * 合并视图。base：基线（上次加载的内容，null 时退化为两方对比，右边初值就是我的版本）；mine：我的版本；
 * disk：{ text, eol }。“保存合并结果”和 ⌘S 由查看器处理（取 text()）。返回 { el, kind: "merge", mv, summary, text(), focus, dispose, next, prev }
 */
export async function mergeView(parent, { path, base, mine, disk }) {
  const cm = await loadCM();
  const res = base != null ? merge3(base, mine, disk.text) : { text: mine, conflicts: [], merged: 0 };
  const ext = await common(cm, path, Math.max(mine.length, disk.text.length));

  // 冲突行标黄：初始范围来自 merge3，之后随编辑映射
  const marks = [];
  for (const c of res.conflicts) {
    const n = splitLines(c.mine).length;
    for (let i = 0; i < Math.max(1, n); i++) marks.push(c.line + i);
  }
  const conflictField = cm.StateField.define({
    create(state) {
      const ranges = [];
      for (const ln of marks) if (ln <= state.doc.lines) ranges.push(cm.Decoration.line({ class: "wb-conflict-line" }).range(state.doc.line(ln).from));
      return cm.Decoration.set(ranges, true);
    },
    update: (deco, tr) => deco.map(tr.changes),
    provide: (f) => cm.EditorView.decorations.from(f),
  });

  const mv = new cm.MergeView({
    parent,
    a: { doc: disk.text, extensions: [...ext, ...readOnly(cm), cm.EditorState.lineSeparator.of(sepOf(disk.text)),
      cm.EditorView.contentAttributes.of({ "aria-label": "磁盘上的当前版本（只读）" }), cm.keymap.of([...cm.searchKeymap, ...cm.defaultKeymap])] },
    b: { doc: res.text, extensions: [...ext, cm.history(), conflictField, cm.EditorState.lineSeparator.of(sepOf(res.text || mine)),
      cm.EditorView.contentAttributes.of({ "aria-label": "合并结果（可编辑）" }),
      cm.keymap.of([...cm.searchKeymap, ...cm.defaultKeymap, ...cm.historyKeymap, cm.indentWithTab])] },
    revertControls: "a-to-b",
    highlightChanges: true,
    gutter: true,
    collapseUnchanged: { margin: 3, minSize: 8 },
  });
  mv.dom.classList.add("wb-mergeview");
  const nav = chunkNav(cm, mv);
  return {
    el: parent, kind: "merge", mv, ...nav,
    summary: { conflicts: res.conflicts.length, merged: res.merged, threeWay: base != null },
    text: () => mv.b.state.sliceDoc(),
    focus: () => mv.b.focus(),
    dispose: () => mv.destroy(),
  };
}

/** 快照对比：left / right 是 { text, label }，都只读 */
export async function snapshotDiff(parent, { path, left, right }) {
  const cm = await loadCM();
  const ext = await common(cm, path, Math.max(left.text.length, right.text.length));
  const side = (s) => ({ doc: s.text, extensions: [...ext, ...readOnly(cm), cm.EditorState.lineSeparator.of(sepOf(s.text)),
    cm.EditorView.contentAttributes.of({ "aria-label": s.label }), cm.keymap.of([...cm.searchKeymap, ...cm.defaultKeymap])] });
  const mv = new cm.MergeView({ parent, a: side(left), b: side(right), highlightChanges: true, gutter: true, collapseUnchanged: { margin: 3, minSize: 8 } });
  mv.dom.classList.add("wb-mergeview");
  const changed = cm.getChunks(mv.b.state)?.chunks.length ?? 0;
  return { el: parent, kind: "diff", mv, changed, ...chunkNav(cm, mv), focus: () => mv.b.focus(), dispose: () => mv.destroy() };
}
