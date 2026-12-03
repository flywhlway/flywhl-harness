// flywhl Agent 控制台入口：应用外壳、路由、侧边栏、全局快捷键与命令面板。
// 页面只是事件流的一个消费者：会话视图订阅 SSE，列表页定时刷新，所有状态以服务端为准。
// 多项目：#/p/<项目>/… 进入某个项目，旧的 #/s/<会话>、#/runs 等落在默认项目（-w 指定的目录）上。
// 工作台（文件、编辑、预览）是 …/ide：每个项目的工作台常驻，切到别的页面只是隐藏。
import { api, setScope } from "./lib/api.js";
import { $, copyText, esc, fmt, h, isTyping, keyLabel, modKey, store } from "./lib/dom.js";
import { icon } from "./lib/icons.js";
import { MODES, RUN_STATUS, TERMINAL, statusTone } from "./lib/meta.js";
import { announce, dialog, flashCopied, installTooltips, notify, openMenu, openPalette, promptDialog, setTitle, setTitleCount, toast } from "./lib/ui.js";
import { mountApprovals, mountRuns, mountTools } from "./views/pages.js";
import { addProjectDialog, fetchProjects, manageProjects, openSwitcher, renderSwitcher } from "./views/projects.js";
import { mountSession } from "./views/session.js";
import { mountSettings } from "./views/settings.js";
import { mountConfig } from "./views/config.js";
import { mountMemory } from "./views/memory.js";
import { mountSkills } from "./views/skills.js";
import { onEvents } from "./ide/events.js";
import { mountWorkbench } from "./ide/shell.js";
import { registerTerminal } from "./ide/terminal.js";
import { openSnapshotDiff, pasteToTerminal, registerSessionPanel } from "./ide/agent.js";

const app = {
  info: null,
  toolFx: {},
  sessions: [],
  archived: [],
  showArchived: false,
  approvals: 0,         // 当前项目待审批数
  approvalsTotal: 0,    // 所有已打开项目的待审批总数（侧边栏角标）
  pid: null,            // 当前项目
  defaultPid: null,     // 默认项目：旧路由都落在它上面
  projects: [],
  home: null,
  view: null,
  prefs: new Proxy(store.get("flywhl-prefs", {}), { set(t, k, v) { t[k] = v; store.set("flywhl-prefs", t); return true; } }),
  navigate(hash, state = {}) {
    navState = state;
    if (location.hash === hash) route(); else location.hash = hash;
  },
  refreshSessions: () => loadSessions(),
  refreshApprovals: () => loadApprovals(),
  renameSession: (sid, title) => renameSession(sid, title),
  exportSession: (sid) => exportSession(sid),
  archiveSession: (sid, archived) => archiveSession(sid, archived),
  notify: (title, opts) => { if (app.prefs.notify) notify(title, opts); },
  /** 当前项目里的页面地址：默认项目沿用旧格式（#/s/<会话>），其余项目带 #/p/<项目> 前缀 */
  link: (path = "/") => linkFor(app.pid, path),
  openProject: (pid) => { closeNav(); app.navigate(linkFor(pid || app.defaultPid, "/")); },
  refreshProjects: () => loadProjects(),
  reloadProject: () => { app.pid = null; route(); },   // 项目的 Harness 重建后：重新取信息、会话与审批
  refreshInfo: () => refreshInfo(),                    // 配置热更新后：侧边栏的供应商与模型、工具列表跟着换
  /** 会话里跳到工作台的动作（整页和右栏会话都用）：快照对比、粘贴到终端 */
  ide: {
    openDiff: (path, snap) => openSnapshotDiff(app, path, snap),
    pasteToTerminal: (cmd) => pasteToTerminal(app, cmd),
  },
};
window.flywhl = app;   // 便于在浏览器控制台里观察状态（学习与调试用）
let navState = {};

// ====================================================================== 主题
const THEMES = [{ id: "system", label: "跟随系统", icon: "monitor" }, { id: "light", label: "浅色", icon: "sun" }, { id: "dark", label: "深色", icon: "moon" }];
function applyTheme(t) {
  document.documentElement.dataset.theme = t;
  try { localStorage.setItem("flywhl-theme", t); } catch { /* 忽略 */ }
  renderFoot();
}

function linkFor(pid, path = "/") {
  return !pid || pid === app.defaultPid ? "#" + path : `#/p/${encodeURIComponent(pid)}${path}`;
}

