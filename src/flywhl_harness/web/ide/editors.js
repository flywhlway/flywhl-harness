// 编辑区：最多两栏，每栏一排标签。
// - 单击打开的是预览态（斜体），下次单击会被替换；双击标签或从树里双击 / Enter 打开就固定。
// - 关闭：标签上的 ×、中键、⌘W（浏览器占用时用 ⌥W）；⌘⇧T / ⌥⇧T 重开刚关的；⌃Tab / ⌥] 按最近使用切换。
// - 标签可以拖拽排序、拖到另一栏；放不下时横向滚动，末尾的下拉按钮列出全部标签。
// - 查看器按需创建，每栏只保留最近用过的 8 个，其余释放、再次切过来时重建。
import { esc, h } from "../lib/dom.js";
import { icon } from "../lib/icons.js";
import { announce, openMenu } from "../lib/ui.js";
import { paths } from "./fsapi.js";
import { createViewer } from "./preview.js";
import { watch } from "./events.js";

const LIVE = 8;
let tabSeq = 0;

export class EditorArea {
  constructor(wb) {
    this.wb = wb;
    this.el = h("div", { class: "wb-editors" });
    this.groups = [];
    this.active = 0;
    this.closed = [];       // 最近关闭的，⌘⇧T 用
    this.listeners = new Set();
    this.addGroup();
  }

  onChange(fn) { this.listeners.add(fn); return () => this.listeners.delete(fn); }
  emit() {
    for (const fn of this.listeners) fn(this.activePath());
    this.persist();
    watch(this.wb.pid, "tabs", { files: this.allPaths().slice(0, 500) });
  }

  allPaths() { return [...new Set(this.groups.flatMap((g) => g.tabs.map((t) => t.path)))]; }
  group() { return this.groups[this.active] || this.groups[0]; }
  activePath() { return this.group()?.current()?.path || null; }

  addGroup() {
    const g = new Group(this, this.groups.length);
    this.groups.push(g);
    this.el.append(g.el);
    this.el.classList.toggle("split", this.groups.length > 1);
    return g;
  }

  removeGroup(g) {
    if (this.groups.length < 2) return;
    g.dispose();
    g.el.remove();
    this.groups = this.groups.filter((x) => x !== g);
    this.groups.forEach((x, i) => { x.index = i; });
    this.active = 0;
    this.el.classList.toggle("split", this.groups.length > 1);
    this.emit();
  }

  /** 打开文件。preview：预览态；group：0 / 1，默认当前栏；line、col、len：跳到的位置 */
  open(path, { preview = false, focus = false, line, col, len, group, reveal = false } = {}) {
    const g = group != null ? (this.groups[group] || this.addGroup()) : this.group();
    this.active = g.index;
    const t = g.open(path, { preview, reveal });
    if (line) t.viewer?.gotoLine(line, col || 1, len || 0);
    if (focus) requestAnimationFrame(() => t.viewer?.focus());
    this.wb.state.pushRecent(path);
    this.emit();
    return t;
  }

  /** ⌘\：把当前标签在右边一栏再打开一份 */
  splitRight() {
    const cur = this.group().current();
    if (!cur) { announce("没有打开的文件可以拆分"); return; }
    const target = this.groups[1] || this.addGroup();
    this.active = target.index;
    target.open(cur.path, { preview: false });
    this.emit();
    requestAnimationFrame(() => target.current()?.viewer?.focus());
  }

  focusGroup(i) {
    const g = this.groups[i];
    if (!g) return;
    this.active = i;
    g.current()?.viewer?.focus() ?? g.strip.focus();
    this.emit();
  }

  closeActive() { const g = this.group(); const t = g.current(); if (t) g.close(t); }

  reopenClosed() {
    const last = this.closed.pop();
    if (last) this.open(last.path, { preview: false, group: Math.min(last.group, this.groups.length - 1) });
    else announce("没有刚关闭的标签");
  }

  cycle(dir = 1) { this.group().cycle(dir); }

  closeAll() { for (const g of [...this.groups].reverse()) for (const t of [...g.tabs]) g.close(t, { quiet: true }); }

