// 工作台外壳：#/p/<项目>/ide（默认项目是 #/ide）。每个项目的工作台 DOM 只建一次，切到别的页面时只是隐藏，
// 标签、展开状态、滚动位置都还在。
//
//   ┌活动栏┬侧面板（资源管理器 / 搜索）┬编辑区（最多两栏）┬右侧面板（可收起）┐
//   │      │                          ├────────────────┤                 │
//   │      │                          │底部面板          │                 │
//
// 底部和右侧面板由其他模块注册：registerPanel(slot, id, mount, { title, icon, order })，
// mount(el, wb) 返回 { focus?, show?, hide?, dispose?, wbVisible?(on) }；第一次打开那个面板时才调用。
// wbVisible：整个工作台显示 / 隐藏（切到别的页面、别的项目）时通知面板。
import { $, h, isMac, keyLabel } from "../lib/dom.js";
import { icon } from "../lib/icons.js";
import { announce, confirmDialog, setTitle, toast } from "../lib/ui.js";
import { AgentActivity, selectionBlock } from "./agentlink.js";
import { languageId } from "./cm.js";
import { DocRegistry } from "./doc.js";
import { EditorArea } from "./editors.js";
import { onEvents, onStatus } from "./events.js";
import { fsApi, paths } from "./fsapi.js";
import { QuickOpen } from "./quickopen.js";
import { SearchPanel } from "./search.js";
import { splitter } from "./split.js";
import { DEFAULT_LAYOUT, createState } from "./state.js";
import { FileTree } from "./tree.js";

const PANELS = { bottom: new Map(), right: new Map() };
const instances = new Map();   // pid → Workbench
const pending = new Map();     // pid → [fn]：从别的页面跳进工作台后要做的事（打开对比、粘贴到终端）

/** 在当前项目的工作台里做一件事：工作台正显示着就直接做，否则先跳过去，等它恢复完标签再做 */
export function withWorkbench(app, fn) {
  const wb = instances.get(app.pid);
  if (wb?.visible) { wb.ready.then(() => fn(wb)); return; }
  if (!pending.has(app.pid)) pending.set(app.pid, []);
  pending.get(app.pid).push(fn);
  app.navigate(app.link("/ide"));
}

/** 注册底部 / 右侧面板（终端、会话等）。已经建好的工作台会立刻出现对应的入口 */
export function registerPanel(slot, id, mount, meta = {}) {
  if (!PANELS[slot]) throw new Error(`没有这个面板位置：${slot}`);
  PANELS[slot].set(id, { id, mount, title: meta.title || id, icon: meta.icon || "panel", order: meta.order || 0, shortcut: meta.shortcut || "" });
  for (const wb of instances.values()) wb.renderPanelTabs(slot);
}

export const panelsIn = (slot) => [...PANELS[slot].values()].sort((a, b) => a.order - b.order);

/** 路由进入工作台：建（或复用）这个项目的工作台并显示。返回给 app.view 的对象，dispose 只是隐藏 */
export function mountWorkbench(app, pid, query = {}) {
  const host = $("#workbench");
  let wb = instances.get(pid);
  if (!wb) {
    wb = new Workbench(app, pid, { root: app.info?.workspace || "", name: app.projects.find((p) => p.id === pid)?.name || paths.name(app.info?.workspace || "") || "项目", files: app.info?.capabilities?.files });
    instances.set(pid, wb);
    host.append(wb.el);
    wb.start();
  }
  for (const [id, other] of instances) other.el.hidden = id !== pid;
  host.hidden = false;
  $("#main").hidden = true;
  $("#main").replaceChildren();   // 上一页（比如整页会话）的 DOM 不留着：右栏会话用的是同一套元素 id
  document.documentElement.classList.add("wb-mode");
  $("#app").classList.toggle("wb-nav-hidden", !!wb.state.get("layout").navHidden);
  wb.setVisible(true);
  setTitle(`工作台 · ${wb.name}`);
  if (query.open) wb.open(query.open, { preview: false, focus: true, line: +query.line || undefined });
  const todo = pending.get(pid);
  if (todo) { pending.delete(pid); wb.ready.then(() => { for (const fn of todo) fn(wb); }); }
  return {
    workbench: wb,
    commands: () => wb.commands(),
    dispose() { wb.setVisible(false); host.hidden = true; $("#main").hidden = false; document.documentElement.classList.remove("wb-mode"); $("#app").classList.remove("wb-nav-hidden"); },
  };
}