// ====================================================================== 侧边栏
function renderSidebarStatic() {
  $("#project-switch").onclick = (e) => openSwitcher(app, e.currentTarget);
  $("#new-session").innerHTML = `${icon("compose")}新建会话`;
  $("#new-session").onclick = () => { closeNav(); app.navigate(app.link("/")); };
  // 名称取可见文字（WCAG 2.5.3 名称含可见标签）；快捷键小块对读屏隐藏，快捷键由 aria-keyshortcuts 声明
  $("#open-palette").innerHTML = `${icon("search")}<span class="grow">搜索或执行命令</span><span class="kbd" aria-hidden="true">${modKey}</span><span class="kbd" aria-hidden="true">K</span>`;
  $("#open-palette").onclick = palette;
  $("#scrim").onclick = closeNav;
  $("#toggle-archived").onclick = () => toggleArchived();
  // 会话条目右侧的“更多”按钮：列表每次刷新都会重绘，所以用事件委托
  $("#session-list").addEventListener("click", (e) => {
    const b = e.target.closest("[data-sess-menu]");
    if (!b) return;
    e.preventDefault();
    const s = [...app.sessions, ...app.archived].find((x) => x.id === b.dataset.sessMenu);
    if (s) sessionMenu(b, s);
  });
}

/** 审批入口：当前项目有待审批就进当前项目；只有别的项目有时，直接进那个项目的审批页 */
function approvalsHref() {
  if (app.approvals || !app.approvalsTotal) return app.link("/approvals");
  const other = app.projects.find((p) => p.id !== app.pid && p.pending_approvals);
  return other ? linkFor(other.id, "/approvals") : app.link("/approvals");
}

function renderNav() {
  const r = currentRoute();
  const items = [
    { href: app.link("/ide"), label: "工作台", icon: "folder", page: "ide" },
    { href: app.link("/runs"), label: "运行记录", icon: "activity", page: "runs" },
    { href: approvalsHref(), label: "审批", icon: "shieldCheck", page: "approvals", count: app.approvalsTotal },
    { href: app.link("/tools"), label: "工具", icon: "wrench", page: "tools" },
    { href: app.link("/memory"), label: "记忆", icon: "memory", page: "memory" },
    { href: app.link("/skills"), label: "技能", icon: "command", page: "skills" },
    { href: app.link("/config"), label: "配置", icon: "sliders", page: "config" },
    { href: app.link("/settings"), label: "环境与安全", icon: "shield", page: "settings" },
  ];
  $("#nav").innerHTML = items.map((it) => `<a href="${it.href}"${r.page === it.page ? ' aria-current="page"' : ""}>${icon(it.icon)}<span>${it.label}</span>${it.count ? `<span class="count" aria-label="${it.count} 个待审批">${it.count}</span>` : ""}</a>`).join("");
}

function renderSessions() {
  const r = currentRoute();
  const ul = $("#session-list");
  const list = app.showArchived ? app.archived : app.sessions;
  $("#recent-label").textContent = app.showArchived ? "已归档会话" : "最近会话";
  if (!list.length) {
    ul.innerHTML = `<li class="empty-hint">${app.showArchived ? "没有已归档的会话。" : "还没有会话。新建一个会话开始任务。"}</li>`;
    return;
  }
  ul.innerHTML = list.map((s) => {
    // 活动运行就是最新一次运行（服务端把它作为 last_run 返回），直接看它的状态：等审批、暂停都要如实显示。
    // 只有列表还没跟上（最新记录已是终态但运行仍在进行）时才退回“运行中”
    let st = s.last_run?.status || "";
    if (s.active_run && (!st || TERMINAL.has(st))) st = "running";
    const tone = statusTone(st) + (s.active_run && st === "running" ? " pulse" : "");
    const label = st ? RUN_STATUS[st]?.label || st : "未运行";
    return `<li><a href="${app.link("/s/" + encodeURIComponent(s.id))}"${r.sid === s.id ? ' aria-current="page"' : ""} title="${esc(s.title)}">
      <span class="dot ${tone}" aria-hidden="true"></span><span class="t">${esc(s.title)}</span><span class="s">${esc(label)} · ${esc(fmt.ago(s.updated_at))}</span></a>
      <button class="sess-more" type="button" data-sess-menu="${esc(s.id)}" aria-haspopup="menu" aria-expanded="false" aria-label="会话操作：${esc(s.title)}">${icon("more", "sm")}</button></li>`;
  }).join("");
}

