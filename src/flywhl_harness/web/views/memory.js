// 「记忆」页：长期记忆的查看与编辑。
// - 用户指令（~/.flywhl/AGENTS.md）：你自己写的全局约定，所有项目的会话开局都带上；
// - 记忆：用户范围（所有项目共用）与这个项目的。这里写的算你写的：模型之后要覆盖它，得经过你当场确认；
// - 删除进回收站，30 天内可以恢复；改动从下一次运行起生效（已开的会话会收到“记忆有变化”的提醒，删除会重拍快照）。
// 记忆正文只放在页面内存里，不写进 localStorage / sessionStorage。
import { api } from "../lib/api.js";
import { $, $$, esc, h } from "../lib/dom.js";
import { icon } from "../lib/icons.js";
import { confirmDialog, dialog, toast } from "../lib/ui.js";
import { pageShell } from "./pages.js";

const TYPES = {
  feedback: { label: "反馈", desc: "对工作方式的纠正或确认（“以后别再……”）", tone: "brand" },
  user: { label: "用户", desc: "你是谁、长期偏好", tone: "info" },
  project: { label: "项目", desc: "项目里的事实与决定", tone: "success" },
  reference: { label: "参考", desc: "外部资源在哪（文档、看板、工单）", tone: "" },
};
const SCOPE_TYPES = { user: ["feedback", "user"], project: ["project", "feedback", "user", "reference"] };
const SCOPE_LABEL = { user: "用户范围", project: "这个项目" };
const NAME_RE = /^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$/;

const code = (t) => `<code class="mono">${esc(t)}</code>`;
const day = (iso) => (iso || "").slice(0, 10) || "—";

