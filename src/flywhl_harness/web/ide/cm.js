// CodeMirror 6 的封装：按需加载 vendor 包、主题映射到 style.css 的令牌（CSS 变量，深浅色自动跟随）、按扩展名选语言。
// 只读查看器在这里；可编辑的编辑器复用同一套主题与语言。
let cmPromise = null;
/** vendor/cm.js 只在第一次打开代码时加载 */
export const loadCM = () => (cmPromise ||= import("../vendor/cm.js"));

const BY_EXT = {
  js: "javascript", mjs: "javascript", cjs: "javascript", jsx: "jsx", ts: "typescript", mts: "typescript", cts: "typescript", tsx: "tsx",
  py: "python", pyi: "python", json: "json", jsonc: "json", json5: "json", webmanifest: "json", ipynb: "json",
  md: "markdown", markdown: "markdown", mdx: "markdown", html: "html", htm: "html", xhtml: "html", vue: "html", svelte: "html",
  css: "css", scss: "css", less: "css", yaml: "yaml", yml: "yaml", sql: "sql",
  sh: "shell", bash: "shell", zsh: "shell", fish: "shell", ksh: "shell", toml: "toml", lock: "toml",
};
const BY_NAME = { dockerfile: "dockerfile", containerfile: "dockerfile", makefile: "shell", ".bashrc": "shell", ".zshrc": "shell", ".profile": "shell", "pipfile": "toml", ".env": "shell" };

export function languageId(path) {
  const name = path.slice(path.lastIndexOf("/") + 1).toLowerCase();
  if (BY_NAME[name]) return BY_NAME[name];
  if (name.startsWith("dockerfile.") || name.endsWith(".dockerfile")) return "dockerfile";
  if (name.startsWith(".env.")) return "shell";
  const i = name.lastIndexOf(".");
  return i > 0 ? BY_EXT[name.slice(i + 1)] || null : null;
}

const langCache = new Map();
export async function languageFor(path) {
  const id = languageId(path);
  if (!id) return null;
  if (!langCache.has(id)) {
    const cm = await loadCM();
    langCache.set(id, cm.LANGUAGES[id]().catch(() => null));
  }
  return langCache.get(id);
}

let themeCache = null;
/** 编辑器主题：颜色全部取 CSS 变量，切换深浅色时不用重建编辑器 */
export async function theme() {
  if (themeCache) return themeCache;
  const cm = await loadCM();
  const t = cm.tags;
  const base = cm.EditorView.theme({
    "&": { color: "var(--text)", backgroundColor: "var(--surface)", fontSize: "var(--fs-sm)", height: "100%" },
    ".cm-scroller": { fontFamily: "var(--font-mono)", lineHeight: "1.55" },
    ".cm-content": { caretColor: "var(--brand)" },
    "&.cm-focused": { outline: "none" },
    ".cm-cursor, .cm-dropCursor": { borderLeftColor: "var(--brand)" },
    "&.cm-focused > .cm-scroller > .cm-selectionLayer .cm-selectionBackground, .cm-selectionBackground, ::selection": { backgroundColor: "var(--brand-soft)" },
    ".cm-gutters": { backgroundColor: "var(--surface)", color: "var(--text-3)", border: "none", borderRight: "1px solid var(--border)" },
    ".cm-activeLine": { backgroundColor: "var(--surface-2)" },
    ".cm-activeLineGutter": { backgroundColor: "var(--surface-2)", color: "var(--text-2)" },
    ".cm-foldPlaceholder": { backgroundColor: "var(--surface-3)", border: "none", color: "var(--text-2)" },
    ".cm-matchingBracket, &.cm-focused .cm-matchingBracket": { backgroundColor: "var(--brand-soft)", outline: "1px solid var(--brand)" },
    ".cm-selectionMatch": { backgroundColor: "var(--surface-3)" },
    ".cm-searchMatch": { backgroundColor: "var(--warning-soft)", outline: "1px solid var(--warning)" },
    ".cm-searchMatch.cm-searchMatch-selected": { backgroundColor: "var(--brand-soft)", outline: "1px solid var(--brand)" },
    ".cm-panels": { backgroundColor: "var(--surface-2)", color: "var(--text)", borderColor: "var(--border)" },
    ".cm-panels.cm-panels-top": { borderBottom: "1px solid var(--border)" },
    ".cm-panel input, .cm-panel button": { font: "inherit", fontSize: "var(--fs-sm)" },
    ".cm-tooltip": { backgroundColor: "var(--surface)", color: "var(--text)", border: "1px solid var(--border-strong)", borderRadius: "var(--r-md)", boxShadow: "var(--shadow-lg)" },
    ".cm-tooltip-autocomplete > ul > li[aria-selected]": { backgroundColor: "var(--brand-soft)", color: "var(--text)" },
    ".cm-line.wb-flash": { backgroundColor: "var(--warning-soft)" },
  });
  const hl = cm.HighlightStyle.define([
    { tag: [t.keyword, t.modifier, t.controlKeyword, t.operatorKeyword, t.definitionKeyword, t.moduleKeyword], color: "var(--hl-k)" },
    { tag: [t.string, t.special(t.string), t.regexp, t.character, t.attributeValue], color: "var(--hl-s)" },
    { tag: [t.number, t.bool, t.null, t.atom, t.unit], color: "var(--hl-n)" },
    { tag: [t.comment, t.lineComment, t.blockComment, t.docComment, t.meta], color: "var(--text-3)", fontStyle: "italic" },
    { tag: [t.typeName, t.className, t.namespace, t.tagName], color: "var(--info)" },
    { tag: [t.function(t.variableName), t.function(t.propertyName), t.definition(t.function(t.variableName))], color: "var(--brand-text)" },
    { tag: [t.propertyName, t.attributeName, t.labelName], color: "var(--text-2)" },
    { tag: t.heading, fontWeight: "700", color: "var(--text)" },
    { tag: t.emphasis, fontStyle: "italic" },
    { tag: t.strong, fontWeight: "700" },
    { tag: t.link, color: "var(--brand-text)", textDecoration: "underline" },
    { tag: t.invalid, color: "var(--danger)" },
    { tag: [t.inserted], color: "var(--success)" },
    { tag: [t.deleted], color: "var(--danger)" },
  ]);
  themeCache = [base, cm.syntaxHighlighting(hl)];
  return themeCache;
}

