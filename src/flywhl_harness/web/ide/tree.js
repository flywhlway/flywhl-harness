// 文件树：虚拟滚动（行高 22px，视口上下各多渲 20 行），展开时才分页加载子目录（每页 500 条，滚到哪页加载哪页）。
//
// 键盘：↑↓ 移动，←→ 折叠 / 展开，Home / End，Enter 打开并固定，Space 只预览，输入前缀跳转，F2 内联重命名，
//       ⌘⌫ / Delete 软删除（toast 撤销，焦点在树上时 ⌘Z 也能撤销），Shift+F10 / 菜单键打开右键菜单。
// 鼠标：单击预览、双击固定，⌘ 点击多选、⇧ 点击选范围；拖拽移动（悬停目录 600ms 自动展开），从系统拖进来的文件走上传。
// 变更事件：只重新列出受影响的、已经加载过的目录，选中、焦点和滚动位置都保留。
import { agentBadge } from "./agentlink.js";
import { copyText, fmt, h, isMac, keyLabel, store } from "../lib/dom.js";
import { icon } from "../lib/icons.js";
import { announce, openMenu, toast, confirmDialog, dialog } from "../lib/ui.js";
import { paths } from "./fsapi.js";
import { watch } from "./events.js";
import { added } from "./watchack.js";

const ROW = 22, OVERSCAN = 20, PAGE = 500, UPLOAD_MAX = 8 * 1024 * 1024;
const GIT = {
  M: { cls: "m", text: "已修改" }, A: { cls: "a", text: "新增（已暂存）" }, U: { cls: "u", text: "未跟踪" },
  D: { cls: "d", text: "已删除" }, C: { cls: "c", text: "有冲突" },
};
const GIT_RANK = { C: 4, M: 3, D: 2, A: 1, U: 1 };   // 目录圆点的颜色取里面最要紧的一种
const DRAG_TYPE = "application/x-flywhl-paths";

let seq = 0;

export class FileTree {
  /** wb：工作台（fs、state、pid、root、open()、activePath()、hasPanel()、openTerminal()） */
  constructor(wb) {
    this.wb = wb;
    this.fs = wb.fs;
    this.expanded = wb.state.get("expanded");
    this.dirs = new Map();      // 目录 → { total, items: [条目 | undefined], pages: Set, loading: Set, error }
    this.nodes = new Map();     // 路径 → 条目
    this.selected = new Set();
    this.focusPath = null;
    this.anchorPath = null;
    this.rows = [];
    this.rowIndex = new Map();
    this.els = new Map();       // 行 key → 元素（复用，滚动时不重建）
    this.ids = new Map();       // 路径 → DOM id（aria-activedescendant 用）
    this.edit = null;           // 内联输入：{ mode: "new" | "rename", dir, kind, path, input }
    this.reloadTimers = new Map();
    this.watched = new Set();   // 已经报给服务端的目录：新加进来的要在订阅生效后重新列一遍
    this.lastTrash = null;
    this.gitMarks = null;       // { files: Map(路径 → 代码), dirs: Map(目录 → 代码), untracked: [目录] }
    this.gitTimer = 0;
    this.showGitDir = store.get("flywhl.tree.showGitDir", false);
    // 在终端或别的工具里提交、切分支不会产生工作区文件变更：回到页面时重新取一次
    window.addEventListener("focus", () => { if (this.wb.visible) this.scheduleGit(300); });
    this.typeahead = { buf: "", at: 0 };
    this.build();
  }

  // ------------------------------------------------------------------ DOM
  build() {
    const tid = `wbt-${++seq}`;
    this.tid = tid;
    this.el = h("div", { class: "wb-tree", role: "tree", tabindex: "0", "aria-label": "项目文件", "aria-multiselectable": "true" });
    this.spacer = h("div", { class: "wb-tree-spacer" });
    this.layer = h("div", { class: "wb-tree-rows", role: "presentation" });
    this.empty = h("div", { class: "wb-tree-empty", hidden: true });
    this.el.append(this.spacer, this.layer, this.empty);
    this.el.addEventListener("scroll", () => this.schedule(), { passive: true });
    this.el.addEventListener("keydown", (e) => this.onKey(e));
    this.el.addEventListener("click", (e) => this.onClick(e));
    this.el.addEventListener("dblclick", (e) => this.onDblClick(e));
    this.el.addEventListener("contextmenu", (e) => this.onContextMenu(e));
    this.el.addEventListener("focus", () => { if (!this.focusPath) this.moveFocus(this.firstNode(), { select: false }); this.updateActive(); });
    this.el.addEventListener("dragstart", (e) => this.onDragStart(e));
    this.el.addEventListener("dragover", (e) => this.onDragOver(e));
    this.el.addEventListener("dragleave", (e) => { if (!this.el.contains(e.relatedTarget)) this.setDropTarget(null); });
    this.el.addEventListener("drop", (e) => this.onDrop(e));
    new ResizeObserver(() => this.schedule()).observe(this.el);
  }

  idOf(path) {
    if (!this.ids.has(path)) this.ids.set(path, `${this.tid}-${this.ids.size}`);
    return this.ids.get(path);
  }

  // ------------------------------------------------------------------ 数据
  async start() {
    await this.loadPage("", 0);
    for (const d of [...this.expanded].sort((a, b) => a.split("/").length - b.split("/").length)) {
      if (paths.ancestors(d).every((a) => this.expanded.has(a))) this.loadPage(d, 0);
    }
    this.subscribe();
  }

