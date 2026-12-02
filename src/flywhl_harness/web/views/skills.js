// 「技能」页：技能目录、插件、插件市场。
// - 技能：按来源列出（用户、插件、额外目录、项目），看全文与支持文件；用户技能可以在这里新建、编辑、删除（删除挪进回收目录）；
//   停用 / 启用改的是用户配置里的 skills.disabled，与配置页同一份；
// - 插件：启用就是确认。确认页列出它会带来的技能、hook、MCP 服务器和联网设置，勾选“已逐条看过”后回传摘要；
//   有更新时先看差异，确认前一直用旧版本；
// - 市场：添加（GitHub 的 owner/repo、https git 地址或本机目录）、刷新、浏览并安装。
// 插件来的文字一律 esc 后再进 innerHTML，命令与差异放进 <pre> 的 textContent。
import { api } from "../lib/api.js";
import { $, $$, esc, h } from "../lib/dom.js";
import { icon } from "../lib/icons.js";
import { confirmDialog, dialog, toast } from "../lib/ui.js";
import { pageShell } from "./pages.js";

const SOURCE = { user: ["用户", "brand"], plugin: ["插件", "info"], extra: ["额外目录", ""], project: ["项目", "success"] };
const NAME_RE = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;
const TEMPLATE = (name) => `---\nname: ${name}\ndescription: 一句话说清它做什么、什么时候用（模型按这一行决定要不要加载）\n---\n\n# ${name}\n\n步骤、约定、检查清单写在这里。较长的参考资料放进同一目录的其他文件，正文里写明什么时候去读。\n`;
const code = (t) => `<code class="mono">${esc(t)}</code>`;
const pre = (text) => { const p = h("pre", { class: "plain mono skl-pre" }); p.textContent = text; return p; };
const callout = (tone, text) => `<div class="callout ${tone}">${icon({ danger: "xCircle", warning: "alert", info: "info" }[tone])}<div class="callout-text">${esc(text)}</div></div>`;

function status(s) {
  if (s.error) return ["danger", `读不懂：${s.error}`];
  if (s.shadowed_by) return ["", `被${s.shadowed_by}遮蔽`];
  if (s.disabled) return ["warning", `已停用：${s.disabled}`];
  return null;
}