export const workbenchOf = (pid) => instances.get(pid) || null;

/** Ctrl+` / Ctrl+⇧+`：看物理键位；没有 code 的合成事件（自动化、部分输入法）退回看字符 */
export const isBackquote = (e) => e.code === "Backquote" || e.key === "`" || (e.shiftKey && e.key === "~");

export class Workbench {
  constructor(app, pid, { root, name, files }) {
    this.app = app;
    this.pid = pid;
    this.root = root;
    this.name = name;
    this.filesCap = files;
    this.fs = fsApi(pid);
    this.state = createState(pid);
    // 手机宽度下侧面板是盖在编辑区上的覆盖层：进来时先收起，让编辑区（或“没有打开的文件”的提示）露出来
    this.narrow = matchMedia("(max-width: 720px)");
    if (this.narrow.matches && this.state.get("layout").sideOpen) this.state.layout({ sideOpen: false });
    this.visible = false;
    this.ready = Promise.resolve();
    this.panels = { bottom: new Map(), right: new Map() };   // 已挂载的面板实例
    this.agent = new AgentActivity(pid, root);   // agent 正在改 / 刚改过的文件（会话视图转来的 Run 事件）
    this.build();
    this.agent.onChange((path) => { this.tree.schedule(); this.editors.agentMark(path); });
  }

  setVisible(on) {
    if (this.visible === on) return;
    this.visible = on;
    for (const slot of ["bottom", "right"]) for (const x of this.panels[slot].values()) x.api.wbVisible?.(on);
  }

