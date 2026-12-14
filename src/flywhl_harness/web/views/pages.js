// 列表页：运行记录、审批收件箱、工具目录。都是“只读视图 + 定时刷新”，不持有长连接。页面外壳也供「环境与安全」页复用。
import { api } from "../lib/api.js";
import { $, $$, debounce, esc, fmt, h } from "../lib/dom.js";
import { icon } from "../lib/icons.js";
import { ACTIVE, EFFECT, costLabel, effectBadge, statusBadge, toolIcon } from "../lib/meta.js";
import { setTitle, toast } from "../lib/ui.js";
import { approvalCard } from "./timeline.js";

export function pageShell(root, { title, iconName }) {
  root.innerHTML = "";
  const header = h("header", { class: "page-header", html: `
    <button class="btn ghost icon menu-toggle" type="button" data-action="open-nav" aria-label="打开导航">${icon("menu")}</button>
    <div class="title">${icon(iconName, "lg")}<h1>${esc(title)}</h1></div><div class="actions" id="pg-actions"></div>` });
  const page = h("div", { class: "page" });
  const inner = h("div", { class: "page-inner" });
  page.append(inner);
  root.append(header, page);
  setTitle(`${title} · flywhl harness`);
  return { header, inner, actions: $("#pg-actions", header) };
}

function poller(fn, ms) {
  let t = 0, alive = true;
  const tick = async () => { if (!alive) return; if (!document.hidden) await fn().catch(() => {}); t = setTimeout(tick, ms); };
  t = setTimeout(tick, ms);
  return () => { alive = false; clearTimeout(t); };
}

const refreshBtn = (onclick) => h("button", { class: "btn", type: "button", onclick, html: `${icon("refresh")}<span class="lbl-sm-hide">刷新</span>` });

// ====================================================================== 运行记录
const GROUPS = [
  { id: "all", label: "全部", match: () => true },
  { id: "active", label: "进行中", match: (r) => ACTIVE.has(r.status) },
  { id: "attention", label: "需要处理", match: (r) => ["waiting_human", "paused", "interrupted", "failed", "incomplete", "budget_exhausted", "loop_detected", "timed_out"].includes(r.status) },
  { id: "completed", label: "已完成", match: (r) => r.status === "completed" },
];
const SORTS = {
  updated_at: (r) => r.updated_at, cost: (r) => r.usage?.cost_usd || 0,
  tokens: (r) => fmt.tokTotal(r.usage), dur: (r) => (r.updated_at || 0) - (r.created_at || 0),
};