  /** 文件变更：打开着的标签重新加载；被删的标为已删除 */
  onFsEvent(msg) {
    if (msg.type !== "fs") return;
    const removed = new Set(), modified = new Set(), added = new Set();
    for (const c of msg.changes || []) (c.kind === "removed" ? removed : c.kind === "added" ? added : modified).add(c.path);
    for (const g of this.groups) for (const t of g.tabs) {
      if (removed.has(t.path)) { t.deleted = true; t.viewer?.setDeleted(true); g.renderTab(t); }
      else if ((modified.has(t.path) || added.has(t.path)) && t.viewer) {
        if (t.deleted) { t.deleted = false; t.viewer.setDeleted(false); g.renderTab(t); }
        clearTimeout(t.reloadTimer);
        t.reloadTimer = setTimeout(() => t.viewer?.reload(), 80);
      }
    }
  }

  /** 树里改名或移动之后：标签跟着换路径（目录改名时它下面的文件也换） */
  renamed(from, to) {
    for (const g of this.groups) for (const t of g.tabs) {
      if (t.path === from || t.path.startsWith(from + "/")) {
        const next = to + t.path.slice(from.length);
        t.path = next;
        t.viewer?.dispose();
        t.viewer = null;
        t.panel.innerHTML = "";
        g.renderTab(t);
        if (g.current() === t) g.activate(t);
      }
    }
    this.emit();
  }

  removed(list) {
    for (const g of this.groups) for (const t of g.tabs) {
      if (list.some((p) => t.path === p || t.path.startsWith(p + "/"))) { t.deleted = true; t.viewer?.setDeleted(true); g.renderTab(t); }
    }
  }

  /** 撤销删除之后：标签去掉“已删除”并重新读取（删除和恢复挨得太近时，监听可能把两次变更合并掉，不能只靠事件） */
  restored(list) {
    for (const g of this.groups) for (const t of g.tabs) {
      if (!t.deleted || !list.some((p) => t.path === p || t.path.startsWith(p + "/"))) continue;
      t.deleted = false;
      t.viewer?.setDeleted(false);
      t.viewer?.reload();
      g.renderTab(t);
    }
  }

  persist() {
    this.wb.state.set("tabs", {
      groups: this.groups.map((g) => ({ tabs: g.tabs.map((t) => ({ path: t.path, preview: t.preview })), active: g.tabs.indexOf(g.current()) })),
      activeGroup: this.active,
    });
  }

  restore() {
    const saved = this.wb.state.get("tabs");
    if (!saved?.groups?.length) return;
    saved.groups.slice(0, 2).forEach((sg, gi) => {
      if (!sg.tabs?.length) return;
      const g = this.groups[gi] || this.addGroup();
      for (const t of sg.tabs) g.add(t.path, { preview: !!t.preview, lazy: true });
      const act = g.tabs[sg.active] || g.tabs[0];
      if (act) g.activate(act);
    });
    this.active = Math.min(saved.activeGroup || 0, this.groups.length - 1);
    this.emit();
  }

  dispose() { for (const g of this.groups) g.dispose(); }
}

class Group {
  constructor(area, index) {
    this.area = area;
    this.index = index;
    this.tabs = [];
    this.mru = [];
    this.el = h("div", { class: "wb-group" });
    this.head = h("div", { class: "wb-tabbar" });
    this.strip = h("div", { class: "wb-tabs", role: "tablist", "aria-label": index ? "右侧编辑栏的标签" : "打开的文件" });
    this.more = h("button", { class: "btn ghost icon sm wb-tabs-more", type: "button", "aria-label": "全部打开的标签", "aria-haspopup": "menu", "aria-expanded": "false", "data-tip": "全部标签" });
    this.more.innerHTML = icon("chevronDown", "sm");
    this.more.onclick = () => this.listMenu();
    this.head.append(this.strip, this.more);
    this.body = h("div", { class: "wb-group-body" });
    this.empty = h("div", { class: "empty-state wb-editor-empty" });
    this.body.append(this.empty);
    this.el.append(this.head, this.body);
    this.renderEmpty();
    this.el.addEventListener("focusin", () => { if (this.area.active !== this.index) { this.area.active = this.index; this.area.emit(); } });
    this.strip.addEventListener("keydown", (e) => this.onStripKey(e));
    this.strip.addEventListener("dragover", (e) => this.onDragOver(e));
    this.strip.addEventListener("drop", (e) => this.onDrop(e));
    this.strip.addEventListener("dragleave", () => this.clearDropMark());
  }

