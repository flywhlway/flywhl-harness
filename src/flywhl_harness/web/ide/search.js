// ⌘⇧F 全局搜索：正则、区分大小写、全字匹配、包含 / 排除 glob；输入停 300ms 才发请求（新请求会取消旧的）。
// 结果按文件分组，键盘可以导航（↓ 从输入框进到结果，↑↓ 移动，←→ 折叠展开，Enter 跳到对应行并高亮）。不做全局替换。
// 被忽略的和敏感的文件不进搜索（与快速打开一致）。
import { esc, h } from "../lib/dom.js";
import { icon } from "../lib/icons.js";
import { announce } from "../lib/ui.js";
import { paths } from "./fsapi.js";

export class SearchPanel {
  constructor(wb) {
    this.wb = wb;
    this.opts = { regex: false, case: false, word: false };
    this.results = null;
    this.collapsed = new Set();
    this.focus = -1;
    this.rows = [];
    this.build();
  }

  build() {
    this.el = h("div", { class: "wb-search" });
    const form = h("div", { class: "wb-search-form", role: "search" });
    this.q = h("input", { class: "input sm", type: "search", placeholder: "在文件中搜索", "aria-label": "搜索内容", spellcheck: "false" });
    const toggles = h("div", { class: "wb-search-toggles", role: "group", "aria-label": "搜索选项" });
    for (const [k, label, txt] of [["case", "区分大小写", "Aa"], ["word", "全字匹配", "ab"], ["regex", "正则表达式", ".*"]]) {
      const b = h("button", { class: "btn ghost sm wb-toggle", type: "button", "aria-pressed": "false", "aria-label": label, "data-tip": label }, txt);
      b.onclick = () => { this.opts[k] = !this.opts[k]; b.setAttribute("aria-pressed", String(this.opts[k])); this.schedule(0); };
      toggles.append(b);
    }
    const qrow = h("div", { class: "wb-search-q" }, this.q, toggles);
    this.more = h("details", { class: "wb-search-more" });
    this.more.innerHTML = `<summary>文件范围</summary>`;
    this.inc = h("input", { class: "input sm", type: "text", placeholder: "包含，例如 src/**/*.py, *.md", "aria-label": "只搜这些文件（glob，逗号分隔）", spellcheck: "false" });
    this.exc = h("input", { class: "input sm", type: "text", placeholder: "排除，例如 tests/**", "aria-label": "排除这些文件（glob，逗号分隔）", spellcheck: "false" });
    this.more.append(this.inc, this.exc);
    form.append(qrow, this.more);
    this.status = h("div", { class: "wb-search-status", role: "status", "aria-live": "polite" });
    this.list = h("div", { class: "wb-search-results", role: "tree", tabindex: "0", "aria-label": "搜索结果" });
    this.el.append(form, this.status, this.list);
    for (const i of [this.q, this.inc, this.exc]) {
      i.addEventListener("input", () => this.schedule());
      i.addEventListener("keydown", (e) => {
        if (e.key === "Enter") { e.preventDefault(); this.schedule(0); }
        else if (e.key === "ArrowDown" && this.rows.length) { e.preventDefault(); this.setFocus(Math.max(0, this.focus)); this.list.focus(); }
      });
    }
    this.list.addEventListener("keydown", (e) => this.onKey(e));
    this.list.addEventListener("click", (e) => {
      const row = e.target.closest("[data-i]");
      if (!row) return;
      this.setFocus(+row.dataset.i);
      this.activate(+row.dataset.i);
    });
  }

  focusInput(text) {
    if (text) this.q.value = text;
    this.q.focus();
    this.q.select();
    if (text) this.schedule(0);
  }

  schedule(ms = 300) {
    clearTimeout(this.timer);
    this.timer = setTimeout(() => this.run(), ms);
  }

  async run() {
    const q = this.q.value;
    this.ctl?.abort();
    if (!q.trim()) { this.results = null; this.render(); this.status.textContent = ""; return; }
    const ctl = (this.ctl = new AbortController());
    this.status.textContent = "正在搜索…";
    try {
      const r = await this.wb.fs.search({ q, regex: this.opts.regex, case: this.opts.case, word: this.opts.word, include: this.inc.value.trim() || null, exclude: this.exc.value.trim() || null }, { signal: ctl.signal });
      if (ctl !== this.ctl) return;
      this.results = r;
      this.collapsed.clear();
      this.focus = -1;
      this.render();
      const notes = [];
      if (r.capped) notes.push("结果太多，只显示前 2000 处");
      if (r.index_truncated) notes.push("项目超过 5 万个文件，只搜了索引里的部分");
      const msg = r.total ? `${r.total} 处匹配，分布在 ${r.files.length} 个文件` : "没有找到";
      this.status.textContent = [msg, ...notes].join("；");
      announce(msg);
    } catch (e) {
      if (e.code === "aborted") return;
      this.results = null;
      this.render();
      this.status.textContent = e.code === "search_timeout" ? `搜索超时：${e.message}` : e.message;
    }
  }