  async loadPage(dir, page) {
    let d = this.dirs.get(dir);
    if (d?.pages.has(page) || d?.loading.has(page)) return;
    if (!d) { d = { total: 0, items: [], pages: new Set(), loading: new Set(), error: null }; this.dirs.set(dir, d); }
    d.loading.add(page);
    try {
      const res = await this.fs.list(dir, page ? String(page * PAGE) : null, { gitDir: this.showGitDir });
      if (this.dirs.get(dir) !== d) return;   // 等待期间目录被整个重载过
      if (d.pages.size && res.total !== d.total) { d.loading.delete(page); this.scheduleReload(dir, 0); return; }
      d.total = res.total;
      d.error = null;
      if (d.items.length !== res.total) d.items.length = res.total;
      res.entries.forEach((e, i) => { d.items[page * PAGE + i] = e; this.nodes.set(e.path, e); });
      d.pages.add(page);
      // 状态栏的 git 标记跟着根目录的结果重绘：推送状态可能先到，那次重绘时还不知道是不是 git 仓库
      if (dir === "" && page === 0 && this.git !== res.git) { this.git = res.git; this.wb.renderStatus?.(); this.scheduleGit(0); }
    } catch (e) {
      if (page === 0) d.error = e.status === 404 ? "目录不存在" : e.message;
      if (page === 0 && e.status === 404 && dir) { this.expanded.delete(dir); this.wb.state.touch("expanded"); }
      else toast(e.message, { tone: "danger", title: "无法加载目录" });
    } finally {
      d.loading.delete(page);
    }
    this.refresh(true);   // 数据一到就同步渲染（拍平 + 可见行只要几毫秒），不再多等一帧
  }

  /** 重新列出一个已加载的目录：只取之前加载过的页（最多 20 页），完成后整体替换 */
  async reloadDir(dir) {
    const old = this.dirs.get(dir);
    if (!old) return;
    const pages = [...old.pages].sort((a, b) => a - b).slice(0, 20);
    if (!pages.length) pages.push(0);
    const next = { total: 0, items: [], pages: new Set(), loading: new Set(), error: null };
    try {
      for (const page of pages) {
        const res = await this.fs.list(dir, page ? String(page * PAGE) : null, { gitDir: this.showGitDir });
        next.total = res.total;
        next.items.length = res.total;
        res.entries.forEach((e, i) => { next.items[page * PAGE + i] = e; });
        next.pages.add(page);
        if (!res.next_cursor) break;
      }
    } catch (e) {
      if (e.status === 404) { this.dropDir(dir); this.refresh(); }
      return;
    }
    const keep = new Set();
    for (const e of next.items) if (e) { keep.add(e.path); this.nodes.set(e.path, e); }
    for (const e of old.items) if (e && !keep.has(e.path)) { this.nodes.delete(e.path); this.dropDir(e.path); this.selected.delete(e.path); }
    this.dirs.set(dir, next);
    this.refresh();
  }

  dropDir(dir) {
    for (const k of [...this.dirs.keys()]) if (k === dir || k.startsWith(dir + "/")) this.dirs.delete(k);
  }

  scheduleReload(dir, ms = 120) {
    clearTimeout(this.reloadTimers.get(dir));
    this.reloadTimers.set(dir, setTimeout(() => { this.reloadTimers.delete(dir); this.reloadDir(dir); }, ms));
  }

  // ------------------------------------------------------------------ git 标记
  /** 重新取 git 状态：文件变更、刷新、窗口重新获得焦点（可能在外面提交过）时调用，合并成一次请求 */
  scheduleGit(ms = 800) {
    clearTimeout(this.gitTimer);
    this.gitTimer = setTimeout(() => this.loadGit(), ms);
  }

  async loadGit() {
    if (!this.git) { if (this.gitMarks) { this.gitMarks = null; this.refresh(); } return; }
    const r = await this.fs.gitStatus().catch(() => null);
    if (!r) return;
    const files = new Map(Object.entries(r.files || {}));
    const dirs = new Map();
    const mark = (path, code) => {
      for (let d = paths.parent(path); d; d = paths.parent(d)) {
        const cur = dirs.get(d);
        if (cur && GIT_RANK[cur] >= GIT_RANK[code]) break;   // 上层已经标过同级或更要紧的
        dirs.set(d, code);
      }
    };
    for (const [p, c] of files) mark(p, c);
    for (const d of r.untracked_dirs || []) mark(d, "U");
    this.gitMarks = { files, dirs, untracked: r.untracked_dirs || [] };
    this.refresh();
  }

  /** 一行的 git 标记："M" 等字母；目录里有改动时是 "dot:M" 这样；没有改动是 "" */
  gitOf(path, isDir) {
    const g = this.gitMarks;
    if (!g) return "";
    const f = g.files.get(path);
    if (f) return f;
    for (const d of g.untracked) if (path === d || path.startsWith(d + "/")) return "U";
    return isDir && g.dirs.has(path) ? "dot:" + g.dirs.get(path) : "";
  }

  toggleGitDir() {
    this.showGitDir = !this.showGitDir;
    store.set("flywhl.tree.showGitDir", this.showGitDir);
    for (const d of this.dirs.keys()) this.scheduleReload(d, 0);
  }

  /** SSE 变更：父目录已加载才需要处理 */
  onFsEvent(msg) {
    if (msg.type === "fs" || msg.type === "lagged") this.scheduleGit();
    if (msg.type === "lagged" || msg.ignore_changed) { for (const d of this.dirs.keys()) this.scheduleReload(d); return; }
    if (msg.type !== "fs") return;
    for (const c of msg.changes || []) {
      if (c.kind === "modified" && this.nodes.get(c.path)?.kind !== "dir") {
        const n = this.nodes.get(c.path);
        if (n) { n.size = c.size ?? n.size; n.mtime_ns = c.mtime_ns ?? n.mtime_ns; }
        continue;
      }
      const parent = paths.parent(c.path);
      if (this.dirs.has(parent)) this.scheduleReload(parent);
      if (c.kind === "removed" && this.dirs.has(c.path)) { this.dropDir(c.path); this.refresh(); }
    }
  }

  subscribe() {
    const dirs = [...this.dirs.keys()].filter((d) => d === "" || this.expanded.has(d)).slice(0, 2000);
    const fresh = added(this.watched, dirs);
    this.watched = new Set(dirs);
    // 目录是先列出来、后订阅的：两者之间的增删没有事件。订阅生效后把刚纳入的目录重新列一遍
    watch(this.wb.pid, "tree", { dirs }).then(() => { for (const d of fresh) if (this.dirs.has(d)) this.scheduleReload(d); });
  }

  // ------------------------------------------------------------------ 展开与折叠
  isExpanded(path) { return this.expanded.has(path); }