  // ------------------------------------------------------------------ DOM
  build() {
    const L = this.state.get("layout");
    const uid = `wb-${Math.random().toString(36).slice(2, 8)}`;
    this.el = h("div", { class: "wb", "data-pid": this.pid });
    this.activity = h("nav", { class: "wb-activity", role: "toolbar", "aria-orientation": "vertical", "aria-label": "工作台视图" });
    this.side = h("aside", { class: "wb-side", id: `${uid}-side`, "aria-label": "侧面板" });
    this.center = h("div", { class: "wb-center" });
    this.bottom = h("section", { class: "wb-bottom", id: `${uid}-bottom`, "aria-label": "底部面板" });
    this.right = h("aside", { class: "wb-right", id: `${uid}-right`, "aria-label": "右侧面板" });
    this.statusbar = h("footer", { class: "wb-statusbar", "aria-label": "工作台状态" });

    this.tree = new FileTree(this);
    this.docs = new DocRegistry(this);   // 打开着的文本缓冲区（两栏共用、未保存的修改、冲突）
    this.editors = new EditorArea(this);
    this.search = new SearchPanel(this);
    this.quick = new QuickOpen(this);

    // 侧面板：标题行（视图名、项目名、操作按钮）+ 内容
    this.sideHead = h("div", { class: "wb-side-head" });
    this.sideBody = h("div", { class: "wb-side-body" });
    this.explorer = h("div", { class: "wb-explorer" }, this.tree.el);
    this.sideBody.append(this.explorer, this.search.el);
    this.side.append(this.sideHead, this.sideBody);

    // 容器还没挂上（宽高为 0）时不设上限，免得按 0 宽夹出一个极小值
    const cap = (size, lo, f) => () => (size() ? Math.max(lo, f(size())) : Infinity);
    const css = (name) => (v) => this.el.style.setProperty(name, `${v}px`);
    const store = (key, name) => (v) => { this.state.get("layout")[key] = v; css(name)(v); };
    this.sideSep = splitter({ axis: "x", label: "调整侧面板宽度", controls: this.side.id, min: 160, max: cap(() => this.el.clientWidth, 200, (w) => w * 0.5), def: DEFAULT_LAYOUT.side,
      get: () => this.state.get("layout").side, set: store("side", "--wb-side"), show: css("--wb-side"),
      onCommit: (v) => this.state.layout({ side: v }) });
    this.rightSep = splitter({ axis: "x", label: "调整右侧面板宽度", controls: this.right.id, min: 260, max: cap(() => this.el.clientWidth, 300, (w) => w * 0.5), def: DEFAULT_LAYOUT.right, invert: true,
      get: () => this.state.get("layout").right, set: store("right", "--wb-right"), show: css("--wb-right"),
      onCommit: (v) => this.state.layout({ right: v }) });
    this.bottomSep = splitter({ axis: "y", label: "调整底部面板高度", controls: this.bottom.id, min: 100, max: cap(() => this.center.clientHeight, 160, (h) => h - 120), def: DEFAULT_LAYOUT.bottom, invert: true,
      get: () => this.state.get("layout").bottom, set: store("bottom", "--wb-bottom"), show: css("--wb-bottom"),
      onCommit: (v) => this.state.layout({ bottom: v }) });
    new ResizeObserver(() => { if (this.el.clientWidth) { this.sideSep.refresh(); this.rightSep.refresh(); this.bottomSep.refresh(); } }).observe(this.el);
    this.sideSep.el.classList.add("side");
    this.rightSep.el.classList.add("right");

    // 面板头：左边是 tablist（只放标签），右边是“收起面板”按钮；按钮不能放进 tablist 里
    this.bottomTabs = h("div", { class: "wb-paneltabs", "data-label": "底部面板" });
    this.bottomBody = h("div", { class: "wb-panelbody" });
    this.bottom.append(this.bottomTabs, this.bottomBody);
    this.rightTabs = h("div", { class: "wb-paneltabs", "data-label": "右侧面板" });
    this.rightBody = h("div", { class: "wb-panelbody" });
    this.right.append(this.rightTabs, this.rightBody);

    this.center.append(this.editors.el, this.bottomSep.el, this.bottom);
    const main = h("div", { class: "wb-main" }, this.activity, this.side, this.sideSep.el, this.center, this.rightSep.el, this.right);
    this.el.append(main, this.statusbar);
    this.el.style.setProperty("--wb-side", `${L.side}px`);
    this.el.style.setProperty("--wb-right", `${L.right}px`);
    this.el.style.setProperty("--wb-bottom", `${L.bottom}px`);

    this.renderActivity();
    this.renderSideHead();
    this.renderPanelTabs("bottom");
    this.renderPanelTabs("right");
    this.applyLayout();
    this.renderStatus();

    this.editors.onChange((path) => { this.tree.setActive(path); this.renderStatus(); if (this.visible) setTitle(`${path ? paths.name(path) + " · " : ""}工作台 · ${this.name}`); });
  }

  start() {
    if (this.filesCap && this.filesCap.enabled === false) {
      this.explorer.innerHTML = "";
      this.explorer.append(h("div", { class: "empty-state" }, "这个服务没有启用文件接口。"));
      return;
    }
    this.unsub = onEvents(this.pid, (msg) => {
      if (msg.type === "project" && msg.event === "close") return;
      this.tree.onFsEvent(msg);
      this.editors.onFsEvent(msg);
      this.quick.onFsEvent(msg);
    });
    this.unstatus = onStatus((s) => { this.watchMode = s.mode; this.connected = s.connected; this.renderStatus(); });
    // 先列出根目录再恢复标签：预览要靠文件树的条目判断敏感文件，省掉不必要的请求
    this.ready = this.tree.start().catch((e) => toast(e.message, { tone: "danger", title: "无法列出项目文件" })).finally(() => this.editors.restore());
    // 上次开着的底部 / 右侧面板（刷新页面后终端接着显示）：只挂载，不抢焦点
    const L = this.state.get("layout");
    if (L.bottomOpen && PANELS.bottom.has(L.bottomPanel)) this.openPanel("bottom", L.bottomPanel, { focus: false });
    if (L.rightOpen && PANELS.right.has(L.rightPanel)) this.openPanel("right", L.rightPanel, { focus: false });
  }