export function mountSkills(root, app) {
  const { inner, actions } = pageShell(root, { title: "技能", iconName: "command" });
  let tab = "skills", skills = null, plugins = null, markets = null, filter = "", source = "all", alive = true;
  const refresh = h("button", { class: "btn", type: "button", html: `${icon("refresh")}<span class="lbl-sm-hide">刷新</span>` });
  actions.append(refresh);

  const writable = () => skills && skills.policy !== "readonly";
  const loosenOk = () => skills && skills.policy === "full";
  // 启用着、带 hook 的插件：停用、卸载就是拆掉它的 hook（可能是守卫），和删配置里的 hook 一样算放宽
  const unhook = (p) => (p.guards ? loosenOk() : writable()) ? ""
    : `disabled${p.guards && writable() ? ' title="它带 hook：停用、卸载算放宽，要在本机或 full 策略下做"' : ""}`;

  function shell() {
    inner.innerHTML = `<div class="tabs skl-tabs" role="tablist" aria-label="技能页">
        ${[["skills", "技能"], ["plugins", "插件"], ["markets", "市场"]].map(([k, l]) => `<button type="button" role="tab" data-tab="${k}" aria-selected="${tab === k}">${l}</button>`).join("")}
      </div><div id="skl-body"></div>`;
    for (const b of $$("[data-tab]", inner)) b.onclick = () => { tab = b.dataset.tab; for (const x of $$("[data-tab]", inner)) x.setAttribute("aria-selected", x === b); render(); };
  }

  async function load(manual = false) {
    try {
      [skills, plugins, markets] = await Promise.all([api.get("/api/skills"), api.get("/api/plugins"), api.get("/api/marketplaces")]);
      if (!alive) return;
      render();
      if (manual) toast("已刷新。", { tone: "success" });
    } catch (e) {
      $("#skl-body", inner).innerHTML = `<div class="empty-state"><span class="ic">${icon("alert", "lg")}</span><h3>无法读取技能</h3><p>${esc(e.message)}</p></div>`;
    }
  }

  function render() {
    const box = $("#skl-body", inner);
    if (!box || !skills) return;
    if (tab === "skills") renderSkills(box);
    else if (tab === "plugins") renderPlugins(box);
    else renderMarkets(box);
  }

  function banners(extra = []) {
    const notes = [...extra];
    if (skills.policy_reason) notes.push(["warning", skills.policy_reason]);
    return notes.length ? `<div class="cfg-banners">${notes.map(([t, x]) => callout(t, x)).join("")}</div>` : "";
  }

  // ================================================================== 技能
  function renderSkills(box) {
    const notes = [];
    if (!skills.enabled) notes.push(["warning", "配置里关闭了技能（load_skills = false）：下面的技能不会进上下文，skill 工具也不可用。在「配置」页的“技能与插件”里打开。"]);
    if (!skills.trusted && skills.skills.some((s) => s.source === "project")) notes.push(["info", "这个工作区没有信任：项目里的技能标为不可信，模型读到的内容按不可信处理。"]);
    for (const p of skills.problems) notes.push(["warning", p]);
    const counts = {};
    for (const s of skills.skills) counts[s.source] = (counts[s.source] || 0) + 1;
    const segs = [["all", "全部"], ...Object.keys(SOURCE).filter((k) => counts[k]).map((k) => [k, SOURCE[k][0]])];
    box.innerHTML = `${banners(notes)}
      <section class="card"><div class="card-head">${icon("command")}<h2>技能与命令</h2><span class="aside">${skills.skills.length} 个</span>
        <button class="btn primary sm" type="button" id="skl-new" ${loosenOk() ? "" : "disabled"}>${icon("plus", "sm")}新建技能</button></div>
        <div class="card-body">
          <div class="filters mem-toolbar"><div class="segmented" role="radiogroup" aria-label="来源">${segs.map(([k, l]) => `<button type="button" role="radio" data-src="${k}" aria-checked="${source === k}">${esc(l)}${k !== "all" ? ` ${counts[k]}` : ""}</button>`).join("")}</div>
            <span class="grow"></span><label class="search-input">${icon("search", "sm")}<input class="input" type="search" id="skl-filter" placeholder="按名字、描述筛选" aria-label="筛选技能" value="${esc(filter)}"></label></div>
          <div id="skl-list"></div>
          <p class="field-help">用户技能放在 ${code(skills.user_dir)}。会话里输入 <code class="mono">/名字 参数</code> 直接调用；模型按清单里的描述自己决定要不要加载。改动从下一次运行起生效，已开的会话会收到“技能有变化”的提醒。</p></div></section>`;
    for (const b of $$("[data-src]", box)) b.onclick = () => { source = b.dataset.src; for (const x of $$("[data-src]", box)) x.setAttribute("aria-checked", x === b); renderSkillList(); };
    $("#skl-filter", box).oninput = (e) => { filter = e.target.value; renderSkillList(); };
    $("#skl-new", box).onclick = () => editSkill(null);
    renderSkillList();
  }

  function renderSkillList() {
    const box = $("#skl-list", inner);
    if (!box) return;
    const q = filter.trim().toLowerCase();
    const list = skills.skills.filter((s) => (source === "all" || s.source === source) && (!q || `${s.name} ${s.description}`.toLowerCase().includes(q)));
    box.innerHTML = list.length ? `<ul class="plain-list mem-list">${list.map(skillRow).join("")}</ul>`
      : `<div class="empty-state compact"><p>${skills.skills.length ? "没有符合筛选的技能。" : `还没有技能。新建一个，或者把技能目录放进 ${esc(skills.user_dir)}、项目的 .claude/skills/。`}</p></div>`;
    for (const li of $$(".mem-row", box)) {
      const s = skills.skills.find((x) => x.name === li.dataset.name);
      $('[data-act="open"]', li).onclick = () => showSkill(s.name);
      $('[data-act="edit"]', li)?.addEventListener("click", () => editSkill(s.name));
      $('[data-act="toggle"]', li)?.addEventListener("click", () => toggleSkill(s));
      $('[data-act="delete"]', li)?.addEventListener("click", () => deleteSkill(s));
    }
  }

  function skillRow(s) {
    const [label, tone] = SOURCE[s.source] || [s.source, ""];
    const st = status(s);
    const flags = [
      st ? `<span class="badge ${st[0]} square">${esc(st[1])}</span>` : "",
      s.trusted ? "" : '<span class="badge warning square">不可信</span>',
      s.kind === "command" ? '<span class="badge square">命令</span>' : "",
      s.model_invocable ? "" : '<span class="badge square" title="模型不会自己加载，只能 /名字 调用">只能 /名字</span>',
      s.user_invocable ? "" : '<span class="badge square">不能 /名字</span>',
      s.allowed_tools.length && s.preauth ? `<span class="badge warning square" title="${esc(s.allowed_tools.join("\n"))}">预授权 ${s.allowed_tools.length} 项</span>` : "",
      s.uses ? `<span class="muted">用过 ${s.uses} 次</span>` : "",
    ].join("");
    const exact = skills.disabled.includes(s.name);
    const toggle = s.error || s.shadowed_by ? "" : `<button class="btn ghost sm" type="button" data-act="toggle" ${writable() && (!s.disabled || exact) ? "" : "disabled"}
      ${s.disabled && !exact ? 'title="是按通配停用的：到「配置」页的“停用的技能”里改"' : ""}>${s.disabled ? "启用" : "停用"}</button>`;
    return `<li class="mem-row" data-name="${esc(s.name)}"><div class="mem-main"><div class="row1"><span class="badge ${tone} square">${esc(label)}</span>
        <span class="mem-name mono">${esc(s.name)}</span>${flags}</div>
        <div class="mem-desc">${esc(s.description || "（没有描述）")}</div></div>
      <div class="mem-acts"><button class="btn sm" type="button" data-act="open">${icon("eye", "sm")}<span class="lbl-sm-hide">查看</span></button>
        ${s.editable ? `<button class="btn sm" type="button" data-act="edit" ${loosenOk() ? "" : "disabled"}>${icon("pencil", "sm")}<span class="lbl-sm-hide">编辑</span></button>` : ""}
        ${toggle}
        ${s.editable ? `<button class="btn ghost icon sm" type="button" data-act="delete" ${writable() ? "" : "disabled"} aria-label="删除 ${esc(s.name)}">${icon("archive", "sm")}</button>` : ""}</div></li>`;
  }

  async function showSkill(name) {
    let s;
    try { s = await api.get(`/api/skills/item/${encodeURIComponent(name)}`); } catch (e) { toast(e.message, { title: "读取失败", tone: "danger" }); return; }
    const body = h("div", { class: "mem-form" });
    body.innerHTML = `<dl class="kv wide"><dt>文件</dt><dd>${code(s.path)}</dd>
      ${s.allowed_tools.length ? `<dt>allowed-tools</dt><dd>${s.allowed_tools.map(code).join(" ")}${s.preauth ? '<span class="muted">调用后到你下一次输入之前预授权</span>' : '<span class="muted">这个来源不预授权，只是提示</span>'}</dd>` : ""}
      ${s.disallowed_tools.length ? `<dt>disallowed-tools</dt><dd>${s.disallowed_tools.map(code).join(" ")}</dd>` : ""}
      ${s.argument_hint ? `<dt>参数</dt><dd>${esc(s.argument_hint)}</dd>` : ""}
      ${s.files.length ? `<dt>支持文件</dt><dd>${s.files.map(code).join(" ")}</dd>` : ""}</dl>
      ${[...s.warnings, ...s.unsupported].map((w) => callout("warning", w)).join("")}`;
    body.append(s.read_error ? h("p", { class: "muted" }, s.read_error) : pre(s.text));
    dialog({ title: s.name, iconName: "command", wide: true, body, confirmText: "关闭", hideCancel: true });
  }

  async function editSkill(name) {
    let cur = null;
    if (name) {
      try { cur = await api.get(`/api/skills/item/${encodeURIComponent(name)}`); } catch (e) { toast(e.message, { title: "读取失败", tone: "danger" }); return; }
    }
    const body = h("div", { class: "mem-form" });
    body.innerHTML = `${name ? "" : `<label class="field"><span class="field-label">名字</span><input class="input mono" id="sk-name" placeholder="release-notes" autocomplete="off" spellcheck="false">
        <span class="field-help">小写字母、数字、短横线；frontmatter 里的 name 要和它一致</span></label>`}
      <label class="field"><span class="field-label">SKILL.md</span><textarea class="textarea mono" id="sk-text" rows="18" spellcheck="false"></textarea>
        <span class="field-help">不要放密钥：技能正文会随请求发给模型供应商。新增 allowed-tools 时会请你逐条确认。</span></label>`;
    const ta = $("#sk-text", body);
    ta.value = cur ? cur.text : TEMPLATE("my-skill");
    let shownName = "my-skill";
    if (!name) $("#sk-name", body).oninput = (e) => {
      const n = e.target.value.trim();
      if (!NAME_RE.test(n)) return;
      ta.value = ta.value.replace(/^name: .*$/m, `name: ${n}`).replace(new RegExp(`^# ${shownName}$`, "m"), `# ${n}`);
      shownName = n;
    };
    // 新增 allowed-tools：服务端返回放宽清单，在这个对话框里展开，勾选后带着摘要再保存（不叠第二个对话框）
    const riskBox = h("div", { hidden: true });
    body.append(riskBox);
    let digest = null;
    const res = await dialog({
      title: name ? `编辑 ${name}` : "新建技能", iconName: "command", wide: true, body, confirmText: "保存",
      onConfirm: async () => {
        const n = name || $("#sk-name", body).value.trim();
        if (!NAME_RE.test(n)) throw new Error("名字只能用小写字母、数字和短横线");
        const confirm = digest && $('[name="ack"]', riskBox)?.checked ? digest : null;
        try {
          return await api.put(`/api/skills/user/${encodeURIComponent(n)}`, { content: ta.value, base: cur ? cur.etag : "", confirm });
        } catch (e) {
          const d = e.data?.detail;
          if (e.status === 409 && d?.code === "confirm") {
            digest = d.digest;
            riskBox.hidden = false;
            riskBox.innerHTML = `${callout("warning", "模型调用这个技能之后，到你下一次输入之前，下面这些工具调用不再逐次请你审批（deny 规则和灾难性命令拦截照样生效）。")}
              <ul class="cfg-risky">${d.risky.map((t) => `<li>${icon("shieldAlert", "sm")}<span>${esc(t)}</span></li>`).join("")}</ul>
              <label class="check cfg-ack"><input type="checkbox" name="ack">我已逐条看过，确认这些预授权</label>`;
            throw new Error("这个技能会预授权工具：看过下面的清单并勾选确认，再点保存");
          }
          throw new Error(d?.message || e.message);
        }
      },
    });
    if (res && res !== true) {
      toast(res.warnings.length ? res.warnings.join("；") : "下一次运行起生效。", { title: name ? "已保存" : "已新建技能", tone: res.warnings.length ? "warning" : "success" });
      load();
    }
  }

  async function toggleSkill(s) {
    try {
      const cfg = await api.get("/api/config");
      const cur = cfg.user["skills.disabled"] || [];
      const next = s.disabled ? cur.filter((x) => x !== s.name) : [...new Set([...cur, s.name])];
      await api.put("/api/config", { values: { ...cfg.user, "skills.disabled": next }, base: cfg.base }, { timeout: 120000 });
      toast(s.disabled ? "下一次运行起可以用。" : "下一次运行起不再出现在清单里，也不能调用。", { title: `${s.disabled ? "已启用" : "已停用"} ${s.name}`, tone: "success" });
      load();
    } catch (e) { toast(e.data?.detail?.message || e.message, { title: "没有改成", tone: "danger" }); }
  }

  async function deleteSkill(s) {
    const ok = await confirmDialog({ title: `删除技能 ${s.name}？`, danger: true, confirmText: "删除",
      desc: "整个技能目录（含支持文件）挪进回收目录，不会直接删掉。已开的会话下一次运行起不再带着它。" });
    if (!ok) return;
    try {
      const r = await api.del(`/api/skills/user/${encodeURIComponent(s.name)}?base=${encodeURIComponent(s.etag)}`);
      toast(`挪到了 ${r.trash}`, { title: "已删除", tone: "success" });
      load();
    } catch (e) { toast(e.data?.detail?.message || e.message, { title: "删除失败", tone: "danger" }); if (e.status === 409) load(); }
  }

  // ================================================================== 插件
  function renderPlugins(box) {
    const notes = [];
    if (!plugins.enabled) notes.push(["warning", "用户配置里关闭了插件（skills.plugins = false）：已启用的插件现在也不加载。"]);
    for (const p of plugins.problems) notes.push(["warning", p]);
    box.innerHTML = `${banners(notes)}
      <section class="card"><div class="card-head">${icon("plug")}<h2>插件</h2><span class="badge warning square" title="清单的兼容范围、命令和配置项后续版本里可能调整">实验性</span><span class="aside">沙箱 ${esc(plugins.sandbox.level)} · 插件默认禁网</span>
        <button class="btn sm" type="button" id="pl-prune" ${writable() ? "" : "disabled"}>${icon("archive", "sm")}清理旧版本</button></div>
        <div class="card-body">
          <div class="filters mem-toolbar"><input class="input mono grow" id="pl-src" placeholder="本机目录的绝对路径，或 名字@市场" aria-label="插件来源" ${loosenOk() ? "" : "disabled"}>
            <button class="btn primary" type="button" id="pl-install" ${loosenOk() ? "" : "disabled"}>${icon("download", "sm")}安装</button></div>
          ${plugins.items.length ? `<ul class="plain-list mem-list">${plugins.items.map(pluginRow).join("")}</ul>` : '<div class="empty-state compact"><p>还没有安装插件。安装之后要看过确认页才会启用。</p></div>'}
        </div></section>`;
    $("#pl-install", box).onclick = install;
    $("#pl-src", box).onkeydown = (e) => { if (e.key === "Enter") install(); };
    $("#pl-prune", box).onclick = async () => {
      try { const r = await api.post("/api/plugins/prune"); toast(r.removed.length ? r.removed.join("、") : "没有可以清理的版本目录。", { title: `清理了 ${r.removed.length} 个`, tone: "success" }); }
      catch (e) { toast(e.message, { tone: "danger" }); }
    };
    for (const li of $$(".mem-row", box)) {
      const id = li.dataset.id;
      $('[data-act="review"]', li).onclick = () => review(id);
      $('[data-act="disable"]', li)?.addEventListener("click", () => act(id, "disable", "已停用（立即生效）"));
      $('[data-act="update"]', li).onclick = () => update(id);
      $('[data-act="remove"]', li).onclick = () => uninstall(id);
    }
  }

  function pluginRow(p) {
    const state = p.enabled ? '<span class="badge success square">已启用</span>' : '<span class="badge square">未启用</span>';
    const pending = p.pending ? `<span class="badge warning square">有待确认的更新 ${esc(p.pending.version || "")}</span>` : "";
    const src = p.source?.type === "marketplace" ? `市场 ${p.source.marketplace || ""}` : p.source?.path || p.source?.type || "";
    return `<li class="mem-row" data-id="${esc(p.id)}"><div class="mem-main"><div class="row1"><span class="mem-name mono">${esc(p.id)}</span>
        <span class="muted">${esc(p.version || "")}</span>${state}${pending}</div><div class="mem-desc">${esc(src)}</div></div>
      <div class="mem-acts"><button class="btn sm ${!p.enabled || p.pending ? "primary" : ""}" type="button" data-act="review">${icon("shieldCheck", "sm")}${!p.enabled || p.pending ? "确认并启用" : "确认页"}</button>
        ${p.enabled ? `<button class="btn ghost sm" type="button" data-act="disable" ${unhook(p)}>停用</button>` : ""}
        <button class="btn ghost sm" type="button" data-act="update" ${loosenOk() ? "" : "disabled"}>更新</button>
        <button class="btn ghost icon sm" type="button" data-act="remove" ${unhook(p)} aria-label="卸载 ${esc(p.id)}">${icon("archive", "sm")}</button></div></li>`;
  }

  async function install() {
    const src = $("#pl-src", inner).value.trim();
    if (!src) return;
    try {
      const r = await api.post("/api/plugins/install", { source: src }, { timeout: 300000 });
      toast("看过确认页才会启用。", { title: `已安装 ${r.id}`, tone: "success" });
      await load();
      review(r.id);
    } catch (e) { toast(e.message, { title: "安装失败", tone: "danger" }); }
  }

  async function act(id, verb, done) {
    try { await api.post(`/api/plugins/${encodeURIComponent(id)}/${verb}`); toast(done, { title: id, tone: "success" }); load(); }
    catch (e) { toast(e.message, { title: id, tone: "danger" }); }
  }

  async function update(id) {
    try {
      const r = await api.post(`/api/plugins/${encodeURIComponent(id)}/update`, {}, { timeout: 300000 });
      const msg = { latest: "已是最新。", replaced: "已更新（还没启用过，启用时照常确认）。", pending: "有新版本：确认前仍用旧版本。" }[r.status];
      toast(msg, { title: id, tone: "success" });
      await load();
      if (r.status === "pending") review(id);
    } catch (e) { toast(e.message, { title: "更新失败", tone: "danger" }); }
  }

  async function uninstall(id) {
    const body = h("label", { class: "check", html: '<input type="checkbox" name="keep">保留它的数据目录（hook 与 MCP 写过的文件）' });
    const ok = await dialog({ title: `卸载 ${id}？`, danger: true, confirmText: "卸载", iconName: "archive", body,
      desc: "从安装记录里移除，没有其他地方在用的版本目录一并清掉。", onConfirm: () => true });
    if (!ok) return;
    try {
      await api.del(`/api/plugins/${encodeURIComponent(id)}?keep_data=${$('[name="keep"]', body).checked}`);
      toast("已卸载。", { title: id, tone: "success" });
      load();
    } catch (e) { toast(e.message, { title: "卸载失败", tone: "danger" }); }
  }

  async function review(id) {
    let rv;
    try { rv = await api.get(`/api/plugins/${encodeURIComponent(id)}/review`); } catch (e) { toast(e.message, { title: "读取失败", tone: "danger" }); return; }
    const body = h("div", { class: "mem-form skl-review" });
    const list = (items, fn) => `<ul class="plain-list">${items.map(fn).join("")}</ul>`;
    body.innerHTML = `<dl class="kv wide"><dt>版本</dt><dd>${esc(rv.version)} · ${rv.files} 个文件，${Math.ceil(rv.bytes / 1024)}KB</dd>
        ${rv.description ? `<dt>说明</dt><dd>${esc(rv.description)}</dd>` : ""}<dt>摘要</dt><dd>${code(rv.digest)}</dd></dl>
      ${rv.intact ? "" : callout("danger", "版本目录和安装时的摘要对不上：不要启用，卸载后重新安装。")}
      ${rv.pending ? callout("warning", `这是待确认的更新：新增 ${rv.diff?.added.length || 0}、删除 ${rv.diff?.removed.length || 0}、修改 ${rv.diff?.changed.length || 0} 个文件。确认前一直用旧版本。`) : ""}
      <div id="rv-diff"></div>
      <h3 class="field-label">技能与命令（${rv.skills.length}）</h3>
      ${rv.skills.length ? list(rv.skills, (s) => `<li><span class="mono">${esc(s.name)}</span> <span class="muted">${esc(s.description || "")}</span>
        ${s.allowed_tools.length ? `<div>${icon("shieldAlert", "sm")} 预授权：${s.allowed_tools.map(code).join(" ")}</div>` : ""}
        ${[s.error ? `读不懂：${s.error}` : "", ...s.warnings].filter(Boolean).map((w) => `<div class="muted">! ${esc(w)}</div>`).join("")}</li>`) : '<p class="muted">没有</p>'}
      <h3 class="field-label">hooks（${rv.hooks.length}）</h3><div id="rv-hooks">${rv.hooks.length ? "" : '<p class="muted">没有</p>'}</div>
      <h3 class="field-label">MCP 服务器（${rv.mcp.length}）</h3><div id="rv-mcp">${rv.mcp.length ? "" : '<p class="muted">没有</p>'}</div>
      ${rv.unsupported.length ? callout("info", `不支持、不会加载的组件：${rv.unsupported.join("、")}`) : ""}
      ${rv.warnings.map((w) => callout("warning", w)).join("")}
      ${rv.notes.length ? `<ul class="cfg-risky">${rv.notes.map((n) => `<li>${icon("shieldAlert", "sm")}<span>${esc(n)}</span></li>`).join("")}</ul>` : ""}`;
    for (const t of rv.diff?.text_diffs || []) $("#rv-diff", body).append(pre(t.diff));
    for (const hk of rv.hooks) {
      $("#rv-hooks", body).append(h("div", { class: "muted", html: `${code(hk.event)} matcher=${code(hk.matcher)} ${hk.runs ? "会运行" : `不运行：${esc(hk.why)}`}` }), pre(hk.command));
    }
    for (const m of rv.mcp) {
      const head = h("div", { class: "muted", html: `${code(m.name)} ${m.runs ? "" : `不运行：${esc(m.why)}`}${m.env?.length ? ` · 环境变量 ${m.env.map(code).join(" ")}` : ""}${m.expands?.length ? ` · ${icon("alert", "sm")}展开的变量 ${m.expands.map(code).join(" ")}` : ""}` });
      $("#rv-mcp", body).append(head);
      if (m.runs) $("#rv-mcp", body).append(pre([m.command, ...(m.args || [])].join(" ")));
    }
    const can = loosenOk() && rv.intact && (!rv.enabled || rv.pending);
    if (can) body.append(h("label", { class: "check cfg-ack", html: '<input type="checkbox" name="ack">我已逐条看过，确认启用（确认即信任它在沙箱里运行上面的 hook 与 MCP 服务器）' }));
    const res = await dialog({
      title: `${rv.enabled && !rv.pending ? "确认页" : "确认并启用"} ${id}`, iconName: "plug", wide: true, body, tone: rv.intact ? "" : "danger",
      confirmText: can ? "确认并启用" : "关闭", hideCancel: !can,
      onConfirm: can ? async (b) => {
        if (!$('[name="ack"]', b).checked) throw new Error("请先勾选确认");
        return api.post(`/api/plugins/${encodeURIComponent(id)}/enable`, { digest: rv.digest });
      } : null,
    });
    if (can && res && res !== true) { toast("正在运行的项目会在空闲时重建，hook 与 MCP 随之生效。", { title: `已启用 ${id}`, tone: "success" }); load(); }
  }

  // ================================================================== 市场
  function renderMarkets(box) {
    box.innerHTML = `${banners()}
      <section class="card"><div class="card-head">${icon("box")}<h2>插件市场</h2><span class="badge warning square" title="清单的兼容范围、命令和配置项后续版本里可能调整">实验性</span><span class="aside">兼容 Claude Code 的 .claude-plugin/marketplace.json</span></div>
        <div class="card-body">
          <div class="filters mem-toolbar"><input class="input mono grow" id="mk-src" placeholder="owner/repo、https 的 git 地址或本机目录" aria-label="市场来源" ${loosenOk() ? "" : "disabled"}>
            <input class="input mono" id="mk-alias" placeholder="别名（可选）" aria-label="市场别名" style="width:140px" ${loosenOk() ? "" : "disabled"}>
            <button class="btn primary" type="button" id="mk-add" ${loosenOk() ? "" : "disabled"}>${icon("plus", "sm")}添加</button></div>
          ${markets.items.length ? `<ul class="plain-list mem-list">${markets.items.map((m) => `<li class="mem-row" data-alias="${esc(m.alias)}"><div class="mem-main">
              <div class="row1"><span class="mem-name mono">${esc(m.alias)}</span><span class="muted">${esc(m.source.path || m.source.url || "")}${m.commit ? ` · ${esc(m.commit.slice(0, 12))}` : ""}</span></div>
              <div class="mk-entries"></div></div>
            <div class="mem-acts"><button class="btn sm" type="button" data-act="browse">${icon("eye", "sm")}浏览</button>
              <button class="btn ghost sm" type="button" data-act="refresh" ${loosenOk() ? "" : "disabled"}>刷新</button>
              <button class="btn ghost icon sm" type="button" data-act="remove" ${writable() ? "" : "disabled"} aria-label="移除 ${esc(m.alias)}">${icon("archive", "sm")}</button></div></li>`).join("")}</ul>`
            : '<div class="empty-state compact"><p>还没有添加市场。第三方市场里条目指向的仓库只能在公网上，拉取时不跟随重定向、不拉子模块、不允许软链接。</p></div>'}
        </div></section>`;
    $("#mk-add", box).onclick = async () => {
      const source = $("#mk-src", box).value.trim(), alias = $("#mk-alias", box).value.trim();
      if (!source) return;
      try { const m = await api.post("/api/marketplaces", { source, alias: alias || null }, { timeout: 300000 }); toast("可以浏览并安装里面的插件了。", { title: `已添加 ${m.alias}`, tone: "success" }); load(); }
      catch (e) { toast(e.message, { title: "添加失败", tone: "danger" }); }
    };
    for (const li of $$(".mem-row", box)) {
      const alias = li.dataset.alias;
      $('[data-act="browse"]', li).onclick = () => browse(alias, $(".mk-entries", li));
      $('[data-act="refresh"]', li).onclick = async () => {
        try { const r = await api.post(`/api/marketplaces/${encodeURIComponent(alias)}/refresh`, {}, { timeout: 300000 }); toast(r.status === "in_place" ? "本机目录就地引用，不用刷新。" : `已更新到 ${r.commit.slice(0, 12)}`, { title: alias, tone: "success" }); load(); }
        catch (e) { toast(e.message, { title: "刷新失败", tone: "danger" }); }
      };
      $('[data-act="remove"]', li).onclick = async () => {
        if (!(await confirmDialog({ title: `移除市场 ${alias}？`, danger: true, confirmText: "移除", desc: "从它装的插件要先卸载。" }))) return;
        try { await api.del(`/api/marketplaces/${encodeURIComponent(alias)}`); toast("已移除。", { title: alias, tone: "success" }); load(); }
        catch (e) { toast(e.message, { title: "移除失败", tone: "danger" }); }
      };
    }
  }

  async function browse(alias, box) {
    let items;
    try { items = (await api.get(`/api/marketplaces/${encodeURIComponent(alias)}/plugins`)).items; } catch (e) { box.textContent = e.message; return; }
    box.innerHTML = items.length ? `<ul class="plain-list">${items.map((e) => `<li class="row-between" data-id="${esc(e.id)}"><span><span class="mono">${esc(e.name)}</span>
        <span class="muted">${esc(e.version || "")} ${esc(e.description)}</span></span>
        ${e.installed ? `<span class="badge ${e.enabled ? "success" : ""} square">${e.enabled ? "已启用" : "已安装"}</span>`
          : `<button class="btn sm" type="button" ${loosenOk() ? "" : "disabled"}>${icon("download", "sm")}安装</button>`}</li>`).join("")}</ul>` : '<p class="muted">这个市场里没有插件。</p>';
    for (const li of $$("[data-id]", box)) {
      const b = $("button", li);
      if (b) b.onclick = async () => {
        b.disabled = true;
        try { const r = await api.post("/api/plugins/install", { source: li.dataset.id }, { timeout: 300000 }); toast("看过确认页才会启用。", { title: `已安装 ${r.id}`, tone: "success" }); await load(); tab = "plugins"; shell(); render(); review(r.id); }
        catch (e) { b.disabled = false; toast(e.message, { title: "安装失败", tone: "danger" }); }
      };
    }
  }

  refresh.onclick = () => load(true);
  shell();
  $("#skl-body", inner).innerHTML = `<div class="empty-state"><span class="spinner" style="width:20px;height:20px"></span><p>正在读取技能…</p></div>`;
  load();
  return { dispose() { alive = false; } };
}
