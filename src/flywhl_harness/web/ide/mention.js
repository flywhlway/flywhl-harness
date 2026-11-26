// 会话输入框里的 @文件补全。候选来自工作台快速打开的索引（已经排除了忽略的和敏感的文件），
// @ 后面还没输入时列出最近打开的文件。选中后只插入文本引用（@路径），不读取、也不注入文件内容：
// agent 仍要用自己的工具去读，权限和敏感档照常生效。
// 按键：↑↓ 选择，Enter / Tab 插入，Esc 关闭（输入框原来的 Enter 发送、↑↓ 翻历史在补全打开时让路）。
import { h, store } from "../lib/dom.js";
import { icon } from "../lib/icons.js";
import { announce } from "../lib/ui.js";
import { formatMention, mentionAt } from "./agentlink.js";
import { fsApi } from "./fsapi.js";
import { prepare, search } from "./fuzzy.js";
import { label } from "./quickopen.js";
import { workbenchOf } from "./shell.js";

const LIMIT = 12;
const STALE_MS = 30000;
const fallback = new Map();   // pid → { items, at, loading }：没打开过工作台时自己取一份索引

function indexFor(pid) {
  const wb = workbenchOf(pid);
  if (wb) return wb.quick.index();
  let c = fallback.get(pid);
  if (c?.items && performance.now() - c.at < STALE_MS) return Promise.resolve(c.items);
  if (c?.loading) return c.loading;
  c = { items: c?.items || null, at: 0, loading: null };
  c.loading = fsApi(pid).files().then((r) => { c.items = prepare(r.files); c.at = performance.now(); return c.items; })
    .finally(() => { c.loading = null; });
  fallback.set(pid, c);
  return c.loading;
}
const cachedIndex = (pid) => (workbenchOf(pid)?.quick.items || fallback.get(pid)?.items || null);
const recentFor = (pid) => workbenchOf(pid)?.state.get("recent") || store.get(`flywhl-ide:${pid}:recent`, []);