  renderActivity() {
    const L = this.state.get("layout");
    const views = [
      { id: "explorer", label: "资源管理器", icon: "folder", key: keyLabel("⌘ ⇧ E") },
      { id: "search", label: "在文件中搜索", icon: "search", key: keyLabel("⌘ ⇧ F") },
    ];
    this.activity.innerHTML = "";
    for (const v of views) {
      const on = L.sideOpen && L.sideView === v.id;
      const b = h("button", { class: `wb-act${on ? " on" : ""}`, type: "button", "aria-pressed": String(on), "aria-label": `${v.label}（${v.key}）`, "data-tip": `${v.label} ${v.key}`, "aria-controls": this.side.id });
      b.innerHTML = icon(v.icon);
      b.onclick = () => this.showView(v.id, { toggle: true });
      this.activity.append(b);
    }
    this.activity.append(h("span", { class: "grow" }));
    for (const slot of ["bottom", "right"]) {
      for (const p of panelsIn(slot)) {
        const on = slot === "bottom" ? L.bottomOpen && L.bottomPanel === p.id : L.rightOpen && L.rightPanel === p.id;
        const b = h("button", { class: `wb-act${on ? " on" : ""}`, type: "button", "aria-pressed": String(on), "aria-label": `${p.title}${p.shortcut ? `（${p.shortcut}）` : ""}`, "data-tip": `${p.title} ${p.shortcut}` });
        b.innerHTML = icon(p.icon);
        b.onclick = () => this.togglePanel(slot, p.id);
        this.activity.append(b);
      }
    }
    const nav = h("button", { class: "wb-act", type: "button", "aria-pressed": String(!L.navHidden), "aria-label": L.navHidden ? "显示主导航" : "隐藏主导航（腾出宽度）", "data-tip": L.navHidden ? "显示主导航" : "隐藏主导航" });
    nav.innerHTML = icon("menu");
    nav.onclick = () => this.toggleNav();
    this.activity.append(nav);
  }

  renderSideHead() {
    const L = this.state.get("layout");
    this.sideHead.innerHTML = "";
    const title = h("h2", { class: "wb-side-title" }, L.sideView === "search" ? "搜索" : "资源管理器");
    const proj = h("span", { class: "wb-side-proj", title: this.root }, this.name);
    const actions = h("div", { class: "wb-side-actions" });
    if (L.sideView === "explorer") {
      for (const [ic, label, run] of [
        ["filePlus", "新建文件", () => this.tree.startNew(this.tree.targetDir(), "file")],
        ["folder", "新建文件夹", () => this.tree.startNew(this.tree.targetDir(), "dir")],
        ["refresh", "刷新", () => { for (const d of this.tree.dirs.keys()) this.tree.scheduleReload(d, 0); this.tree.scheduleGit(0); }],
        ["layers", "全部折叠", () => this.tree.collapseAll()],
      ]) {
        const b = h("button", { class: "btn ghost icon sm", type: "button", "aria-label": label, "data-tip": label });
        b.innerHTML = icon(ic, "sm");
        b.onclick = run;
        actions.append(b);
      }
    }
    this.sideHead.append(h("div", { class: "wb-side-names" }, title, proj), actions);
    this.explorer.hidden = L.sideView !== "explorer";
    this.search.el.hidden = L.sideView !== "search";
    this.side.setAttribute("aria-label", L.sideView === "search" ? "搜索" : "资源管理器");
  }