  async expand(path, on = true) {
    const n = this.nodes.get(path);
    if (!n || n.kind !== "dir") return;
    if (on) {
      this.expanded.add(path);
      if (!this.dirs.has(path)) { this.expandDir = path; this.expandT0 = performance.now(); this.loadPage(path, 0); }
    } else {
      this.expanded.delete(path);
      for (const s of [...this.selected]) if (s.startsWith(path + "/")) this.selected.delete(s);
      if (this.focusPath?.startsWith(path + "/")) this.focusPath = path;
    }
    this.wb.state.touch("expanded");
    this.refresh();
    this.subscribe();
  }

  collapseAll() {
    this.expanded.clear();
    this.wb.state.touch("expanded");
    this.selected.clear();
    if (this.focusPath?.includes("/")) this.focusPath = this.focusPath.split("/")[0];
    this.refresh();
    this.subscribe();
    announce("已全部折叠");
  }

  /** 定位到一个文件：逐级展开上级目录、加载它所在的那一页，然后滚到可见处 */
  async reveal(path, { focus = false } = {}) {
    for (const a of paths.ancestors(path)) {
      if (!this.nodes.has(a)) await this.ensureEntry(a);
      if (!this.expanded.has(a)) { this.expanded.add(a); this.wb.state.touch("expanded"); }
      if (!this.dirs.has(a)) await this.loadPage(a, 0);
    }
    if (!this.nodes.has(path)) await this.ensureEntry(path);
    if (!this.nodes.has(path)) return;
    this.selected = new Set([path]);
    this.focusPath = this.anchorPath = path;
    this.refresh();
    this.subscribe();
    this.scrollToPath(path);
    if (focus) this.el.focus({ preventScroll: true });
  }

  /** 条目落在还没加载的页里：按目录逐页加载直到找到（目录最多 20 页） */
  async ensureEntry(path) {
    const dir = paths.parent(path);
    if (!this.dirs.has(dir)) await this.loadPage(dir, 0);
    for (let p = 1; !this.nodes.has(path) && p < 20; p++) {
      const d = this.dirs.get(dir);
      if (!d || p * PAGE >= d.total) break;
      await this.loadPage(dir, p);
    }
  }

  // ------------------------------------------------------------------ 拍平与渲染
  flatten() {
    const out = [];
    const walk = (dir, depth) => {
      if (this.edit?.mode === "new" && this.edit.dir === dir) out.push({ type: "input", key: "input", dir, depth });
      const d = this.dirs.get(dir);
      if (!d || (!d.pages.size && !d.error)) { out.push({ type: "msg", key: `msg:${dir}`, depth, text: "正在加载…" }); return; }
      if (d.error) { out.push({ type: "msg", key: `msg:${dir}`, depth, text: d.error, tone: "danger" }); return; }
      if (!d.total && dir) out.push({ type: "msg", key: `msg:${dir}`, depth, text: "空目录" });
      for (let i = 0; i < d.total; i++) {
        const e = d.items[i];
        if (!e) { out.push({ type: "slot", key: `slot:${dir}:${i}`, dir, index: i, depth }); continue; }
        out.push({ type: "node", key: `n:${e.path}`, path: e.path, depth, pos: i + 1, size: d.total });
        if (e.kind === "dir" && this.expanded.has(e.path)) walk(e.path, depth + 1);
      }
    };
    walk("", 0);
    this.rows = out;
    this.rowIndex = new Map();
    out.forEach((r, i) => { if (r.type === "node") this.rowIndex.set(r.path, i); });
  }

  refresh(now = false) {
    this.flatten();
    if (!now) { this.schedule(); return; }
    if (this.raf) { cancelAnimationFrame(this.raf); this.raf = 0; }
    this.render();
  }

  schedule() {
    if (this.raf) return;
    this.raf = requestAnimationFrame(() => { this.raf = 0; this.render(); });
  }

  render() {
    const vp = this.el, n = this.rows.length;
    this.spacer.style.height = `${n * ROW}px`;
    const root = this.dirs.get("");
    this.empty.hidden = !(root && root.pages.size && !root.total);
    this.empty.textContent = "项目里还没有文件。右键或用命令面板新建一个。";
    const first = Math.max(0, Math.floor(vp.scrollTop / ROW) - OVERSCAN);
    const last = Math.min(n, Math.ceil((vp.scrollTop + vp.clientHeight) / ROW) + OVERSCAN);
    const want = new Set();
    const needPages = new Map();
    for (let i = first; i < last; i++) {
      const r = this.rows[i];
      want.add(r.key);
      let el = this.els.get(r.key);
      if (!el) { el = this.makeRow(r); this.els.set(r.key, el); this.layer.append(el); }
      this.updateRow(el, r, i);
      if (r.type === "slot") needPages.set(`${r.dir}\u0000${Math.floor(r.index / PAGE)}`, [r.dir, Math.floor(r.index / PAGE)]);
    }
    for (const [k, el] of this.els) {
      if (want.has(k) || (this.edit && el.contains(this.edit.input))) continue;   // 正在输入的行滚出视口也不拆：拆了会失焦
      el.remove();
      this.els.delete(k);
    }
    for (const [dir, page] of needPages.values()) this.loadPage(dir, page);
    this.updateActive();
    if (this.expandDir && this.dirs.get(this.expandDir)?.pages.size) {
      this.lastExpandMs = performance.now() - this.expandT0;
      performance.measure(`wb-expand:${this.expandDir}`, { start: this.expandT0, end: performance.now() });
      this.expandDir = null;
    }
  }

  makeRow(r) {
    const el = h("div", { class: "wb-row", role: r.type === "node" ? "treeitem" : "none" });
    if (r.type === "input") {
      el.classList.add("input");
      el.append(h("span", { class: "wb-twisty" }), h("span", { class: "wb-ic", html: icon(this.edit.kind === "dir" ? "folder" : "file", "sm") }), this.edit.input);
    }
    return el;
  }