export const BIG_TEXT = 2 * 1024 * 1024;   // 超过这个大小关掉高亮与折叠

/**
 * 只读的代码查看器。返回 { view, setText, gotoLine, dispose }。
 * eol 是服务端检测出的行尾（crlf 时按 \r\n 分行，原样显示）；big 时不高亮、不折叠。
 */
export async function readOnlyView(parent, text, { path, eol = "lf", size = 0 } = {}) {
  const cm = await loadCM();
  const big = size > BIG_TEXT;
  const lang = big ? null : await languageFor(path || "");
  const ext = [
    cm.lineNumbers(), cm.highlightActiveLineGutter(), cm.highlightSpecialChars(), cm.drawSelection(),
    cm.highlightActiveLine(), cm.highlightSelectionMatches(), cm.search({ top: true }),
    cm.keymap.of([...cm.searchKeymap, ...cm.defaultKeymap, ...(big ? [] : cm.foldKeymap)]),
    cm.EditorState.readOnly.of(true), cm.EditorView.editable.of(true),   // 可聚焦、可选中、可查找，但不能改
    cm.EditorState.lineSeparator.of(eol === "crlf" ? "\r\n" : null),
    ...(await theme()), flashExtension(cm).field,
  ];
  if (!big) ext.push(cm.foldGutter(), cm.bracketMatching());
  if (lang) ext.push(lang);
  const view = new cm.EditorView({ parent, state: cm.EditorState.create({ doc: text, extensions: ext }) });
  return {
    view,
    setText(next) {   // 外部修改后静默重载：尽量保住光标与滚动位置
      const top = view.scrollDOM.scrollTop;
      const head = Math.min(view.state.selection.main.head, next.length);
      view.dispatch({ changes: { from: 0, to: view.state.doc.length, insert: next }, selection: { anchor: head } });
      view.scrollDOM.scrollTop = top;
    },
    gotoLine(line, col = 1, len = 0) { gotoLine(cm, view, line, col, len); },
    focus: () => view.focus(),
    dispose: () => view.destroy(),
  };
}

let flashExt = null;
/** 跳转后短暂高亮目标行：用行装饰而不是直接改 DOM（编辑器重绘时 DOM 会被换掉） */
export function flashExtension(cm) {
  if (flashExt) return flashExt;
  const setFlash = cm.StateEffect.define();
  const field = cm.StateField.define({
    create: () => cm.Decoration.none,
    update(deco, tr) {
      deco = deco.map(tr.changes);
      for (const e of tr.effects) {
        if (e.is(setFlash)) deco = e.value == null ? cm.Decoration.none : cm.Decoration.set([cm.Decoration.line({ class: "wb-flash" }).range(e.value)]);
      }
      return deco;
    },
    provide: (f) => cm.EditorView.decorations.from(f),
  });
  flashExt = { setFlash, field };
  return flashExt;
}

/** 跳到第 line 行（从 1 开始），选中 [col, col+len) 并短暂高亮这一行 */
export function gotoLine(cm, view, line, col = 1, len = 0) {
  const doc = view.state.doc;
  const ln = doc.line(Math.max(1, Math.min(doc.lines, line | 0 || 1)));
  const from = Math.min(ln.to, ln.from + Math.max(0, col - 1));
  const { setFlash } = flashExtension(cm);
  view.dispatch({
    selection: { anchor: from, head: Math.min(ln.to, from + len) },
    effects: [cm.EditorView.scrollIntoView(from, { y: "center" }), setFlash.of(ln.from)],
  });
  setTimeout(() => { if (view.dom.isConnected) view.dispatch({ effects: setFlash.of(null) }); }, 1200);
}