function renderFoot() {
  const foot = $("#sidebar-foot");
  if (!app.info) return;
  const cur = document.documentElement.dataset.theme || "system";
  foot.innerHTML = `
    <div class="row" title="${esc(app.info.workspace)}">${icon("folder", "sm")}<span class="v">${esc(app.info.workspace)}</span></div>
    <div class="row">${icon("cpu", "sm")}<span class="v">${esc(app.info.provider)} / ${esc(app.info.model)}</span></div>
    <div class="theme"><span>外观</span><div class="segmented" role="radiogroup" aria-label="外观主题">${THEMES.map((t) => `<button type="button" role="radio" aria-checked="${t.id === cur}" data-theme-id="${t.id}" aria-label="${t.label}" data-tip="${t.label}">${icon(t.icon, "sm")}</button>`).join("")}</div></div>`;
  foot.querySelectorAll("[data-theme-id]").forEach((b) => (b.onclick = () => applyTheme(b.dataset.themeId)));
}

const openNav = () => { $("#app").classList.add("nav-open"); $("#scrim").hidden = false; $("#sidebar").querySelector("a, button")?.focus(); };
function closeNav() { $("#app").classList.remove("nav-open"); $("#scrim").hidden = true; }

async function loadSessions() {
  try {
    app.sessions = await api.get("/api/sessions");
    if (app.showArchived) app.archived = await api.get("/api/sessions?archived=true");
    renderSessions();
  } catch { /* 侧边栏刷新失败不打扰用户 */ }
}

function toggleArchived(on = !app.showArchived) {
  app.showArchived = on;
  $("#toggle-archived").setAttribute("aria-pressed", String(on));
  renderSessions();
  loadSessions();
}

/** 项目清单：切换器、审批角标（所有已打开项目的待审批总数）都用它 */
async function loadProjects() {
  try { app.projects = await fetchProjects(); } catch { return; }
  app.approvalsTotal = app.projects.reduce((n, p) => n + (p.pending_approvals || 0), 0);
  renderSwitcher(app);
  renderNav();
}

let seenApprovals = null;   // 已经见过的审批：只为新出现的发桌面通知（首次加载不通知）
async function loadApprovals() {
  const before = app.approvalsTotal;
  let list;
  try { [list] = await Promise.all([api.get("/api/approvals"), loadProjects()]); } catch { return; }
  const n = list.length;
  app.approvalsTotal = Math.max(app.approvalsTotal, n);   // 两个请求之间刚出现的审批：至少算上当前项目的
  if (n > app.approvals) announce(`有 ${n} 个操作等待审批`);   // 数量增加时播报完整的一句话，而不是单独的数字
  const fresh = seenApprovals ? list.filter((a) => !seenApprovals.has(a.id)) : [];
  seenApprovals = new Set(list.map((a) => a.id));
  if (fresh.length) {
    const a = fresh[0];
    app.notify(fresh.length > 1 ? `${fresh.length} 个操作等待审批` : "有操作等待你的审批", {
      body: `${a.session_title ? a.session_title + "：" : ""}${a.tool} · ${a.summary}`, tag: "flywhl-approval",
      onClick: () => app.navigate(app.link(a.session_id ? "/s/" + a.session_id : "/approvals")),
    });
  }
  setTitleCount(app.approvalsTotal);
  if (n !== app.approvals || before !== app.approvalsTotal) { app.approvals = n; renderNav(); }
}

/** 当前项目的信息重新取一次（热更新后供应商、模型、工具可能变了）；失败不打扰 */
async function refreshInfo() {
  const pid = app.pid;
  let info;
  try { info = await api.get("/api/info"); } catch { return; }
  if (pid !== app.pid) return;
  app.info = info;
  for (const k of Object.keys(app.toolFx)) delete app.toolFx[k];
  for (const t of info.tools) app.toolFx[t.name] = t.effect;
  renderFoot();
}

// ====================================================================== 会话操作（页头菜单、侧边栏菜单、命令面板共用）
const sidPath = (sid) => `/api/sessions/${encodeURIComponent(sid)}`;

async function renameSession(sid, current) {
  const title = await promptDialog({
    title: "重命名会话", label: "会话标题", value: current, multiline: false, confirmText: "保存",
    help: "只影响显示，不会发给模型。", validate: (v) => (v ? "" : "标题不能为空"),
  });
  if (title == null || title === current) return null;
  try {
    const r = await api.patch(sidPath(sid), { title });
    await loadSessions();
    app.view?.applyTitle?.(sid, r.title);
    return r.title;
  } catch (e) { toast(e.message, { tone: "danger", title: "重命名失败" }); return null; }
}

