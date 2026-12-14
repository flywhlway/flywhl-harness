// 「配置」：编辑用户配置（~/.flywhl/config.toml），保存后热更新到每个已打开的项目。
// 只写用户这一层：项目的 flywhl.toml、环境变量、命令行参数优先级更高，被它们覆盖的项会标出来。
// 放宽限制的改动由服务端判定，页面回传服务端算出的摘要才保存，和项目配置的 --trust 是同一个思路。
// 密钥只写不读：输入框里的值只在这次请求里用，不进 localStorage / sessionStorage，接口也不会把它返回来。
import { api } from "../lib/api.js";
import { $, $$, debounce, esc, h } from "../lib/dom.js";
import { icon } from "../lib/icons.js";
import { modeOf } from "../lib/meta.js";
import { confirmDialog, dialog, toast } from "../lib/ui.js";
import { MASK, SOURCE, diffKeys, display, matches, parseText, rebase, same, sourceOf, toText } from "../lib/configform.js";
import { onEvents } from "../ide/events.js";
import { pageShell } from "./pages.js";
import { manageProjects } from "./projects.js";

const GROUP_ICON = { profile: "sliders", model: "cpu", prompt: "compose", runtime: "zap", context: "layers", budget: "gauge", loop_guard: "retry",
  permissions: "shield", sandbox: "box", web: "globe", extensions: "hook" };
const ENUM_LABEL = {
  "permissions.on_ask": { wait: "等待人工审批", deny: "自动拒绝", allow: "自动放行（等同 --yes）" },
  "permissions.sandbox": { auto: "自动（有就用）", off: "关闭", macos: "macOS Seatbelt", linux: "Linux bubblewrap" },
  "permissions.sandbox_network": { auto: "自动", allow: "不限", deny: "禁止联网", allowlist: "出站白名单" },
  "web.default": { off: "关闭", search: "仅搜索", fetch: "搜索并读取" },
  "web.fetch_scope": { cited: "只读出现过的网址", ask: "其他网址要确认", public: "任意公网网址" },
  "web.fetch_backend": { deepseek: "DeepSeek", direct: "直接访问" },
  durability: { full: "每次写入都落盘", normal: "交给操作系统缓冲" },
  thinking: { enabled: "开", disabled: "关" },
};
const KEY_STATE = { env: ["info", "环境变量"], saved: ["success", "已保存"], none: ["outline", "不需要"] };
const STATE_TEXT = { applied: "已应用", pending: "等运行结束", applying: "正在应用", failed: "重建失败" };
const SECRET_HELP = "Agent 的工具和命令读不到这个文件；值不会再显示出来，也不会存进浏览器。";

