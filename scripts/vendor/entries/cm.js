// CodeMirror 6 的入口：工作台只从这里取编辑器的积木。语言包按需动态加载（打包时各自拆成独立的块）。
export {
  Annotation, ChangeSet, Compartment, EditorSelection, EditorState, Prec, RangeSetBuilder,
  StateEffect, StateField, Text, Transaction,
} from "@codemirror/state";
export {
  Decoration, EditorView, GutterMarker, ViewPlugin, WidgetType, crosshairCursor, drawSelection, dropCursor,
  gutter, highlightActiveLine, highlightActiveLineGutter, highlightSpecialChars, keymap, lineNumbers,
  placeholder, rectangularSelection, scrollPastEnd, showPanel,
} from "@codemirror/view";
export { defaultKeymap, history, historyKeymap, indentWithTab, redo, undo } from "@codemirror/commands";
export {
  HighlightStyle, LanguageSupport, StreamLanguage, bracketMatching, foldGutter, foldKeymap, indentOnInput,
  indentUnit, syntaxHighlighting,
} from "@codemirror/language";
export {
  SearchQuery, findNext, findPrevious, highlightSelectionMatches, openSearchPanel, search, searchKeymap,
  setSearchQuery,
} from "@codemirror/search";
export {
  autocompletion, closeBrackets, closeBracketsKeymap, completeAnyWord, completionKeymap,
} from "@codemirror/autocomplete";
export {
  MergeView, acceptChunk, getChunks, goToNextChunk, goToPreviousChunk, rejectChunk, unifiedMergeView,
} from "@codemirror/merge";
export { tags } from "@lezer/highlight";

import { StreamLanguage } from "@codemirror/language";

const legacy = (load) => () => load().then((m) => StreamLanguage.define(m));

/** 语言 id → 加载函数（返回 CodeMirror 扩展）。新增语言在这里登记，再在 web/ide/cm.js 里按扩展名映射 */
export const LANGUAGES = {
  javascript: () => import("@codemirror/lang-javascript").then((m) => m.javascript()),
  jsx: () => import("@codemirror/lang-javascript").then((m) => m.javascript({ jsx: true })),
  typescript: () => import("@codemirror/lang-javascript").then((m) => m.javascript({ typescript: true })),
  tsx: () => import("@codemirror/lang-javascript").then((m) => m.javascript({ jsx: true, typescript: true })),
  python: () => import("@codemirror/lang-python").then((m) => m.python()),
  json: () => import("@codemirror/lang-json").then((m) => m.json()),
  markdown: () => import("@codemirror/lang-markdown").then((m) => m.markdown()),
  html: () => import("@codemirror/lang-html").then((m) => m.html()),
  css: () => import("@codemirror/lang-css").then((m) => m.css()),
  yaml: () => import("@codemirror/lang-yaml").then((m) => m.yaml()),
  sql: () => import("@codemirror/lang-sql").then((m) => m.sql()),
  shell: legacy(() => import("@codemirror/legacy-modes/mode/shell").then((m) => m.shell)),
  toml: legacy(() => import("@codemirror/legacy-modes/mode/toml").then((m) => m.toml)),
  dockerfile: legacy(() => import("@codemirror/legacy-modes/mode/dockerfile").then((m) => m.dockerFile)),
};
