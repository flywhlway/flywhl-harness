// 多项目：侧边栏顶部的项目切换器、“添加项目”对话框（目录补全）、工作区信任确认、项目管理。
// 项目清单与信任记录都在服务端（~/.flywhl/projects.json、trusted.json），页面不缓存，每次打开菜单都重新取。
import { api } from "../lib/api.js";
import { $, copyText, debounce, esc, h } from "../lib/dom.js";
import { icon } from "../lib/icons.js";
import { confirmDialog, dialog, flashCopied, openMenu, promptDialog, toast } from "../lib/ui.js";

const RECENT = 8;   // 菜单里最多列出的项目数，其余在“管理项目”里

/** 家目录显示成 ~，路径太长时只留开头与结尾 */
function shortPath(p, home) {
  let s = home && (p === home || p.startsWith(home + "/")) ? "~" + p.slice(home.length) : p;
  if (s.length > 48) s = s.slice(0, 18) + "…" + s.slice(-28);
  return s;
}

/** 家目录的真实路径：从目录补全接口取一次（它只在家目录下工作，path 就是家目录），取不到就不缩写 */
async function homeOf(app) {
  if (app.home == null) app.home = (await api.get("/api/dirs").catch(() => null))?.path || "";
  return app.home;
}

export async function fetchProjects() {
  return api.get("/api/projects");
}

/** 侧边栏顶部的切换按钮：当前项目名、未信任标记、其他项目的待审批数 */
export function renderSwitcher(app) {
  const btn = $("#project-switch");
  if (!btn) return;
  const cur = (app.projects || []).find((p) => p.id === app.pid);
  const name = cur?.name || app.info?.workspace?.split("/").pop() || "项目";
  const others = (app.projects || []).filter((p) => p.id !== app.pid).reduce((n, p) => n + (p.pending_approvals || 0), 0);
  const untrusted = cur && !cur.trusted;
  btn.innerHTML = `${icon("folder", "sm")}<span class="name">${esc(name)}</span>`
    + (cur?.data_warning ? `<span class="flag" data-tip="会话库可能是随仓库带进来的：在“管理项目”里查看隔离办法">${icon("alert", "sm")}</span>`
      : untrusted ? `<span class="flag" data-tip="未信任：读到的文件算不可信内容">${icon("shieldAlert", "sm")}</span>` : "")
    + (others ? `<span class="count" aria-label="其他项目有 ${others} 个待审批">${others}</span>` : "")
    + icon("chevronDown", "sm");
  btn.setAttribute("aria-label", `当前项目：${name}${untrusted ? "（未信任）" : ""}${cur?.data_warning ? "（会话库来源可疑）" : ""}。切换项目`);
  btn.title = cur?.root || app.info?.workspace || "";
}

export async function openSwitcher(app, anchor) {
  let list;
  try { list = await fetchProjects(); } catch (e) { toast(e.message, { tone: "danger", title: "无法读取项目清单" }); return; }
  app.projects = list;
  renderSwitcher(app);
  const home = await homeOf(app);
  const cur = list.find((p) => p.id === app.pid);
  const items = [{ head: "最近项目" }];
  for (const p of list.slice(0, RECENT)) {
    const bits = [shortPath(p.root, home)];
    if (p.pending_approvals) bits.push(`${p.pending_approvals} 个待审批`);
    if (!p.trusted) bits.push("未信任");
    if (p.warnings?.length) bits.push("配置待确认");
    if (p.data_warning) bits.push("会话库来源可疑");
    items.push({ label: p.name + (p.default ? "（默认）" : ""), desc: bits.join(" · "), icon: p.pinned ? "lock" : "folder",
      checked: p.id === app.pid, onSelect: () => app.openProject(p.id) });
  }
  items.push("sep");
  if (cur?.data_warning) items.push({ label: "会话库的隔离办法…", icon: "alert", onSelect: () => dataWarningDialog(cur) });
  if (cur && !cur.trusted) items.push({ label: "信任当前项目…", icon: "shieldAlert", onSelect: () => trustDialog(app, cur) });
  items.push({ label: "添加项目…", icon: "plus", onSelect: () => addProjectDialog(app) });
  items.push({ label: "管理项目…", icon: "layers", onSelect: () => manageProjects(app) });
  openMenu(anchor, items, { align: "start", label: "切换项目" });
}