  applyLayout() {
    const L = this.state.get("layout");
    this.el.classList.toggle("no-side", !L.sideOpen);
    const hasBottom = L.bottomOpen && panelsIn("bottom").length;
    const hasRight = L.rightOpen && panelsIn("right").length;
    this.el.classList.toggle("no-bottom", !hasBottom);
    this.el.classList.toggle("no-right", !hasRight);
    this.side.hidden = !L.sideOpen;
    this.sideSep.el.hidden = !L.sideOpen;
    this.bottom.hidden = this.bottomSep.el.hidden = !hasBottom;
    this.right.hidden = this.rightSep.el.hidden = !hasRight;
    this.sideSep.refresh();
  }

  renderStatus() {
    const git = this.tree.git;
    const mode = this.watchMode === "watchfiles" ? "实时监听" : this.watchMode === "poll" ? "轮询（每 1–2 秒）" : "连接中…";
    const cur = this.activePath();
    this.statusbar.innerHTML = "";
    const left = h("div", { class: "l" });
    left.append(h("span", { class: "it", title: this.root }, h("span", { html: icon("folder", "sm") }), this.name));
    if (git) left.append(h("span", { class: "it" }, h("span", { html: icon("branch", "sm") }), "git"));
    const right = h("div", { class: "r" });
    if (cur) right.append(h("span", { class: "it mono" }, cur));
    right.append(h("span", { class: `it${this.connected === false ? " warn" : ""}`, title: "文件变更推送" }, h("span", { html: icon(this.connected === false ? "alert" : "activity", "sm") }), this.connected === false ? "推送已断开，正在重连" : mode));
    this.statusbar.append(left, right);
  }

  // ------------------------------------------------------------------ 视图与面板
  showView(id, { toggle = false, focus = true } = {}) {
    const L = this.state.get("layout");
    if (toggle && L.sideOpen && L.sideView === id) { this.state.layout({ sideOpen: false }); }
    else this.state.layout({ sideOpen: true, sideView: id });
    this.applyLayout();
    this.renderActivity();
    this.renderSideHead();
    if (focus && this.state.get("layout").sideOpen) requestAnimationFrame(() => (id === "search" ? this.search.focusInput() : this.tree.el.focus()));
  }

  toggleSide() {
    const L = this.state.get("layout");
    this.state.layout({ sideOpen: !L.sideOpen });
    this.applyLayout();
    this.renderActivity();
    announce(L.sideOpen ? "已收起侧面板" : "已展开侧面板");
  }

  toggleNav() {
    const hidden = !this.state.get("layout").navHidden;
    this.state.layout({ navHidden: hidden });
    $("#app").classList.toggle("wb-nav-hidden", hidden);
    this.renderActivity();
    announce(hidden ? "已隐藏主导航" : "已显示主导航");
  }

  hasPanel(slot, id) { return PANELS[slot]?.has(id) || false; }

  renderPanelTabs(slot) {
    const head = slot === "bottom" ? this.bottomTabs : this.rightTabs;
    const L = this.state.get("layout");
    const cur = slot === "bottom" ? L.bottomPanel : L.rightPanel;
    head.innerHTML = "";
    const tabs = h("div", { class: "wb-ptablist", role: "tablist", "aria-label": head.dataset.label });
    for (const p of panelsIn(slot)) {
      const on = p.id === cur;
      const b = h("button", { class: `wb-ptab${on ? " on" : ""}`, role: "tab", type: "button", "aria-selected": String(on), tabindex: on ? "0" : "-1" });
      b.innerHTML = icon(p.icon, "sm");
      b.append(h("span", {}, p.title));
      b.onclick = () => this.openPanel(slot, p.id);
      tabs.append(b);
    }
    const close = h("button", { class: "btn ghost icon sm wb-pclose", type: "button", "aria-label": "收起面板", "data-tip": "收起面板" });
    close.innerHTML = icon("x", "sm");
    close.onclick = () => this.closePanel(slot);
    head.append(tabs, h("span", { class: "grow" }), close);
    if (this.activity) this.renderActivity();
    this.applyLayout?.();
  }