  renderEmpty() {
    const mod = /Mac|iPhone|iPad/.test(navigator.platform || "") ? "⌘" : "Ctrl";
    this.empty.innerHTML = `<span class="ic">${icon("file", "lg")}</span><h3>${this.index ? "右侧编辑栏" : "没有打开的文件"}</h3>`
      + `<p>在左边的文件树里单击文件预览，双击固定；或按 <span class="kbd">${mod}</span><span class="kbd">P</span> 按名字打开。</p>`;
    this.empty.hidden = !!this.tabs.length;
  }

  current() { return this.mru.length ? this.mru[this.mru.length - 1] : null; }

  find(path) { return this.tabs.find((t) => t.path === path); }

  add(path, { preview = false, lazy = false, reveal = false } = {}) {
    const id = `wbtab-${++tabSeq}`;
    const t = { id, path, preview, reveal, viewer: null, deleted: false };
    t.tab = h("div", { class: "wb-tab", role: "tab", id, tabindex: "-1", "aria-controls": `${id}-panel`, draggable: "true" });
    t.panel = h("div", { class: "wb-panel", role: "tabpanel", id: `${id}-panel`, "aria-labelledby": id, hidden: true });
    t.tab.addEventListener("click", (e) => { if (!e.target.closest(".wb-tab-close")) this.activate(t, { focus: false }); });
    t.tab.addEventListener("dblclick", () => { if (t.preview) { t.preview = false; this.renderTab(t); this.area.emit(); } });
    t.tab.addEventListener("auxclick", (e) => { if (e.button === 1) { e.preventDefault(); this.close(t); } });
    t.tab.addEventListener("mousedown", (e) => { if (e.button === 1) e.preventDefault(); });
    t.tab.addEventListener("dragstart", (e) => { e.dataTransfer.setData("application/x-flywhl-tab", JSON.stringify({ group: this.index, id })); e.dataTransfer.effectAllowed = "move"; });
    this.tabs.push(t);
    this.strip.append(t.tab);
    this.body.append(t.panel);
    this.renderTab(t);
    this.renderEmpty();
    if (!lazy) this.activate(t);
    return t;
  }

  open(path, { preview, reveal }) {
    let t = this.find(path);
    if (t) {
      if (!preview && t.preview) { t.preview = false; this.renderTab(t); }
      this.activate(t);
      return t;
    }
    const pv = this.tabs.find((x) => x.preview);
    if (preview && pv) {   // 预览态的标签只有一个：替换它
      pv.viewer?.dispose();
      pv.viewer = null;
      pv.panel.innerHTML = "";
      pv.path = path;
      pv.deleted = false;
      pv.reveal = reveal;
      this.renderTab(pv);
      this.activate(pv);
      return pv;
    }
    return this.add(path, { preview, reveal });
  }

  renderTab(t) {
    const name = paths.name(t.path);
    const dup = this.area.groups.some((g) => g.tabs.some((x) => x !== t && paths.name(x.path) === name));
    t.tab.className = `wb-tab${t.preview ? " preview" : ""}${t.deleted ? " deleted" : ""}${this.current() === t ? " active" : ""}`;
    t.tab.title = t.path + (t.deleted ? "（已删除）" : "");
    t.tab.innerHTML = `<span class="wb-ic">${icon("file", "sm")}</span><span class="wb-tab-name">${esc(name)}</span>`
      + (dup ? `<span class="wb-tab-dir">${esc(paths.parent(t.path) || "./")}</span>` : "")
      + `<button class="wb-tab-close" type="button" tabindex="-1" aria-label="关闭 ${esc(name)}">${icon("x", "sm")}</button>`;
    t.tab.querySelector(".wb-tab-close").onclick = (e) => { e.stopPropagation(); this.close(t); };
    t.tab.setAttribute("aria-label", `${name}${t.preview ? "（预览）" : ""}${t.deleted ? "（已删除）" : ""}`);
  }

  activate(t, { focus = false } = {}) {
    this.mru = [...this.mru.filter((x) => x !== t), t];
    for (const x of this.tabs) {
      const on = x === t;
      x.panel.hidden = !on;
      x.tab.classList.toggle("active", on);
      x.tab.setAttribute("aria-selected", String(on));
      x.tab.tabIndex = on ? 0 : -1;
    }
    if (!t.viewer) {
      t.viewer = createViewer(t.path, { fs: this.area.wb.fs, open: (p, o) => this.area.wb.open(p, o), reveal: t.reveal, entry: (p) => this.area.wb.tree.nodes.get(p) });
      t.panel.append(t.viewer.el);
      if (t.deleted) t.viewer.setDeleted(true);
    }
    this.trim();
    t.tab.scrollIntoView({ block: "nearest", inline: "nearest" });
    if (focus) t.viewer.focus();
    this.area.emit();
  }