  updateRow(el, r, i) {
    el.style.transform = `translateY(${i * ROW}px)`;
    el.style.setProperty("--depth", r.depth);
    if (r.type === "input") return;
    if (r.type === "msg") { el.className = `wb-row msg${r.tone ? " " + r.tone : ""}`; el.textContent = r.text; return; }
    if (r.type === "slot") { el.className = "wb-row slot"; el.textContent = ""; return; }
    const e = this.nodes.get(r.path);
    const isDir = e.kind === "dir", open = isDir && this.expanded.has(e.path);
    const sel = this.selected.has(e.path), foc = this.focusPath === e.path;
    const renaming = this.edit?.mode === "rename" && this.edit.path === e.path;
    const agent = this.wb.agent?.markOf(e.path) || "";
    const gm = this.gitOf(e.path, isDir);
    const sig = [e.name, e.kind, e.ignored, e.sensitive, e.outside, open, sel, foc, renaming, r.depth, r.pos, r.size, this.dropTarget === e.path, this.wb.activePath?.() === e.path, agent, gm].join("|");
    if (el.dataset.sig === sig) return;
    el.dataset.sig = sig;
    const keepInput = renaming && el.contains(this.edit.input);
    el.dataset.path = e.path;
    el.id = this.idOf(e.path);
    el.className = `wb-row node${e.ignored ? " ignored" : ""}${sel ? " selected" : ""}${foc ? " focused" : ""}${this.dropTarget === e.path ? " drop" : ""}${this.wb.activePath?.() === e.path ? " active" : ""}${agent ? ` agent-${agent}` : ""}`;
    el.setAttribute("aria-level", String(r.depth + 1));
    el.setAttribute("aria-setsize", String(r.size));
    el.setAttribute("aria-posinset", String(r.pos));
    el.setAttribute("aria-selected", String(sel));
    if (isDir) el.setAttribute("aria-expanded", String(open)); else el.removeAttribute("aria-expanded");
    el.draggable = !renaming;
    if (keepInput) return;
    const lock = e.sensitive === "deny" ? `<span class="wb-badge" role="img" aria-label="凭证文件，打不开" data-tip="凭证文件：能看到，控制台不打开">${icon("lock", "sm")}</span>`
      : e.sensitive === "ask" ? `<span class="wb-badge ask" role="img" aria-label="可能含密钥" data-tip="可能含密钥：打开时要先确认">${icon("lock", "sm")}</span>` : "";
    const link = e.kind === "link" || e.outside ? `<span class="wb-badge" role="img" aria-label="${e.outside ? "指向项目之外的链接" : "断开的链接"}" data-tip="${e.outside ? "指向项目之外：能看到，打不开" : "断开的软链接"}">${icon("external", "sm")}</span>` : "";
    el.innerHTML = `<span class="wb-twisty">${isDir ? icon(open ? "chevronDown" : "chevronRight", "sm") : ""}</span>`
      + `<span class="wb-ic">${icon(isDir ? "folder" : "file", "sm")}</span>`
      + (renaming ? "" : `<span class="wb-name"></span>`) + lock + link + agentBadge(agent) + gitBadge(gm);
    if (renaming) el.insertBefore(this.edit.input, el.children[2] || null);
    else el.querySelector(".wb-name").textContent = e.name;
    if (e.link_target) el.title = `→ ${e.link_target}`; else el.removeAttribute("title");
  }

  updateActive() {
    const id = this.focusPath && this.rowIndex.has(this.focusPath) ? this.idOf(this.focusPath) : null;
    if (id && document.getElementById(id)) this.el.setAttribute("aria-activedescendant", id);
    else this.el.removeAttribute("aria-activedescendant");
  }

  scrollToPath(path) {
    const i = this.rowIndex.get(path);
    if (i == null) return;
    const top = i * ROW, vp = this.el;
    if (top < vp.scrollTop) vp.scrollTop = top;
    else if (top + ROW > vp.scrollTop + vp.clientHeight) vp.scrollTop = top + ROW - vp.clientHeight;
    this.render();
  }

  /** 当前标签变了：高亮它，并在需要时展开定位 */
  setActive(path) {
    this.schedule();
    if (path && this.wb.state.get("layout").autoReveal !== false && !this.isVisible(path)) this.reveal(path);
  }

  isVisible(path) {
    const i = this.rowIndex.get(path);
    if (i == null) return false;
    return i * ROW >= this.el.scrollTop && (i + 1) * ROW <= this.el.scrollTop + this.el.clientHeight;
  }

  // ------------------------------------------------------------------ 焦点与选择
  nodeRows() { return this.rows.filter((r) => r.type === "node"); }
  firstNode() { return this.rows.find((r) => r.type === "node")?.path || null; }

  moveFocus(path, { select = true, extend = false } = {}) {
    if (!path) return;
    this.focusPath = path;
    if (extend && this.anchorPath) this.selectRange(this.anchorPath, path);
    else if (select) { this.selected = new Set([path]); this.anchorPath = path; }
    this.scrollToPath(path);
    this.schedule();
  }

  selectRange(a, b) {
    const ia = this.rowIndex.get(a), ib = this.rowIndex.get(b);
    if (ia == null || ib == null) return;
    const [lo, hi] = ia < ib ? [ia, ib] : [ib, ia];
    this.selected = new Set(this.rows.slice(lo, hi + 1).filter((r) => r.type === "node").map((r) => r.path));
  }

  step(delta) {
    const i = this.rowIndex.get(this.focusPath);
    let j = i == null ? 0 : i + delta;
    while (j >= 0 && j < this.rows.length && this.rows[j].type !== "node") j += Math.sign(delta) || 1;
    return this.rows[j]?.type === "node" ? this.rows[j].path : null;
  }

  /** 选中的条目（没有选中时是焦点所在的条目），按路径排序、去掉被父目录包含的 */
  targets() {
    const s = this.selected.size ? [...this.selected] : this.focusPath ? [this.focusPath] : [];
    s.sort();
    return s.filter((p, i) => !s.slice(0, i).some((q) => p.startsWith(q + "/")));
  }

  /**
   * 新建的目标目录：选中的焦点在目录上就是它，在文件上就是文件所在目录。
   * 树获得焦点时会把键盘焦点放到第一行但不选中（比如在内联输入框里按 Esc 之后），那不算用户选的位置，回到根目录。
   */
  targetDir() {
    const n = this.selected.has(this.focusPath) ? this.nodes.get(this.focusPath) : null;
    if (!n) return "";
    return n.kind === "dir" ? n.path : paths.parent(n.path);
  }

