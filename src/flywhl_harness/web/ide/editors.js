// 编辑区：最多两栏，每栏一排标签。
// - 单击打开的是预览态（斜体），下次单击会被替换；双击标签或从树里双击 / Enter 打开就固定。
// - 关闭：标签上的 ×、中键、⌘W（浏览器占用时用 ⌥W）；⌘⇧T / ⌥⇧T 重开刚关的；⌃Tab / ⌥] 按最近使用切换。
// - 标签可以拖拽排序、拖到另一栏；放不下时横向滚动，末尾的下拉按钮列出全部标签。
// - 查看器按需创建，每栏只保留最近用过的 8 个（有未保存修改的不释放），其余释放、再次切过来时重建。
// - 编辑过的标签自动固定；有未保存修改时标签上是圆点，关闭时问“保存 / 不保存 / 取消”；离开页面时浏览器会提醒。
// - 快照对比标签（t.diff = { sha, ts, message }）和普通标签分开：同一个文件可以同时开着两种。
import { esc, h } from "../lib/dom.js";
import { icon } from "../lib/icons.js";
import { announce, openMenu, toast, unsavedDialog } from "../lib/ui.js";
import { agentBadge } from "./agentlink.js";
import { hasDraft } from "./drafts.js";
import { paths } from "./fsapi.js";
import { createViewer, snapTime } from "./preview.js";
import { watch } from "./events.js";
import { added, diskChange } from "./watchack.js";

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
    this.watched = new Set();   // 已经报给服务端的文件：新加进来的要在订阅生效后核对一遍
    this.addGroup();
    this.unDocs = wb.docs.onState((doc, type) => this.onDocState(doc, type));
    // 有未保存的修改时离开页面先提醒（≤1MB 的非敏感草稿刷新后还能恢复，但更大的、敏感文件的不能）
    this.onUnload = (e) => { if (this.wb.docs.dirty().length) { e.preventDefault(); e.returnValue = ""; } };
    window.addEventListener("beforeunload", this.onUnload);
  }

  /** 标签有没有未保存的修改：缓冲区还没建（刷新后没切过去的标签）时看有没有草稿 */
  tabDirty(t) {
    if (t.diff) return false;
    const d = this.wb.docs.find(t.path);
    return d ? d.dirty : hasDraft(this.wb.pid, t.path);
  }

  /** 同名文件的目录提示要看所有栏的标签：开、关标签后整体重绘一遍（标签不多） */
  renderTabs() { for (const g of this.groups) for (const t of g.tabs) g.renderTab(t); }

  /** 另一个（非对比）标签也开着同一个文件 */
  otherTab(t) { return this.groups.some((g) => g.tabs.some((x) => x !== t && !x.diff && x.path === t.path)); }

  onDocState(doc, type) {
    if (type === "change") return;
    for (const g of this.groups) for (const t of g.tabs) {
      if (t.path !== doc.path || t.diff) continue;
      if (type === "dirty" && doc.dirty && t.preview) t.preview = false;   // 编辑过就固定，不会被下一次单击替换
      if (type === "saved" && t.deleted) { t.deleted = false; t.viewer?.setDeleted(false); }
      else if (doc.loaded && !!t.deleted !== doc.deleted) t.deleted = doc.deleted;   // 例如刷新后按“已删除”恢复的草稿
      g.renderTab(t);
    }
    if (type === "dirty" || type === "saved") this.emit();
  }

  /** ⌘S：保存当前标签 */
  saveActive() {
    const t = this.group().current();
    if (!t) return;
    if (t.diff) { announce("对比视图不能保存"); return; }
    this.group().saveTab(t);
  }

  /** ⌘⌥S：保存全部。有冲突或出错的留着，最后列出来 */
  async saveAll() {
    // 刷新后还没切过去的标签只有草稿、没有缓冲区：先建出来
    for (const g of this.groups) for (const t of g.tabs) {
      if (!t.diff && !this.wb.docs.find(t.path) && hasDraft(this.wb.pid, t.path)) { g.ensureViewer(t); await t.viewer.ready; }
    }
    const docs = this.wb.docs.dirty();
    const failed = [];
    for (const d of docs) {
      if (d.conflict) { failed.push(d.path); continue; }
      try { if (!(await d.save())) failed.push(d.path); } catch { failed.push(d.path); }
    }
    if (failed.length) toast(`${failed.map((p) => paths.name(p)).join("、")} 没有保存：有冲突或出错，请到对应标签处理。`, { tone: "warning", title: `${failed.length} 个文件没有保存` });
    else announce(docs.length ? `已保存 ${docs.length} 个文件` : "没有需要保存的文件");
    return !failed.length;
  }

  /** 打开快照对比标签（快照里的版本 ↔ 当前） */
  openDiff(path, snap) {
    const g = this.group();
    const t = g.find(path, snap.sha) || g.add(path, { diff: { sha: snap.sha, ts: snap.ts, message: snap.message || "" } });
    g.activate(t, { focus: true });
    this.emit();
    return t;
  }

  onChange(fn) { this.listeners.add(fn); return () => this.listeners.delete(fn); }

  /** agent 活动标记变了：重画这个文件的标签 */
  agentMark(path) {
    for (const g of this.groups) for (const t of g.tabs) if (t.path === path && !t.diff) g.renderTab(t);
  }
  emit() {
    for (const fn of this.listeners) fn(this.activePath());
    this.persist();
    const files = this.allPaths().slice(0, 500);
    const fresh = added(this.watched, files);
    this.watched = new Set(files);
    watch(this.wb.pid, "tabs", { files }).then(() => this.recheck(fresh));
  }

  /**
   * 文件是先读出来、后订阅的：两者之间磁盘上的改动没有事件。订阅生效后拿磁盘上现在的 stat 和打开时的比，
   * 对不上就按一次外部变更处理（干净的缓冲区静默重载，有未保存修改的出冲突条）。
   */
  recheck(list) {
    const want = new Set(list);
    for (const g of this.groups) for (const t of g.tabs) {
      const v = t.viewer;
      if (!want.has(t.path) || !v || t.diff || t.deleted) continue;
      Promise.resolve(v.ready).catch(() => {}).then(async () => {
        if (t.viewer !== v || !v.stat) return;   // 标签关了、查看器换了，或者第一次加载就没读到（敏感文件、已经不存在）
        let now = null;
        try { now = await this.wb.fs.stat(t.path, v.reveal); } catch (e) { if (e.status !== 404) return; }
        if (t.viewer !== v) return;
        const change = diskChange(t.path, v.stat, now);
        if (change) this.onFsEvent({ type: "fs", pid: this.wb.pid, changes: [change] });
      });
    }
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
    if (!last) { announce("没有刚关闭的标签"); return; }
    if (last.diff) { this.active = Math.min(last.group, this.groups.length - 1); this.openDiff(last.path, last.diff); return; }
    this.open(last.path, { preview: false, group: Math.min(last.group, this.groups.length - 1) });
  }

  cycle(dir = 1) { this.group().cycle(dir); }

  /** 关闭全部：有未保存的先问一次（全部保存 / 全部不保存 / 取消） */
  async closeAll() {
    const dirty = [...new Set(this.groups.flatMap((g) => g.tabs.filter((t) => this.tabDirty(t)).map((t) => t.path)))];
    if (dirty.length) {
      const choice = await unsavedDialog({ title: `${dirty.length} 个文件有没保存的修改`, desc: `${dirty.slice(0, 6).map((p) => paths.name(p)).join("、")}${dirty.length > 6 ? " 等" : ""}。不保存的话，这些修改会丢掉。`, saveText: "全部保存", discardText: "全部不保存" });
      if (!choice) return false;
      if (choice === "save" && !(await this.saveAll())) return false;
    }
    for (const g of [...this.groups].reverse()) for (const t of [...g.tabs]) await g.close(t, { quiet: true, force: true });
    for (const p of dirty) this.wb.docs.discard(p);   // 标签都关了才丢：缓冲区这时已经没有查看器引用
    return true;
  }

  /** 文件变更：打开着的标签重新加载；被删的标为已删除 */
  onFsEvent(msg) {
    if (msg.type !== "fs") return;
    const removed = new Set(), modified = new Set(), added = new Set();
    for (const c of msg.changes || []) (c.kind === "removed" ? removed : c.kind === "added" ? added : modified).add(c.path);
    for (const p of removed) this.wb.docs.find(p)?.markDeleted(true);   // 没有标签的缓冲区（有未保存修改）也要知道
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
    this.wb.docs.rename(from, to);   // 缓冲区（含未保存的修改）和草稿跟着换路径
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
    for (const d of [...this.wb.docs.docs.values()]) if (list.some((p) => d.path === p || d.path.startsWith(p + "/"))) d.markDeleted(true);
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
      groups: this.groups.map((g) => ({ tabs: g.tabs.map((t) => ({ path: t.path, preview: t.preview, diff: t.diff || undefined })), active: g.tabs.indexOf(g.current()) })),
      activeGroup: this.active,
    });
  }

  restore() {
    const saved = this.wb.state.get("tabs");
    if (!saved?.groups?.length) return;
    saved.groups.slice(0, 2).forEach((sg, gi) => {
      if (!sg.tabs?.length) return;
      const g = this.groups[gi] || this.addGroup();
      for (const t of sg.tabs) g.add(t.path, { preview: !!t.preview, lazy: true, diff: t.diff?.sha ? t.diff : null });
      const act = g.tabs[sg.active] || g.tabs[0];
      if (act) g.activate(act);
    });
    this.active = Math.min(saved.activeGroup || 0, this.groups.length - 1);
    this.emit();
  }

  dispose() {
    for (const g of this.groups) g.dispose();
    this.unDocs?.();
    window.removeEventListener("beforeunload", this.onUnload);
  }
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

  /** sha 为空找普通标签，否则找这个快照的对比标签 */
  find(path, sha = null) { return this.tabs.find((t) => t.path === path && (t.diff?.sha || null) === sha); }

  add(path, { preview = false, lazy = false, reveal = false, diff = null } = {}) {
    const id = `wbtab-${++tabSeq}`;
    const t = { id, path, preview: diff ? false : preview, reveal, viewer: null, deleted: false, diff };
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
    this.area.renderTabs();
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
    if (preview && pv && !this.area.tabDirty(pv)) {   // 预览态的标签只有一个：替换它（有未保存修改的不替换）
      pv.viewer?.dispose();
      pv.viewer = null;
      pv.panel.innerHTML = "";
      pv.path = path;
      pv.diff = null;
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
    const dirty = this.area.tabDirty(t);
    const dup = !t.diff && this.area.groups.some((g) => g.tabs.some((x) => x !== t && !x.diff && paths.name(x.path) === name));
    const label = t.diff ? `${name}（快照 ${snapTime(t.diff.ts)}）` : name;
    const dir = dup ? paths.parent(t.path) || "./" : "";
    const agent = t.diff ? "" : this.area.wb.agent?.markOf(t.path) || "";
    const agentText = { editing: "（agent 正在修改）", edited: "（agent 刚修改过）" }[agent] || "";
    t.tab.className = `wb-tab${t.preview ? " preview" : ""}${t.deleted ? " deleted" : ""}${dirty ? " dirty" : ""}${t.diff ? " diff" : ""}${this.current() === t ? " active" : ""}${agent ? ` agent-${agent}` : ""}`;
    t.tab.title = t.path + (t.diff ? ` · 快照 ${snapTime(t.diff.ts)} ↔ 当前` : "") + (t.deleted ? "（已删除）" : "") + (dirty ? "（未保存）" : "") + agentText;
    const shown = t.diff ? `${name} ↔ 快照` : name;
    // 关闭“按钮”只给鼠标用，不做成 button：tab 里不能再嵌可聚焦的控件（读屏会把两者混在一起）。
    // 键盘和读屏用 ⌘W / ⌥W、中键或右键菜单关闭
    t.tab.innerHTML = `<span class="wb-ic">${icon(t.diff ? "history" : "file", "sm")}</span><span class="wb-tab-name">${esc(shown)}</span>`
      // 名字和目录之间留一个空格文本节点（flex 容器里不渲染，间距照旧由 gap 给）：可见文字按行内拼接是
      // “test_pricing.py tests”，和 aria-label 一致；少了空格就成了“test_pricing.pytests”（WCAG 2.5.3）。
      // agent 标记的说明已经写进 aria-label，标记本身对读屏隐藏
      + (dup ? ` <span class="wb-tab-dir">${esc(dir)}</span>` : "")
      + agentBadge(agent, { decorative: true })
      + `<span class="wb-tab-close" aria-hidden="true" title="关闭 ${esc(label)}"><span class="wb-tab-dot"></span>${icon("x", "sm")}</span>`;
    t.tab.querySelector(".wb-tab-close").onclick = (e) => { e.stopPropagation(); this.close(t); };
    // 名称以可见文字开头（WCAG 2.5.3），状态跟在后面
    const extra = t.diff ? `（快照 ${snapTime(t.diff.ts)}）` : "";
    t.tab.setAttribute("aria-label", `${shown}${dir ? " " + dir : ""}${extra}${t.preview ? "（预览）" : ""}${t.deleted ? "（已删除）" : ""}${dirty ? "（未保存）" : ""}${agentText}`);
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
    this.ensureViewer(t);
    this.trim();
    t.tab.scrollIntoView({ block: "nearest", inline: "nearest" });
    if (focus) t.viewer.focus();
    this.area.emit();
  }

  ensureViewer(t) {
    if (t.viewer) return t.viewer;
    const wb = this.area.wb;
    t.viewer = createViewer(t.path, { fs: wb.fs, docs: wb.docs, open: (p, o) => wb.open(p, o), openDiff: (p, s) => this.area.openDiff(p, s),
      reveal: t.reveal, entry: (p) => wb.tree.nodes.get(p), snap: t.diff });
    t.panel.append(t.viewer.el);
    if (t.deleted) t.viewer.setDeleted(true);
    return t.viewer;
  }

  /** 只保留最近用过的 LIVE 个查看器（有未保存修改的留着：冲突条、合并进度都在查看器里） */
  trim() {
    const keep = new Set(this.mru.slice(-LIVE));
    for (const t of this.tabs) if (t.viewer && !keep.has(t) && !this.area.tabDirty(t)) { t.viewer.dispose(); t.viewer = null; t.panel.innerHTML = ""; }
  }

  /** 保存一个标签；冲突或失败时切到它，让人看到冲突条。返回是否已经没有未保存的修改 */
  async saveTab(t) {
    const v = this.ensureViewer(t);
    await v.ready;
    const res = await v.save();
    const ok = !!res && !this.area.wb.docs.find(t.path)?.dirty;
    if (!ok && this.current() !== t) this.activate(t);
    return ok;
  }

  /** 关闭标签。有未保存的修改且没有别的标签开着同一个文件时先问；force：已经问过了。返回是否真的关了 */
  async close(t, { quiet = false, force = false } = {}) {
    let drop = false;
    if (!force && this.area.tabDirty(t) && !this.area.otherTab(t)) {
      if (this.current() !== t) this.activate(t);
      const choice = await unsavedDialog({ title: `要保存对 ${paths.name(t.path)} 的修改吗？`, desc: "不保存的话，这些修改会丢掉。" });
      if (!choice) return false;
      if (choice === "save" && !(await this.saveTab(t))) return false;
      drop = choice === "discard";
    }
    const i = this.tabs.indexOf(t);
    if (i < 0) return false;
    t.viewer?.dispose();
    if (drop) this.area.wb.docs.discard(t.path);   // 查看器释放之后再丢，缓冲区直接回收
    t.tab.remove();
    t.panel.remove();
    clearTimeout(t.reloadTimer);
    this.tabs.splice(i, 1);
    const wasCurrent = this.current() === t;
    this.mru = this.mru.filter((x) => x !== t);
    if (!t.preview) this.area.closed.push({ path: t.path, group: this.index, diff: t.diff });
    if (this.area.closed.length > 20) this.area.closed.shift();
    this.area.renderTabs();
    this.renderEmpty();
    if (!this.tabs.length && this.index > 0) { this.area.removeGroup(this); return true; }
    if (wasCurrent && this.current()) this.activate(this.current(), { focus: !quiet && this.el.contains(document.activeElement) });
    if (!quiet) announce(`已关闭 ${paths.name(t.path)}`);
    this.area.emit();
    return true;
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
    else if (e.key === "Delete") { e.preventDefault(); this.close(this.tabs[i]).then(() => this.current()?.tab.focus()); return; }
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
    // 拖到另一栏：在这里打开，原栏关掉（缓冲区两边共用，未保存的修改不受影响）
    if (t.diff) this.area.openDiff(t.path, t.diff);
    else this.open(t.path, { preview: false });
    src.close(t, { quiet: true, force: true });
  }

  dispose() { for (const t of this.tabs) { t.viewer?.dispose(); clearTimeout(t.reloadTimer); } }
}