export function mountRuns(root, app) {
  const { inner, actions } = pageShell(root, { title: "运行记录", iconName: "activity" });
  const S = { runs: [], group: "all", q: "", children: false, sort: "updated_at", dir: -1, loaded: false };
  inner.innerHTML = `
    <div class="page-intro"><p>所有会话的运行历史。点击一行打开对应会话；暂停、中断或失败的运行可以在会话里继续或重试。</p></div>
    <div class="stat-cards" id="rn-stats"></div>
    <div class="filters">
      <div class="segmented" role="radiogroup" aria-label="按状态筛选" id="rn-groups"></div>
      <span class="grow"></span>
      <label class="check"><input type="checkbox" id="rn-children">包含子代理</label>
      <div class="search-input">${icon("search")}<label class="sr-only" for="rn-q">搜索任务或会话</label><input class="input" id="rn-q" placeholder="搜索任务或会话" type="search"></div>
    </div>
    <div class="table-card"><div class="table-scroll" id="rn-table"></div></div>`;
  actions.append(refreshBtn(() => load(true)));
  const groups = $("#rn-groups", inner);
  for (const g of GROUPS) {
    const b = h("button", { type: "button", role: "radio", "aria-checked": String(g.id === S.group) }, g.label);
    b.onclick = () => { S.group = g.id; $$("button", groups).forEach((x) => x.setAttribute("aria-checked", String(x === b))); renderTable(); };
    groups.append(b);
  }
  $("#rn-q", inner).oninput = debounce((e) => { S.q = e.target.value.trim().toLowerCase(); renderTable(); }, 150);
  $("#rn-children", inner).onchange = (e) => { S.children = e.target.checked; load(true); };

  // 轮询拿到的数据没变就不重绘：整表重绘会换掉所有按钮和行，正在点的排序按钮失效、键盘焦点丢失。
  // “更新时间”是相对时间，没变化时也每分钟重绘一次，免得一直停在“刚刚”
  let sig = "", drawn = 0;
  async function load(manual = false) {
    try {
      const runs = await api.get(`/api/runs?limit=500&children=${S.children}`);
      const next = JSON.stringify(runs);
      if (!manual && S.loaded && next === sig && Date.now() - drawn < 60_000) return;
      sig = next; drawn = Date.now();
      S.runs = runs;
      S.loaded = true;
      renderStats(); renderTable();
    } catch (e) { if (manual || !S.loaded) toast(e.message, { tone: "danger", title: "加载运行记录失败" }); }
  }

  function renderStats() {
    const r = S.runs;
    const cost = r.reduce((s, x) => s + (x.usage?.cost_usd || 0), 0);
    const tok = r.reduce((s, x) => s + fmt.tokTotal(x.usage), 0);
    const stat = (k, v, ic) => `<div class="stat"><span class="k">${icon(ic, "sm")}${k}</span><span class="v">${v}</span></div>`;
    $("#rn-stats", inner).innerHTML = stat("运行总数", fmt.int(r.length), "activity")
      + stat("进行中", fmt.int(r.filter((x) => ACTIVE.has(x.status)).length), "clock")
      + stat("需要处理", fmt.int(r.filter(GROUPS[2].match).length), "alert")
      + stat("Token 合计", fmt.k(tok), "database") + stat("费用合计", costLabel(cost).text, "coins");
  }

  function renderTable() {
    const box = $("#rn-table", inner);
    // 重绘前记下焦点在哪一行或哪个排序按钮上，重绘后放回去
    const ae = box.contains(document.activeElement) ? document.activeElement : null;
    const keep = ae?.dataset.rid ? `tr[data-rid="${CSS.escape(ae.dataset.rid)}"]` : ae?.dataset.sort ? `[data-sort="${CSS.escape(ae.dataset.sort)}"]` : null;
    const g = GROUPS.find((x) => x.id === S.group);
    let rows = S.runs.filter(g.match);
    if (S.q) rows = rows.filter((r) => ((r.prompt || "") + " " + (r.session_title || "") + " " + r.id).toLowerCase().includes(S.q));
    const key = SORTS[S.sort];
    rows.sort((a, b) => (key(a) - key(b)) * S.dir);
    if (!S.loaded) { box.innerHTML = `<div class="empty-state"><span class="spinner"></span></div>`; return; }
    if (!rows.length) {
      box.innerHTML = `<div class="empty-state"><span class="ic">${icon("activity", "lg")}</span><h3>${S.runs.length ? "没有符合条件的运行" : "还没有运行"}</h3><p>${S.runs.length ? "换一个筛选条件或搜索词试试。" : "在新会话里描述一个任务，运行记录会出现在这里。"}</p></div>`;
      return;
    }
    const th = (id, label, cls = "") => {
      const sorted = S.sort === id;
      return `<th class="${cls}" aria-sort="${sorted ? (S.dir < 0 ? "descending" : "ascending") : "none"}"><button type="button" data-sort="${id}">${label}${sorted ? icon(S.dir < 0 ? "chevronDown" : "chevronUp", "sm") : ""}</button></th>`;
    };
    box.innerHTML = `<table class="table responsive runs"><thead><tr><th>状态</th><th>任务</th><th class="num">尝试</th><th class="num">轮次</th>
      ${th("tokens", "Token", "num")}${th("cost", "费用", "num")}${th("dur", "耗时", "num")}${th("updated_at", "更新时间", "num")}</tr></thead>
      <tbody>${rows.map((r) => `<tr class="clickable" data-sid="${esc(r.session_id)}" data-rid="${esc(r.id)}" tabindex="0" aria-label="打开会话：${esc(r.session_title || r.prompt || r.id)}">
        <td>${statusBadge(r.status)}</td>
        <td><div class="cell-main" title="${esc(r.prompt || "")}">${r.parent_run_id ? `<span class="badge square" style="margin-right:6px">${icon("bot")}子代理</span>` : ""}${esc(r.prompt || "（恢复执行）")}</div>
          <div class="cell-sub">${esc(r.session_title || "")} · <span class="mono">${esc(fmt.shortId(r.id))}</span></div></td>
        <td class="num" data-hide-sm>${r.attempt}</td><td class="num" data-hide-sm>${esc(r.result?.turns ?? "—")}</td>
        <td class="num">${fmt.tokTotal(r.usage) ? fmt.k(fmt.tokTotal(r.usage)) : "—"}</td>
        <td class="num" data-hide-sm title="${esc(costLabel(r.usage?.cost_usd).title)}">${costLabel(r.usage?.cost_usd).text}</td>
        <td class="num" data-hide-sm>${fmt.dur((r.updated_at || 0) - (r.created_at || 0))}</td>
        <td class="num" title="${esc(fmt.time(r.updated_at))}">${esc(fmt.ago(r.updated_at))}</td></tr>`).join("")}</tbody></table>`;
    $$("[data-sort]", box).forEach((b) => (b.onclick = () => {
      if (S.sort === b.dataset.sort) S.dir = -S.dir; else { S.sort = b.dataset.sort; S.dir = -1; }
      renderTable();
    }));
    $$("tr[data-sid]", box).forEach((tr) => {
      const open = () => app.navigate(app.link("/s/" + tr.dataset.sid));
      tr.onclick = open;
      tr.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); } };
    });
    if (keep) $(keep, box)?.focus();
  }

  renderTable();
  load();
  const stop = poller(load, 5000);
  return { dispose: stop };
}