  // ------------------------------------------------------------------ 打开
  activate(path, { pinned = false, focusEditor = false } = {}) {
    const n = this.nodes.get(path);
    if (!n) return;
    if (n.kind === "dir") { this.expand(path, !this.expanded.has(path)); return; }
    this.wb.open(path, { preview: !pinned, focus: focusEditor });
    // 手机宽度下文件树盖在编辑区上：打开文件后收起，直接看到内容
    if (this.wb.narrow?.matches && this.wb.state.get("layout").sideOpen) this.wb.toggleSide();
  }

  // ------------------------------------------------------------------ 键盘
  onKey(e) {
    if (this.edit && e.target === this.edit.input) return;
    const mod = isMac ? e.metaKey : e.ctrlKey;
    const cur = this.focusPath, n = this.nodes.get(cur);
    const page = Math.max(1, Math.floor(this.el.clientHeight / ROW) - 1);
    let handled = true;
    switch (e.key) {
      case "ArrowDown": this.moveFocus(this.step(1) || cur, { extend: e.shiftKey }); break;
      case "ArrowUp": this.moveFocus(this.step(-1) || cur, { extend: e.shiftKey }); break;
      case "PageDown": this.moveFocus(this.step(page) || this.nodeRows().at(-1)?.path, { extend: e.shiftKey }); break;
      case "PageUp": this.moveFocus(this.step(-page) || this.firstNode(), { extend: e.shiftKey }); break;
      case "Home": this.moveFocus(this.firstNode(), { extend: e.shiftKey }); break;
      case "End": this.moveFocus(this.nodeRows().at(-1)?.path, { extend: e.shiftKey }); break;
      case "ArrowRight":
        if (n?.kind === "dir") { if (!this.expanded.has(cur)) this.expand(cur, true); else this.moveFocus(this.step(1)); }
        break;
      case "ArrowLeft":
        if (n?.kind === "dir" && this.expanded.has(cur)) this.expand(cur, false);
        else if (cur && paths.parent(cur)) this.moveFocus(paths.parent(cur));
        break;
      case "Enter": if (cur) this.activate(cur, { pinned: true, focusEditor: n?.kind !== "dir" }); break;
      case " ": if (cur) this.activate(cur, { pinned: false }); break;
      case "F2": if (cur) this.startRename(cur); break;
      case "Delete": this.remove(); break;
      case "Backspace": if (mod) this.remove(); else handled = false; break;
      case "Escape": if (this.selected.size > 1 && cur) { this.selected = new Set([cur]); this.schedule(); } else handled = false; break;
      case "ContextMenu": this.openContextMenu(null); break;
      default:
        if (e.key === "F10" && e.shiftKey) this.openContextMenu(null);
        else if (mod && e.key.toLowerCase() === "z" && !e.shiftKey) this.undo();
        else if (mod && e.key.toLowerCase() === "a") { this.selected = new Set(this.nodeRows().map((r) => r.path)); this.schedule(); }
        else if (e.key.length === 1 && !mod && !e.altKey && e.key !== " ") this.typeAhead(e.key);
        else handled = false;
    }
    if (handled) { e.preventDefault(); e.stopPropagation(); }
  }

  typeAhead(ch) {
    const now = performance.now();
    this.typeahead.buf = now - this.typeahead.at > 700 ? ch.toLowerCase() : this.typeahead.buf + ch.toLowerCase();
    this.typeahead.at = now;
    const rows = this.nodeRows();
    const start = Math.max(0, rows.findIndex((r) => r.path === this.focusPath));
    const single = this.typeahead.buf.length === 1;
    for (let k = 0; k < rows.length; k++) {
      const r = rows[(start + (single ? k + 1 : k)) % rows.length];
      if (this.nodes.get(r.path)?.name.toLowerCase().startsWith(this.typeahead.buf)) { this.moveFocus(r.path); return; }
    }
  }

  // ------------------------------------------------------------------ 鼠标
  rowOf(e) { return e.target.closest?.(".wb-row.node"); }

  onClick(e) {
    const row = this.rowOf(e);
    if (!row || (this.edit && row.contains(this.edit.input))) return;
    const path = row.dataset.path;
    this.el.focus({ preventScroll: true });
    if (e.metaKey || e.ctrlKey) {
      if (this.selected.has(path)) this.selected.delete(path); else this.selected.add(path);
      this.focusPath = this.anchorPath = path;
      this.schedule();
      return;
    }
    if (e.shiftKey && this.anchorPath) { this.focusPath = path; this.selectRange(this.anchorPath, path); this.schedule(); return; }
    this.moveFocus(path);
    if (e.target.closest(".wb-twisty") || this.nodes.get(path)?.kind === "dir") this.expand(path, !this.expanded.has(path));
    else this.activate(path, { pinned: false });
  }

  onDblClick(e) {
    const row = this.rowOf(e);
    if (!row) return;
    const n = this.nodes.get(row.dataset.path);
    if (n?.kind !== "dir") this.activate(n.path, { pinned: true, focusEditor: true });
  }

  onContextMenu(e) {
    e.preventDefault();
    const row = this.rowOf(e);
    if (row) {
      const path = row.dataset.path;
      if (!this.selected.has(path)) { this.selected = new Set([path]); this.anchorPath = path; }
      this.focusPath = path;
      this.schedule();
    } else { this.selected.clear(); this.focusPath = null; this.schedule(); }
    this.openContextMenu({ x: e.clientX, y: e.clientY });
  }