  render() {
    this.rows = [];
    const r = this.results;
    if (!r) { this.list.innerHTML = ""; return; }
    for (const f of r.files) {
      this.rows.push({ type: "file", path: f.path, n: f.matches.length });
      if (!this.collapsed.has(f.path)) for (const m of f.matches) this.rows.push({ type: "match", path: f.path, m });
    }
    let html = "";
    this.rows.forEach((row, i) => {
      const foc = i === this.focus ? " focused" : "";
      if (row.type === "file") {
        const open = !this.collapsed.has(row.path);
        html += `<div class="wb-sr-file${foc}" role="treeitem" aria-level="1" aria-expanded="${open}" id="wbsr-${i}" data-i="${i}">`
          + `<span class="wb-twisty">${icon(open ? "chevronDown" : "chevronRight", "sm")}</span><span class="wb-ic">${icon("file", "sm")}</span>`
          + `<span class="name">${esc(paths.name(row.path))}</span><span class="dir">${esc(paths.parent(row.path))}</span><span class="count">${row.n}</span></div>`;
      } else {
        const { text, ranges } = row.m;
        let out = "", last = 0;
        for (const [a, b] of ranges) { out += esc(text.slice(last, a)) + `<mark>${esc(text.slice(a, b))}</mark>`; last = b; }
        out += esc(text.slice(last));
        html += `<div class="wb-sr-match${foc}" role="treeitem" aria-level="2" id="wbsr-${i}" data-i="${i}"><span class="ln">${row.m.line}</span><span class="tx">${out}</span></div>`;
      }
    });
    this.list.innerHTML = html;   // 文件名与匹配内容都经过 esc()
    if (this.focus >= 0) this.list.setAttribute("aria-activedescendant", `wbsr-${this.focus}`);
    else this.list.removeAttribute("aria-activedescendant");
  }

  setFocus(i) {
    this.focus = Math.max(0, Math.min(this.rows.length - 1, i));
    this.list.querySelectorAll(".focused").forEach((x) => x.classList.remove("focused"));
    const el = this.list.querySelector(`#wbsr-${this.focus}`);
    if (el) { el.classList.add("focused"); el.scrollIntoView({ block: "nearest" }); this.list.setAttribute("aria-activedescendant", el.id); }
  }

  toggle(path, on) {
    if (on ?? this.collapsed.has(path)) this.collapsed.delete(path); else this.collapsed.add(path);
    const keep = this.rows[this.focus];
    this.render();
    const j = this.rows.findIndex((r) => r.type === "file" && r.path === keep?.path);
    if (j >= 0) this.setFocus(j);
  }

  activate(i) {
    const row = this.rows[i];
    if (!row) return;
    if (row.type === "file") { this.toggle(row.path); return; }
    const [a, b] = row.m.ranges[0] || [0, 0];
    this.wb.open(row.path, { preview: true, line: row.m.line, col: row.m.col + a + 1, len: b - a });
  }

  onKey(e) {
    const row = this.rows[this.focus];
    let handled = true;
    if (e.key === "ArrowDown") this.setFocus(this.focus + 1);
    else if (e.key === "ArrowUp") { if (this.focus <= 0) this.q.focus(); else this.setFocus(this.focus - 1); }
    else if (e.key === "Home") this.setFocus(0);
    else if (e.key === "End") this.setFocus(this.rows.length - 1);
    else if (e.key === "ArrowRight" && row?.type === "file") this.toggle(row.path, true);
    else if (e.key === "ArrowLeft") {
      if (row?.type === "file") this.toggle(row.path, false);
      else { const j = this.rows.findIndex((r) => r.type === "file" && r.path === row?.path); if (j >= 0) this.setFocus(j); }
    } else if (e.key === "Enter" || e.key === " ") this.activate(this.focus);
    else handled = false;
    if (handled) { e.preventDefault(); e.stopPropagation(); }
  }
}