// ====================================================================== 添加项目
/** 输入框里的路径拆成“已输入完的目录”和“正在输入的名字”，用 /api/dirs 补全目录名 */
function splitPath(v) {
  if (v === "~") return ["~/", ""];
  const i = v.lastIndexOf("/");
  return i < 0 ? ["", v] : [v.slice(0, i + 1), v.slice(i + 1)];
}

export async function addProjectDialog(app) {
  const id = "ap-" + Math.random().toString(36).slice(2, 8);
  const body = h("div", { class: "stack-3" });
  body.innerHTML = `
    <div class="field"><label class="field-label" for="${id}-path">项目目录</label>
      <input class="input mono" id="${id}-path" list="${id}-dirs" placeholder="~/code/my-project" autocomplete="off" spellcheck="false">
      <datalist id="${id}-dirs"></datalist>
      <div class="field-help">绝对路径，可以用 ~ 开头；输入时补全家目录下的目录名。不能选根目录、家目录本身或 ~/.flywhl。</div></div>
    <div class="field"><label class="field-label" for="${id}-name">名字（可选）</label>
      <input class="input" id="${id}-name" placeholder="默认用目录名" autocomplete="off"></div>`;
  const input = $(`#${id}-path`, body), list = $(`#${id}-dirs`, body), nameInput = $(`#${id}-name`, body);
  let seq = 0;
  const complete = debounce(async () => {
    const v = input.value.trim();
    if (v && !v.startsWith("~") && !v.startsWith("/")) { list.innerHTML = ""; return; }
    const [dir, prefix] = splitPath(v || "~");
    const mine = ++seq;
    let res;
    try { res = await api.get(`/api/dirs?path=${encodeURIComponent(dir || "~")}&hidden=${prefix.startsWith(".")}`); }
    catch { if (mine === seq) list.innerHTML = ""; return; }   // 家目录之外、凭证目录：不补全，也不打扰
    if (mine !== seq) return;
    const lower = prefix.toLowerCase();
    const base = dir || "~/";
    list.innerHTML = res.dirs.filter((n) => n.toLowerCase().startsWith(lower)).slice(0, 50)
      .map((n) => `<option value="${esc(base + n)}"></option>`).join("");
  }, 150);
  input.addEventListener("input", complete);
  input.addEventListener("focus", complete, { once: true });
  for (const el of [input, nameInput]) el.addEventListener("keydown", (e) => {   // Enter 直接确认（补全列表打开时浏览器先选中候选）
    if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); el.closest(".dialog")?.querySelector(".dialog-foot .btn:last-child")?.click(); }
  });
  const p = await dialog({
    title: "添加项目", iconName: "plus", body, confirmText: "添加",
    desc: "每个项目用自己目录下的 .flywhl/ 保存会话，配置、hook、MCP 互不影响。",
    onConfirm: async () => {
      const path = input.value.trim();
      if (!path) { input.focus(); throw new Error("请填写项目目录"); }
      return api.post("/api/projects", { path, name: nameInput.value.trim() || null });
    },
  });
  if (!p) return null;
  toast(p.root, { title: `已添加项目：${p.name}`, tone: "success" });
  app.openProject(p.id);
  if (p.data_warning) await dataWarningDialog(p);   // 先说清楚会话库的来路，再问要不要信任这些文件
  if (!p.trusted) await trustDialog(app, p);
  return p;
}

// ====================================================================== 随仓库带进来的数据目录
/** 数据目录被 git 跟踪、会话库不是本机建的：说明后果，逐步给出隔离办法（命令可以复制）。页面不替人执行，也不删任何文件 */
export async function dataWarningDialog(p) {
  const w = p.data_warning;
  const body = h("div", { class: "stack-3" });
  body.innerHTML = `
    <p>${esc(w.message)}</p>
    <ol class="plain-list data-steps">${w.steps.map((s, i) => `<li><div>${i + 1}. ${esc(s.text)}</div>${s.cmd ? `
      <div class="cmd-row"><code class="cmd">${esc(s.cmd)}</code>
        <button class="btn ghost icon sm" type="button" data-copy="${i}" data-tip="复制命令" aria-label="复制第 ${i + 1} 步的命令">${icon("copy", "sm")}</button></div>` : ""}</li>`).join("")}</ol>
    <p class="field-help">命令在项目根目录（标题下方的路径）里执行，只挪动、不删除。挪开之前，工作区在项目里的会话照常可用。</p>`;
  body.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-copy]");
    if (!b) return;
    if (await copyText(w.steps[+b.dataset.copy].cmd)) flashCopied(b);
    else toast("浏览器拒绝了剪贴板访问", { tone: "warning" });
  });
  await dialog({ title: "会话库可能是随仓库带进来的", iconName: "alert", tone: "danger", body, wide: true,
    desc: p.root, confirmText: "知道了", hideCancel: true });
}