/** 给输入框加上 @文件补全。host 是放弹层的容器（要能定位）。返回 { onKey(e) → 是否处理了, dispose() } */
export function attachMention(ta, { pid, host, onInsert = () => {} }) {
  const id = `mention-${Math.random().toString(36).slice(2, 8)}`;
  const pop = h("div", { class: "mention-pop", id, role: "listbox", "aria-label": "引用文件", hidden: true });
  host.classList.add("has-mention");
  host.append(pop);
  let shown = [], sel = 0, cur = null, seq = 0;

  const close = () => {
    if (pop.hidden) return;
    pop.hidden = true;
    cur = null;
    ta.removeAttribute("aria-activedescendant");
  };

  const render = (items) => {
    const t0 = performance.now();
    const recent = recentFor(pid);
    if (!cur.query) {
      // 最近打开的文件里可能有敏感文件（人自己确认后打开过）：只留索引里有的；索引还没到时只留文件树确认过不敏感的
      const known = items ? new Set(items.map((x) => x.path)) : null;
      const tree = workbenchOf(pid)?.tree;
      const ok = (p) => (known ? known.has(p) : !!tree && ((n) => !!n && !n.sensitive && !n.ignored)(tree.nodes.get(p)));
      shown = recent.filter(ok).slice(0, LIMIT).map((p) => ({ path: p, pos: [] }));
      if (!shown.length && items) shown = items.slice(0, LIMIT).map((x) => ({ path: x.path, pos: [] }));
    } else if (items) {
      shown = search(items, cur.query, { limit: LIMIT, recent: new Map(recent.map((p, i) => [p, i])) });
    } else shown = [];
    sel = Math.min(sel, Math.max(0, shown.length - 1));
    pop.innerHTML = "";
    const head = !cur.query ? (shown.length && recent.length ? "最近打开" : "项目文件") : `匹配“${cur.query}”`;
    pop.append(h("div", { class: "mention-head", role: "presentation" }, h("span", {}, head),
      h("span", { class: "hint" }, "只插入路径，不附带文件内容")));
    if (!shown.length) {
      pop.append(h("div", { class: "mention-empty" }, items ? "没有匹配的文件（忽略的和敏感文件不在索引里）" : "正在读取文件索引…"));
    }
    shown.forEach((r, i) => {
      const it = h("div", { class: "mention-item", role: "option", id: `${id}-${i}`, "aria-selected": String(i === sel) });
      it.innerHTML = `${icon("file", "sm")}${label(r)}`;
      it.addEventListener("mousedown", (e) => { e.preventDefault(); pick(i); });   // mousedown：不让输入框失焦
      it.addEventListener("mousemove", () => { if (sel !== i) { sel = i; mark(); } });
      pop.append(it);
    });
    pop.hidden = false;
    mark();
    performance.measure("wb-mention", { start: t0, end: performance.now() });
  };

  const mark = () => {
    pop.querySelectorAll(".mention-item").forEach((x, i) => x.setAttribute("aria-selected", String(i === sel)));
    const el = document.getElementById(`${id}-${sel}`);
    if (el) { ta.setAttribute("aria-activedescendant", el.id); el.scrollIntoView({ block: "nearest" }); }
  };

  const update = () => {
    const m = mentionAt(ta.value, ta.selectionStart ?? ta.value.length);
    if (!m || ta.selectionStart !== ta.selectionEnd) { close(); return; }
    const fresh = !cur || cur.start !== m.start;
    cur = m;
    if (fresh) sel = 0;
    const items = cachedIndex(pid);
    render(items);   // 最近文件和已有的索引同步出结果；索引还没取到时先显示“正在读取”
    if (fresh && shown.length) announce(`${shown.length} 个文件，↑↓ 选择，Enter 插入`);
    const my = ++seq;
    indexFor(pid).then((x) => { if (my === seq && cur && x !== items) render(x); }).catch(() => {});
  };

  const pick = (i) => {
    const r = shown[i];
    if (!r || !cur) return;
    const text = formatMention(r.path);
    const end = ta.selectionStart ?? ta.value.length;
    ta.setRangeText(text, cur.start, end, "end");
    close();
    onInsert();
    ta.focus();
    announce(`已插入 @${r.path}`);
  };

  const onInput = () => update();
  const onFocus = () => { indexFor(pid).catch(() => {}); };   // 先把索引取好，输入 @ 时就能直接匹配
  const onBlur = () => setTimeout(() => { if (document.activeElement !== ta) close(); }, 0);
  const onClickCaret = () => { if (!pop.hidden) update(); };
  ta.addEventListener("input", onInput);
  ta.addEventListener("focus", onFocus);
  ta.addEventListener("blur", onBlur);
  ta.addEventListener("click", onClickCaret);
  ta.setAttribute("aria-controls", id);

  return {
    /** 输入框的 keydown 先交给这里：补全打开时接管 ↑↓ Enter Tab Esc，返回 true 表示处理了 */
    onKey(e) {
      if (pop.hidden || e.isComposing) return false;
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        if (!shown.length) return false;
        e.preventDefault();
        sel = (sel + (e.key === "ArrowDown" ? 1 : -1) + shown.length) % shown.length;
        mark();
        return true;
      }
      if ((e.key === "Enter" || e.key === "Tab") && !e.shiftKey && shown.length) { e.preventDefault(); pick(sel); return true; }
      if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(); return true; }
      if (e.key === "ArrowLeft" || e.key === "ArrowRight" || e.key === "Home" || e.key === "End") setTimeout(update, 0);
      return false;
    },
    get open() { return !pop.hidden; },
    dispose() {
      seq++;
      ta.removeEventListener("input", onInput);
      ta.removeEventListener("focus", onFocus);
      ta.removeEventListener("blur", onBlur);
      ta.removeEventListener("click", onClickCaret);
      pop.remove();
    },
  };
}