export function mountMemory(root, app) {
  const { inner, actions } = pageShell(root, { title: "记忆", iconName: "memory" });
  let data = null, filter = "", scopeTab = "all", insDirty = false, alive = true;

  const newBtn = h("button", { class: "btn primary", type: "button", html: `${icon("plus")}<span class="lbl-sm-hide">新建记忆</span>` });
  const refresh = h("button", { class: "btn", type: "button", html: `${icon("refresh")}<span class="lbl-sm-hide">刷新</span>` });
  actions.append(newBtn, refresh);

  async function load(manual = false) {
    try {
      data = await api.get("/api/memory");
      if (!alive) return;
      render();
      if (manual) toast("已刷新。", { tone: "success" });
    } catch (e) {
      inner.innerHTML = `<div class="empty-state"><span class="ic">${icon("alert", "lg")}</span><h3>无法读取长期记忆</h3><p>${esc(e.message)}</p></div>`;
    }
  }

  const canWrite = () => data && data.writable && data.root && !data.read_only;

  function banner() {
    const notes = [];
    if (!data.enabled) notes.push(["warning", "配置里关闭了长期记忆：下面的内容不会进上下文，memory 工具也不可用。在「配置」页的“长期记忆”里打开。"]);
    else if (data.problem) notes.push(["danger", data.problem]);
    if (data.read_only) notes.push(["warning", data.read_only]);
    if (!data.writable) notes.push(["warning", "控制台没有访问令牌（--no-token）：长期记忆只能查看。"]);
    if (data.enabled && !data.auto_save) notes.push(["info", "配置里关掉了“允许模型保存记忆”：模型只能查看，记忆只能在这里添加。"]);
    if (!notes.length) return "";
    const ic = { danger: "xCircle", warning: "alert", info: "info" };
    return `<div class="cfg-banners">${notes.map(([tone, t]) => `<div class="callout ${tone}">${icon(ic[tone])}<div class="callout-text">${esc(t)}</div></div>`).join("")}</div>`;
  }

  function items() {
    const out = [];
    for (const [scope, s] of Object.entries(data.scopes || {})) for (const m of s.items) out.push(m);
    const q = filter.trim().toLowerCase();
    return out.filter((m) => (scopeTab === "all" || m.scope === scopeTab)
      && (!q || `${m.name} ${m.description} ${TYPES[m.type]?.label || ""}`.toLowerCase().includes(q)));
  }

  function row(m) {
    const t = TYPES[m.type] || { label: m.type, tone: "" };
    const origin = m.origin === "user" ? "你写的" : "模型记下";
    const flags = [m.tainted ? `<span class="badge warning square" title="写入时会话读过不可信内容，经你当场确认">读过不可信内容时写入</span>` : "",
      m.error ? `<span class="badge danger square">读不懂：${esc(m.error)}</span>` : ""].join("");
    return `<li class="mem-row" data-ref="${esc(m.scope + "/" + m.name)}">
      <div class="mem-main"><div class="row1"><span class="badge ${t.tone} square">${esc(t.label)}</span>
        <span class="mem-name mono">${esc(m.name)}</span><span class="muted">${esc(SCOPE_LABEL[m.scope])} · ${esc(day(m.updated))} · ${origin}</span>${flags}</div>
        <div class="mem-desc">${esc(m.description || "（没有描述）")}</div></div>
      <div class="mem-acts">
        <button class="btn sm" type="button" data-act="open" aria-label="查看或编辑 ${esc(m.name)}">${icon("pencil", "sm")}<span class="lbl-sm-hide">查看</span></button>
        <button class="btn ghost icon sm" type="button" data-act="delete" ${canWrite() ? "" : "disabled"} aria-label="删除 ${esc(m.name)}">${icon("archive", "sm")}</button>
      </div></li>`;
  }

  function renderList() {
    const box = $("#mem-list", inner);
    if (!box) return;
    const list = items();
    const total = Object.values(data.scopes || {}).reduce((n, s) => n + s.items.length, 0);
    box.innerHTML = list.length ? `<ul class="plain-list mem-list">${list.map(row).join("")}</ul>`
      : `<div class="empty-state compact"><p>${total ? "没有符合筛选的记忆。" : "还没有记忆。对话里说“以后都……”“记住……”，模型会把它记下来；也可以在这里新建。"}</p></div>`;
    for (const li of $$(".mem-row", box)) {
      const [scope, name] = li.dataset.ref.split("/");
      $('[data-act="open"]', li).onclick = () => openEditor(scope, name);
      $('[data-act="delete"]', li).onclick = () => remove(scope, name);
    }
  }

  function render() {
    const scopes = data.scopes || {};
    const counts = Object.fromEntries(Object.entries(scopes).map(([k, s]) => [k, s.items.length]));
    const tabs = [["all", "全部"], ...Object.keys(scopes).map((k) => [k, SCOPE_LABEL[k]])];
    const draft = insDirty ? $("#mem-ins-text", inner)?.value : null;   // 重绘（比如刚保存了一条记忆）不冲掉没保存的用户指令
    inner.innerHTML = `${banner()}
      <div class="settings-grid">
        <section class="card" id="mem-ins"></section>
        <section class="card"><div class="card-head">${icon("folder")}<h2>存放位置</h2><span class="aside">重装、升级都不会动它</span></div>
          <div class="card-body"><dl class="kv wide">
            <dt>记忆目录</dt><dd>${data.root ? code(data.root) : '<span class="muted">不可用</span>'}</dd>
            ${scopes.project ? `<dt>这个项目</dt><dd>${code(scopes.project.key)}<span class="muted">${esc(scopes.project.root)}</span></dd>` : ""}
            <dt>用户指令</dt><dd>${code(data.instructions_path)}</dd>
          </dl>
          <p class="field-help">备份：<code class="mono">flywhl memory export ~/flywhl-memory.tar.gz</code>。同一仓库的各个 worktree 共用一份项目记忆；仓库搬家后在下面认领旧目录里的记忆。</p>
          <div id="mem-projects"></div></div></section>
      </div>
      <section class="card"><div class="card-head">${icon("memory")}<h2>记忆</h2><span class="aside">${Object.entries(counts).map(([k, n]) => `${esc(SCOPE_LABEL[k])} ${n} 条`).join(" · ")}</span></div>
        <div class="card-body">
          <div class="filters mem-toolbar"><div class="segmented" role="radiogroup" aria-label="范围">${tabs.map(([k, l]) => `<button type="button" role="radio" data-scope="${k}" aria-checked="${scopeTab === k}">${esc(l)}</button>`).join("")}</div>
            <span class="grow"></span><label class="search-input">${icon("search", "sm")}<input class="input" type="search" id="mem-filter" placeholder="按名字、描述筛选" aria-label="筛选记忆" value="${esc(filter)}"></label></div>
          <div id="mem-list"></div></div></section>
      <section class="card" id="mem-trash"><div class="card-head">${icon("archive")}<h2>回收站</h2><span class="aside">删除和被覆盖的旧版本，保留 30 天</span></div>
        <div class="card-body"><div class="muted">正在读取…</div></div></section>`;
    renderInstructions(draft);
    renderList();
    for (const b of $$("[data-scope]", inner)) b.onclick = () => { scopeTab = b.dataset.scope; for (const x of $$("[data-scope]", inner)) x.setAttribute("aria-checked", x === b); renderList(); };
    $("#mem-filter", inner).oninput = (e) => { filter = e.target.value; renderList(); };
    newBtn.disabled = !canWrite();
    loadTrash();
    loadProjects();
  }

  // ------------------------------------------------------------------ 用户指令
  let insBase = "";
  async function renderInstructions(draft = null) {
    const box = $("#mem-ins", inner);
    box.innerHTML = `<div class="card-head">${icon("user")}<h2>用户指令</h2><span class="aside">${data.user_instructions ? "所有项目的会话开局都带上" : "配置里关闭了加载"}</span></div>
      <div class="card-body"><div class="field"><textarea class="textarea mono" id="mem-ins-text" rows="9" spellcheck="false"
        placeholder="写给 agent 的全局约定，例如：&#10;- 回复用简体中文&#10;- 推送、发版之前先问我" aria-label="用户指令"></textarea>
        <div class="field-help">只有你能改：模型的文件工具和命令都读写不了这个文件。改动从下一次运行起生效。</div></div>
        <div class="row-end"><span class="muted" id="mem-ins-state"></span><button class="btn primary sm" type="button" id="mem-ins-save" disabled>保存</button></div></div>`;
    const ta = $("#mem-ins-text", box), save = $("#mem-ins-save", box), state = $("#mem-ins-state", box);
    if (draft != null) {
      ta.value = draft; save.disabled = !canWrite(); state.textContent = "有未保存的改动";   // insBase 保持原来读到的版本
    } else {
      try {
        const r = await api.get("/api/memory/instructions");
        ta.value = r.text; insBase = r.etag; insDirty = false;
      } catch (e) { state.textContent = e.message; }
    }
    ta.disabled = !canWrite();
    ta.oninput = () => { insDirty = true; save.disabled = !canWrite(); state.textContent = "有未保存的改动"; };
    save.onclick = async () => {
      save.disabled = true;
      try {
        const r = await api.put("/api/memory/instructions", { text: ta.value, base: insBase });
        insBase = r.etag; insDirty = false; state.textContent = "";
        toast("下一次运行起生效。", { title: "已保存用户指令", tone: "success" });
      } catch (e) {
        save.disabled = false;
        state.textContent = e.status === 409 ? "别处已经改过这份指令：复制好你的改动，刷新后再改" : e.message;
      }
    };
  }

  // ------------------------------------------------------------------ 编辑
  async function openEditor(scope, name) {
    let m = null;
    if (name) {
      try { m = await api.get(`/api/memory/${encodeURIComponent(scope)}/${encodeURIComponent(name)}`); }
      catch (e) { toast(e.message, { title: "读取失败", tone: "danger" }); return; }
    }
    const isNew = !m;
    const scopes = Object.keys(data.scopes || {});
    const body = h("div", { class: "mem-form" });
    body.innerHTML = `
      ${isNew ? `<label class="field"><span class="field-label">范围</span><select class="select" id="me-scope">${scopes.map((s) => `<option value="${s}"${s === (scope || "project") ? " selected" : ""}>${esc(SCOPE_LABEL[s])}${s === "user" ? "（所有项目共用）" : ""}</option>`).join("")}</select></label>
        <label class="field"><span class="field-label">名字</span><input class="input mono" id="me-name" placeholder="commit-style" autocomplete="off" spellcheck="false">
          <span class="field-help">小写字母、数字、短横线</span></label>` : ""}
      <label class="field"><span class="field-label">类型</span><select class="select" id="me-type"></select><span class="field-help" id="me-type-help"></span></label>
      <label class="field"><span class="field-label">描述</span><input class="input" id="me-desc" maxlength="200" placeholder="一行话说清这条记忆：开局的索引里只显示这一行"></label>
      <label class="field"><span class="field-label">正文</span><textarea class="textarea" id="me-content" rows="10" spellcheck="false"></textarea>
        <span class="field-help">只记结论和理由（不超过 8KB）。不要放密钥。</span></label>
      ${m ? `<div class="kv-inline"><span><b>来源</b>${m.origin === "user" ? "你写的" : "模型记下"}</span><span><b>创建</b>${esc(day(m.created))}</span>
        <span><b>更新</b>${esc(day(m.updated))}</span>${m.evidence ? `<span><b>依据</b>${esc(m.evidence)}</span>` : ""}</div>` : ""}`;
    const sel = () => (isNew ? $("#me-scope", body).value : scope);
    const fillTypes = () => {
      const t = $("#me-type", body), cur = t.value || m?.type || (sel() === "user" ? "feedback" : "project");
      t.innerHTML = SCOPE_TYPES[sel()].map((k) => `<option value="${k}"${k === cur ? " selected" : ""}>${esc(TYPES[k].label)}</option>`).join("");
      $("#me-type-help", body).textContent = TYPES[t.value]?.desc || "";
    };
    fillTypes();
    if (isNew) $("#me-scope", body).onchange = fillTypes;
    $("#me-type", body).onchange = () => { $("#me-type-help", body).textContent = TYPES[$("#me-type", body).value]?.desc || ""; };
    if (m) { $("#me-desc", body).value = m.description; $("#me-content", body).value = m.content; }
    const ro = !canWrite();
    let conflict = false;
    if (ro) for (const el of $$("input, select, textarea", body)) el.disabled = true;
    const res = await dialog({
      title: isNew ? "新建记忆" : `${SCOPE_LABEL[scope]} · ${name}`, iconName: "memory", wide: true, body,
      confirmText: ro ? "关闭" : "保存", hideCancel: ro,
      onConfirm: ro ? null : async () => {
        const s = sel(), n = isNew ? $("#me-name", body).value.trim() : name;
        if (!NAME_RE.test(n)) throw new Error("名字只能用小写字母、数字和短横线，1–64 个字符，首尾不能是短横线");
        try {
          return await api.put(`/api/memory/${encodeURIComponent(s)}/${encodeURIComponent(n)}`, {
            type: $("#me-type", body).value, description: $("#me-desc", body).value, content: $("#me-content", body).value,
            base: m ? m.etag : "" });
        } catch (e) {
          if (e.status === 409) conflict = true;
          throw e;
        }
      },
    });
    if (conflict && !res) load();   // 关掉冲突的对话框后列表换成最新版本
    if (res && res !== true) {
      toast(res.changed ? "下一次运行起生效；已开的会话会收到更新提醒。" : "内容没有变化。", { title: res.is_new ? "已新建记忆" : "已保存", tone: "success" });
      load();
    }
  }

  async function remove(scope, name) {
    const m = (data.scopes?.[scope]?.items || []).find((x) => x.name === name);
    const ok = await confirmDialog({ title: `删除记忆 ${name}？`, danger: true, confirmText: "删除",
      desc: "移进回收站，30 天内可以恢复。已开的会话从下一次运行起不再带着它。" });
    if (!ok) return;
    try {
      const item = await api.del(`/api/memory/${encodeURIComponent(scope)}/${encodeURIComponent(name)}${m?.etag ? `?base=${encodeURIComponent(m.etag)}` : ""}`);
      toast(name, { title: "已移进回收站", tone: "success", action: { label: "撤销", run: () => restore(scope, item.id) } });
      load();
    } catch (e) {
      toast(e.message, { title: "删除失败", tone: "danger" });
      if (e.status === 409) load();   // 别处改过：刷新成最新版本，再删一次就行
    }
  }

  // ------------------------------------------------------------------ 回收站
  async function restore(scope, tid) {
    try {
      const m = await api.post(`/api/memory/trash/${encodeURIComponent(scope)}/${encodeURIComponent(tid)}/restore`);
      toast(m.name, { title: "已恢复", tone: "success" });
      load();
    } catch (e) { toast(e.message, { title: "恢复失败", tone: "danger" }); }
  }

  async function loadTrash() {
    const box = $("#mem-trash .card-body", inner);
    if (!box || !data.root) { if (box) box.innerHTML = '<p class="muted">不可用</p>'; return; }
    let list = [];
    try { list = (await api.get("/api/memory/trash")).items; } catch (e) { box.innerHTML = `<p class="muted">${esc(e.message)}</p>`; return; }
    if (!alive) return;
    box.innerHTML = list.length ? `<ul class="plain-list mem-list">${list.map((t) => `<li class="mem-row" data-scope="${esc(t.scope)}" data-tid="${esc(t.id)}">
      <div class="mem-main"><div class="row1"><span class="badge square">${esc(TYPES[t.type]?.label || t.type)}</span><span class="mem-name mono">${esc(t.name)}</span>
        <span class="muted">${esc(SCOPE_LABEL[t.scope])} · ${t.reason === "overwrite" ? "被覆盖的旧版本" : "已删除"} · ${esc(day(t.deleted))}</span></div>
        <div class="mem-desc">${esc(t.description || "")}</div></div>
      <div class="mem-acts"><button class="btn sm" type="button" data-act="restore" ${canWrite() ? "" : "disabled"}>${icon("undo", "sm")}恢复</button>
        <button class="btn ghost sm danger-text" type="button" data-act="purge" ${canWrite() ? "" : "disabled"}>彻底删除</button></div></li>`).join("")}</ul>`
      : '<p class="muted">回收站是空的。</p>';
    for (const li of $$(".mem-row", box)) {
      const scope = li.dataset.scope, tid = li.dataset.tid;
      $('[data-act="restore"]', li).onclick = () => restore(scope, tid);
      $('[data-act="purge"]', li).onclick = async () => {
        const ok = await confirmDialog({ title: "彻底删除这一项？", danger: true, confirmText: "彻底删除",
          desc: "删除后无法恢复，记忆快照也会一起清掉。模型在以前的会话里看到过的内容还留在那些会话的历史里。" });
        if (!ok) return;
        try { await api.del(`/api/memory/trash/${encodeURIComponent(scope)}/${encodeURIComponent(tid)}`); toast("已彻底删除。", { tone: "success" }); loadTrash(); }
        catch (e) { toast(e.message, { title: "删除失败", tone: "danger" }); }
      };
    }
  }

  // ------------------------------------------------------------------ 项目认领
  async function loadProjects() {
    const box = $("#mem-projects", inner);
    if (!box || !data.root || !data.scopes?.project) return;
    let list = [];
    try { list = (await api.get("/api/memory/projects")).items; } catch { return; }
    const lost = list.filter((x) => !x.current && !x.exists && x.count);
    if (!alive || !lost.length) return;
    box.innerHTML = `<div class="field-label" style="margin-top:12px">目录已经不在的项目记忆</div><ul class="plain-list">${lost.map((x) => `<li class="row-between">
      <span>${code(x.key)} <span class="muted">${x.count} 条 · 原来在 ${esc(x.root || "?")}</span></span>
      <button class="btn sm" type="button" data-key="${esc(x.key)}" ${canWrite() ? "" : "disabled"}>并入这个项目</button></li>`).join("")}</ul>`;
    for (const b of $$("[data-key]", box)) b.onclick = async () => {
      const ok = await confirmDialog({ title: "把这些记忆并入当前项目？", confirmText: "并入",
        desc: "重名的会加上 -2、-3 后缀。只在确认这是同一个仓库搬了家时这样做：别的项目的记忆会出现在这个项目的会话里。" });
      if (!ok) return;
      try { const r = await api.post("/api/memory/adopt", { key: b.dataset.key }); toast(`并入了 ${r.moved.length} 条。`, { tone: "success" }); load(); }
      catch (e) { toast(e.message, { title: "并入失败", tone: "danger" }); }
    };
  }

  newBtn.onclick = () => openEditor(scopeTab === "user" ? "user" : "project", null);
  refresh.onclick = () => load(true);
  inner.innerHTML = `<div class="empty-state"><span class="spinner" style="width:20px;height:20px"></span><p>正在读取长期记忆…</p></div>`;
  load();
  const onUnload = (e) => { if (insDirty) { e.preventDefault(); e.returnValue = ""; } };
  addEventListener("beforeunload", onUnload);
  return {
    dispose() { alive = false; removeEventListener("beforeunload", onUnload); },
    leave: async () => !insDirty || !!(await confirmDialog({ title: "离开会丢掉未保存的用户指令", danger: true, confirmText: "离开",
      cancelText: "留在这里", desc: "用户指令有改动还没保存。" })),
  };
}