  /** 右键菜单：at 为空时（键盘打开）定位在焦点行下面 */
  openContextMenu(at) {
    document.querySelectorAll(".wb-menu-anchor").forEach((x) => x.remove());
    let x, y;
    if (at) ({ x, y } = at);
    else {
      const el = this.focusPath && document.getElementById(this.idOf(this.focusPath));
      const r = (el || this.el).getBoundingClientRect();
      x = r.left + 24; y = r.top + (el ? ROW : 0);
    }
    const anchor = h("span", { class: "wb-menu-anchor", tabindex: "-1", style: `left:${x}px;top:${y}px` });
    anchor.addEventListener("focus", () => { anchor.remove(); this.el.focus({ preventScroll: true }); });
    document.body.append(anchor);
    const ts = this.targets(), one = ts.length === 1 ? this.nodes.get(ts[0]) : null;
    const dir = this.targetDir();
    const term = this.wb.hasPanel?.("bottom", "terminal");
    const items = [
      { label: "新建文件…", icon: "filePlus", onSelect: () => this.startNew(dir, "file") },
      { label: "新建文件夹…", icon: "folder", onSelect: () => this.startNew(dir, "dir") },
    ];
    if (ts.length) {
      items.push("sep");
      if (one) items.push({ label: "重命名…", icon: "pencil", kbd: "F2", onSelect: () => this.startRename(one.path) });
      items.push({ label: ts.length > 1 ? `创建 ${ts.length} 个副本` : "创建副本", icon: "copy", onSelect: () => this.duplicate(ts) });
      items.push({ label: ts.length > 1 ? `删除 ${ts.length} 项` : "删除", icon: "x", danger: true, kbd: keyLabel("⌘ ⌫"), onSelect: () => this.remove() });
      items.push("sep");
      items.push({ label: "复制路径", icon: "copy", onSelect: () => this.copyPaths(ts, true) });
      items.push({ label: "复制相对路径", icon: "copy", onSelect: () => this.copyPaths(ts, false) });
    }
    // 终端没开时也能点：弹出服务端给的原因（怎么打开）
    items.push({ label: "在终端中打开", icon: "terminal", desc: term ? "" : "未启用", onSelect: () => this.wb.openTerminal(dir) });
    if (one) items.push({ label: one.kind === "dir" ? "下载为 zip" : "下载", icon: "download", disabled: one.sensitive === "deny" || one.outside, onSelect: () => this.download(one) });
    items.push("sep", { label: "回收站…", icon: "archive", onSelect: () => this.openTrash() }, { label: "全部折叠", icon: "layers", onSelect: () => this.collapseAll() },
      { label: "显示 .git 目录", icon: "eye", checked: this.showGitDir, toggle: true, onSelect: () => this.toggleGitDir() });
    openMenu(anchor, items, { align: "start", label: "文件操作" });
  }