  /** 打开某个面板（第一次打开时才挂载）；返回面板实例 */
  openPanel(slot, id, { focus = true } = {}) {
    const def = PANELS[slot].get(id);
    if (!def) return null;
    const body = slot === "bottom" ? this.bottomBody : this.rightBody;
    let inst = this.panels[slot].get(id);
    if (!inst) {
      const el = h("div", { class: "wb-panel-host", "data-panel": id });
      body.append(el);
      inst = { el, api: def.mount(el, this) || {} };
      this.panels[slot].set(id, inst);
    }
    for (const [pid, x] of this.panels[slot]) { const on = pid === id; x.el.hidden = !on; if (on) x.api.show?.(); else x.api.hide?.(); }
    this.state.layout(slot === "bottom" ? { bottomOpen: true, bottomPanel: id } : { rightOpen: true, rightPanel: id });
    this.renderPanelTabs(slot);
    this.applyLayout();
    if (focus) requestAnimationFrame(() => inst.api.focus?.());
    return inst.api;
  }

  closePanel(slot) {
    this.state.layout(slot === "bottom" ? { bottomOpen: false } : { rightOpen: false });
    for (const x of this.panels[slot].values()) x.api.hide?.();
    this.applyLayout();
    this.renderActivity();
    this.editors.group().current()?.viewer?.focus();
  }

  togglePanel(slot, id) {
    const L = this.state.get("layout");
    const open = slot === "bottom" ? L.bottomOpen : L.rightOpen;
    const cur = slot === "bottom" ? L.bottomPanel : L.rightPanel;
    const target = id || cur || panelsIn(slot)[0]?.id;
    if (!target) { if (slot === "bottom") this.terminalOff(); else toast("没有可以显示的面板"); return; }
    if (open && cur === target) this.closePanel(slot); else this.openPanel(slot, target);
  }

  /** 终端没开时说明原因（服务端在 /api/info 里给出：--expose 没加 --terminal、--no-token、缺 [ide] 依赖……） */
  terminalOff() {
    toast(this.app.info?.capabilities?.terminal?.reason || "这个服务没有启用集成终端", { title: "终端不可用", tone: "warning", timeout: 8000 });
  }

  /** 右键菜单里的“在终端中打开”：终端面板注册后它会提供 openAt(cwd) */
  openTerminal(cwd) {
    const api = this.openPanel("bottom", "terminal");
    if (!api) { this.terminalOff(); return; }
    api.openAt?.(cwd);
  }

  /**
   * ⌘L：把当前编辑器里选中的代码作为 ```语言 路径:L起-L止 代码块插进右栏会话的输入框（不发送）；
   * 没有选区时只打开会话面板。敏感文件先确认。
   */
  async sendSelection() {
    const t = this.editors.group().current();
    const view = t && !t.diff ? t.viewer?.inner?.view : null;
    const sel = view?.state.selection.main;
    if (!sel || sel.empty) {
      const api = this.openPanel("right", "session");
      if (!api) toast("会话面板没有注册");
      else if (t && !view) toast("这个视图不能选取文字发送：打开文本文件后再选。", { title: "没有可发送的选区" });
      return;
    }
    const doc = view.state.doc;
    const from = doc.lineAt(sel.from).number;
    let to = doc.lineAt(sel.to).number;
    if (sel.to > sel.from && doc.lineAt(sel.to).from === sel.to) to -= 1;   // 选到下一行行首：不算那一行
    const text = view.state.sliceDoc(sel.from, sel.to);
    if (await this.isSensitive(t.path)) {
      const ok = await confirmDialog({ title: "发送敏感文件里的内容？", danger: true, confirmText: "仍然插入",
        desc: `${t.path} 可能含密钥。选中的 ${to - from + 1} 行会插进会话输入框，发送后会交给模型。` });
      if (!ok) return;
    }
    const api = this.openPanel("right", "session");
    if (!api) { toast("会话面板没有注册"); return; }
    api.insert(selectionBlock({ path: t.path, lang: languageId(t.path) || "", text, from, to }));
    announce(`已把 ${t.path} 第 ${from}${to !== from ? `–${to}` : ""} 行插进会话输入框，没有发送`);
  }

