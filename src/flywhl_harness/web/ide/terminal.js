// 集成终端面板（工作台底部）：多个终端标签，每个标签最多左右两栏。
//
// 每个终端是服务端的一个伪终端进程（/api/p/<项目>/terms），浏览器通过 WebSocket 收发字节：
//   - 输出按字节偏移续传：断线后 0.5–5 秒退避重连，带 ?from=<已收到的字节数>，不重放也不漏；
//   - 每显示完 64KB 回一次 ack，服务端据此停读或续读伪终端（背压一路传回进程）；
//   - 尺寸变化 50ms 防抖后发 resize；进程退出后在终端里按 Enter 重新启动。
// 页面刷新、关掉面板都不杀进程：重新打开时按服务端的列表接上。只有点“关闭终端”才结束进程。
// xterm.js 在第一次打开面板时才加载；WebGL 渲染失败（或上下文丢失）时退回 DOM 渲染。
import { h, isMac, keyLabel } from "../lib/dom.js";
import { icon } from "../lib/icons.js";
import { announce, promptDialog, toast } from "../lib/ui.js";
import { isBackquote, registerPanel } from "./shell.js";
import { arrangeTerminals, layoutOf } from "./termlayout.js";

const ACK_EVERY = 64 * 1024;
const RESIZE_DELAY = 50;
const BACKOFF = [500, 1000, 2000, 4000, 5000];
const enc = new TextEncoder();

let xtermPromise = null;
/** 加载 xterm（含样式表）；只加载一次 */
function loadXterm() {
  if (!xtermPromise) {
    const link = h("link", { rel: "stylesheet", href: "/static/vendor/xterm.css" });
    document.head.append(link);
    xtermPromise = import("../vendor/xterm.js");
  }
  return xtermPromise;
}

/** 注册终端面板。只在服务端报告终端可用时调用（/api/info 的 capabilities.terminal.enabled） */
export function registerTerminal() {
  registerPanel("bottom", "terminal", (el, wb) => new TerminalPanel(el, wb).api(), {
    title: "终端", icon: "terminal", order: 10, shortcut: keyLabel("⌃ `"),
  });
}

// ---------------------------------------------------------------------- 配色
const ANSI_DARK = ["#1e2430", "#f87171", "#4ade80", "#facc15", "#60a5fa", "#c084fc", "#22d3ee", "#d1d5db",
  "#4b5563", "#fca5a5", "#86efac", "#fde047", "#93c5fd", "#d8b4fe", "#67e8f9", "#f9fafb"];
const ANSI_LIGHT = ["#1f2937", "#c62828", "#15803d", "#a16207", "#1d4ed8", "#7c3aed", "#0e7490", "#6b7280",
  "#4b5563", "#dc2626", "#16a34a", "#b45309", "#2563eb", "#9333ea", "#0891b2", "#111827"];
const ANSI_NAMES = ["black", "red", "green", "yellow", "blue", "magenta", "cyan", "white"];

function cssVar(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }

function isDarkColor(c) {
  const m = /^#?([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})/i.exec(c);
  if (!m) return false;
  const [r, g, b] = m.slice(1).map((x) => parseInt(x, 16));
  return 0.299 * r + 0.587 * g + 0.114 * b < 128;
}

function termTheme() {
  const bg = cssVar("--surface") || "#ffffff";
  const ansi = isDarkColor(bg) ? ANSI_DARK : ANSI_LIGHT;
  const t = { background: bg, foreground: cssVar("--text"), cursor: cssVar("--brand"), cursorAccent: bg,
    selectionBackground: isDarkColor(bg) ? "rgba(96,165,250,.35)" : "rgba(37,99,235,.22)" };
  ANSI_NAMES.forEach((n, i) => {
    t[n] = ansi[i];
    t[`bright${n[0].toUpperCase()}${n.slice(1)}`] = ansi[i + 8];
  });
  return t;
}