// ====================================================================== 信任
/** 工作区信任：含义与命令行 flywhl serve / chat 启动时的询问相同 */
export async function trustDialog(app, p) {
  const body = h("div", { class: "stack-3" });
  body.innerHTML = `
    <p>不信任时，读到的文件算不可信内容，之后的写操作和外部操作都要人确认，allow 规则和会话授权不再自动放行。</p>
    <p>这些文件是你自己或你信得过的人写的吗？确认后记入信任记录（flywhl 用户目录下的 <code>trusted.json</code>）。</p>
    <p class="field-help">只影响之后新建的会话，已有的会话保持原样。不信任也能正常使用，只是要多确认几次。</p>`;
  const ok = await dialog({
    title: "信任这个工作区？", iconName: "shieldAlert", tone: "warning", body, confirmText: "信任", cancelText: "暂不信任",
    desc: `这个工作区还没有信任过：${p.root}`,
    onConfirm: () => api.post(`/api/projects/${encodeURIComponent(p.id)}/trust`, { confirm: true }),
  });
  if (!ok) return false;
  toast("之后新建的会话不再因为读了项目文件而带污点。", { title: `已信任：${p.name}`, tone: "success" });
  await app.refreshProjects();
  return true;
}

/** 项目配置里需要信任才生效的设置：逐条列出，确认的是此刻看到的这份内容（digest） */
async function trustConfigDialog(app, p) {
  const body = h("div", { class: "stack-3" });
  body.innerHTML = `
    <p>这份配置里的以下设置会执行命令、改变请求去向或放宽审批，没信任之前已被忽略：</p>
    <ul class="plain-list mono">${p.warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>
    <p class="field-help">文件：<code>${esc(p.config_trust.path)}</code>。确认后记入 trusted.json；文件内容（连同引用的脚本）变了会再次要求确认。</p>`;
  const r = await dialog({
    title: "信任项目配置？", iconName: "shieldAlert", tone: "warning", body, wide: true, confirmText: "信任并重新加载",
    onConfirm: () => api.post(`/api/projects/${encodeURIComponent(p.id)}/trust-config`, { digest: p.config_trust.digest }),
  });
  if (!r) return;
  toast(r.restart_required ? "默认项目的配置在启动时加载：重启 flywhl serve 后生效。" : "已按新的配置重新打开项目。",
    { title: "已信任项目配置", tone: "success" });
  await app.refreshProjects();
  if (p.id === app.pid && !r.restart_required) app.reloadProject();
}