  async isSensitive(path) {
    const known = this.docs.find(path)?.sensitive || this.tree.nodes.get(path)?.sensitive;
    if (known) return true;
    try { return !!(await this.fs.stat(path)).sensitive; } catch { return false; }
  }

  /** Ctrl+⇧+`：新开一个终端 */
  newTerminal() {
    const api = this.openPanel("bottom", "terminal");
    if (!api) { this.terminalOff(); return; }
    api.newTerminal?.();
  }

  // ------------------------------------------------------------------ 文件
  open(path, opts = {}) {
    if (!path) return null;
    return this.editors.open(path, opts);
  }

  activePath() { return this.editors?.activePath() || null; }
  renamed(from, to) { this.editors.renamed(from, to); this.state.dropRecent(from); }
  removed(list) { this.editors.removed(list); for (const p of list) this.state.dropRecent(p); }
  restored(list) { this.editors.restored(list); }

  // ------------------------------------------------------------------ 命令与快捷键
  commands() {
    const g = "工作台";
    const cmds = [
      { group: g, label: "按名字打开文件…", icon: "fileSearch", hint: keyLabel("⌘ P"), keywords: "quick open file goto", run: () => this.quick.open() },
      { group: g, label: "在文件中搜索…", icon: "search", hint: keyLabel("⌘ ⇧ F"), keywords: "search find grep", run: () => this.showView("search") },
      { group: g, label: "显示资源管理器", icon: "folder", hint: keyLabel("⌘ ⇧ E"), keywords: "explorer tree", run: () => this.showView("explorer") },
      { group: g, label: "显示或收起侧面板", icon: "panel", hint: keyLabel("⌘ B"), keywords: "sidebar toggle", run: () => this.toggleSide() },
      { group: g, label: "新建文件…", icon: "filePlus", keywords: "new file create", run: () => { this.showView("explorer", { focus: false }); this.tree.startNew(this.tree.targetDir(), "file"); } },
      { group: g, label: "新建文件夹…", icon: "folder", keywords: "new folder mkdir", run: () => { this.showView("explorer", { focus: false }); this.tree.startNew(this.tree.targetDir(), "dir"); } },
      { group: g, label: "全部折叠", icon: "layers", keywords: "collapse", run: () => this.tree.collapseAll() },
      { group: g, label: "打开回收站…", icon: "archive", keywords: "trash restore recycle 恢复 删除", run: () => this.tree.openTrash() },
      { group: g, label: "把选区发送到会话", icon: "chat", hint: keyLabel("⌘ L"), keywords: "send selection chat agent", run: () => this.sendSelection() },
      { group: g, label: this.state.get("layout").navHidden ? "显示主导航" : "隐藏主导航", icon: "menu", keywords: "nav sidebar", run: () => this.toggleNav() },
    ];
    const cur = this.activePath();
    const curTab = this.editors.group().current();
    if (cur) {
      if (!curTab?.diff) cmds.push({ group: g, label: "保存", icon: "check", hint: keyLabel("⌘ S"), keywords: "save write", run: () => this.editors.saveActive() });
      if (!curTab?.diff) cmds.push({ group: g, label: "与快照对比…", icon: "history", keywords: "diff snapshot history compare", run: () => curTab?.viewer?.openHistory() });
      cmds.push({ group: g, label: "在文件树中定位当前文件", icon: "folder", keywords: "reveal", run: () => { this.showView("explorer", { focus: false }); this.tree.reveal(cur, { focus: true }); } });
      cmds.push({ group: g, label: "向右拆分", icon: "panel", hint: keyLabel("⌘ \\"), keywords: "split", run: () => this.editors.splitRight() });
      cmds.push({ group: g, label: "关闭当前标签", icon: "x", hint: keyLabel("⌥ W"), keywords: "close tab", run: () => this.editors.closeActive() });
      cmds.push({ group: g, label: "关闭全部标签", icon: "x", keywords: "close all tabs", run: () => this.editors.closeAll() });
    }
    if (this.docs.dirty().length) cmds.push({ group: g, label: `全部保存（${this.docs.dirty().length} 个文件）`, icon: "check", hint: keyLabel("⌘ ⌥ S"), keywords: "save all", run: () => this.editors.saveAll() });
    cmds.push({ group: g, label: "重新打开刚关闭的标签", icon: "undo", hint: keyLabel("⌥ ⇧ T"), keywords: "reopen", run: () => this.editors.reopenClosed() });
    for (const slot of ["bottom", "right"]) for (const p of panelsIn(slot)) cmds.push({ group: g, label: `显示或收起${p.title}`, icon: p.icon, hint: p.shortcut, run: () => this.togglePanel(slot, p.id) });
    for (const p of this.state.get("recent").slice(0, 8)) cmds.push({ group: "最近打开的文件", label: paths.name(p), hint: paths.parent(p), icon: "file", keywords: p, run: () => this.open(p, { focus: true }) });
    return cmds;
  }