// ---------------------------------------------------------------------- 一个终端（一条连接）
class TermView {
  constructor(panel, info) {
    this.panel = panel;
    this.info = info;
    this.tid = info.tid;
    this.title = info.title || "终端";
    this.osTitle = "";
    this.offset = null;          // 已经收到的字节数（服务端偏移）；null 表示还没连过，从回放缓冲开头收
    this.pendingAck = 0;
    this.retry = 0;
    this.exited = info.alive === false ? info.exit || {} : null;
    this.gone = false;
    this.disposed = false;
    this.el = h("div", { class: "wb-term-pane", "data-tid": this.tid });
    this.status = h("div", { class: "wb-term-status", hidden: true, role: "status" });
    this.el.append(this.status);
  }

  get label() { return this.osTitle || this.title; }

  async start() {
    const X = await loadXterm();
    if (this.disposed) return;
    const term = this.term = new X.Terminal({
      fontFamily: cssVar("--font-mono") || "monospace",
      fontSize: 13,
      lineHeight: 1.15,
      cursorBlink: true,
      scrollback: 5000,
      allowProposedApi: true,         // 搜索插件的匹配高亮要用
      macOptionIsMeta: false,
      theme: termTheme(),
    });
    this.fit = new X.FitAddon();
    this.search = new X.SearchAddon();
    term.loadAddon(this.fit);
    term.loadAddon(this.search);
    // 只打开 http(s) 链接，新窗口不带 opener
    term.loadAddon(new X.WebLinksAddon((e, uri) => {
      if (/^https?:\/\//i.test(uri)) window.open(uri, "_blank", "noopener,noreferrer");
    }));
    term.open(this.el);
    X.loadWebgl().then((Webgl) => {
      if (this.disposed) return;
      const gl = new Webgl();
      gl.onContextLoss(() => gl.dispose());   // GPU 上下文丢了：退回 DOM 渲染
      term.loadAddon(gl);
    }).catch(() => { /* 没有 WebGL：DOM 渲染 */ });

    term.attachCustomKeyEventHandler((e) => this.onKey(e));
    term.onData((d) => this.input(d));
    term.onBinary((d) => this.sendBytes(Uint8Array.from(d, (c) => c.charCodeAt(0) & 0xff)));
    term.onResize(() => this.scheduleResize());
    term.onTitleChange((t) => { this.osTitle = (t || "").slice(0, 80); this.panel.renderTabs(); });
    this.ro = new ResizeObserver(() => this.refit());
    this.ro.observe(this.el);
    this.refit();
    this.connect();
  }

  /** 交给工作台的按键：Ctrl+` 切换面板、Ctrl+⇧+` 新终端；Mac 上 ⌘K 清屏、⌘F 查找。返回 false 表示不发给 shell */
  onKey(e) {
    if (e.type !== "keydown") return true;
    if (e.ctrlKey && !e.metaKey && isBackquote(e)) return false;
    const mod = isMac ? e.metaKey : e.ctrlKey && e.shiftKey;
    if (mod && e.key.toLowerCase() === "f") { e.preventDefault(); this.panel.openFind(); return false; }
    if (isMac && e.metaKey && !e.shiftKey && e.key.toLowerCase() === "k") { e.preventDefault(); this.term.clear(); return false; }
    return true;
  }

  input(d) {
    if (this.exited || this.gone) {
      if (d === "\r") this.restart();
      return;
    }
    this.sendBytes(enc.encode(d));
  }

  sendBytes(bytes) {
    if (this.ws?.readyState !== WebSocket.OPEN) return;
    for (let i = 0; i < bytes.length; i += 32 * 1024) this.ws.send(bytes.subarray(i, i + 32 * 1024));
  }

  /**
   * 把一段单行文本粘贴进 shell 的输入行（会话联动的“粘贴到终端”用；确认和单行检查由调用方做）。
   * 走 xterm 的 paste：shell 开了括号粘贴模式时整段作为粘贴内容，不会被当成按键执行。连接还没好时先存着，hello 之后再粘。
   * 进程已经结束时返回 false。
   */
  paste(text) {
    if (this.exited || this.gone || !this.term) return false;
    if (this.ws?.readyState === WebSocket.OPEN && this.offset != null) this.term.paste(text);
    else this.pendingPaste = text;
    return true;
  }

  url() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const q = this.offset == null ? "" : `?from=${this.offset}`;
    return `${proto}://${location.host}/api/p/${encodeURIComponent(this.panel.wb.pid)}/terms/${encodeURIComponent(this.tid)}/ws${q}`;
  }