async function exportSession(sid) {
  try {
    await api.download(`${sidPath(sid)}/export`, `${sid}.md`);
    toast("当前分支的对话记录（含工具调用与结果）已保存为 Markdown。", { title: "导出完成", tone: "success" });
  } catch (e) { toast(e.message, { tone: "danger", title: "导出失败" }); }
}

async function archiveSession(sid, archived = true) {
  try { await api.patch(sidPath(sid), { archived }); }
  catch (e) { toast(e.message, { tone: "danger", title: archived ? "无法归档" : "无法取消归档" }); return false; }
  await loadSessions();
  app.view?.applyArchived?.(sid, archived);
  if (archived) {
    const wasOpen = currentRoute().sid === sid;   // 归档正在看的会话会回到开始页；撤销时再带回来
    toast("可以在侧边栏「已归档」里找回。", { title: "会话已归档", tone: "success",
      action: { label: "撤销", run: async () => { if (await archiveSession(sid, false) && wasOpen) app.navigate(app.link("/s/" + sid)); } } });
    if (wasOpen) app.navigate(app.link("/"));
  } else toast("会话回到了最近会话列表。", { title: "已取消归档", tone: "success" });
  return true;
}

function sessionMenu(anchor, s) {
  openMenu(anchor, [
    { label: "重命名…", icon: "pencil", onSelect: () => renameSession(s.id, s.title) },
    { label: "导出为 Markdown", icon: "download", onSelect: () => exportSession(s.id) },
    { label: "复制会话 ID", icon: "copy", onSelect: async () => { if (await copyText(s.id)) toast(s.id, { title: "已复制会话 ID", tone: "success" }); } },
    "sep",
    s.archived ? { label: "取消归档", icon: "archive", onSelect: () => archiveSession(s.id, false) }
      : { label: "归档", icon: "archive", disabled: !!s.active_run, onSelect: () => archiveSession(s.id, true) },
  ], { label: `会话操作：${s.title}` });
}

