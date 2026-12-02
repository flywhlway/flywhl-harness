// 可编辑的代码编辑器（CodeMirror 6）。
// 扩展：行号、当前行高亮、折叠、撤销历史、多光标（⌥ 拖拽矩形选择、⌘D 选下一个相同的词）、括号匹配与自动闭合、
// 基于词的补全、⌘F 查找 / ⌘⌥F 替换、Tab 缩进；语言按扩展名懒加载；主题与只读查看器共用（跟随深浅色）。
// 大于 2MB 的文件关掉高亮和折叠（超过 5MB 的根本不会进编辑器，走分段只读）。
// 内容属于 TextDoc：这里把本编辑器的修改交给它，再把其他编辑器的修改（另一栏打开的同一文件）应用过来。
import { BIG_TEXT, flashExtension, gotoLine, languageFor, loadCM, theme } from "./cm.js";

let remoteAnno = null;

/** 在 parent 里挂一个编辑 doc 的编辑器（⌘S 由工作台的全局快捷键处理）。返回 { el, kind: "edit", view, focus, gotoLine, dispose } */
export async function editorView(parent, doc, { path } = {}) {
  const cm = await loadCM();
  remoteAnno ||= cm.Annotation.define();
  const big = (doc.size || 0) > BIG_TEXT;
  const lang = big ? null : await languageFor(path || "");
  const sep = new cm.Compartment();
  let lineBreak = doc.lineBreak;
  const api = { el: parent, kind: "edit", view: null };
  const ext = [
    cm.lineNumbers(), cm.highlightActiveLineGutter(), cm.highlightSpecialChars(), cm.history(), cm.drawSelection(),
    cm.dropCursor(), cm.EditorState.allowMultipleSelections.of(true), cm.indentOnInput(), cm.closeBrackets(),
    cm.autocompletion({ override: [cm.completeAnyWord], activateOnTyping: true }),
    cm.rectangularSelection(), cm.crosshairCursor(), cm.highlightActiveLine(), cm.highlightSelectionMatches(), cm.search({ top: true }),
    cm.keymap.of([
      { key: "Mod-Alt-f", preventDefault: true, run: cm.openSearchPanel },   // 查找面板里就有替换
      ...cm.closeBracketsKeymap, ...cm.defaultKeymap, ...cm.searchKeymap, ...cm.historyKeymap,
      ...(big ? [] : cm.foldKeymap), ...cm.completionKeymap, cm.indentWithTab,
    ]),
    sep.of(cm.EditorState.lineSeparator.of(lineBreak)),
    ...(await theme()), flashExtension(cm).field,
    cm.EditorView.updateListener.of((u) => {
      for (const tr of u.transactions) if (tr.docChanged && !tr.annotation(remoteAnno)) doc.edit(tr.changes, api);
    }),
    cm.EditorView.contentAttributes.of({ "aria-label": `编辑 ${path || ""}` }),
  ];
  // 粘贴、拖进来的文本换成这个文件的行尾（CRLF 文件里贴 LF 文本不会变成混合行尾；本来就混用的文件保持原样）
  if (doc.eol !== "mixed") ext.push(cm.EditorState.transactionFilter.of((tr) => {
    if (!tr.docChanged || !(tr.isUserEvent("input.paste") || tr.isUserEvent("input.drop"))) return tr;
    const want = tr.startState.lineBreak;
    const bad = want === "\n" ? /\r\n?/g : /\r\n|\r|\n/g;
    let fixed = false;
    const changes = [];
    tr.changes.iterChanges((fromA, toA, _fromB, _toB, ins) => {
      const t = ins.sliceString(0, ins.length, want), n = t.replace(bad, want);
      if (n !== t) fixed = true;
      changes.push({ from: fromA, to: toA, insert: n });
    });
    if (!fixed) return tr;
    const cs = tr.startState.changes(changes);
    return { changes: cs, selection: tr.startState.selection.map(cs, 1), scrollIntoView: true, userEvent: tr.annotation(cm.Transaction.userEvent) };
  }));
  if (!big) ext.push(cm.foldGutter(), cm.bracketMatching());
  if (lang) ext.push(lang);
  const view = new cm.EditorView({ parent, state: cm.EditorState.create({ doc: doc.doc, extensions: ext }) });
  const quiet = [remoteAnno.of(true), cm.Transaction.addToHistory.of(false)];
  Object.assign(api, {
    view,
    /** 另一个编辑器里的修改（两边的文档在修改前一致，所以 ChangeSet 可以直接用） */
    applyRemote(changes) { view.dispatch({ changes, annotations: quiet }); },
    /** 整体换成磁盘内容：保住光标所在行和滚动位置；newBreak 不为空时换行尾设置 */
    replaceAll(text, newBreak) {
      const top = view.scrollDOM.scrollTop;
      const line = view.state.doc.lineAt(view.state.selection.main.head);
      const col = view.state.selection.main.head - line.from;
      const effects = [];
      if (newBreak && newBreak !== lineBreak) { lineBreak = newBreak; effects.push(sep.reconfigure(cm.EditorState.lineSeparator.of(newBreak))); }
      view.dispatch({ changes: { from: 0, to: view.state.doc.length, insert: text }, effects, annotations: quiet });
      const ln = view.state.doc.line(Math.min(line.number, view.state.doc.lines));
      view.dispatch({ selection: { anchor: Math.min(ln.to, ln.from + col) }, annotations: quiet });
      view.scrollDOM.scrollTop = top;
    },
    gotoLine(line, col = 1, len = 0) { gotoLine(cm, view, line, col, len); },
    focus: () => view.focus(),
    dispose() { doc.detach(api); view.destroy(); },
  });
  doc.attach(api);
  return api;
}