  // ------------------------------------------------------------------ 内联输入
  makeInput(value, onCommit) {
    const input = h("input", { class: "wb-inline-input", type: "text", value, spellcheck: "false", "aria-label": "名称" });
    let done = false;
    const finish = async (commit) => {
      if (done) return;
      const v = input.value.trim();
      if (commit && v) {
        const err = validName(v);
        if (err) { input.classList.add("invalid"); input.setAttribute("aria-invalid", "true"); toast(err, { tone: "warning" }); input.focus(); return; }
        done = true;
        input.readOnly = true;   // 服务端要先打快照，大项目可能要几秒：这期间的按键不能改名字
        input.setAttribute("aria-busy", "true");
        input.classList.add("busy");
        const ok = await onCommit(v).catch((e) => { toast(e.message, { tone: "danger", title: "操作失败" }); return false; });
        input.readOnly = false;
        input.removeAttribute("aria-busy");
        input.classList.remove("busy");
        if (ok === false) { done = false; input.focus(); input.select(); return; }
      }
      done = true;
      this.edit = null;
      input.remove();
      this.refresh();
      this.el.focus({ preventScroll: true });
    };
    input.addEventListener("keydown", (e) => {
      e.stopPropagation();
      if (input.readOnly) { if (e.key !== "Tab") e.preventDefault(); return; }
      if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); finish(true); }
      else if (e.key === "Escape") { e.preventDefault(); finish(false); }
    });
    input.addEventListener("blur", () => setTimeout(() => { if (!done && document.activeElement !== input) finish(!!input.value.trim()); }, 0));
    input.addEventListener("click", (e) => e.stopPropagation());
    return input;
  }

  async startNew(dir, kind) {
    if (dir && !this.expanded.has(dir)) await this.expand(dir, true);
    const input = this.makeInput("", async (name) => {
      const path = paths.join(dir, name);
      if (kind === "dir") await this.fs.mkdir(path); else await this.fs.create(path);
      await this.reloadDir(dir);
      this.reveal(path, { focus: true });
      if (kind === "file") this.wb.open(path, { preview: false });
      announce(`已新建${kind === "dir" ? "文件夹" : "文件"} ${name}`);
      return true;
    });
    this.edit = { mode: "new", dir, kind, input };
    this.flatten();
    const i = this.rows.findIndex((r) => r.type === "input");
    if (i >= 0 && (i * ROW < this.el.scrollTop || (i + 1) * ROW > this.el.scrollTop + this.el.clientHeight)) this.el.scrollTop = Math.max(0, i * ROW - ROW * 2);
    this.refresh(true);
    input.focus();   // 同步聚焦：紧跟着敲的字不能落到文件树上
  }

  startRename(path) {
    const n = this.nodes.get(path);
    if (!n) return;
    const input = this.makeInput(n.name, async (name) => {
      if (name === n.name) return true;
      const to = paths.join(paths.parent(path), name);
      try { await this.fs.rename(path, to); }
      catch (e) {
        if (e.status !== 409) throw e;
        const ok = await confirmDialog({ title: `${name} 已存在`, desc: "覆盖后，原来的文件会移进回收站，可以恢复。", confirmText: "覆盖", danger: true });
        if (!ok) return false;
        await this.fs.rename(path, to, true);
      }
      this.wb.renamed?.(path, to);
      await this.reloadDir(paths.parent(path));
      this.reveal(to, { focus: true });
      announce(`已重命名为 ${name}`);
      return true;
    });
    this.edit = { mode: "rename", path, input };
    this.scrollToPath(path);
    this.refresh(true);
    input.focus();
    const dot = n.kind === "dir" ? -1 : n.name.lastIndexOf(".");
    input.setSelectionRange(0, dot > 0 ? dot : n.name.length);   // 默认选中不含扩展名的部分
  }

  // ------------------------------------------------------------------ 文件操作
  async remove() {
    const ts = this.targets().filter((p) => this.nodes.has(p));
    if (!ts.length) return;
    const at = this.rowIndex.get(this.focusPath) ?? 0;
    let res;
    try { res = await this.fs.remove(ts); }
    catch (e) { toast(e.message, { tone: "danger", title: "删除失败" }); return; }
    const ok = res.items.filter((i) => i.ok), bad = res.items.filter((i) => !i.ok);
    for (const p of new Set(ok.map((i) => paths.parent(i.path)))) await this.reloadDir(p);
    if (ok.length) {
      this.lastTrash = res.trash_id;
      this.wb.removed?.(ok.map((i) => i.path));
      const what = ok.length === 1 ? `「${paths.name(ok[0].path)}」` : `${ok.length} 项`;
      toast(`${what}已移到回收站，7 天内可以恢复。`, { title: "已删除", tone: "success", timeout: 8000, action: { label: "撤销", run: () => this.undo(res.trash_id) } });
      announce(`已删除 ${what}，按 ${keyLabel("⌘ Z")} 撤销`);
      const rows = this.rows;
      let j = Math.min(at, rows.length - 1);
      while (j > 0 && rows[j]?.type !== "node") j--;
      if (rows[j]?.type === "node") this.moveFocus(rows[j].path);
    }
    if (bad.length) toast(bad.map((i) => `${i.path}：${i.detail}`).join("\n"), { tone: "danger", title: `${bad.length} 项没有删除` });
  }

  async undo(trashId = this.lastTrash, { title = "已撤销删除" } = {}) {
    if (!trashId) { toast("没有可以撤销的删除。"); return; }
    try {
      const res = await this.fs.restore(trashId, "rename");
      if (trashId === this.lastTrash) this.lastTrash = null;
      const ok = res.results.filter((r) => r.ok);
      for (const p of new Set(ok.map((r) => paths.parent(r.to)))) await this.reloadDir(p);
      this.wb.restored?.(ok.map((r) => r.to));
      if (ok[0]) this.reveal(ok[0].to, { focus: document.activeElement === this.el });
      const renamed = ok.filter((r) => r.to !== r.path);
      toast(renamed.length ? `原位置已有同名文件，恢复成了 ${renamed.map((r) => paths.name(r.to)).join("、")}` : `已恢复 ${ok.length} 项`, { tone: "success", title });
      const bad = res.results.filter((r) => !r.ok);
      if (bad.length) toast(bad.map((r) => `${r.path}：${r.detail}`).join("\n"), { tone: "danger", title: `${bad.length} 项没有恢复` });
    } catch (e) { toast(e.message, { tone: "danger", title: "撤销失败" }); }
  }

  /**
   * 回收站：删除提示说“7 天内可以恢复”，撤销按钮和 ⌘Z 只管最近一次（刷新就没了），这里列出全部条目。
   * 恢复与撤销同一套（同名冲突时换名）；永久删除再确认一次。
   */
  async openTrash() {
    const box = h("ul", { class: "list wb-trash", "aria-label": "回收站条目" });
    const render = async () => {
      let entries;
      try { entries = (await this.fs.trash()).entries || []; }
      catch (e) { box.replaceChildren(h("li", { class: "muted" }, e.message)); return; }
      if (!entries.length) { box.replaceChildren(h("li", { class: "muted wb-trash-empty" }, "回收站是空的。")); return; }
      box.replaceChildren(...entries.map((t) => {
        const names = t.items.map((i) => i.orig);
        const label = names.length > 3 ? `${names.slice(0, 3).join("、")} 等 ${names.length} 项` : names.join("、");
        const restore = h("button", { class: "btn sm", type: "button" }, h("span", { html: icon("undo", "sm") }), "恢复");
        const purge = h("button", { class: "btn sm danger-outline", type: "button" }, "永久删除");
        restore.onclick = async () => { restore.disabled = purge.disabled = true; await this.undo(t.id, { title: "已从回收站恢复" }); render(); };
        purge.onclick = async () => {
          const ok = await confirmDialog({ title: "永久删除？", desc: `${label} 会从磁盘上删掉，不能再恢复。`, confirmText: "永久删除", danger: true });
          if (!ok) return;
          try { await this.fs.purge(t.id); } catch (e) { toast(e.message, { tone: "danger", title: "永久删除失败" }); }
          render();
        };
        return h("li", { class: "list-row" },
          h("span", { html: icon(t.items.some((i) => i.kind === "dir") ? "folder" : "file", "sm") }),
          h("span", { class: "p mono", title: names.join("\n") }, label),
          h("span", { class: "muted", title: fmt.time(t.deleted_at) }, fmt.ago(t.deleted_at)),
          h("span", { class: "row-actions" }, restore, purge));
      }));
    };
    await render();
    await dialog({ title: "回收站", desc: "删除的文件在这里保留 7 天（总量超过 2GB 时从最早的开始清理）。", iconName: "archive",
      body: box, confirmText: "关闭", hideCancel: true, wide: true });
  }

  async duplicate(ts) {
    const groups = new Map();
    for (const p of ts) { const d = paths.parent(p); if (!groups.has(d)) groups.set(d, []); groups.get(d).push(p); }
    for (const [dir, list] of groups) {
      try {
        const res = await this.fs.copy(list, dir);
        await this.reloadDir(dir);
        const made = res.results.filter((r) => r.ok);
        if (made[0]) this.reveal(made[0].to);
        const bad = res.results.filter((r) => !r.ok);
        if (bad.length) toast(bad.map((r) => `${r.path}：${r.detail}`).join("\n"), { tone: "danger", title: "没有复制" });
      } catch (e) { toast(e.message, { tone: "danger", title: "复制失败" }); }
    }
  }

  async copyPaths(ts, absolute) {
    const text = ts.map((p) => (absolute ? `${this.wb.root}/${p}` : p)).join("\n");
    if (await copyText(text)) toast(text, { title: absolute ? "已复制路径" : "已复制相对路径", tone: "success" });
    else toast("浏览器拒绝了剪贴板访问", { tone: "warning" });
  }

  download(n) {
    const a = h("a", { href: n.kind === "dir" ? this.fs.zipUrl(n.path) : this.fs.rawUrl(n.path, { download: true }), download: "" });
    document.body.append(a);
    a.click();
    a.remove();
  }

  // ------------------------------------------------------------------ 拖拽
  onDragStart(e) {
    const row = this.rowOf(e);
    if (!row) return;
    const path = row.dataset.path;
    if (!this.selected.has(path)) { this.selected = new Set([path]); this.focusPath = this.anchorPath = path; this.schedule(); }
    const ts = this.targets();
    e.dataTransfer.setData(DRAG_TYPE, JSON.stringify(ts));
    e.dataTransfer.setData("text/plain", ts.join("\n"));
    e.dataTransfer.effectAllowed = "copyMove";
    this.dragging = ts;
  }

  dropDirOf(e) {
    const row = this.rowOf(e);
    if (!row) return "";
    const n = this.nodes.get(row.dataset.path);
    return n?.kind === "dir" ? n.path : paths.parent(n?.path || "");
  }

  onDragOver(e) {
    const types = [...(e.dataTransfer?.types || [])];
    const internal = types.includes(DRAG_TYPE), files = types.includes("Files");
    if (!internal && !files) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = internal ? "move" : "copy";
    const dir = this.dropDirOf(e);
    this.setDropTarget(dir);
    const row = this.rowOf(e);
    const hover = row && this.nodes.get(row.dataset.path)?.kind === "dir" && !this.expanded.has(row.dataset.path) ? row.dataset.path : null;
    if (hover !== this.hoverDir) {
      clearTimeout(this.hoverTimer);
      this.hoverDir = hover;
      if (hover) this.hoverTimer = setTimeout(() => this.expand(hover, true), 600);
    }
  }

  setDropTarget(dir) {
    if (this.dropTarget === dir) return;
    this.dropTarget = dir;
    this.el.classList.toggle("drop-root", dir === "");
    if (dir == null) { clearTimeout(this.hoverTimer); this.hoverDir = null; }
    this.schedule();
  }

  async onDrop(e) {
    e.preventDefault();
    const dir = this.dropDirOf(e);
    this.setDropTarget(null);
    const raw = e.dataTransfer.getData(DRAG_TYPE);
    if (raw) {
      const list = JSON.parse(raw).filter((p) => paths.parent(p) !== dir && !paths.within(dir, p));
      this.dragging = null;
      if (list.length) await this.moveInto(list, dir);
      return;
    }
    const items = [...(e.dataTransfer.items || [])].filter((it) => it.kind === "file");
    const folders = items.filter((it) => it.webkitGetAsEntry?.()?.isDirectory).map((it) => it.webkitGetAsEntry().name);
    const files = [...(e.dataTransfer.files || [])].filter((f) => !folders.includes(f.name));
    if (folders.length) toast(`只能上传单个文件，跳过了文件夹 ${folders.join("、")}；文件夹请在终端里复制进项目`, { tone: "warning" });
    if (files.length) await this.upload(files, dir);
  }

  async moveInto(list, dir, overwrite = false) {
    try {
      const res = await this.fs.move(list, dir, overwrite);
      const ok = res.results.filter((r) => r.ok), exists = res.results.filter((r) => !r.ok && r.code === "exists");
      for (const d of new Set([dir, ...ok.map((r) => paths.parent(r.path))])) await this.reloadDir(d);
      for (const r of ok) this.wb.renamed?.(r.path, r.to);
      if (ok.length) announce(`已移动 ${ok.length} 项到 ${dir || "项目根目录"}`);
      if (exists.length && !overwrite) {
        const yes = await confirmDialog({ title: `${exists.length} 项在目标位置已存在`, desc: "覆盖后，目标位置原来的文件会移进回收站。", confirmText: "覆盖", danger: true });
        if (yes) await this.moveInto(exists.map((r) => r.path), dir, true);
      }
      const bad = res.results.filter((r) => !r.ok && r.code !== "exists");
      if (bad.length) toast(bad.map((r) => `${r.path}：${r.detail}`).join("\n"), { tone: "danger", title: `${bad.length} 项没有移动` });
    } catch (err) { toast(err.message, { tone: "danger", title: "移动失败" }); }
  }

  async upload(files, dir) {
    let done = 0;
    for (const f of files) {
      if (f.size > UPLOAD_MAX) { toast(`${f.name} 超过 8MB，请在终端里复制进项目`, { tone: "warning", title: "没有上传" }); continue; }
      const path = paths.join(dir, f.name);
      try { await this.fs.upload(path, f); done++; }
      catch (e) {
        if (e.status === 409) {
          const yes = await confirmDialog({ title: `${f.name} 已存在`, desc: "覆盖后，原来的文件会移进回收站。", confirmText: "覆盖", danger: true });
          if (yes) { try { await this.fs.upload(path, f, true); done++; } catch (e2) { toast(e2.message, { tone: "danger", title: `${f.name} 上传失败` }); } }
        } else toast(e.message, { tone: "danger", title: `${f.name} 上传失败` });
      }
    }
    await this.reloadDir(dir);
    if (done) { toast(`已上传 ${done} 个文件到 ${dir || "项目根目录"}`, { tone: "success" }); }
  }

  dispose() { cancelAnimationFrame(this.raf); for (const t of this.reloadTimers.values()) clearTimeout(t); }
}

/** 文件名校验：不能含 /、不能是 . 或 ..、不能含控制字符 */
export function validName(v) {
  if (v.includes("/") || v.includes("\\")) return "名称里不能有 / 或 \\";
  if (v === "." || v === "..") return "名称不能是 . 或 ..";
  if (/[\u0000-\u001f\u007f]/.test(v)) return "名称里不能有控制字符";
  if (new TextEncoder().encode(v).length > 255) return "名称太长（最多 255 字节）";
  return "";
}

/** git 标记：文件给字母，目录给圆点；读屏读到的是文字说明 */
function gitBadge(gm) {
  if (!gm) return "";
  if (gm.startsWith("dot:")) {
    const g = GIT[gm.slice(4)];
    return `<span class="wb-git wb-git-dot ${g.cls}" role="img" aria-label="里面有未提交的改动" data-tip="里面有未提交的改动"></span>`;
  }
  const g = GIT[gm];
  return `<span class="wb-git ${g.cls}" role="img" aria-label="${g.text}" data-tip="git：${g.text}">${gm === "C" ? "!" : gm}</span>`;
}