  /** 只保留最近用过的 LIVE 个查看器 */
  trim() {
    const keep = new Set(this.mru.slice(-LIVE));
    for (const t of this.tabs) if (t.viewer && !keep.has(t)) { t.viewer.dispose(); t.viewer = null; t.panel.innerHTML = ""; }
  }

  close(t, { quiet = false } = {}) {
    const i = this.tabs.indexOf(t);
    if (i < 0) return;
    t.viewer?.dispose();
    t.tab.remove();
    t.panel.remove();
    clearTimeout(t.reloadTimer);
    this.tabs.splice(i, 1);
    const wasCurrent = this.current() === t;
    this.mru = this.mru.filter((x) => x !== t);
    if (!t.preview) this.area.closed.push({ path: t.path, group: this.index });
    if (this.area.closed.length > 20) this.area.closed.shift();
    this.renderEmpty();
    if (!this.tabs.length && this.index > 0) { this.area.removeGroup(this); return; }
    if (wasCurrent && this.current()) this.activate(this.current(), { focus: !quiet && this.el.contains(document.activeElement) });
    if (!quiet) announce(`已关闭 ${paths.name(t.path)}`);
    this.area.emit();
  }

  cycle(dir) {
    if (this.mru.length < 2) return;
    const order = [...this.mru].reverse();   // 最近的在前
    const t = order[dir > 0 ? 1 : order.length - 1];
    this.activate(t, { focus: true });
  }

  listMenu() {
    openMenu(this.more, this.tabs.map((t) => ({
      label: paths.name(t.path), desc: paths.parent(t.path) || "./", icon: "file", checked: this.current() === t,
      onSelect: () => this.activate(t, { focus: true }),
    })), { label: "全部打开的标签" });
  }

  onStripKey(e) {
    const i = this.tabs.findIndex((t) => t.tab === document.activeElement);
    if (i < 0) return;
    let j = null;
    if (e.key === "ArrowRight") j = (i + 1) % this.tabs.length;
    else if (e.key === "ArrowLeft") j = (i - 1 + this.tabs.length) % this.tabs.length;
    else if (e.key === "Home") j = 0;
    else if (e.key === "End") j = this.tabs.length - 1;
    else if (e.key === "Delete") { e.preventDefault(); this.close(this.tabs[i]); this.current()?.tab.focus(); return; }
    else if (e.key === "Enter" || e.key === " ") { e.preventDefault(); this.activate(this.tabs[i], { focus: true }); return; }
    if (j == null) return;
    e.preventDefault();
    this.activate(this.tabs[j]);
    this.tabs[j].tab.focus();
  }

  dropIndex(e) {
    const els = this.tabs.map((t) => t.tab);
    for (let i = 0; i < els.length; i++) {
      const r = els[i].getBoundingClientRect();
      if (e.clientX < r.left + r.width / 2) return i;
    }
    return els.length;
  }

  onDragOver(e) {
    if (![...e.dataTransfer.types].includes("application/x-flywhl-tab")) return;
    e.preventDefault();
    this.clearDropMark();
    const i = this.dropIndex(e);
    (this.tabs[i]?.tab || this.strip).classList.add(this.tabs[i] ? "drop-before" : "drop-end");
  }

  clearDropMark() { this.strip.querySelectorAll(".drop-before").forEach((x) => x.classList.remove("drop-before")); this.strip.classList.remove("drop-end"); }

  onDrop(e) {
    const raw = e.dataTransfer.getData("application/x-flywhl-tab");
    this.clearDropMark();
    if (!raw) return;
    e.preventDefault();
    const { group, id } = JSON.parse(raw);
    const src = this.area.groups[group];
    const t = src?.tabs.find((x) => x.id === id);
    if (!t) return;
    let i = this.dropIndex(e);
    if (src === this) {
      const from = this.tabs.indexOf(t);
      this.tabs.splice(from, 1);
      if (from < i) i--;
      this.tabs.splice(i, 0, t);
      this.strip.insertBefore(t.tab, this.tabs[i + 1]?.tab || null);
      this.area.emit();
      return;
    }
    // 拖到另一栏：在这里打开，原栏关掉
    this.open(t.path, { preview: false });
    src.close(t, { quiet: true });
  }

  dispose() { for (const t of this.tabs) { t.viewer?.dispose(); clearTimeout(t.reloadTimer); } }
}