// ====================================================================== 管理
function projectCard(p, app, home) {
  const badges = [
    p.default ? `<span class="badge outline">默认</span>` : "",
    p.id === app.pid ? `<span class="badge brand">当前</span>` : "",
    p.pinned ? `<span class="badge outline">${icon("lock")}置顶</span>` : "",
    p.trusted ? `<span class="badge success">${icon("shieldCheck")}已信任</span>` : `<span class="badge warning">${icon("shieldAlert")}未信任</span>`,
    p.active_runs ? `<span class="badge brand">${p.active_runs} 个运行中</span>` : "",
    p.pending_approvals ? `<span class="badge warning">${p.pending_approvals} 个待审批</span>` : "",
    p.terminals ? `<span class="badge outline">${icon("terminal")}${p.terminals} 个终端</span>` : "",
  ].join("");
  const busy = p.active_runs > 0 ? "有运行中的任务，结束后再移除" : p.terminals > 0 ? "还有打开的终端，关掉后再移除" : "";
  return `<li class="project-card" data-pid="${esc(p.id)}">
    <div class="pc-head"><span class="pc-name">${esc(p.name)}</span>${badges}</div>
    <div class="pc-root mono" title="${esc(p.root)}">${esc(shortPath(p.root, home))}</div>
    ${p.data_warning ? `<div class="callout danger"><span class="ic">${icon("alert", "sm")}</span><span class="callout-text">${esc(p.data_warning.message)}</span></div>` : ""}
    ${p.warnings?.length ? `<div class="callout warning"><span class="ic">${icon("alert", "sm")}</span><span class="callout-text">项目配置里有 ${p.warnings.length} 项设置需要信任才生效，目前已忽略。</span></div>` : ""}
    <div class="pc-actions">
      ${p.id !== app.pid ? `<button class="btn sm" type="button" data-pa="open">${icon("external", "sm")}打开</button>` : ""}
      ${!p.registered ? "" : `<button class="btn sm ghost" type="button" data-pa="rename">${icon("pencil", "sm")}改名</button>
      <button class="btn sm ghost" type="button" data-pa="pin" aria-pressed="${p.pinned}">${icon("lock", "sm")}${p.pinned ? "取消置顶" : "置顶"}</button>`}
      ${p.trusted ? "" : `<button class="btn sm ghost" type="button" data-pa="trust">${icon("shieldCheck", "sm")}信任…</button>`}
      ${p.warnings?.length ? `<button class="btn sm ghost" type="button" data-pa="trust-config">${icon("shieldAlert", "sm")}查看配置…</button>` : ""}
      ${p.data_warning ? `<button class="btn sm ghost" type="button" data-pa="data">${icon("alert", "sm")}隔离办法…</button>` : ""}
      ${p.default ? "" : `<button class="btn sm danger-outline" type="button" data-pa="remove"${busy ? ` disabled data-tip="${busy}"` : ""}>${icon("x", "sm")}移除</button>`}
    </div></li>`;
}

export async function manageProjects(app) {
  for (;;) {
    let list;
    try { list = await fetchProjects(); } catch (e) { toast(e.message, { tone: "danger", title: "无法读取项目清单" }); return; }
    app.projects = list;
    const home = await homeOf(app);
    let chosen = null;
    const body = h("div");
    body.innerHTML = `<ul class="project-cards">${list.map((p) => projectCard(p, app, home)).join("")}</ul>
      <p class="field-help">移除只是从清单里拿掉，不删除任何文件；项目自己的 .flywhl/ 留着，再次添加时会话都还在。</p>`;
    body.addEventListener("click", (e) => {
      const b = e.target.closest("[data-pa]");
      if (!b || b.disabled) return;
      chosen = { act: b.dataset.pa, p: list.find((x) => x.id === b.closest("[data-pid]").dataset.pid) };
      b.closest(".dialog")?.querySelector(".dialog-foot .btn:last-child")?.click();   // 关掉管理框，再打开对应的小对话框
    });
    const r = await dialog({ title: "管理项目", iconName: "layers", body, wide: true, confirmText: "完成", hideCancel: true,
      onConfirm: () => chosen || true });
    if (!r || r === true) return;
    const { act, p } = r;
    const path = `/api/projects/${encodeURIComponent(p.id)}`;
    try {
      if (act === "open") { app.openProject(p.id); return; }
      if (act === "rename") {
        const name = await promptDialog({ title: "重命名项目", label: "项目名字", value: p.name, multiline: false, confirmText: "保存",
          help: "只影响显示。", validate: (v) => (v ? "" : "名字不能为空") });
        if (name && name !== p.name) await api.patch(path, { name });
      } else if (act === "pin") await api.patch(path, { pinned: !p.pinned });
      else if (act === "trust") await trustDialog(app, p);
      else if (act === "trust-config") await trustConfigDialog(app, p);
      else if (act === "data") await dataWarningDialog(p);
      else if (act === "remove") {
        const ok = await confirmDialog({ title: `从清单移除「${p.name}」？`, danger: true, confirmText: "移除",
          desc: "只从项目清单里拿掉，不删除任何文件。" });
        if (ok) {
          await api.del(path);
          toast(p.root, { title: `已从清单移除：${p.name}`, tone: "success" });
          if (p.id === app.pid) { app.openProject(null); return; }
        }
      }
    } catch (e) { toast(e.message, { tone: "danger", title: "操作失败" }); }
    await app.refreshProjects();
  }
}