  connect() {
    if (this.disposed) return;
    clearTimeout(this.retryTimer);
    let ws;
    try { ws = new WebSocket(this.url()); } catch { this.scheduleReconnect(); return; }
    ws.binaryType = "arraybuffer";
    this.ws = ws;
    ws.onmessage = (ev) => {
      if (ws !== this.ws) return;
      if (typeof ev.data !== "string") { this.output(new Uint8Array(ev.data)); return; }
      let m;
      try { m = JSON.parse(ev.data); } catch { return; }
      this.control(m);
    };
    ws.onclose = (ev) => {
      if (ws !== this.ws || this.disposed) return;
      this.ws = null;
      if (ev.code === 4404) { this.markGone(); return; }
      if (!this.exited && !this.gone) this.scheduleReconnect();
    };
  }

  control(m) {
    if (m.type === "hello") {
      this.retry = 0;
      this.showStatus("");
      this.offset = m.offset;
      this.title = m.title || this.title;
      if (m.alive && (m.cols !== this.term.cols || m.rows !== this.term.rows)) this.sendResize();
      if (this.pendingPaste != null && m.alive) { const t = this.pendingPaste; this.pendingPaste = null; this.term.paste(t); }
      this.panel.renderTabs();
    } else if (m.type === "lagged") {
      this.offset = m.offset;
      this.term.write("\r\n\x1b[2m[有一段输出太久没显示，已经被丢弃]\x1b[0m\r\n");
    } else if (m.type === "exit") {
      this.exited = { code: m.code, signal: m.signal };
      const why = m.signal ? `信号 ${m.signal}` : `退出码 ${m.code ?? "?"}`;
      this.term.write(`\r\n\x1b[2m[进程已结束：${why}。按 Enter 重新启动]\x1b[0m\r\n`);
      this.panel.renderTabs();
    } else if (m.type === "error") {
      this.term?.write(`\r\n\x1b[31m${m.message}\x1b[0m\r\n`);
    }
  }

  output(bytes) {
    this.offset = (this.offset ?? 0) + bytes.length;
    this.term.write(bytes, () => {
      this.pendingAck += bytes.length;
      if (this.pendingAck >= ACK_EVERY && this.ws?.readyState === WebSocket.OPEN) {
        this.ws.send(JSON.stringify({ type: "ack", bytes: this.pendingAck }));
        this.pendingAck = 0;
      }
    });
  }

  scheduleReconnect() {
    const wait = BACKOFF[Math.min(this.retry, BACKOFF.length - 1)];
    this.retry++;
    this.showStatus(this.retry > 1 ? `连接已断开，${Math.round(wait / 100) / 10} 秒后重试…` : "正在重新连接…");
    this.pendingAck = 0;   // 新连接里服务端从零开始计未确认字节
    this.retryTimer = setTimeout(() => this.connect(), wait);
  }

  markGone() {
    this.gone = true;
    this.term?.write("\r\n\x1b[2m[这个终端在服务端已经不存在（服务重启过或被回收）。按 Enter 新开一个]\x1b[0m\r\n");
    this.panel.renderTabs();
  }

  /** 进程结束后按 Enter：在同一个目录新开一个进程，接在同一块屏幕上 */
  async restart() {
    if (this.restarting) return;
    this.restarting = true;
    try {
      const info = await this.panel.create(this.info.cwd || "");
      if (!info) return;
      this.ws?.close();
      this.ws = null;
      // 旧进程已经结束：从服务端列表里去掉，免得刷新页面后多出一个已结束的标签
      if (!this.gone) fetchJson("DELETE", `${this.panel.base()}/${encodeURIComponent(this.tid)}`).catch(() => {});
      Object.assign(this, { info, tid: info.tid, title: info.title, osTitle: "", offset: null, exited: null, gone: false, retry: 0, pendingAck: 0 });
      this.el.dataset.tid = info.tid;
      this.term.reset();
      this.connect();
      this.panel.renderTabs();
    } finally {
      this.restarting = false;
    }
  }