  /** 工作台可见时的全局快捷键（document 级，由 app.js 转来）。返回 true 表示处理了 */
  onGlobalKey(e) {
    if (!this.visible || document.querySelector(".dialog-backdrop")) return false;
    const mod = isMac ? e.metaKey : e.ctrlKey;
    const k = e.key.toLowerCase();
    const inside = this.el.contains(document.activeElement) || document.activeElement === document.body;
    if (mod && !e.shiftKey && !e.altKey && k === "p") { this.quick.open(); return true; }
    if (mod && e.altKey && !e.shiftKey && e.code === "KeyS") { this.editors.saveAll(); return true; }   // ⌥S 在 Mac 上 e.key 是 ß，看 code
    if (mod && !e.shiftKey && !e.altKey && k === "s") { this.editors.saveActive(); return true; }
    if (mod && e.shiftKey && k === "f") { this.showView("search"); return true; }
    if (mod && e.shiftKey && k === "e") { this.showView("explorer"); return true; }
    if (mod && !e.shiftKey && k === "b") { this.toggleSide(); return true; }
    if (mod && e.key === "\\" && inside) { this.editors.splitRight(); return true; }
    if ((mod && !e.shiftKey && k === "w") || (e.altKey && !mod && !e.shiftKey && e.code === "KeyW")) { this.editors.closeActive(); return true; }
    if ((mod && e.shiftKey && k === "t") || (e.altKey && e.shiftKey && e.code === "KeyT")) { this.editors.reopenClosed(); return true; }
    if (e.ctrlKey && e.key === "Tab") { this.editors.cycle(e.shiftKey ? -1 : 1); return true; }
    if (e.altKey && !mod && (e.code === "BracketRight" || e.code === "BracketLeft")) { this.editors.cycle(e.code === "BracketRight" ? 1 : -1); return true; }
    if (mod && (e.key === "1" || e.key === "2")) { this.editors.focusGroup(+e.key - 1); return true; }
    if (e.ctrlKey && !e.metaKey && isBackquote(e)) { if (e.shiftKey) this.newTerminal(); else this.togglePanel("bottom", null); return true; }
    // ⌘L 发送选区。Windows / Linux 上 Ctrl+L 在终端里是清屏，焦点在终端时留给 shell
    if (mod && !e.shiftKey && !e.altKey && k === "l" && (isMac || !document.activeElement?.closest(".xterm"))) { this.sendSelection(); return true; }
    return false;
  }

  dispose() {
    this.agent.dispose();
    this.unsub?.();
    this.unstatus?.();
    this.tree.dispose();
    this.editors.dispose();
    for (const slot of ["bottom", "right"]) for (const x of this.panels[slot].values()) x.api.dispose?.();
  }
}