// ====================================================================== 审批收件箱
// 批准或拒绝后运行在后台继续，审批页没有会话页那样的状态事件：每 1.5 秒刷新一次侧栏，
// 直到这个会话的运行结束或又停在等审批，最多 30 秒，之后交给 6 秒一次的轮询。
// 第一次刷新时服务端可能还没把运行切回运行中，所以只有从第二次起，才把“等审批”当作停下的信号
const following = new Set();
async function followSession(app, sid) {
  if (!sid || following.has(sid)) return;
  following.add(sid);
  try {
    for (let i = 0; i < 20; i++) {
      if (i) await new Promise((r) => setTimeout(r, 1500));
      await app.refreshSessions();
      const s = (app.sessions || []).find((x) => x.id === sid);
      if (!s?.active_run || (i && s.last_run?.status === "waiting_human")) return;
    }
  } finally { following.delete(sid); }
}

export function mountApprovals(root, app) {
  const { inner, actions } = pageShell(root, { title: "审批", iconName: "shieldCheck" });
  inner.innerHTML = `<div class="page-intro"><p>所有会话中等待人工确认的操作。批准、修改参数后批准或拒绝，结果会立即回到对应的运行中；超时未处理的审批会被自动拒绝。</p></div>
    <section class="ap-fatigue" id="ap-stats" aria-label="审批疲劳指标" hidden></section>
    <div class="approval-inbox" id="ap-list"></div>
    <section class="ap-auto" id="ap-auto" aria-labelledby="ap-auto-h" hidden></section>`;
  actions.append(refreshBtn(() => { load(true); loadStats(); }));
  const list = $("#ap-list", inner);
  const stats = $("#ap-stats", inner);
  let ids = "";
  // 疲劳指标：最近 500 条审批现算（要逐条生成授权规则），只在打开、手动刷新与处理完审批后更新，不跟着轮询
  async function loadStats() {
    let st;
    try { st = await api.get("/api/approvals/stats"); } catch { return; }
    stats.hidden = !st.human;
    if (!st.human) return;
    const pct = (x) => (x == null ? "—" : `${Math.round(x * 100)}%`);
    const sec = (x) => (x == null ? "—" : fmt.dur(x));
    const fastWarn = st.fast_rate != null && st.fast_rate >= 0.3 && st.approved >= 5;
    const stat = (k, v, ic, warn = false) => `<div class="stat${warn ? " warn" : ""}"><span class="k">${icon(ic, "sm")}${k}</span><span class="v">${v}</span></div>`;
    stats.innerHTML = `<div class="stat-cards">
        ${stat("人工决定", st.human, "user")}
        ${stat("批准率", pct(st.approve_rate), "check")}
        ${stat(`${st.fast_seconds} 秒内批准`, `${st.fast}<small>${pct(st.fast_rate)}</small>`, "zap", fastWarn)}
        ${stat("等待 中位 / P90", `${sec(st.wait_p50)}<small>/ ${sec(st.wait_p90)}</small>`, "clock")}
        ${stat("超时拒绝", st.timeouts, "timer", st.timeouts > 0)}
      </div>
      ${fastWarn ? `<p class="warn-line">${icon("alert", "sm")}<span>批准里有 ${pct(st.fast_rate)} 在 ${st.fast_seconds} 秒内点下，可能没看清就批了。总在批准的同类操作改成规则，把审批留给真正需要判断的动作。</span></p>` : ""}
      ${st.repeated.length ? `<p class="grant-line">${icon("repeat", "sm")}<span>人工批准最多的同类操作（写进 <code>permissions.rules</code> 就不用每次问）：${st.repeated.map((r) => `<code>${esc(r.key)}</code> ×${r.count}`).join("、")}</span></p>` : ""}`;
  }
  async function load(manual = false) {
    let items;
    try { items = await api.get("/api/approvals"); } catch (e) { if (manual) toast(e.message, { tone: "danger" }); return; }
    const sig = items.map((a) => a.id).join(",");
    if (sig === ids && !manual) return;          // 没有变化就不重绘，避免打断正在编辑参数的审批人
    ids = sig;
    list.innerHTML = "";
    if (!items.length) {
      list.innerHTML = `<div class="empty-state"><span class="ic">${icon("shieldCheck", "lg")}</span><h3>没有待审批的操作</h3><p>Agent 需要执行写入、命令或外部操作时，会在这里请求你的确认。</p></div>`;
      return;
    }
    for (const a of items) {
      const card = approvalCard(a, { sid: null, showSource: true, onResolved: () => { card.remove(); app.refreshApprovals(); followSession(app, a.session_id); load(true); loadStats(); } });
      const link = h("a", { class: "btn ghost sm", href: app.link("/s/" + a.session_id), html: `${icon("external", "sm")}打开会话` });
      $(".approval-foot", card).prepend(link);
      list.append(card);
    }
  }
  // 全自主模式的裁决：没人当场看，事后在这里查。只列最近的，跟着刷新按钮与轮询一起更新
  const auto = $("#ap-auto", inner);
  let autoSig = "";
  async function loadAuto() {
    let recs;
    try { recs = await api.get("/api/approvals?status=&by=policy:autonomous"); } catch { return; }
    const sig = recs.map((a) => a.id).join(",");
    if (sig === autoSig) return;
    autoSig = sig;
    auto.hidden = !recs.length;
    if (!recs.length) return;
    const rows = recs.slice(-50).reverse().map((a) => `<tr>
        <td class="nowrap" title="${esc(new Date((a.decided_at || a.created_at) * 1000).toLocaleString("zh-CN"))}">${esc(fmt.ago(a.decided_at || a.created_at))}</td>
        <td>${a.status === "approved" ? `<span class="badge success">放行</span>` : `<span class="badge danger">拒绝</span>`}</td>
        <td class="mono">${esc(a.summary || a.tool)}</td>
        <td>${esc(a.decision_reason || "")}</td>
        <td><a href="${app.link("/s/" + a.session_id)}">${esc(a.session_title || a.session_id)}</a></td></tr>`).join("");
    auto.innerHTML = `<h2 id="ap-auto-h">全自主裁决 <small class="muted">最近 ${Math.min(recs.length, 50)} 条，共 ${recs.length} 条</small></h2>
      <p class="muted">全自主模式的会话不停下来问你：系统沙箱兜得住的操作直接放行，兜不住的直接拒绝。每一次都记在这里。</p>
      <div class="table-card"><div class="table-scroll"><table class="table"><thead><tr><th>时间</th><th>结果</th><th>操作</th><th>依据</th><th>会话</th></tr></thead><tbody>${rows}</tbody></table></div></div>`;
  }
  load(true);
  loadStats();
  loadAuto();
  const stop = poller(() => Promise.all([load(), loadAuto()]), 3000);   // poller 要的是 Promise：返回 undefined 会让轮询停掉
  return { dispose: stop };
}

