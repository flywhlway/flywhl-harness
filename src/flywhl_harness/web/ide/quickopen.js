// ⌘P 快速打开：按名字模糊匹配项目文件（索引来自 /files，排除忽略和敏感文件）。
// 输入 “路径:行号” 打开并跳到那一行；只输入 “:行号” 跳到当前文件的那一行；空输入时列出最近打开的文件。
// ↑↓ 选择，Enter 打开，⌘Enter 在右侧一栏打开，Esc 关闭。
import { $, esc, h, modKey } from "../lib/dom.js";
import { icon } from "../lib/icons.js";
import { toast } from "../lib/ui.js";
import { parseQuery, prepare, search } from "./fuzzy.js";
import { paths } from "./fsapi.js";

const STALE_MS = 30000;

export class QuickOpen {
  constructor(wb) {
    this.wb = wb;
    this.items = null;
    this.loadedAt = 0;
    this.stale = true;
    this.truncated = false;
    this.lastMs = 0;
  }

  /** 有文件增删时只标记过期，下次打开再取（不在后台反复拉 5 万条） */
  onFsEvent(msg) {
    if (msg.type === "lagged" || msg.ignore_changed) this.stale = true;
    else if (msg.type === "fs" && msg.changes?.some((c) => c.kind !== "modified")) this.stale = true;
  }

  async index() {
    if (this.items && !this.stale && performance.now() - this.loadedAt < STALE_MS) return this.items;
    if (this.loading) return this.loading;
    this.loading = this.wb.fs.files().then((r) => {
      this.items = prepare(r.files);
      this.truncated = r.truncated;
      this.loadedAt = performance.now();
      this.stale = false;
      return this.items;
    }).finally(() => { this.loading = null; });
    return this.loading;
  }

  open(initial = "") {
    if ($(".palette")) return;
    const prev = document.activeElement;
    const backdrop = h("div", { class: "dialog-backdrop" });
    const box = h("div", { class: "dialog palette wb-quickopen", role: "dialog", "aria-modal": "true", "aria-label": "按名字打开文件" });
    box.innerHTML = `<div class="palette-input">${icon("fileSearch", "lg")}
        <input type="text" role="combobox" aria-expanded="true" aria-controls="qo-list" aria-autocomplete="list" placeholder="按文件名查找，输入 :行号 跳到行" autocomplete="off" spellcheck="false"></div>
      <div class="palette-list" id="qo-list" role="listbox" aria-label="文件"></div>
      <div class="palette-foot"><span><span class="kbd">↑</span><span class="kbd">↓</span>选择</span><span><span class="kbd">↵</span>打开</span><span><span class="kbd">${modKey}</span><span class="kbd">↵</span>在右侧打开</span><span class="qo-status" style="margin-left:auto"></span></div>`;
    backdrop.append(box);
    $("#overlay-root").append(backdrop);
    const input = $("input", box), list = $(".palette-list", box), status = $(".qo-status", box);
    input.value = initial;
    let shown = [], sel = 0, items = null;

    const recentMap = () => new Map(this.wb.state.get("recent").map((p, i) => [p, i]));
    const render = () => {
      const { text, line } = parseQuery(input.value);
      list.innerHTML = "";
      if (!text && line) {
        shown = [{ path: this.wb.activePath(), line, current: true }].filter((x) => x.path);
        if (!shown.length) { list.append(h("div", { class: "palette-empty" }, "没有打开的文件，无法跳到行")); return; }
      } else if (!text) {
        const known = items ? new Set(items.map((x) => x.path)) : null;
        shown = this.wb.state.get("recent").filter((p) => !known || known.has(p)).slice(0, 30).map((p) => ({ path: p, pos: [] }));
        if (!shown.length) { list.append(h("div", { class: "palette-empty" }, items ? "输入文件名开始查找" : "正在读取文件索引…")); return; }
        list.append(h("div", { class: "palette-group", role: "presentation" }, "最近打开"));
      } else if (!items) {
        list.append(h("div", { class: "palette-empty" }, "正在读取文件索引…"));
        return;
      } else {
        const t = performance.now();
        shown = search(items, text, { limit: 60, recent: recentMap() });
        this.lastMs = performance.now() - t;
        if (!shown.length) { list.append(h("div", { class: "palette-empty" }, "没有匹配的文件（被忽略的和敏感文件不在索引里）")); return; }
      }
      sel = Math.min(sel, shown.length - 1);
      shown.forEach((r, i) => {
        const it = h("div", { class: "palette-item qo-item", role: "option", id: `qo-${i}`, "aria-selected": String(i === sel) });
        it.innerHTML = `${icon("file")}${label(r, line)}`;
        it.onmousemove = () => { if (sel !== i) { sel = i; update(); } };
        it.onclick = (e) => run(i, e.metaKey || e.ctrlKey);
        list.append(it);
      });
      update();
    };
    const update = () => {
      list.querySelectorAll(".palette-item").forEach((x, i) => x.setAttribute("aria-selected", String(i === sel)));
      const cur = $(`#qo-${sel}`, list);
      if (cur) { input.setAttribute("aria-activedescendant", cur.id); cur.scrollIntoView({ block: "nearest" }); }
    };
    const close = (refocus = true) => { document.removeEventListener("keydown", onKey, true); backdrop.remove(); if (refocus && prev?.focus) prev.focus(); };
    const run = (i, side = false) => {
      const r = shown[i];
      if (!r) return;
      const { line, col } = parseQuery(input.value);
      close(false);
      this.wb.open(r.path, { preview: false, focus: true, line: r.line || line, col: col || 1, group: side ? 1 : undefined });
    };
    const onKey = (e) => {
      if (e.key === "Escape") { e.preventDefault(); close(); }
      else if (e.key === "ArrowDown") { e.preventDefault(); sel = (sel + 1) % Math.max(1, shown.length); update(); }
      else if (e.key === "ArrowUp") { e.preventDefault(); sel = (sel - 1 + shown.length) % Math.max(1, shown.length); update(); }
      else if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); run(sel, e.metaKey || e.ctrlKey); }
      else if (e.key === "Tab") e.preventDefault();
    };
    document.addEventListener("keydown", onKey, true);
    input.oninput = () => { sel = 0; render(); };
    backdrop.addEventListener("mousedown", (e) => { if (e.target === backdrop) close(); });
    render();
    input.focus();
    input.select();
    this.index().then((x) => {
      items = x;
      status.textContent = `${x.length.toLocaleString("zh-CN")} 个文件${this.truncated ? "（超过上限，只索引了一部分）" : ""}`;
      if (backdrop.isConnected) render();
    }).catch((e) => { status.textContent = "索引读取失败"; toast(e.message, { tone: "danger", title: "无法读取文件索引" }); });
  }
}

/** 文件名在前、目录在后，匹配到的字符加粗 */
export function label(r, line) {
  const p = r.path, cut = p.lastIndexOf("/") + 1;
  const marks = new Set(r.pos || []);
  const part = (from, to) => {
    let out = "";
    for (let i = from; i < to; i++) out += marks.has(i) ? `<mark>${esc(p[i])}</mark>` : esc(p[i]);
    return out;
  };
  const where = r.current ? `跳到第 ${line} 行` : paths.parent(p) ? part(0, cut - 1) : "";
  return `<span class="lbl">${part(cut, p.length)}${line && !r.current ? `<span class="qo-line">:${line}</span>` : ""}</span><span class="hint qo-dir">${where}</span>`;
}