  refit() {
    if (!this.term || !this.el.clientWidth || !this.el.clientHeight) return;   // 面板隐藏时不量尺寸
    try { this.fit.fit(); } catch { /* 还没渲染 */ }
  }

  scheduleResize() {
    clearTimeout(this.resizeTimer);
    this.resizeTimer = setTimeout(() => this.sendResize(), RESIZE_DELAY);
  }

  sendResize() {
    if (this.ws?.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify({ type: "resize", cols: this.term.cols, rows: this.term.rows }));
  }

  showStatus(text) {
    this.status.textContent = text;
    this.status.hidden = !text;
  }

  setTheme() { if (this.term) this.term.options.theme = termTheme(); }
  focus() { this.term?.focus(); }

  dispose() {
    this.disposed = true;
    clearTimeout(this.retryTimer);
    clearTimeout(this.resizeTimer);
    this.ro?.disconnect();
    const ws = this.ws;
    this.ws = null;
    ws?.close();
    this.term?.dispose();
    this.el.remove();
  }
}

// ---------------------------------------------------------------------- 面板：标签 × 至多两栏
class TerminalPanel {
  constructor(el, wb) {
    this.el = el;
    this.wb = wb;
    this.groups = [];            // [{ panes: [TermView, TermView?], active: 0 }]
    this.current = null;
    this.visible = false;
    el.classList.add("wb-term");
    this.tabs = h("div", { class: "wb-term-tabs", role: "tablist", "aria-label": "终端" });
    const act = (name, label, fn) => {
      const b = h("button", { class: "btn ghost icon sm", type: "button", "aria-label": label, "data-tip": label });
      b.innerHTML = icon(name, "sm");
      b.onclick = fn;
      return b;
    };
    this.bar = h("div", { class: "wb-term-bar" }, this.tabs, h("span", { class: "grow" }),
      act("plus", `新建终端（${keyLabel("⌃ ⇧ `")}）`, () => this.newTerminal()),
      act("columns", "拆分终端", () => this.split()),
      act("search", `查找（${keyLabel(isMac ? "⌘ F" : "⌃ ⇧ F")}）`, () => this.openFind()),
      act("x", "关闭终端（结束进程）", () => this.closeActive()));
    this.findBar = this.buildFind();
    this.body = h("div", { class: "wb-term-body" });
    el.append(this.bar, this.findBar, this.body);
    this.themeObs = new MutationObserver(() => this.eachView((v) => v.setTheme()));
    this.themeObs.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    this.mq = matchMedia("(prefers-color-scheme: dark)");
    this.onScheme = () => this.eachView((v) => v.setTheme());
    this.mq.addEventListener("change", this.onScheme);
    this.ready = this.restore();
  }

  api() {
    return {
      focus: () => this.focus(),
      show: () => { this.visible = true; requestAnimationFrame(() => this.eachView((v) => v.refit())); },
      hide: () => { this.visible = false; },
      dispose: () => this.dispose(),
      openAt: (cwd) => this.ready.then(() => this.newTerminal(cwd)),
      newTerminal: () => this.ready.then(() => this.newTerminal()),
      active: () => this.activeView(),
      /** 粘贴进当前终端的输入行（不回车）；没有终端时先建一个。返回是否粘上了 */
      paste: (text) => this.ready.then(async () => {
        if (!this.activeView()) await this.newTerminal();
        const v = this.activeView();
        const ok = !!v?.paste(text);
        if (ok) v.focus();
        return ok;
      }),
    };
  }

  base() { return `/api/p/${encodeURIComponent(this.wb.pid)}/terms`; }

  eachView(fn) { for (const g of this.groups) g.panes.forEach(fn); }
  activeView() { return this.current ? this.current.panes[this.current.active] || this.current.panes[0] : null; }

  /** 打开面板时接上服务端已有的终端（刷新页面、换个浏览器标签都能接上）；一个都没有就新开一个 */
  async restore() {
    let list = [];
    try { list = await fetchJson("GET", this.base()); } catch (e) { toast(e.message, { tone: "danger", title: "终端" }); }
    // 按上次的标签和分栏排回去（本地只存了 id）；已经回收的丢掉，新的各占一个标签
    const plan = arrangeTerminals(list, this.wb.state.get("terms"));
    for (const panes of plan.groups) this.addGroup(panes.map((info) => new TermView(this, info)), { select: false });
    if (this.groups.length) this.select(this.groups[plan.current], plan.active);
    else await this.newTerminal();
  }

  async create(cwd = "") {
    const { cols, rows } = this.activeView()?.term || { cols: 80, rows: 24 };
    try {
      return await fetchJson("POST", this.base(), { cwd: cwd || null, cols, rows });
    } catch (e) {
      toast(e.message, { tone: e.status === 429 ? "warning" : "danger", title: "没能打开终端" });
      return null;
    }
  }

  async newTerminal(cwd = "") {
    const info = await this.create(cwd);
    if (!info) return null;
    const v = new TermView(this, info);
    this.addGroup([v]);
    announce(`已打开终端：${info.cwd || "项目根目录"}`);
    return v;
  }

  addGroup(panes, { select = true } = {}) {
    const g = { panes, active: 0, el: h("div", { class: "wb-term-group" }) };
    g.el.hidden = true;
    for (const v of panes) g.el.append(v.el);
    this.body.append(g.el);
    this.groups.push(g);
    for (const v of panes) v.start();
    if (select) this.select(g); else this.renderTabs();
    return g;
  }

  select(g, pane) {
    this.current = g;
    if (pane != null) g.active = pane;
    for (const x of this.groups) x.el.hidden = x !== g;
    this.renderTabs();
    requestAnimationFrame(() => { for (const v of g.panes) v.refit(); this.activeView()?.focus(); });
  }

  /** 当前标签拆成左右两栏：右边新开一个终端（工作目录跟左边一样） */
  async split() {
    const g = this.current;
    if (!g) { await this.newTerminal(); return; }
    if (g.panes.length >= 2) { toast("一个标签最多两栏"); return; }
    const info = await this.create(g.panes[0].info.cwd || "");
    if (!info) return;
    const v = new TermView(this, info);
    g.panes.push(v);
    g.el.append(v.el);
    v.start();
    this.select(g, 1);
  }

  renderTabs() {
    this.tabs.innerHTML = "";
    this.groups.forEach((g, i) => {
      const on = g === this.current;
      const names = g.panes.map((v) => v.label);
      const dead = g.panes.every((v) => v.exited || v.gone);
      const b = h("button", { class: `wb-term-tab${on ? " on" : ""}${dead ? " dead" : ""}`, role: "tab", type: "button", "aria-selected": String(on), tabindex: on ? "0" : "-1", title: names.join(" | ") });
      b.innerHTML = icon(g.panes.length > 1 ? "columns" : "terminal", "sm");
      b.append(h("span", {}, `${i + 1}. ${names.join(" | ")}`));
      b.onclick = () => this.select(g);
      b.ondblclick = () => this.rename(g.panes[g.active] || g.panes[0]);
      b.onkeydown = (e) => {
        const step = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
        if (!step) return;
        e.preventDefault();
        const n = this.groups[(i + step + this.groups.length) % this.groups.length];
        this.select(n);
        this.tabs.children[this.groups.indexOf(n)]?.focus();
      };
      this.tabs.append(b);
    });
    markActivePane(this);
    this.wb.state.set("terms", layoutOf(this.groups, this.current));   // 增删、拆分、切换、重启都会走到这里
  }

  async rename(v) {
    const t = await promptDialog({ title: "重命名终端", label: "名称", value: v.title, multiline: false, validate: (s) => (s.trim() ? "" : "名称不能为空") });
    if (!t) return;
    try {
      const info = await fetchJson("PATCH", `${this.base()}/${encodeURIComponent(v.tid)}`, { title: t.trim() });
      v.title = info.title;
      v.osTitle = "";
      this.renderTabs();
    } catch (e) { toast(e.message, { tone: "danger" }); }
  }

  /** 关闭当前栏（结束进程）；标签里没有终端了就去掉标签 */
  async closeActive() {
    const g = this.current;
    const v = this.activeView();
    if (!g || !v) return;
    try { await fetchJson("DELETE", `${this.base()}/${encodeURIComponent(v.tid)}`); } catch (e) { if (e.status !== 404) { toast(e.message, { tone: "danger" }); return; } }
    v.dispose();
    g.panes.splice(g.panes.indexOf(v), 1);
    g.active = 0;
    if (!g.panes.length) {
      const i = this.groups.indexOf(g);
      this.groups.splice(i, 1);
      g.el.remove();
      const next = this.groups[Math.min(i, this.groups.length - 1)];
      if (next) this.select(next);
      else { this.current = null; this.renderTabs(); this.wb.closePanel("bottom"); }
    } else this.select(g);
  }

  buildFind() {
    const input = h("input", { class: "input sm", type: "search", placeholder: "在终端输出里查找", "aria-label": "在终端输出里查找" });
    const go = (back) => {
      const v = this.activeView();
      if (!v?.search || !input.value) return;
      const opts = { decorations: { matchOverviewRuler: "#facc15", activeMatchColorOverviewRuler: "#f97316", matchBackground: "#facc1566", activeMatchBackground: "#f9731699" } };
      if (back) v.search.findPrevious(input.value, opts); else v.search.findNext(input.value, opts);
    };
    input.oninput = () => go(false);
    input.onkeydown = (e) => {
      if (e.key === "Enter") { e.preventDefault(); go(e.shiftKey); }
      else if (e.key === "Escape") { e.preventDefault(); this.closeFind(); }
    };
    const close = h("button", { class: "btn ghost icon sm", type: "button", "aria-label": "关闭查找" });
    close.innerHTML = icon("x", "sm");
    close.onclick = () => this.closeFind();
    const bar = h("div", { class: "wb-term-find", hidden: true }, input,
      h("span", { class: "muted" }, "Enter 下一个 · ⇧Enter 上一个"), close);
    bar.input = input;
    return bar;
  }

  openFind() {
    this.findBar.hidden = false;
    this.findBar.input.focus();
    this.findBar.input.select();
  }

  closeFind() {
    this.findBar.hidden = true;
    this.activeView()?.search?.clearDecorations();
    this.activeView()?.focus();
  }

  focus() { this.ready.then(() => this.activeView()?.focus()); }

  dispose() {
    this.themeObs.disconnect();
    this.mq.removeEventListener("change", this.onScheme);
    this.eachView((v) => v.dispose());
    this.groups = [];
  }
}

/** 拆分后的两栏：当前栏加个细边框，方便看出键盘输入去了哪边 */
function markActivePane(panel) {
  for (const g of panel.groups) for (const [i, v] of g.panes.entries()) {
    v.el.classList.toggle("active", g.panes.length > 1 && i === g.active);
    v.el.onfocusin = () => {
      if (g.active === i) return;
      g.active = i;
      markActivePane(panel);
      panel.wb.state.set("terms", layoutOf(panel.groups, panel.current));
    };
  }
}

/** 终端接口用的小请求函数：路径已经写明项目，不走 api.js 的项目前缀改写 */
async function fetchJson(method, url, body) {
  const r = await fetch(url, {
    method,
    credentials: "same-origin",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  }).catch(() => { throw Object.assign(new Error("无法连接到 flywhl 服务"), { status: 0 }); });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(typeof data.detail === "string" ? data.detail : `请求失败（HTTP ${r.status}）`), { status: r.status });
  return data;
}