export function mountConfig(root, app) {
  const { inner, actions } = pageShell(root, { title: "配置", iconName: "sliders" });
  const S = {
    cfg: null, prov: null, fields: new Map(), draft: {}, local: {}, server: {}, warn: {}, preview: null,
    filter: "", onlyCustom: false, stale: false, saving: false, alive: true, pseq: 0, allKeys: false,
  };
  const readonly = () => S.cfg?.policy === "readonly";
  const project = () => app.pid || app.defaultPid;
  const dirtyKeys = () => [...new Set([...diffKeys(S.cfg.user, S.draft), ...Object.keys(S.local)])];
  const isDirty = () => !!S.cfg && dirtyKeys().length > 0;

  // ------------------------------------------------------------------ 读取
  async function fetchAll() {
    const q = project() ? `?project=${encodeURIComponent(project())}` : "";
    const [cfg, prov] = await Promise.all([api.get(`/api/config${q}`), api.get("/api/config/providers")]);
    return { cfg, prov };
  }

  async function load({ manual = false } = {}) {
    let data;
    try { data = await fetchAll(); }
    catch (e) {
      inner.innerHTML = "";
      inner.append(h("div", { class: "empty-state", html: `<span class="ic">${icon("alert", "lg")}</span><h3>无法读取配置</h3><p>${esc(e.message)}</p>` }));
      return;
    }
    if (!S.alive) return;
    S.cfg = data.cfg; S.prov = data.prov;
    S.fields = new Map(S.cfg.schema.map((f) => [f.key, f]));
    S.draft = { ...S.cfg.user }; S.local = {}; S.server = {}; S.warn = {}; S.preview = null; S.stale = false;
    render();
    if (manual) toast("已重新读取配置。", { tone: "success" });
  }

  /** 事件推送（热更新状态、别处改了文件、密钥变了）：没有未保存的改动就整页刷新，有就只更新状态与提示 */
  const refreshSoon = debounce(async () => {
    if (!S.alive || S.saving || !S.cfg) return;
    let data;
    try { data = await fetchAll(); } catch { return; }
    if (!S.alive) return;
    if (!isDirty()) {
      const top = inner.parentElement?.scrollTop;
      S.cfg = data.cfg; S.prov = data.prov; S.draft = { ...S.cfg.user };
      render();
      if (top != null) inner.parentElement.scrollTop = top;
      return;
    }
    if (data.cfg.base !== S.cfg.base) S.stale = data.cfg;
    S.cfg = { ...S.cfg, status: data.cfg.status, project: { ...S.cfg.project, ...pickStatus(data.cfg.project) } };
    S.prov = data.prov;
    paintBanners(); paintKeys();
  }, 300);
  const pickStatus = (p) => ({ load_error: p.load_error, trust_pending: p.trust_pending, unapplied: p.unapplied });

  // ------------------------------------------------------------------ 整页
  function render() {
    const c = S.cfg, p = c.project;
    inner.innerHTML = `
      <div class="page-intro"><p>修改保存到用户配置 <code>${esc(c.path)}</code>，对所有项目生效。项目的 <code>flywhl.toml</code>、环境变量和命令行参数优先级更高，被它们覆盖的项会标出来。
        保存后已打开的项目立即按新配置重建；正在运行的任务不受影响，结束后再切换。保存会按标准格式重写这个文件，原有注释不保留，改之前的版本留在同目录的 <code>config.toml.bak</code>。</p></div>
      <div id="cfg-banners" class="cfg-banners"></div>
      <div class="cfg-tools">
        <label class="cfg-search">${icon("search", "sm")}<input class="input" type="search" id="cfg-filter" placeholder="筛选：名称、键名或说明" aria-label="筛选配置项" autocomplete="off" value="${esc(S.filter)}"></label>
        <label class="check"><input type="checkbox" id="cfg-only" ${S.onlyCustom ? "checked" : ""}>只看自定义过的</label>
        <span class="muted cfg-project" title="${esc(p.root)}">来源与生效值按项目「${esc(p.name)}」显示</span>
      </div>
      <nav class="cfg-toc" aria-label="配置分组"></nav>
      <div id="cfg-groups" class="cfg-groups"></div>
      <p class="cfg-empty muted" hidden>没有匹配的配置项。</p>
      <div class="cfg-bar" role="region" aria-label="未保存的配置改动" hidden></div>`;
    paintBanners();
    const groups = $("#cfg-groups", inner);
    for (const g of c.groups) groups.append(groupCard(g));
    paintToc();
    applyFilter();
    paintBar();
    $("#cfg-filter", inner).addEventListener("input", debounce((e) => { S.filter = e.target.value; applyFilter(); }, 120));
    $("#cfg-only", inner).onchange = (e) => { S.onlyCustom = e.target.checked; applyFilter(); };
  }

  function groupCard(g) {
    const fields = S.cfg.schema.filter((f) => f.group === g.id);
    const card = h("section", { class: "card cfg-group", id: `cfg-g-${g.id}`, "aria-labelledby": `cfg-gt-${g.id}`, dataset: { group: g.id } });
    card.innerHTML = `<div class="card-head">${icon(GROUP_ICON[g.id] || "sliders")}<h2 id="cfg-gt-${esc(g.id)}">${esc(g.label)}</h2><span class="aside" data-count></span></div>`;
    if (g.id === "model") card.append(modelPanel());
    const rows = h("div", { class: "cfg-rows" });
    fields.forEach((f) => rows.append(row(f)));
    card.append(rows);
    return card;
  }

  // ------------------------------------------------------------------ 一行配置
  const fid = (key) => "cf-" + key.replace(/[^\w-]/g, "_");
  const enumLabel = (f, v) => {
    if (v == null) return display(f, v);
    if (f.key === "permissions.mode") return modeOf(v).label;
    if (f.key === "provider") return providerLabel(v);
    return ENUM_LABEL[f.key]?.[v] || String(v);
  };
  const providerLabel = (name) => {
    if (name === "auto") return "自动选择";
    const p = S.prov?.profiles.find((x) => x.name === name);
    return p ? `${p.label}（${name}）` : name;
  };

  function row(f) {
    const r = h("div", { class: "cfg-row", dataset: { key: f.key } });
    const scope = f.scope === "session" ? `<span class="badge outline square" data-tip="已有的会话保持原来的设置">只影响新会话</span>` : "";
    r.innerHTML = `<div class="cfg-meta"><label class="cfg-label" for="${fid(f.key)}">${esc(f.label)}</label><code class="cfg-key">${esc(f.key)}</code>${scope}
        ${f.help ? `<div class="cfg-help">${esc(f.help)}</div>` : ""}</div>
      <div class="cfg-ctl"></div>
      <div class="cfg-eff"></div>`;
    $(".cfg-ctl", r).append(control(f), h("div", { class: "field-error", role: "alert", hidden: true }), h("div", { class: "cfg-notes" }));
    paintEff(r, f);
    paintRow(f.key, r);
    return r;
  }

  function control(f) {
    const id = fid(f.key), v = S.draft[f.key], dis = readonly() || f.readonly;
    let el;
    if (f.readonly) {
      el = h("input", { class: "input mono", id, value: toText(f, S.cfg.project.effective[f.key]), disabled: true, "aria-describedby": id + "-ro" });
      return h("div", {}, el, h("div", { class: "field-help", id: id + "-ro", text: "只能在启动时指定（-w / --data-dir），这里不能改" }));
    }
    if (f.kind === "bool" || f.kind === "enum") {
      el = h("select", { class: "select", id, disabled: dis });
      const def = f.kind === "bool" ? (f.default ? "开" : "关") : enumLabel(f, f.default);
      el.append(h("option", { value: "" }, `默认（${def}）`));
      const opts = f.kind === "bool" ? [["true", "开"], ["false", "关"]] : (f.choices || []).filter((x) => x != null).map((x) => [x, enumLabel(f, x)]);
      for (const [val, lab] of opts) el.append(h("option", { value: val }, lab));
      el.value = v === undefined ? "" : toText(f, v);
      el.addEventListener("change", () => onEdit(f, el));
      if (f.key === "provider") el.addEventListener("change", () => { paintModelHints(); paintKeys(); });
      return el;
    }
    if (f.kind === "secret") {
      el = h("input", { class: "input mono", id, type: "password", autocomplete: "new-password", spellcheck: "false", disabled: dis,
        placeholder: v === MASK ? "已设置（隐藏）。输入新值替换" : "不建议：会以明文写进配置文件" });
      el.addEventListener("input", () => onEdit(f, el));
      return el;
    }
    if (["text", "list", "json"].includes(f.kind)) {
      el = h("textarea", { class: `textarea${f.kind === "text" ? "" : " mono"}`, id, rows: f.kind === "json" ? 5 : f.kind === "text" ? 4 : 3,
        spellcheck: f.kind === "text" ? "true" : "false", disabled: dis,
        placeholder: f.kind === "list" ? `每行一项${f.choices?.length ? `，可选：${f.choices.join("、")}` : ""}${f.default?.length ? `。默认：${f.default.join("、")}` : ""}`
          : f.kind === "json" ? (Array.isArray(f.default) ? "JSON 数组，如 [ { … } ]" : "JSON 对象，如 { \"key\": \"value\" }") : "留空使用内置提示词" });
      el.value = toText(f, v);
    } else {
      el = h("input", { class: `input${f.kind === "str" ? " mono" : " tnum"}`, id, autocomplete: "off", spellcheck: "false", disabled: dis,
        inputmode: f.kind === "int" ? "numeric" : f.kind === "float" ? "decimal" : null,
        placeholder: f.default != null ? `默认：${display(f, f.default)}` : display(f, null) });
      if (f.key === "model") el.setAttribute("list", "cfg-models");
      else if (f.suggest?.length) el.setAttribute("list", id + "-dl");
      el.value = toText(f, v);
    }
    el.addEventListener("input", () => onEdit(f, el));
    if (f.suggest?.length && f.key !== "model") {
      const dl = h("datalist", { id: id + "-dl" });
      for (const s of f.suggest) dl.append(h("option", { value: s }));
      return h("div", {}, el, dl);
    }
    return el;
  }

  function onEdit(f, el) {
    const key = f.key;
    if (f.kind === "secret") {
      if (el.value) S.draft[key] = el.value;
      else if (S.cfg.user[key] === MASK) S.draft[key] = MASK;   // 清空输入框 = 不改原来的值；要删掉用“恢复默认”
      else delete S.draft[key];
      delete S.local[key];
    } else {
      const res = parseText(f, el.value);
      if (res.error) S.local[key] = res.error;
      else {
        delete S.local[key];
        if (res.unset) delete S.draft[key]; else S.draft[key] = res.value;
      }
    }
    delete S.server[key];
    delete S.warn[key];
    paintRow(key);
    paintBar();
    paintToc();
    schedulePreview();
  }

  function resetField(key) {
    const f = S.fields.get(key);
    delete S.draft[key]; delete S.local[key]; delete S.server[key]; delete S.warn[key];
    const el = $("#" + fid(key), inner);
    if (el) {
      el.value = "";
      if (f.kind === "secret") el.placeholder = "不建议：会以明文写进配置文件";
    }
    paintRow(key); paintBar(); paintToc(); schedulePreview();
    if (key === "provider") { paintModelHints(); paintKeys(); }
    el?.focus();
  }

  const rowEl = (key) => inner.querySelector(`.cfg-row[data-key="${CSS.escape(key)}"]`);

  /** 生效值一栏：现在实际用的值、它来自哪一层；被更高一层覆盖时说清楚 */
  function paintEff(r, f) {
    const p = S.cfg.project, src = sourceOf(p.sources, f.key);
    const eff = p.effective[f.key];
    const tip = src === "env" ? `环境变量 ${p.env?.[f.key] || ""}` : src === "project" ? (p.config_path || "项目配置") : SOURCE[src];
    const unapplied = (p.unapplied || []).includes(f.key);
    $(".cfg-eff", r).innerHTML = `<div class="cfg-eff-v"><span class="muted">生效</span><span class="v${f.kind === "str" || f.kind === "json" ? " mono" : ""}" title="${esc(typeof eff === "string" ? eff : JSON.stringify(eff ?? null))}">${esc(f.kind === "enum" ? enumLabel(f, eff) : display(f, eff))}</span></div>
      <div class="cfg-eff-s"><span class="badge ${src === "default" ? "outline" : src === "user" ? "brand" : "warning"} square" data-tip="${esc(tip)}">${esc(SOURCE[src] || src)}</span>
        ${unapplied ? `<span class="badge info square" data-tip="正在用的还是旧值：等运行结束，或重建失败">待应用</span>` : ""}
        <button class="btn ghost sm" type="button" data-reset="${esc(f.key)}" hidden>${icon("undo", "sm")}恢复默认</button></div>`;
    $("[data-reset]", r).onclick = () => resetField(f.key);
  }

  function paintRow(key, r = rowEl(key)) {
    if (!r) return;
    const f = S.fields.get(key);
    const user = S.cfg.user, inDraft = key in S.draft;
    const dirty = (key in user) !== inDraft || (inDraft && !same(user[key], S.draft[key])) || key in S.local;
    r.classList.toggle("dirty", dirty);
    r.classList.toggle("custom", inDraft);
    const err = S.local[key] || S.server[key] || "";
    const box = $(".field-error", r);
    box.hidden = !err;
    box.innerHTML = err ? `${icon("alert", "sm")}<span>${esc(err)}</span>` : "";
    $("#" + fid(key), r)?.classList.toggle("invalid", !!err);
    const reset = $("[data-reset]", r);
    if (reset) reset.hidden = readonly() || f.readonly || !(inDraft || key in S.local);
    const src = sourceOf(S.cfg.project.sources, key);
    const notes = [];
    if (inDraft && ["project", "env", "cli"].includes(src)) notes.push(`这个项目里它来自${SOURCE[src]}，这里的值不生效`);
    if (S.warn[key] && !notes.includes(S.warn[key])) notes.push(S.warn[key]);
    $(".cfg-notes", r).innerHTML = notes.map((t) => `<div class="warn-line">${icon("alert", "sm")}<span>${esc(t)}</span></div>`).join("");
  }

  // ------------------------------------------------------------------ 模型与供应商：密钥、候选模型、测试连接
  function modelPanel() {
    const box = h("div", { class: "cfg-model" });
    box.innerHTML = `<datalist id="cfg-models"></datalist>
      <div class="cfg-keys-head"><h3>${icon("key", "sm")}密钥</h3><span class="muted">按环境变量名保存在 <code>${esc(S.prov.secrets_path)}</code>；同名环境变量优先</span></div>
      <ul class="cfg-keys" id="cfg-keys"></ul>
      <div class="cfg-test-row">
        <button class="btn" type="button" id="cfg-test-btn">${icon("zap")}测试连接</button>
        <span class="muted">按当前页面上的设置（含未保存的改动）发出两三次很小的真实请求：流式文本、工具调用往返</span>
      </div>
      <div id="cfg-test" class="cfg-test" aria-live="polite" hidden></div>`;
    $(".cfg-test-row", box).hidden = readonly();
    $("#cfg-test-btn", box).onclick = () => testModel();
    queueMicrotask(() => { paintKeys(); paintModelHints(); });
    return box;
  }

  const currentProvider = () => S.draft.provider ?? S.cfg.project.effective.provider ?? "auto";

  /** 候选模型与输入框提示随供应商变：选了具体供应商只列它的模型，自动选择时列“供应商:模型” */
  function paintModelHints() {
    const dl = $("#cfg-models", inner);
    if (!dl) return;
    const prov = currentProvider(), prof = S.prov.profiles.find((p) => p.name === prov);
    const models = S.prov.models.filter((m) => prov === "auto" || m.provider === prov);
    dl.innerHTML = models.map((m) => `<option value="${esc(prov === "auto" ? `${m.provider}:${m.name}` : m.name)}">${esc(`${m.context_window ? Math.round(m.context_window / 1000) + "K 上下文" : ""}${m.input_price ? ` · ${m.input_price}/${m.output_price} ${m.currency}` : ""}`)}</option>`).join("")
      + (prof && !models.some((m) => m.name === prof.default_model) ? `<option value="${esc(prof.default_model)}">供应商默认</option>` : "");
    const ph = (key, text) => { const el = $("#" + fid(key), inner); if (el && !el.value) el.placeholder = text; };
    ph("model", prof ? `默认：${prof.default_model}` : "按供应商的默认模型");
    ph("base_url", prof?.base_url ? `默认：${prof.base_url}` : "供应商默认地址");
    ph("api_key_env", prof?.key_env?.length ? `默认：${prof.key_env.join(" 或 ")}` : "这个供应商不需要密钥");
  }

  function paintKeys() {
    const ul = $("#cfg-keys", inner);
    if (!ul) return;
    const P = S.prov, cur = currentProvider();
    const needing = P.profiles.filter((p) => p.needs_key);
    const known = new Set(needing.flatMap((p) => p.key_env));
    // 默认只列当前供应商和已经有密钥的，其余收起：十来行“未配置”淹没了要看的那一行
    const relevant = (p) => p.name === cur || p.key_env.some((n) => P.secrets[n]);
    const profs = S.allKeys ? needing : needing.filter(relevant);
    const folded = needing.length - profs.length;
    const extra = Object.keys(P.secrets).filter((n) => !known.has(n));
    const chip = (n) => {
      const st = P.secrets[n];
      const [tone, label] = KEY_STATE[st] || ["outline", "未配置"];
      return `<span class="cfg-key-name"><code class="mono">${esc(n)}</code><span class="badge ${tone} square">${label}</span></span>`;
    };
    const acts = (names) => readonly() ? "" : `<button class="btn sm" type="button" data-secret-set="${esc(names[0])}">${icon("key", "sm")}${names.some((n) => P.secrets[n]) ? "更换" : "设置"}</button>`
      + names.filter((n) => P.secrets[n] === "saved").map((n) => `<button class="btn ghost sm" type="button" data-secret-del="${esc(n)}" aria-label="清除 ${esc(n)}">清除</button>`).join("");
    ul.innerHTML = profs.map((p) => `<li class="${p.name === cur ? "current" : ""}"><span class="cfg-key-p">${esc(p.label)}${p.name === cur ? `<span class="badge brand square">当前</span>` : ""}</span>
        <span class="cfg-key-ns">${p.key_env.map(chip).join("")}</span><span class="cfg-key-a">${acts(p.key_env)}</span></li>`).join("")
      + extra.map((n) => `<li><span class="cfg-key-p">其他</span><span class="cfg-key-ns">${chip(n)}</span><span class="cfg-key-a">${acts([n])}</span></li>`).join("")
      + `<li class="add">${folded ? `<button class="btn ghost sm" type="button" data-keys-all>${icon("chevronDown", "sm")}其余 ${folded} 个供应商（未配置）</button>` : ""}
          ${readonly() ? "" : `<button class="btn ghost sm" type="button" data-secret-new>${icon("plus", "sm")}保存其他变量（自建网关、联网后端）</button>`}</li>`;
    $$("[data-secret-set]", ul).forEach((b) => (b.onclick = () => secretDialog(b.dataset.secretSet)));
    $$("[data-secret-del]", ul).forEach((b) => (b.onclick = () => deleteSecret(b.dataset.secretDel)));
    $("[data-secret-new]", ul)?.addEventListener("click", () => secretDialog(""));
    $("[data-keys-all]", ul)?.addEventListener("click", () => { S.allKeys = true; paintKeys(); });
  }

  async function secretDialog(name) {
    const st = name ? S.prov.secrets[name] : null;
    const body = h("div", { class: "field-stack" });
    body.innerHTML = `${name ? "" : `<label class="field"><span class="field-label">环境变量名</span><input class="input mono" name="secret-name" autocomplete="off" spellcheck="false" placeholder="例如 MY_GATEWAY_KEY"><span class="field-help">配置里用 api_key_env（或联网后端的 api_key_env）指向这个名字</span></label>`}
      <label class="field"><span class="field-label">${name ? esc(name) : "密钥"}</span><input class="input mono" type="password" name="secret-value" autocomplete="new-password" spellcheck="false" placeholder="粘贴密钥"></label>
      <p class="field-help">保存在 <code>${esc(S.prov.secrets_path)}</code>，仅本人可读。${SECRET_HELP}${st === "env" ? "环境变量里已经有同名变量：它优先，这里保存的暂时不会被用到。" : ""}</p>`;
    let saved = null;
    const ok = await dialog({
      title: name ? `${st ? "更换" : "设置"}密钥` : "保存密钥", iconName: "key", body, confirmText: "保存",
      onConfirm: async (box) => {
        const n = name || $('[name="secret-name"]', box).value.trim();
        const input = $('[name="secret-value"]', box);
        if (!/^[A-Z_][A-Z0-9_]{0,127}$/.test(n)) throw new Error("变量名只能用大写字母、数字和下划线，不能以数字开头");
        if (!input.value.trim()) throw new Error("请填写密钥");
        try { saved = await api.put(`/api/config/secrets/${encodeURIComponent(n)}`, { value: input.value }, { timeout: 120000 }); }
        finally { input.value = ""; }   // 不论成败都清掉，不在页面上多留一刻
      },
    });
    if (!ok || !saved) return;
    toast(`${applyText(saved.apply)}`, { title: `已保存 ${saved.name}`, tone: "success" });
    afterChange();
  }

  async function deleteSecret(name) {
    const ok = await confirmDialog({ title: `清除 ${name}？`, danger: true, confirmText: "清除",
      desc: "从密钥文件里删掉它。用到它的供应商会变成缺密钥，已打开的项目按新状态重建。环境变量里的同名变量不受影响。" });
    if (!ok) return;
    try {
      const r = await api.del(`/api/config/secrets/${encodeURIComponent(name)}`, { timeout: 120000 });
      toast(r.removed ? applyText(r.apply) : "密钥文件里本来就没有它。", { title: r.removed ? `已清除 ${name}` : "没有可清除的", tone: "success" });
      afterChange();
    } catch (e) { toast(e.message, { tone: "danger", title: "清除失败" }); }
  }

  /** 保存（配置或密钥）之后：重新读取；侧边栏的供应商与模型、工具列表跟着更新 */
  async function afterChange() {
    if (isDirty()) refreshSoon(); else await load();
    app.refreshInfo?.();
  }

  async function testModel(confirm = null) {
    if (Object.keys(S.local).length) { focusFirstError(); toast("有输入不合法，改好后再测试。", { tone: "warning" }); return; }
    const box = $("#cfg-test", inner), btn = $("#cfg-test-btn", inner);
    box.hidden = false;
    box.innerHTML = `<div class="cfg-test-run"><span class="spinner"></span>正在测试，最多需要一两分钟…</div>`;
    btn.disabled = true;
    try {
      const values = diffKeys(S.cfg.user, S.draft).length ? S.draft : undefined;
      const r = await api.post("/api/config/test-model", { values, confirm, project: S.cfg.project.id }, { timeout: 300000 });
      box.innerHTML = testResult(r);
    } catch (e) {
      const d = detail(e);
      if (e.status === 409 && d.code === "confirm") {
        box.hidden = true;
        if (await confirmRisky(d.risky, "测试")) return testModel(d.digest);
        return;
      }
      if (e.status === 403 && d.code === "blocked") { box.hidden = true; blockedDialog(d); return; }
      if (e.status === 422 && d.code === "invalid") showServerErrors(d.errors);
      box.innerHTML = `<div class="callout danger">${icon("xCircle")}<div class="callout-text">${esc(d.message || e.message)}</div></div>`;
    } finally { btn.disabled = false; }
  }

  function testResult(r) {
    const steps = r.steps.map((s) => `<li class="${s.ok ? "ok" : "bad"}">${icon(s.ok ? "checkCircle" : "xCircle", "sm")}<span class="n">${esc(s.name)}</span>
      <span class="d">${esc(s.detail || "")}</span><span class="t tnum">${esc(s.seconds)} 秒</span></li>`).join("");
    const u = r.usage || {};
    return `<div class="cfg-test-head"><span class="badge ${r.ok ? "success" : "danger"}">${icon(r.ok ? "checkCircle" : "xCircle", "sm")}${r.ok ? "连接正常" : "连接失败"}</span>
        <code class="mono">${esc(r.spec)}</code>${r.served_model && !r.spec.endsWith(r.served_model) ? `<span class="muted">服务端回报的模型：${esc(r.served_model)}</span>` : ""}</div>
      ${steps ? `<ul class="cfg-test-steps">${steps}</ul>` : ""}
      ${r.error ? `<div class="callout danger">${icon("alert")}<div class="callout-text">${esc(r.error)}</div></div>` : ""}
      <div class="muted tnum">用量：输入 ${esc(u.input ?? 0)} · 输出 ${esc(u.output ?? 0)} tokens${u.cost_usd ? ` · 约 $${esc(u.cost_usd.toFixed(4))}` : ""}</div>`;
  }

  // ------------------------------------------------------------------ 提示条
  function paintBanners() {
    const box = $("#cfg-banners", inner);
    if (!box) return;
    const c = S.cfg, p = c.project, mine = c.status?.[p.id];
    const out = [];
    const callout = (tone, ic, html, btn = "") => `<div class="callout ${tone}">${icon(ic)}<div class="callout-text">${html}</div>${btn}</div>`;
    if (c.policy_reason) out.push(callout(c.policy === "readonly" ? "info" : "warning", "lock", esc(c.policy_reason)));
    if (S.stale) out.push(callout("warning", "alert", "配置文件在别处被修改了（另一个标签页、编辑器或命令行）。可以在新版本上重做你的改动，检查后再保存。",
      `<button class="btn sm" type="button" data-act="rebase">在新版本上重做</button>`));
    if (c.file_error) out.push(callout("danger", "xCircle", `用户配置文件读不出来：${esc(c.file_error)}。下面按默认值显示；保存会整体改写它，原文件留在同目录的 .bak 里。`));
    if (p.load_error) out.push(callout("danger", "xCircle", `项目「${esc(p.name)}」按磁盘上的配置加载失败：${esc(p.load_error)}`));
    if (p.trust_pending) out.push(callout("warning", "shieldAlert", "这个项目的 flywhl.toml 里有需要信任才生效的设置（放宽权限、hook、MCP 等），信任之前按没有它们处理。",
      `<button class="btn sm" type="button" data-act="trust">管理项目…</button>`));
    if (!c.hot && p.default) out.push(callout("warning", "alert", "这个服务启动时没有提供重建默认项目的方式：默认项目的改动要重启 <code>flywhl serve</code> 才生效，其他项目照常热更新。"));
    if (mine?.state === "pending") out.push(callout("info", "clock", "有任务正在运行：配置等它结束后自动切换，正在跑的任务继续用旧配置。"));
    if (mine?.state === "applying") out.push(callout("info", "refresh", "正在按新配置重建…"));
    if (mine?.state === "failed") out.push(callout("danger", "xCircle", `按新配置重建失败，仍在用旧配置：${esc(mine.error)}`,
      readonly() ? "" : `<button class="btn sm" type="button" data-act="apply">重试</button>`));
    const others = Object.entries(c.status || {}).filter(([pid, s]) => pid !== p.id && s.state === "failed");
    if (others.length) out.push(callout("warning", "alert", `另有 ${others.length} 个已打开的项目按新配置重建失败，仍在用旧配置：${others.map(([pid, s]) => esc(`${projectName(pid)}：${s.error}`)).join("；")}`));
    box.innerHTML = out.join("");
    box.hidden = !out.length;
    $('[data-act="rebase"]', box)?.addEventListener("click", rebaseDraft);
    $('[data-act="trust"]', box)?.addEventListener("click", () => manageProjects(app));
    $('[data-act="apply"]', box)?.addEventListener("click", () => applyNow());
  }
  const projectName = (pid) => app.projects.find((x) => x.id === pid)?.name || pid;

  async function applyNow() {
    try {
      const r = await api.post(`/api/config/apply?project=${encodeURIComponent(S.cfg.project.id)}`, {}, { timeout: 120000 });
      const st = r.status?.[S.cfg.project.id]?.state;
      toast(st === "failed" ? r.status[S.cfg.project.id].error : st === "pending" ? "有任务正在运行，结束后切换。" : "已按磁盘上的配置重建。",
        { title: st === "failed" ? "重建失败" : "已重新应用", tone: st === "failed" ? "danger" : "success" });
      afterChange();
    } catch (e) { toast(e.message, { tone: "danger", title: "无法重新应用" }); }
  }

  // ------------------------------------------------------------------ 目录、筛选、计数
  function paintToc() {
    const nav = $(".cfg-toc", inner);
    if (!nav) return;
    const n = (g) => S.cfg.schema.filter((f) => f.group === g && f.key in S.draft).length;
    const d = (g) => S.cfg.schema.filter((f) => f.group === g && dirtyKeys().includes(f.key)).length;
    nav.innerHTML = S.cfg.groups.map((g) => `<button type="button" class="cfg-toc-i${d(g.id) ? " dirty" : ""}" data-group="${esc(g.id)}">${esc(g.label)}${n(g.id) ? `<span class="n" aria-label="${n(g.id)} 项自定义">${n(g.id)}</span>` : ""}</button>`).join("");
    $$("[data-group]", nav).forEach((b) => (b.onclick = () => {
      const card = $(`#cfg-g-${b.dataset.group}`, inner);
      if (card.hidden) { S.filter = ""; S.onlyCustom = false; $("#cfg-filter", inner).value = ""; $("#cfg-only", inner).checked = false; applyFilter(); }
      card.scrollIntoView({ block: "start", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
      card.querySelector("select, input, textarea")?.focus({ preventScroll: true });
    }));
    for (const card of $$(".cfg-group", inner)) {
      const k = n(card.dataset.group);
      $("[data-count]", card).textContent = k ? `${k} 项自定义` : "";
    }
  }

  function applyFilter() {
    let any = false;
    for (const card of $$(".cfg-group", inner)) {
      let shown = 0;
      for (const r of $$(".cfg-row", card)) {
        const f = S.fields.get(r.dataset.key);
        const vis = matches(f, S.filter) && (!S.onlyCustom || f.key in S.draft || f.key in S.cfg.user);
        r.hidden = !vis;
        shown += vis;
      }
      const filtering = S.filter.trim() || S.onlyCustom;
      card.hidden = !!filtering && !shown;
      $(".cfg-model", card)?.toggleAttribute("hidden", !!filtering);
      any ||= !card.hidden;
    }
    $(".cfg-empty", inner).hidden = any;
  }

  // ------------------------------------------------------------------ 试算、保存
  const schedulePreview = debounce(async () => {
    const seq = ++S.pseq;
    if (!diffKeys(S.cfg.user, S.draft).length) { S.preview = null; S.server = {}; S.warn = {}; repaintRows(); paintBar(); return; }
    let r;
    try { r = await api.post("/api/config/preview", { values: S.draft }); } catch { return; }   // 试算失败不打扰，保存时服务端会再校验
    if (seq !== S.pseq || !S.alive) return;
    S.preview = r;
    S.server = Object.fromEntries(Object.entries(r.errors || {}).filter(([k]) => S.fields.has(k)));
    S.warn = Object.fromEntries((r.warnings || []).map((w) => [w.key, w.text]));
    repaintRows();
    paintBar();
  }, 400);
  const repaintRows = () => { for (const key of S.fields.keys()) paintRow(key); };

  function paintBar() {
    const bar = $(".cfg-bar", inner);
    if (!bar) return;
    const keys = dirtyKeys();
    bar.hidden = readonly() || !keys.length;
    if (bar.hidden) return;
    const pv = S.preview, risky = pv?.risky?.length || 0;
    const general = Object.entries(pv?.errors || {}).filter(([k]) => !S.fields.has(k)).map(([, v]) => v);
    const bad = Object.keys(S.local).length + Object.keys(S.server).length;
    bar.innerHTML = `<div class="cfg-bar-main"><span class="cfg-bar-t"><b class="tnum">${keys.length}</b> 项改动未保存</span>
        ${bad ? `<span class="badge danger">${bad} 项不合法</span>` : ""}
        ${risky ? `<span class="badge warning" data-tip="${esc(pv.risky.join("\n"))}">${risky} 项放宽限制${pv.blocked ? "，当前访问方式下不能保存" : "，保存时逐条确认"}</span>` : ""}
        <span class="grow"></span>
        <button class="btn" type="button" data-act="discard">放弃改动</button>
        <button class="btn primary" type="button" data-act="save" ${S.saving || bad || general.length ? "disabled" : ""}>${S.saving ? `<span class="spinner"></span>正在保存` : `${icon("check")}保存并应用`}</button></div>
      ${general.length ? `<div class="cfg-bar-err">${general.map((t) => `<div class="field-error">${icon("alert", "sm")}<span>${esc(t)}</span></div>`).join("")}</div>` : ""}`;
    $('[data-act="discard"]', bar).onclick = discard;
    $('[data-act="save"]', bar).onclick = () => save();
  }

  async function discard() {
    const ok = await confirmDialog({ title: "放弃未保存的改动？", desc: `${dirtyKeys().length} 项改动会恢复成配置文件里现在的样子。`, danger: true, confirmText: "放弃" });
    if (!ok) return;
    S.stale ? await load() : (S.draft = { ...S.cfg.user }, S.local = {}, S.server = {}, S.warn = {}, S.preview = null, render());
  }

  async function save(confirm = null) {
    if (Object.keys(S.local).length) { focusFirstError(); return; }
    S.saving = true; paintBar();
    try {
      const r = await api.put("/api/config", { values: S.draft, base: S.cfg.base, confirm }, { timeout: 120000 });
      S.saving = false;
      toast(applyText(r.status), { title: `已保存 ${r.changed.length} 项`, tone: "success" });
      await load();
      app.refreshInfo?.();
    } catch (e) {
      S.saving = false; paintBar();
      const d = detail(e);
      if (e.status === 409 && d.code === "confirm") { if (await confirmRisky(d.risky, "保存")) return save(d.digest); return; }
      if (e.status === 409 && d.code === "conflict") return conflict();
      if (e.status === 422 && d.code === "invalid") { showServerErrors(d.errors); toast("有设置没通过校验，已在对应的项下标出。", { tone: "danger", title: "没有保存" }); return; }
      if (e.status === 403 && d.code === "blocked") { blockedDialog(d); return; }
      toast(d.message || e.message, { tone: "danger", title: "保存失败" });
    }
  }

  const detail = (e) => (e.data && typeof e.data.detail === "object" && e.data.detail) || {};

  function showServerErrors(errors) {
    S.server = Object.fromEntries(Object.entries(errors || {}).filter(([k]) => S.fields.has(k)));
    S.preview = { ...(S.preview || {}), errors };
    repaintRows(); paintBar(); focusFirstError();
  }

  function focusFirstError() {
    const key = [...S.fields.keys()].find((k) => S.local[k] || S.server[k]);
    if (!key) return;
    const r = rowEl(key);
    if (r?.hidden) { S.filter = ""; S.onlyCustom = false; $("#cfg-filter", inner).value = ""; $("#cfg-only", inner).checked = false; applyFilter(); }
    r?.scrollIntoView({ block: "center" });
    $("#" + fid(key), inner)?.focus({ preventScroll: true });
  }

  const riskyList = (items) => h("ul", { class: "cfg-risky", html: items.map((t) => `<li>${icon("shieldAlert", "sm")}<span>${esc(t)}</span></li>`).join("") });

  /** 放宽限制的改动逐条列出，勾选“已逐条看过”才能继续；回传的摘要由服务端重算比对 */
  async function confirmRisky(items, verb) {
    const body = h("div", {});
    body.append(riskyList(items), h("label", { class: "check cfg-ack", html: `<input type="checkbox" name="ack">我已逐条看过，确认${verb === "测试" ? "按这些设置发出请求" : "保存这些改动"}` }));
    return dialog({
      title: verb === "测试" ? "测试会按放宽的设置发出请求" : "这些改动会放宽限制", tone: "warning", iconName: "shieldAlert", wide: true, body,
      desc: verb === "测试" ? "比如请求会发到新的地址、带上新的密钥变量。确认后才发出。" : "保存后立即作用于所有已打开的项目。确认前请逐条核对。",
      confirmText: verb === "测试" ? "确认并测试" : "确认并保存",
      onConfirm: (box) => { if (!$('[name="ack"]', box).checked) throw new Error("请先勾选确认"); },
    });
  }

  function blockedDialog(d) {
    dialog({ title: "当前访问方式下不能放宽这些设置", desc: d.message, tone: "danger", iconName: "lock", body: riskyList(d.risky || []), confirmText: "知道了", hideCancel: true });
  }

  async function conflict() {
    const choice = await dialog({ title: "配置文件在别处被修改了", tone: "warning", iconName: "alert", confirmText: "在新版本上重做",
      desc: "打开这页之后，配置文件被另一个标签页、编辑器或命令行改过。可以在新版本上重做你的改动，检查后再保存；或者放弃你的改动。",
      extra: [{ label: "放弃我的改动", value: "discard", danger: true }] });
    if (choice === true) rebaseDraft();
    else if (choice === "discard") load();
  }

  async function rebaseDraft() {
    const oldUser = S.cfg.user, draft = S.draft;
    let data;
    try { data = await fetchAll(); } catch (e) { toast(e.message, { tone: "danger" }); return; }
    S.cfg = data.cfg; S.prov = data.prov;
    S.fields = new Map(S.cfg.schema.map((f) => [f.key, f]));
    S.draft = rebase(oldUser, draft, S.cfg.user);
    S.local = {}; S.server = {}; S.warn = {}; S.stale = false;
    render();
    schedulePreview();
    toast("已在新版本上重做你的改动，检查后再保存。", { tone: "success" });
  }

  /** 应用结果的一句话：几个项目已切换、几个等运行结束、几个失败 */
  function applyText(status = {}) {
    const all = Object.values(status);
    const n = (s) => all.filter((x) => x.state === s).length;
    const parts = [];
    if (n("applied")) parts.push(`${n("applied")} 个已打开的项目已切换到新配置`);
    if (n("pending")) parts.push(`${n("pending")} 个项目有任务在运行，结束后切换`);
    if (n("failed")) parts.push(`${n("failed")} 个项目重建失败，仍用旧配置`);
    if (!S.cfg?.hot && S.cfg?.project.default) parts.push("默认项目要重启服务才生效");
    return parts.join("；") || "已写入；之后打开的项目按新配置加载";
  }

  // ------------------------------------------------------------------ 生命周期
  const offEvents = onEvents("*", (m) => { if (m.type === "project" && m.event === "config") refreshSoon(); });
  const onUnload = (e) => { if (isDirty()) { e.preventDefault(); e.returnValue = ""; } };
  addEventListener("beforeunload", onUnload);
  const applyBtn = h("button", { class: "btn", type: "button", "data-tip": "项目的 flywhl.toml 改过之后用：按磁盘上的配置重建这个项目",
    onclick: () => applyNow(), html: `${icon("retry")}<span class="lbl-sm-hide">重新应用</span>` });
  actions.append(
    applyBtn,
    h("button", { class: "btn", type: "button", onclick: async () => {
      if (isDirty() && !(await confirmDialog({ title: "重新读取会丢掉未保存的改动", desc: `${dirtyKeys().length} 项改动还没保存。`, danger: true, confirmText: "重新读取" }))) return;
      load({ manual: true });
    }, html: `${icon("refresh")}<span class="lbl-sm-hide">刷新</span>` }));
  inner.innerHTML = `<div class="empty-state"><span class="spinner" style="width:20px;height:20px"></span><p>正在读取配置…</p></div>`;
  load().then(() => { applyBtn.hidden = readonly(); });

  return {
    dispose() { S.alive = false; offEvents(); removeEventListener("beforeunload", onUnload); },
    /** 应用内跳到别的页面之前（路由里调用）：有未保存的改动就问一句，返回能不能离开 */
    leave: async () => !isDirty() || !!(await confirmDialog({ title: "离开会丢掉未保存的改动", danger: true, confirmText: "离开",
      cancelText: "留在这里", desc: `${dirtyKeys().length} 项配置改动还没保存。` })),
  };
}