// ====================================================================== 路由
function currentRoute() {
  let p = location.hash.replace(/^#/, "") || "/";
  let pid = app.defaultPid;
  const pm = p.match(/^\/p\/([^/?]+)(\/.*)?$/);
  if (pm) { pid = decodeURIComponent(pm[1]); p = pm[2] || "/"; }
  const m = p.match(/^\/s\/([^/?]+)/);
  if (m) return { pid, page: "session", sid: decodeURIComponent(m[1]) };
  if (p.startsWith("/runs")) return { pid, page: "runs" };
  if (p.startsWith("/approvals")) return { pid, page: "approvals" };
  if (p.startsWith("/tools")) return { pid, page: "tools" };
  if (p.startsWith("/settings")) return { pid, page: "settings" };
  if (p.startsWith("/config")) return { pid, page: "config" };
  if (p.startsWith("/memory")) return { pid, page: "memory" };
  if (p.startsWith("/skills")) return { pid, page: "skills" };
  if (p === "/ide" || p.startsWith("/ide?") || p.startsWith("/ide/")) {
    const q = Object.fromEntries(new URLSearchParams(p.split("?")[1] || ""));
    return { pid, page: "ide", query: q };
  }
  return { pid, page: "new" };
}

/** 进入一个项目：接口前缀、项目信息、会话列表、审批都换成它的。打不开（目录没了、数据目录冲突）时留在原项目并说明原因 */
async function enterProject(pid) {
  const prev = app.pid;
  setScope(pid === app.defaultPid ? "" : pid);
  let info;
  try { info = await api.get("/api/info"); }
  catch (e) {
    setScope(prev && prev !== app.defaultPid ? prev : "");
    setTitle("无法打开项目 · flywhl harness");
    $("#main").innerHTML = `<div class="empty-state" style="height:100%"><span class="ic">${icon("alert", "lg")}</span><h3>无法打开这个项目</h3><p>${esc(e.message)}</p><a class="btn" href="${linkFor(prev || app.defaultPid, "/")}">${icon("undo")}回到之前的项目</a></div>`;
    return false;
  }
  app.pid = pid;
  app.info = info;
  for (const k of Object.keys(app.toolFx)) delete app.toolFx[k];
  for (const t of info.tools) app.toolFx[t.name] = t.effect;
  app.sessions = []; app.archived = []; app.approvals = 0; seenApprovals = null;
  renderFoot();
  renderSwitcher(app);
  await Promise.all([loadSessions(), loadApprovals()]);
  return true;
}

let routeSeq = 0;
let shownHash = null;   // 当前页面对应的地址：离开被取消时退回这里
async function route() {
  // 有未保存改动的页面（配置页）：离开前问一句；取消就把地址改回去，不触发 hashchange
  if (shownHash !== null && location.hash !== shownHash && app.view?.leave && !(await app.view.leave())) {
    history.replaceState(null, "", shownHash || location.pathname);
    renderNav();
    return;
  }
  const seq = ++routeSeq;
  const r = currentRoute();
  const state = navState;
  navState = {};
  if (r.pid !== app.pid) {
    app.view?.dispose?.();   // 先停掉旧项目的视图（SSE、轮询），再换接口前缀
    app.view = null;
    if (!(await enterProject(r.pid)) || seq !== routeSeq) { renderNav(); return; }
  }
  app.view?.dispose?.();
  const main = $("#main");
  if (r.page === "ide") app.view = mountWorkbench(app, r.pid, r.query);
  else if (r.page === "session") app.view = mountSession(main, app, r.sid, state);
  else if (r.page === "runs") app.view = mountRuns(main, app);
  else if (r.page === "approvals") app.view = mountApprovals(main, app);
  else if (r.page === "tools") app.view = mountTools(main, app);
  else if (r.page === "settings") app.view = mountSettings(main, app);
  else if (r.page === "config") app.view = mountConfig(main, app);
  else if (r.page === "memory") app.view = mountMemory(main, app);
  else if (r.page === "skills") app.view = mountSkills(main, app);
  else app.view = mountSession(main, app, null);
  if (r.sid && r.pid === app.defaultPid) store.set("flywhl-last-session", r.sid);
  shownHash = location.hash;
  renderNav();
  renderSessions();
  closeNav();
  if (state.focusMain) main.focus({ preventScroll: true });   // 路由切换后把焦点交给主内容区（屏幕阅读器从这里开始读）
}

// ====================================================================== 命令面板与快捷键
function palette() {
  openPalette(() => {
    const v = app.view;
    const cmds = [
      { group: "操作", label: "新建会话", icon: "compose", run: () => app.navigate(app.link("/")) },
      { group: "操作", label: "添加项目…", icon: "plus", keywords: "project add folder", run: () => addProjectDialog(app) },
      { group: "操作", label: "管理项目…", icon: "layers", keywords: "project manage trust", run: () => manageProjects(app) },
      { group: "前往", label: "工作台", icon: "folder", keywords: "ide files editor workbench", run: () => app.navigate(app.link("/ide")) },
      { group: "前往", label: "运行记录", icon: "activity", keywords: "runs history", run: () => app.navigate(app.link("/runs")) },
      { group: "前往", label: "审批", icon: "shieldCheck", hint: app.approvalsTotal ? `${app.approvalsTotal} 个待处理` : "", keywords: "approvals", run: () => app.navigate(approvalsHref()) },
      { group: "前往", label: "工具", icon: "wrench", keywords: "tools", run: () => app.navigate(app.link("/tools")) },
      { group: "前往", label: "记忆", icon: "memory", keywords: "memory remember agents.md instructions 长期记忆 用户指令 回收站", run: () => app.navigate(app.link("/memory")) },
      { group: "前往", label: "技能", icon: "command", keywords: "skills plugins marketplace 技能 插件 市场 slash command", run: () => app.navigate(app.link("/skills")) },
      { group: "前往", label: "配置", icon: "sliders", keywords: "config settings provider model key budget 供应商 模型 密钥 预算", run: () => app.navigate(app.link("/config")) },
      { group: "前往", label: "环境与安全", icon: "shield", keywords: "settings security sandbox token", run: () => app.navigate(app.link("/settings")) },
      { group: "前往", label: app.showArchived ? "显示最近会话" : "显示已归档会话", icon: "archive", keywords: "archived", run: () => toggleArchived() },
    ];
    if (v?.workbench) cmds.push(...v.commands());
    else cmds.push({ group: "工作台", label: "按名字打开文件…", icon: "fileSearch", keywords: "quick open file", run: () => { app.navigate(app.link("/ide")); setTimeout(() => app.view?.workbench?.quick.open(), 50); } });
    if (v?.sid) {
      const s = app.sessions.find((x) => x.id === v.sid) || app.archived.find((x) => x.id === v.sid);
      cmds.push({ group: "当前会话", label: "显示或隐藏检查器", icon: "panel", hint: keyLabel("⌘ \\"), run: () => v.toggleInspector() });
      if (v.running) cmds.push({ group: "当前会话", label: "停止当前运行", icon: "stop", run: () => v.stop() });
      cmds.push({ group: "当前会话", label: "重命名会话", icon: "pencil", keywords: "rename title", run: () => v.rename() });
      cmds.push({ group: "当前会话", label: "导出为 Markdown", icon: "download", keywords: "export markdown", run: () => exportSession(v.sid) });
      if (!v.running && !s?.archived) cmds.push({ group: "当前会话", label: "归档会话", icon: "archive", keywords: "archive", run: () => archiveSession(v.sid, true) });
      for (const m of MODES) cmds.push({ group: "当前会话", label: `权限模式：${m.label}`, icon: m.icon, keywords: m.id, run: () => v.setMode(m.id) });
    }
    for (const t of THEMES) cmds.push({ group: "外观", label: `主题：${t.label}`, icon: t.icon, keywords: "theme", run: () => applyTheme(t.id) });
    cmds.push({ group: "帮助", label: "键盘快捷键", icon: "keyboard", keywords: "shortcut help", run: shortcutsHelp });
    for (const p of app.projects.slice(0, 20)) if (p.id !== app.pid) cmds.push({ group: "切换项目", label: p.name, icon: "folder", hint: p.pending_approvals ? `${p.pending_approvals} 个待审批` : "", keywords: `project ${p.root}`, run: () => app.openProject(p.id) });
    for (const s of app.sessions.slice(0, 50)) cmds.push({ group: "会话", label: s.title, icon: "chat", hint: fmt.ago(s.updated_at), run: () => app.navigate(app.link("/s/" + s.id)) });
    return cmds;
  });
}

function shortcutsHelp() {
  // 用 Mac 符号书写，keyLabel 换成当前平台的写法；" / " 分隔的是备选按法
  const rows = [["⌘ K", "打开命令面板"], ["/", "聚焦输入框"], ["Enter", "发送 / 插话"], ["⇧ Enter", "换行"],
    ["↑ / ↓", "输入框为空时翻阅发送过的任务"], ["A", "跳到第一个待审批操作（再按 Enter 批准）"],
    ["⌘ \\", "显示或隐藏检查器（工作台里：向右拆分编辑区）"], ["⌘ Enter", "对话框中确认"], ["Esc", "关闭菜单、对话框与面板"],
    ["⌘ ⇧ P", `命令面板（同 ${keyLabel("⌘ K")}）`], ["⌘ P", "工作台：按名字打开文件，输入 :行号 跳到行"], ["⌘ ⇧ F", "工作台：在文件中搜索"],
    ["⌘ B", "工作台：显示或收起侧面板"], ["⌘ W / ⌥ W", `工作台：关闭标签（浏览器占用 ${keyLabel("⌘ W")} 时用 ${keyLabel("⌥ W")}）`],
    ["⌘ ⇧ T / ⌥ ⇧ T", "工作台：重新打开刚关闭的标签"], ["⌃ Tab / ⌥ ]", "工作台：按最近使用切换标签"],
    ["⌘ L", "工作台：把编辑器里的选区插进右栏会话的输入框（不发送）；没有选区时打开会话"], ["@", "会话输入框：引用项目里的文件（只插入路径）"],
    ["⌃ `", "工作台：显示或收起终端"], ["⌃ ⇧ `", "工作台：新开一个终端"],
    ["F2", "文件树：重命名"], ["⌘ ⌫", "文件树：删除（可撤销）"], ["⌘ Z", "文件树：撤销删除"], ["Space / Enter", "文件树：预览 / 打开并固定"]];
  const body = h("div", { html: `<table class="table" style="font-size:var(--fs-sm)"><tbody>${rows.map(([k, d]) => `<tr><td style="width:40%">${k.split(" / ").map((x) => `<span class="kbd">${esc(keyLabel(x))}</span>`).join(" / ")}</td><td>${esc(d)}</td></tr>`).join("")}</tbody></table>` });
  dialog({ title: "键盘快捷键", iconName: "keyboard", body, confirmText: "知道了", hideCancel: true });
}

/** A：把焦点移到第一个待审批操作的“批准”按钮上。只移动焦点、不替人批准——批准仍要再按一次 Enter */
function focusApproval() {
  const btn = $('.approval:not(.resolving) [data-act="approve"]');
  if (btn) {
    btn.scrollIntoView({ block: "center", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
    btn.focus({ preventScroll: true });
    announce("已定位到待审批操作，按 Enter 批准，Tab 切换到其他选项");
  } else if (app.approvalsTotal) app.navigate(approvalsHref());
  else toast("当前没有等待审批的操作。");
}

function installShortcuts() {
  document.addEventListener("keydown", (e) => {
    const mod = e.metaKey || e.ctrlKey;
    if (app.view?.workbench?.onGlobalKey(e)) { e.preventDefault(); e.stopPropagation(); return; }
    if (mod && (e.key.toLowerCase() === "k" || (e.shiftKey && e.key.toLowerCase() === "p"))) { e.preventDefault(); palette(); }
    else if (mod && e.key === "\\") { e.preventDefault(); app.view?.toggleInspector?.(); }
    else if (e.key === "/" && !isTyping(e) && !mod) { e.preventDefault(); app.view?.focusComposer?.(); }
    else if (e.key.toLowerCase() === "a" && !mod && !e.altKey && !e.shiftKey && !isTyping(e) && !$(".dialog-backdrop, .popover")) { e.preventDefault(); focusApproval(); }
    else if (e.key === "Escape" && $("#app").classList.contains("nav-open")) closeNav();
    else if (e.key === "Escape" && app.view?.closeInspectorOverlay?.()) e.preventDefault();
  });
  document.addEventListener("click", async (e) => {
    if (e.target.closest('[data-action="open-nav"]')) { openNav(); return; }
    const copy = e.target.closest("[data-copy-code]");   // Markdown 代码块的复制按钮（流式重绘时不用逐个绑定）
    if (copy) {
      const code = copy.closest(".code")?.querySelector("pre")?.textContent ?? "";
      if (await copyText(code)) flashCopied(copy); else toast("浏览器拒绝了剪贴板访问", { tone: "warning" });
    }
  });
}

// ====================================================================== 启动
async function boot() {
  renderSidebarStatic();
  installTooltips();
  installShortcuts();
  try {
    app.info = await api.get("/api/info");
  } catch (e) {
    $("#main").innerHTML = `<div class="empty-state" style="height:100%"><span class="ic">${icon("alert", "lg")}</span><h3>无法连接到 flywhl 服务</h3><p>${esc(e.message)}</p><button class="btn" type="button" data-action="reload">${icon("refresh")}重试</button></div>`;
    $('#main [data-action="reload"]').onclick = () => location.reload();   // CSP 不执行内联 onclick
    return;
  }
  for (const t of app.info.tools) app.toolFx[t.name] = t.effect;
  app.defaultPid = app.pid = app.info.projects?.default || null;
  if (app.info.capabilities?.terminal?.enabled) registerTerminal();   // 关着时右键菜单里的“在终端中打开”显示为不可用
  registerSessionPanel();   // 工作台右栏的会话（紧凑模式）
  renderFoot();
  renderSwitcher(app);
  await Promise.all([loadSessions(), loadApprovals()]);
  if (!location.hash) {     // 首次打开：回到上次的会话
    const last = store.get("flywhl-last-session");
    if (last && app.sessions.some((s) => s.id === last)) history.replaceState(null, "", "#/s/" + last);
  }
  addEventListener("hashchange", () => route());
  // 配置热更新（页面保存、别处改了配置文件、密钥变了）：当前项目重建后刷新侧边栏信息
  let infoTimer = 0;
  onEvents("*", (m) => {
    if (m.type !== "project" || m.event !== "config" || m.pid !== app.pid) return;
    clearTimeout(infoTimer);
    infoTimer = setTimeout(refreshInfo, 400);
  });
  route();
  setInterval(() => {
    if (!document.hidden) { loadSessions(); loadApprovals(); }
    else if (app.prefs.notify) loadApprovals();   // 页面在后台：只查审批，有新的才发桌面通知
  }, 6000);
  matchMedia("(prefers-color-scheme: dark)").addEventListener?.("change", () => renderFoot());
}

boot().catch((e) => { console.error(e); toast(e.message, { tone: "danger", title: "初始化失败" }); });