// ====================================================================== 工具目录
const WEB_TOOLS = new Set(["web_search", "web_fetch"]);

/** 联网工具的可用性：没注册的工具不在表里，这里说明原因 */
function webNote(w) {
  if (!w) return "";
  const row = (name, ok, why) => `<li>${icon(ok ? "checkCircle" : "ban", "sm")}<span class="mono">${name}</span><span>${ok ? "可用" : `不可用：${esc(why || "未启用")}`}</span></li>`;
  const backends = w.backends.length ? `后端 ${esc(w.backends.join("、"))}；` : "";
  return `<div class="callout info web-note"><span class="ic">${icon("globe")}</span><div class="callout-text">
    <p>联网工具由会话的「联网」开关控制：开工前选择，开工后只能收紧。${backends}结果按不可信内容处理。</p>
    <ul class="plain-list">${row("web_search", w.available, w.reason)}${row("web_fetch", w.fetch_available, w.reason)}</ul></div></div>`;
}

export function mountTools(root, app) {
  const { inner } = pageShell(root, { title: "工具", iconName: "wrench" });
  const tools = app.info.tools;
  const count = (fx) => tools.filter((t) => t.effect === fx).length;
  const S = { fx: "all", q: "" };
  inner.innerHTML = `
    <div class="page-intro"><p>Agent 可以调用的工具及其副作用等级。等级决定并发、自动重试、默认审批与取消方式：只读工具自动执行，写入与外部操作按权限模式请求确认。</p></div>
    <div class="stat-cards">
      ${Object.entries(EFFECT).map(([k, v]) => `<div class="stat"><span class="k">${effectBadge(k)}</span><span class="v">${count(k)}</span><span class="muted" style="font-size:var(--fs-xs)">${esc(v.hint)}</span></div>`).join("")}
    </div>
    ${webNote(app.info.capabilities?.web)}
    <div class="filters">
      <div class="segmented" role="radiogroup" aria-label="按副作用筛选" id="tl-fx"></div><span class="grow"></span>
      <div class="search-input">${icon("search")}<label class="sr-only" for="tl-q">搜索工具</label><input class="input" id="tl-q" type="search" placeholder="搜索名称或说明"></div>
    </div>
    <div class="table-card"><div class="table-scroll" id="tl-table"></div></div>`;
  const seg = $("#tl-fx", inner);
  for (const [id, label] of [["all", "全部"], ["read", "只读"], ["write", "写入"], ["external", "外部"]]) {
    const b = h("button", { type: "button", role: "radio", "aria-checked": String(id === S.fx) }, label);
    b.onclick = () => { S.fx = id; $$("button", seg).forEach((x) => x.setAttribute("aria-checked", String(x === b))); render(); };
    seg.append(b);
  }
  $("#tl-q", inner).oninput = debounce((e) => { S.q = e.target.value.trim().toLowerCase(); render(); }, 120);
  function render() {
    const rows = tools.filter((t) => (S.fx === "all" || t.effect === S.fx) && (!S.q || (t.name + " " + t.description).toLowerCase().includes(S.q)));
    $("#tl-table", inner).innerHTML = rows.length ? `<table class="table responsive"><thead><tr><th>工具</th><th>副作用</th><th>说明</th></tr></thead><tbody>${rows.map((t) => `<tr>
      <td style="white-space:nowrap"><span style="display:inline-flex;gap:8px;align-items:center">${icon(toolIcon(t.name))}<span class="mono" style="font-weight:600">${esc(t.name)}</span>${t.name.startsWith("mcp__") ? '<span class="badge square info">MCP</span>' : ""}${WEB_TOOLS.has(t.name) ? '<span class="badge square info" title="会出网：要会话开了联网才能用">联网</span>' : ""}</span></td>
      <td>${effectBadge(t.effect)}</td><td style="color:var(--text-2);line-height:1.6;min-width:280px">${esc(t.description)}</td></tr>`).join("")}</tbody></table>`
      : `<div class="empty-state"><span class="ic">${icon("search", "lg")}</span><h3>没有匹配的工具</h3></div>`;
  }
  render();
  return { dispose() {} };
}
