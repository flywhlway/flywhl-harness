// 检查器：观察一次 Run 的内部——概览（状态、预算、状态流转）、上下文、事件流、历史（分支与快照）。
import { api, apiUrl } from "../lib/api.js";
import { $, $$, copyText, debounce, esc, fmt, h, store } from "../lib/dom.js";
import { icon } from "../lib/icons.js";
import { RUN_STATUS, TERMINAL, branchLabel, costLabel, eventGroup, snapLabel, statusBadge } from "../lib/meta.js";
import { confirmDialog, dialog, toast } from "../lib/ui.js";

const TABS = [
  { id: "overview", label: "概览", icon: "activity" },
  { id: "context", label: "上下文", icon: "database" },
  { id: "events", label: "事件", icon: "listChecks" },
  { id: "history", label: "历史", icon: "history" },
];

export function createInspector(V, app) {
  const el = h("aside", { class: "inspector", "aria-label": "检查器" });
  const tablist = h("div", { class: "tabs", role: "tablist", "aria-label": "检查器视图" });
  const panels = {};
  let tab = store.get("flywhl-tab", "overview");
  if (!TABS.some((t) => t.id === tab)) tab = "overview";

  for (const t of TABS) {
    const b = h("button", { role: "tab", id: "tab-" + t.id, type: "button", "aria-controls": "panel-" + t.id, html: `${icon(t.icon, "sm")}${t.label}` });
    b.onclick = () => setTab(t.id);
    tablist.append(b);
    panels[t.id] = h("section", { class: "tab-panel", role: "tabpanel", id: "panel-" + t.id, "aria-labelledby": "tab-" + t.id, tabindex: "0" });
  }
  tablist.addEventListener("keydown", (e) => {     // 方向键在标签之间移动（WAI-ARIA tabs 模式）
    const i = TABS.findIndex((t) => t.id === tab);
    const next = e.key === "ArrowRight" ? (i + 1) % TABS.length : e.key === "ArrowLeft" ? (i - 1 + TABS.length) % TABS.length : e.key === "Home" ? 0 : e.key === "End" ? TABS.length - 1 : -1;
    if (next < 0) return;
    e.preventDefault();
    setTab(TABS[next].id);
    $("#tab-" + TABS[next].id, tablist).focus();
  });
  el.append(tablist, ...Object.values(panels));

  function setTab(id) {
    tab = id;
    store.set("flywhl-tab", id);
    for (const t of TABS) {
      const b = $("#tab-" + t.id, tablist);
      b.setAttribute("aria-selected", String(t.id === id));
      b.tabIndex = t.id === id ? 0 : -1;
      panels[t.id].hidden = t.id !== id;
    }
    render();
  }

  function render() {
    if (tab === "overview") renderOverview(panels.overview, V, app);
    else if (tab === "context") renderContext(panels.context, V, app);
    else if (tab === "events") renderEvents(panels.events, V, app);
    else renderHistory(panels.history, V, app);
  }

  setTab(tab);
  return {
    el, render,
    get tab() { return tab; },
    onEvent(ev) {
      if (tab === "events") appendEventRow(panels.events, ev, V);
      else if (tab === "overview" && ["status", "usage", "run_end"].includes(ev.type)) render();
      else if (tab === "context" && ["compaction_end", "run_end"].includes(ev.type)) render();
    },
  };
}

// ====================================================================== 概览
function meter(label, val, max, { text, tone, marks = [] } = {}) {
  const pct = max ? Math.min(100, (val / max) * 100) : 0;
  const cls = tone || (pct >= 90 ? "hot" : pct >= 70 ? "warn" : "");
  const m = marks.map(([v, c]) => `<span class="mark ${c}" style="left:${Math.min(100, (v / max) * 100)}%"></span>`).join("");
  return `<div class="meter" role="group" aria-label="${esc(label)}"><div class="top"><span>${esc(label)}</span><span class="v">${esc(text ?? `${fmt.int(val)}${max ? " / " + fmt.int(max) : ""}`)}</span></div>
    <div class="bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(pct)}" aria-label="${esc(label)}"><i class="${cls}" style="width:${pct}%"></i>${m}</div></div>`;
}

const clipText = (s, n) => (s.length > n ? s.slice(0, n) + "…" : s);
const tokText = (u) => `${fmt.k(fmt.tokIn(u))} 入${u.cache_read_tokens ? `（缓存 ${fmt.k(u.cache_read_tokens)}）` : ""} · ${fmt.k(u.output_tokens)} 出`;

/** 一次运行的计数。取值顺序：实时 usage 事件 → result（结束时写入）→ checkpoint.budget（每轮结束写入，运行中也有，
 *  旧版本留下的 Run 只有它记了工具次数）。实时 usage 只有页面开着时才收得到，运行结束后才打开时退回到落盘的数据。 */
function runCounts(r, live) {
  const u = live || {};
  const res = r?.result || {};
  const ck = r?.checkpoint?.budget || {};
  const pick = (k) => u[k] ?? res[k] ?? ck[k];
  const usage = u.usage || (fmt.tokTotal(r?.usage) ? r.usage : ck.usage) || {};
  return {
    turns: Number(pick("turns") || 0), tools: Number(pick("tool_calls") || 0),
    searches: Number(pick("web_searches") || 0), fetches: Number(pick("web_fetches") || 0),
    toolCost: Number(pick("tool_cost_usd") || 0), web: pick("web_searches") != null, usage,
  };
}

function addCounts(a, b) {
  const sum = (k) => (a.usage[k] || 0) + (b.usage[k] || 0);
  return {
    turns: a.turns + b.turns, tools: a.tools + b.tools, searches: a.searches + b.searches, fetches: a.fetches + b.fetches,
    toolCost: a.toolCost + b.toolCost, web: a.web || b.web,
    usage: { input_tokens: sum("input_tokens"), output_tokens: sum("output_tokens"), cache_read_tokens: sum("cache_read_tokens"),
             cache_write_tokens: sum("cache_write_tokens"), cost_usd: sum("cost_usd") },
  };
}

const FSM = {
  created: [6, 8], queued: [6, 40], running: [92, 40], waiting_human: [92, 8], paused: [6, 98], interrupted: [92, 98],
  cancelling: [92, 156], completed: [214, 8], incomplete: [214, 32], failed: [214, 56], budget_exhausted: [214, 80],
  loop_detected: [214, 104], timed_out: [214, 128], cancelled: [214, 156],
};
const FSM_EDGES = [["created", "queued"], ["queued", "running"], ["running", "waiting_human"], ["waiting_human", "running"],
  ["running", "paused"], ["paused", "queued"], ["running", "interrupted"], ["interrupted", "queued"], ["running", "cancelling"],
  ["cancelling", "cancelled"], ["running", "completed"], ["running", "incomplete"], ["running", "failed"],
  ["running", "budget_exhausted"], ["running", "loop_detected"], ["running", "timed_out"], ["failed", "queued"]];

function fsmSvg(cur, visited, hot) {
  const W = 104, H = 18;
  const c = (s) => [FSM[s][0] + W / 2, FSM[s][1] + H / 2];
  const edges = FSM_EDGES.map(([a, b]) => {
    const [x1, y1] = c(a), [x2, y2] = c(b);
    let sx = x1, sy = y1, ex = x2, ey = y2;
    if (Math.abs(x2 - x1) > Math.abs(y2 - y1)) { sx = x1 + Math.sign(x2 - x1) * W / 2; ex = x2 - Math.sign(x2 - x1) * W / 2; }
    else { sy = y1 + Math.sign(y2 - y1) * H / 2; ey = y2 - Math.sign(y2 - y1) * H / 2; }
    if (a === "waiting_human" && b === "running") { sx += 14; ex += 14; }
    if (a === "running" && b === "waiting_human") { sx -= 14; ex -= 14; }
    return `<path class="ed${hot && hot[0] === a && hot[1] === b ? " hot" : ""}" d="M${sx} ${sy} L${ex} ${ey}"/>`;
  }).join("");
  const nodes = Object.keys(FSM).map((s) => `<g class="${s === cur ? "cur" : visited.has(s) ? "visited" : ""}"><rect x="${FSM[s][0]}" y="${FSM[s][1]}" width="${W}" height="${H}" rx="4"/><text x="${FSM[s][0] + W / 2}" y="${FSM[s][1] + H / 2 + 0.5}">${s}</text></g>`).join("");
  return `<svg class="fsm" viewBox="0 0 324 180" role="img" aria-label="Run 状态机，当前状态 ${esc(cur || "无")}"><defs><marker id="fsm-arrow" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="5" markerHeight="5" orient="auto"><path d="M0 0 L8 4 L0 8 z" fill="var(--text-3)"/></marker></defs>${edges}${nodes}</svg>`;
}

async function loadTrail(V) {
  // 页面打开之前就结束的 Run：从轨迹里取出状态迁移事件（只取一次）
  const r = V.run;
  if (!r || V.trailFor === r.id || V.loadingTrail) return false;
  V.loadingTrail = true;
  try {
    const t = await api.get(`/api/runs/${r.id}/trajectory`);
    V.trail = (t.events || []).filter((e) => e.type === "status").map((e) => ({ ...e.data, ts: e.ts }));
    V.trailFor = r.id;
    return true;
  } catch { return false; } finally { V.loadingTrail = false; }
}

function renderOverview(p, V, app) {
  const r = V.run;
  if (!V.sid) { p.innerHTML = emptyHint("尚未开始", "发送第一条任务后，这里会实时显示运行状态、预算与状态流转。"); return; }
  if (r && V.trailFor !== r.id && !V.running) loadTrail(V).then((ok) => ok && renderOverview(p, V, app));
  // 实时 usage 事件只有页面开着时才收得到。运行结束后才打开、或运行中途打开时，退回到落盘的数据：
  // result（结束时写入）→ checkpoint.budget（每轮结束写入，运行中也有，旧版本留下的 Run 只有它记了工具次数）
  // 实时 usage 只属于它到达时正在看的那次运行：换了运行（新任务、重试）之后不能再拿来顶替
  const u = (V.usage && V.usageFor === r?.id && V.usage) || {};
  const c = runCounts(r, u);
  const usage = c.usage;
  // 上限取这次运行开跑时的配置（落在 run.config.replay 里），不取服务现在的配置：改过上限之后，旧运行的分母不能跟着变
  const replay = r?.config?.replay || {};
  const rb = { ...(app.info?.budget || {}), ...(replay.budget || {}) };
  const rw = replay.web || {};
  const visited = new Set(V.trail.flatMap((x) => [x.from, x.to]));
  const last = V.trail[V.trail.length - 1];
  const runs = V.detail?.runs || [];
  const tokens = fmt.tokTotal(usage);
  const maxTok = u.max_total_tokens || rb.max_total_tokens || 0;
  const maxCost = u.max_cost_usd || rb.max_cost_usd || 0;
  const webCap = V.detail?.session?.meta?.capabilities?.web || "off";
  const webOn = webCap !== "off" || c.web;
  const lim = app.info?.capabilities?.web?.limits || {};
  const modelCost = Number(usage.cost_usd || 0);
  const webMeters = webOn ? `
      ${meter("联网搜索", c.searches, u.max_web_searches ?? rw.max_searches_per_run ?? lim.searches)}
      ${webCap === "fetch" || c.fetches ? meter("网页读取", c.fetches, u.max_web_fetches ?? rw.max_fetches_per_run ?? lim.fetches) : ""}` : "";
  const costText = c.toolCost ? `模型 ${fmt.money(modelCost)} + 联网 ${fmt.money(c.toolCost)}${maxCost ? " / " + fmt.money(maxCost) : ""}`
    : maxCost ? `${fmt.money(usage.cost_usd)} / ${fmt.money(maxCost)}` : costLabel(usage.cost_usd).text;
  // 本会话累计：同一个任务常常跨几次运行（失败后发“继续”、追加要求），每次运行的预算从零算起。
  // 只看最新一次运行，前面花掉的轮次、token、读取次数在概览里就消失了，和时间线对不上
  const live = V.usageFor && V.usage ? { [V.usageFor]: V.usage } : {};
  const total = runs.reduce((acc, x) => addCounts(acc, runCounts(x, live[x.id])), runCounts(null));
  const totalSection = runs.length > 1 ? `
    <div class="panel-section">
      <div class="panel-title">本会话累计<span class="aside tnum">${runs.length} 次运行</span></div>
      <dl class="kv tnum">
        <dt>轮次</dt><dd>${fmt.int(total.turns)}</dd>
        <dt>工具调用</dt><dd>${fmt.int(total.tools)}</dd>
        <dt>Token</dt><dd>${tokText(total.usage)}</dd>
        <dt>费用</dt><dd title="${esc(costLabel(total.usage.cost_usd).title)}">${total.toolCost ? `模型 ${costLabel(total.usage.cost_usd).text} + 联网 ${fmt.money(total.toolCost)}` : costLabel(total.usage.cost_usd).text}</dd>
        ${total.web || webOn ? `<dt>联网搜索</dt><dd>${fmt.int(total.searches)} 次</dd><dt>网页读取</dt><dd>${fmt.int(total.fetches)} 次</dd>` : ""}
      </dl>
      <p class="muted" style="font-size:var(--fs-xs);margin:8px 0 0">预算上限按每次运行计算：新任务（包括失败后发送的“继续”）重新计数，“重试”接着原来的计数。</p>
    </div>` : "";
  const runLabel = r ? (r.prompt ? `“${clipText(r.prompt, 14)}”` : "恢复执行") : "";

  p.innerHTML = `
    <div class="panel-section">
      <div class="panel-title">当前运行${r ? `<span class="aside">${statusBadge(r.status)}</span>` : ""}</div>
      ${r ? `<dl class="kv">
        <dt>Run ID</dt><dd><span class="mono">${esc(fmt.shortId(r.id))}</span><button class="btn ghost icon sm" type="button" data-copy="${esc(r.id)}" aria-label="复制 Run ID" data-tip="复制完整 Run ID">${icon("copy", "sm")}</button></dd>
        <dt>尝试</dt><dd class="tnum">第 ${r.attempt} 次</dd>
        <dt>版本</dt><dd class="tnum">v${r.version} <span class="muted" style="font-size:var(--fs-xs)">每次状态迁移 +1</span></dd>
        <dt>Worker</dt><dd><span class="mono">${esc(r.worker_id || "—")}</span></dd>
        <dt>心跳</dt><dd>${esc(r.heartbeat_at ? fmt.ago(r.heartbeat_at) : "—")}</dd>
        <dt>创建于</dt><dd>${esc(fmt.time(r.created_at))}</dd></dl>` : `<p class="muted" style="font-size:var(--fs-sm)">这个会话还没有运行。</p>`}
    </div>
    <div class="panel-section">
      <div class="panel-title">本次运行预算${runLabel ? `<span class="aside" title="${esc(r?.prompt || "")}">${esc(runLabel)}</span>` : ""}</div>
      ${meter("轮次", c.turns, u.max_turns ?? rb.max_turns)}
      ${meter("工具调用", c.tools, u.max_tool_calls ?? rb.max_tool_calls)}
      ${meter("Token", tokens, maxTok, { text: `${tokText(usage)}${maxTok ? " / " + fmt.k(maxTok) : ""}` })}
      ${meter("费用", modelCost + c.toolCost, maxCost, { text: costText })}${webMeters}
    </div>${totalSection}
    <div class="panel-section">
      <div class="panel-title">状态流转<span class="aside">CAS 迁移，含原因</span></div>
      ${V.trail.length ? `<ol class="steps">${V.trail.map((x, i) => `<li class="${i === V.trail.length - 1 ? "cur" : ""}"><span class="node" aria-hidden="true"></span>
        <span class="t">${statusBadge(x.from, { square: true, still: true })}${icon("chevronRight", "sm")}${statusBadge(x.to, { square: true, still: i < V.trail.length - 1 || !V.running })}${x.version ? `<span class="muted tnum" style="font-size:11px">v${x.version}</span>` : ""}</span>
        ${x.reason ? `<span class="why">${esc(x.reason)}</span>` : ""}</li>`).join("")}</ol>`
        : `<p class="muted" style="font-size:var(--fs-sm)">${V.loadingTrail ? "正在加载…" : "暂无状态迁移记录"}</p>`}
      <details class="disclosure"><summary>${icon("chevronRight", "sm chev")}<span>状态机全图</span><span class="aside">14 个状态</span></summary>
        <div class="content">${fsmSvg(r?.status, visited, last ? [last.from, last.to] : null)}</div></details>
    </div>
    <div class="panel-section">
      <div class="panel-title">本会话的运行<span class="aside tnum">${runs.length} 次</span></div>
      <ul class="list">${runs.map((x) => `<li class="list-row">${statusBadge(x.status)}<span class="p" title="${esc(x.prompt || "")}">${esc(x.prompt || "（恢复执行）")}</span><span class="muted tnum" style="font-size:11px">${esc(fmt.ago(x.updated_at))}</span>
        <span class="row-actions">
          ${x.status === "failed" ? `<button class="btn sm" type="button" data-resume="${esc(x.id)}">${icon("retry", "sm")}重试</button>` : ""}
          ${["paused", "interrupted"].includes(x.status) ? `<button class="btn sm" type="button" data-resume="${esc(x.id)}">${icon("play", "sm")}继续运行</button>` : ""}
          ${TERMINAL.has(x.status) ? `<button class="btn sm" type="button" data-replay="${esc(x.id)}" data-tip="用录制的模型输出重放，不调用模型、不执行任何副作用">${icon("rewind", "sm")}确定性回放</button>` : ""}
          <a class="btn sm ghost" href="${esc(apiUrl(`/api/runs/${encodeURIComponent(x.id)}/trajectory`))}" target="_blank" rel="noopener">${icon("external", "sm")}轨迹 JSON</a>
        </span></li>`).join("") || `<li class="muted" style="font-size:var(--fs-sm);padding:8px 10px">还没有运行</li>`}</ul>
    </div>`;

  $$("[data-copy]", p).forEach((b) => (b.onclick = async () => { if (await copyText(b.dataset.copy)) toast("已复制 Run ID", { tone: "success", timeout: 1800 }); }));
  $$("[data-resume]", p).forEach((b) => (b.onclick = () => app.resumeRun(runs.find((x) => x.id === b.dataset.resume))));
  $$("[data-replay]", p).forEach((b) => (b.onclick = async () => {
    b.disabled = true;
    const html = b.innerHTML;
    b.innerHTML = `<span class="spinner" style="width:12px;height:12px;border-width:1.5px"></span>回放中`;
    try {
      const rep = await api.post(`/api/runs/${b.dataset.replay}/replay`, {}, { timeout: 120000 });
      showReplayReport(rep, runs.find((x) => x.id === b.dataset.replay));
    } catch (e) { toast(e.message, { tone: "danger", title: "回放失败" }); }
    b.disabled = false; b.innerHTML = html;
  }));
}

// ====================================================================== 回放报告
// 结论只看后端的 deterministic。回放时模型输出取自录制，工具序列和最终答案几乎总是相同，
// 真正的信号是上下文指纹有没有分叉；只比那两项，harness 行为变了也会报“一致”。
// 录制时走到了结局的 Run，结局与最终答案也要一致；取消、崩溃这类结局回放走不到，不比较（与 ReplayReport.deterministic 同口径）
const REACHES_END = new Set(["completed", "budget_exhausted"]);
const statusLabel = (s) => RUN_STATUS[s]?.label || s || "—";

function firstDiff(a, b) {
  for (let i = 0; i < Math.max(a.length, b.length); i++) if (a[i] !== b[i]) return i;
  return -1;
}

function replayChecks(rep) {
  const at = firstDiff(rep.original_tools, rep.replay_tools);
  const reached = REACHES_END.has(rep.original_status);
  return [
    { ok: !rep.divergence, label: "模型看到的上下文",
      detail: rep.divergence ? `第 ${rep.divergence.step + 1} 次模型调用前就与录制不同` : "每次模型调用前的上下文指纹都与录制一致" },
    { ok: rep.same_tool_sequence, label: "工具调用序列",
      detail: rep.same_tool_sequence ? `${rep.original_tools.length} 次调用，名称与顺序一致`
        : `录制 ${rep.original_tools.length} 次、回放 ${rep.replay_tools.length} 次，从第 ${at + 1} 次开始不同` },
    { ok: reached ? rep.status === rep.original_status : null, label: "结局",
      detail: reached ? `录制「${statusLabel(rep.original_status)}」，回放「${statusLabel(rep.status)}」`
        : `录制时以「${statusLabel(rep.original_status)}」结束，回放走不到同样的结局，不比较` },
    { ok: reached ? rep.same_final_text : null, label: "最终答案",
      detail: reached ? (rep.same_final_text ? "逐字相同" : "与录制不同") : "同上，不比较" },
  ];
}

function replayVerdict(rep) {
  if (rep.deterministic) return { title: "回放一致", tone: "success", iconName: "checkCircle", desc: "harness 当前的行为与录制时一致。" };
  const why = rep.divergence
    ? `第 ${rep.divergence.step + 1} 次模型调用前，模型看到的上下文就与录制不同：系统提示词、工具定义、截断或压缩规则等 harness 行为发生了变化。`
    : !rep.same_tool_sequence ? "工具调用序列与录制不同。" : "回放的结局或最终答案与录制不同。";
  return { title: "回放出现差异", tone: "warning", iconName: "alert", desc: why };
}

function replayBody(rep, run) {
  const at = firstDiff(rep.original_tools, rep.replay_tools);
  const rows = Math.max(rep.original_tools.length, rep.replay_tools.length);
  const mark = (ok) => ok === null ? `<span class="rc-ic skip" title="不比较">${icon("info", "sm")}</span>`
    : `<span class="rc-ic ${ok ? "ok" : "bad"}">${icon(ok ? "check" : "x", "sm")}</span><span class="sr-only">${ok ? "一致" : "不一致"}</span>`;
  const seq = rows ? `<div class="replay-seq" role="table" aria-label="工具调用序列对照">
      <div class="rs-row rs-head" role="row"><span role="columnheader">#</span><span role="columnheader">录制</span><span role="columnheader">回放</span></div>
      ${Array.from({ length: rows }, (_, i) => `<div class="rs-row${at >= 0 && i >= at ? " differs" : ""}${i === at ? " first" : ""}" role="row"><span role="cell" class="tnum">${i + 1}</span>
        <span role="cell" class="mono">${esc(rep.original_tools[i] ?? "—")}</span><span role="cell" class="mono">${esc(rep.replay_tools[i] ?? "—")}</span></div>`).join("")}</div>`
    : `<p class="muted" style="font-size:var(--fs-sm)">两边都没有工具调用。</p>`;
  const finalDiff = REACHES_END.has(rep.original_status) && !rep.same_final_text;
  const el = h("div", { class: "replay-report" });
  el.innerHTML = `
    <ul class="replay-checks">${replayChecks(rep).map((c) => `<li>${mark(c.ok)}<span class="lb">${esc(c.label)}</span><span class="dt">${esc(c.detail)}</span></li>`).join("")}</ul>
    <div class="replay-status">录制 ${statusBadge(rep.original_status, { still: true })}${icon("chevronRight", "sm")}回放 ${statusBadge(rep.status, { still: true })}</div>
    <details class="disclosure"${rep.same_tool_sequence ? "" : " open"}><summary>${icon("chevronRight", "sm chev")}<span>工具调用序列</span><span class="aside tnum">录制 ${rep.original_tools.length} · 回放 ${rep.replay_tools.length}</span></summary>
      <div class="content">${seq}</div></details>
    ${rep.divergence ? `<details class="disclosure"><summary>${icon("chevronRight", "sm chev")}<span>上下文指纹</span><span class="aside">第 ${rep.divergence.step + 1} 次模型调用</span></summary>
      <div class="content"><dl class="kv"><dt>录制</dt><dd><span class="mono">${esc(rep.divergence.expected)}</span></dd><dt>回放</dt><dd><span class="mono">${esc(rep.divergence.actual)}</span></dd></dl>
      <p class="muted" style="font-size:var(--fs-xs);margin-top:6px">指纹覆盖系统提示词、每个工具的名称/描述/参数 schema 和全部消息，任何一项变了都会不同。</p></div></details>` : ""}
    ${finalDiff ? `<details class="disclosure"><summary>${icon("chevronRight", "sm chev")}<span>最终答案对照</span></summary>
      <div class="content replay-final"><span class="muted">录制</span><pre class="plain">${esc(run?.result?.text || "（页面上没有录制的最终答案）")}</pre>
      <span class="muted">回放</span><pre class="plain">${esc(rep.final_text || "（空）")}</pre></div></details>` : ""}
    <div class="replay-foot"><span>回放没有调用模型，工具结果取自录制；${rep.workspace ? `临时工作区副本保留在 <span class="mono">${esc(rep.workspace)}</span>` : "临时工作区副本已删除"}。</span>
      <button class="btn sm ghost" type="button" data-copy-report>${icon("copy", "sm")}复制报告 JSON</button></div>`;
  $("[data-copy-report]", el).onclick = async () => {
    if (await copyText(JSON.stringify(rep, null, 2))) toast("回放报告已复制", { tone: "success", timeout: 1800 });
  };
  return el;
}

function showReplayReport(rep, run) {
  dialog({ ...replayVerdict(rep), body: replayBody(rep, run), wide: true, hideCancel: true, confirmText: "关闭" });
}

// ====================================================================== 上下文
async function renderContext(p, V) {
  if (!V.sid) { p.innerHTML = emptyHint("尚未开始", "会话开始后，这里会显示模型每次调用时看到的上下文与水位。"); return; }
  if (!p.childElementCount) p.innerHTML = skeleton();
  let c;
  try { c = await api.get(`/api/sessions/${V.sid}/context`); } catch (e) { p.innerHTML = errorHint(e.message); return; }
  const st = c.stats;
  const max = Math.max(...c.items.map((i) => i.tokens), 1);
  const total = Math.max(1, c.system_tokens + c.tools_tokens + c.messages_tokens);
  const seg = (v, color) => `<i style="width:${(v / total) * 100}%;background:${color}"></i>`;
  p.innerHTML = `
    <div class="panel-section">
      <div class="panel-title">上下文水位<span class="aside">${st.source === "usage+estimate" ? "真实用量 + 增量估算" : "本地估算"}</span></div>
      ${meter(`${fmt.k(st.tokens)} / ${fmt.k(st.window)} tokens`, st.tokens, st.window, { text: `${(st.ratio * 100).toFixed(1)}%`, marks: [[st.clear_at, "clear"], [st.compact_at, "compact"]] })}
      <div class="legend"><span><i style="background:var(--warning)"></i>清理旧结果 ${fmt.k(st.clear_at)}</span><span><i style="background:var(--danger)"></i>触发压缩 ${fmt.k(st.compact_at)}</span></div>
    </div>
    <div class="panel-section">
      <div class="panel-title">构成</div>
      <div class="stack-bar" role="img" aria-label="系统提示 ${fmt.k(c.system_tokens)}，工具定义 ${fmt.k(c.tools_tokens)}，消息 ${fmt.k(c.messages_tokens)}">
        ${seg(c.system_tokens, "var(--info)")}${seg(c.tools_tokens, "var(--warning)")}${seg(c.messages_tokens, "var(--brand)")}</div>
      <div class="legend"><span><i style="background:var(--info)"></i>系统提示 ${fmt.k(c.system_tokens)}</span><span><i style="background:var(--warning)"></i>工具定义 ${fmt.k(c.tools_tokens)}</span><span><i style="background:var(--brand)"></i>消息 ${fmt.k(c.messages_tokens)} · ${c.items.length} 条</span></div>
      <div class="toolbar" style="margin-top:4px"><button class="btn sm" type="button" id="compact-btn" ${V.running ? "disabled" : ""} data-tip="${V.running ? "运行中不能手动压缩" : "把较早的历史改写为结构化摘要"}">${icon("database", "sm")}立即压缩</button></div>
    </div>
    ${c.compaction ? `<details class="disclosure"><summary>${icon("chevronRight", "sm chev")}<span>当前生效的压缩摘要</span><span class="aside">压缩前 ${fmt.k(c.compaction.tokens_before)}</span></summary><div class="content"><pre class="plain" id="comp-summary"></pre></div></details>` : ""}
    <div class="panel-section">
      <div class="panel-title">模型此刻看到的消息<span class="aside">按 token 占比</span></div>
      <ul class="ctx-items">${c.items.map((i) => `<li title="${esc(i.preview)}"><span class="r">${esc(i.kind && i.kind !== "prompt" ? i.kind : i.role)}</span><span class="pv">${esc(i.tool ? i.tool + "：" : "")}${esc(i.preview)}</span><span class="tk">${fmt.k(i.tokens)}</span><span class="sp" style="width:${(i.tokens / max) * 100}%"></span></li>`).join("")}</ul>
    </div>
    <details class="disclosure"><summary>${icon("chevronRight", "sm chev")}<span>系统提示词</span><span class="aside">会话创建时冻结</span></summary><div class="content"><pre class="plain" id="sys-prompt"></pre></div></details>`;
  if (c.compaction) $("#comp-summary", p).textContent = c.compaction.summary;
  $("#sys-prompt", p).textContent = c.system_prompt;
  const btn = $("#compact-btn", p);
  btn.onclick = async () => {
    btn.disabled = true;
    try {
      const r = await api.post(`/api/sessions/${V.sid}/compact`, {}, { timeout: 120000 });
      toast(r.ok ? `${fmt.k(r.result.tokens_before)} → ${fmt.k(r.result.tokens_after)} tokens` : "没有可以压缩的历史", { tone: r.ok ? "success" : "info", title: r.ok ? "压缩完成" : "" });
      await V.reload();
      renderContext(p, V);
    } catch (e) { toast(e.message, { tone: "danger" }); btn.disabled = false; }
  };
}

// ====================================================================== 事件
const GROUP_LABELS = { all: "全部类型", run: "运行与回合", msg: "消息", tool: "工具", policy: "审批", ctx: "上下文", other: "通知与错误" };

function eventDesc(ev) {
  const d = ev.data || {};
  switch (ev.type) {
    case "status": return `${d.from} → ${d.to}${d.reason ? " · " + d.reason : ""}`;
    case "message_update": return `${d.kind} ${JSON.stringify(d.delta ?? d.name ?? "").slice(0, 60)}`;
    case "message_end": return `${d.message?.role || ""} ${d.message?.meta?.kind || ""}`;
    case "tool_start": return `${d.name} [${d.effect}]`;
    case "tool_end": return `${d.name} → ${d.status}${d.duration_ms != null ? " · " + d.duration_ms + "ms" : ""}`;
    case "tool_update": return Object.keys(d.update || {}).join(", ");
    case "run_end": return `${d.status} · ${d.reason || ""}`;
    case "usage": return `第 ${d.turns} 轮 · 工具 ${d.tool_calls}`;
    case "notice": return d.text || d.code || "";
    case "approval_request": return `${d.tool} · ${d.summary || ""}`;
    case "approval_resolved": return d.autonomous ? (d.approved ? "全自主放行" : "全自主拒绝") : d.approved ? "已批准" : "已拒绝";
    default: return Object.keys(d).slice(0, 4).join(", ");
  }
}

function eventVisible(ev, V) {
  if (ev.type === "__gap") return true;
  if (!V.showDeltas && (ev.type === "message_update" || ev.type === "tool_update")) return false;
  if (V.evFilter !== "all" && eventGroup(ev.type) !== V.evFilter) return false;
  if (V.evQuery && !(ev.type + " " + eventDesc(ev)).toLowerCase().includes(V.evQuery)) return false;
  return true;
}

function renderEvents(p, V) {
  p.innerHTML = `
    <div class="panel-section">
      <div class="toolbar">
        <label class="sr-only" for="ev-filter">按类型筛选</label>
        <select class="select" id="ev-filter" style="height:28px;font-size:var(--fs-xs)">${Object.entries(GROUP_LABELS).map(([k, v]) => `<option value="${k}"${V.evFilter === k ? " selected" : ""}>${v}</option>`).join("")}</select>
        <label class="sr-only" for="ev-q">搜索事件</label>
        <input class="input" id="ev-q" placeholder="搜索…" value="${esc(V.evQuery)}" style="height:28px;font-size:var(--fs-xs);flex:1;min-width:80px">
      </div>
      <div class="toolbar">
        <label class="check"><input type="checkbox" id="ev-deltas" ${V.showDeltas ? "checked" : ""}>显示增量事件</label>
        <span class="grow"></span>
        <span class="muted tnum" style="font-size:var(--fs-xs)">最新序号 <b id="ev-seq">${V.lastSeq}</b></span>
      </div>
      <div class="toolbar">
        <button class="btn sm" type="button" id="ev-drop" ${V.es ? "" : "disabled"} data-tip="主动断开事件流，2 秒后凭最后序号续传（Run 在服务端继续执行）">${icon("refresh", "sm")}模拟断线重连</button>
      </div>
    </div>
    <ul class="event-list" id="ev-list" aria-label="事件流"></ul>`;
  $("#ev-filter", p).onchange = (e) => { V.evFilter = e.target.value; fillEvents(p, V); };
  $("#ev-q", p).oninput = debounce((e) => { V.evQuery = e.target.value.trim().toLowerCase(); fillEvents(p, V); }, 150);
  $("#ev-deltas", p).onchange = (e) => { V.showDeltas = e.target.checked; fillEvents(p, V); };
  $("#ev-drop", p).onclick = () => V.simulateDrop();
  fillEvents(p, V);
}

function fillEvents(p, V) {
  const list = $("#ev-list", p);
  if (!list) return;
  list.innerHTML = "";
  const evs = V.events.filter((e) => eventVisible(e, V)).slice(-500);
  if (!evs.length) list.append(h("li", { class: "gap", style: "color:var(--text-3)" }, V.events.length ? "没有符合条件的事件" : "打开页面后收到的实时事件会显示在这里"));
  for (const ev of evs) list.append(eventRow(ev));
  p.scrollTop = p.scrollHeight;
}

function eventRow(ev) {
  if (ev.type === "__gap") return h("li", { class: "gap", html: `${icon("refresh", "sm")} ${esc(ev.text)}` });
  const li = h("li");
  const b = h("button", { class: "ev", type: "button", "aria-expanded": "false", html: `<span class="q">${ev.seq}</span><span class="ty c-${eventGroup(ev.type)}">${esc(ev.type)}</span><span class="ds">${esc(eventDesc(ev))}</span>` });
  b.onclick = () => {
    const pre = $("pre", li);
    b.setAttribute("aria-expanded", String(!pre));
    if (pre) pre.remove(); else { const x = h("pre"); x.textContent = JSON.stringify(ev, null, 2); li.append(x); }
  };
  li.append(b);
  return li;
}

export function appendEventRow(p, ev, V) {
  const seq = $("#ev-seq", p);
  if (seq) seq.textContent = V.lastSeq;
  const list = $("#ev-list", p);
  if (!list || !eventVisible(ev, V)) return;
  list.querySelector("li.gap:only-child")?.remove();
  const near = p.scrollHeight - p.scrollTop - p.clientHeight < 120;
  list.append(eventRow(ev));
  if (list.childElementCount > 600) list.firstElementChild.remove();
  if (near) p.scrollTop = p.scrollHeight;
}

// ====================================================================== 历史：分支与快照
/** 快照是谁留下的：本会话 / 子代理 / 另一会话（可点过去）/ 手动修改；回滚、旧数据没有归属就不标 */
function snapOwner(o, V, app) {
  if (!o) return "";
  if (o.human) return `<span class="badge square" title="在工作台或文件接口里手动保存前留下的">手动修改</span>`;
  if (o.mine) return `<span class="badge square brand">${o.session_id === V.sid ? "本会话" : "子代理"}</span>`;
  const title = o.session_title || o.session_id;
  return `<a class="badge square snap-owner" href="${app.link("/s/" + encodeURIComponent(o.session_id))}" title="另一会话：${esc(title)}">另一会话：${esc(title)}</a>`;
}

async function renderHistory(p, V, app) {
  if (!V.sid) { p.innerHTML = emptyHint("尚未开始", "会话的分支历史与工作区快照会显示在这里。"); return; }
  if (!p.childElementCount) p.innerHTML = skeleton();
  let tree, snaps;
  try { [tree, snaps] = await Promise.all([api.get(`/api/sessions/${V.sid}/tree`), api.get(`/api/sessions/${V.sid}/snapshots`)]); }
  catch (e) { p.innerHTML = errorHint(e.message); return; }
  const byId = Object.fromEntries(tree.map((n) => [n.id, n]));
  const depth = (n) => { let d = 0, q = n.parent_id; while (q && byId[q]) { d++; q = byId[q].parent_id; } return d; };
  const kids = {};
  for (const n of tree) (kids[n.parent_id || "root"] ||= []).push(n);
  const forks = new Set(Object.entries(kids).filter(([, v]) => v.length > 1).map(([k]) => k));
  const others = snaps.filter((x) => !x.owner?.mine).length;
  const shown = V.snapMine ? snaps.filter((x) => x.owner?.mine) : snaps;
  p.innerHTML = `
    <div class="panel-section">
      <div class="panel-title">会话分支<span class="aside">历史只追加；切换分支只移动 head</span></div>
      <div class="toolbar"><button class="btn sm" type="button" id="branch-root">${icon("branch", "sm")}从开头新建分支</button></div>
      <ul class="tree">${tree.map((n) => `<li class="${n.on_path ? "on" : ""} ${n.head ? "head" : ""}" style="padding-left:${Math.min(depth(n), 8) * 4 + 6}px">
        <span aria-hidden="true">${n.head ? icon("commit", "sm") : forks.has(n.parent_id) ? icon("branch", "sm") : ""}</span>
        <span class="lb" title="${esc(n.label)}">${n.head ? '<span class="sr-only">当前位置：</span>' : ""}${esc(branchLabel(n))}</span>
        <button class="btn ghost sm" type="button" data-branch="${esc(n.id)}" aria-label="从这里创建分支">从此分支</button></li>`).join("") || `<li class="empty">暂无条目</li>`}</ul>
    </div>
    <div class="panel-section">
      <div class="panel-title">工作区快照<span class="aside">写操作前自动创建；同一工作区的会话共用</span></div>
      ${others ? `<div class="toolbar"><label class="check"><input type="checkbox" id="snap-mine" ${V.snapMine ? "checked" : ""}>只看本会话</label><span class="muted" style="font-size:11px">另有 ${others} 个不是本会话留下的</span></div>` : ""}
      <ul class="list">${shown.map((s) => `<li class="list-row"><span class="badge mono square">${esc(s.sha.slice(0, 8))}</span><span class="p" title="${esc(s.message)}">${esc(snapLabel(s.message))}</span>${snapOwner(s.owner, V, app)}<span class="muted" style="font-size:11px">${esc(fmt.ago(s.ts))}</span>
        <span class="row-actions"><button class="btn sm" type="button" data-rollback="${esc(s.sha)}">${icon("undo", "sm")}回滚到此</button></span></li>`).join("") || `<li class="muted" style="font-size:var(--fs-sm);padding:8px 10px">${snaps.length ? "本会话还没有留下快照" : "暂无快照（只有写操作才会创建）"}</li>`}</ul>
    </div>`;
  $("#snap-mine", p)?.addEventListener("change", (e) => { V.snapMine = e.target.checked; renderHistory(p, V, app); });
  const branch = async (entryId) => {
    try {
      await api.post(`/api/sessions/${V.sid}/branch`, { entry_id: entryId });
      toast("下一条输入将从这里继续，旧分支完整保留。", { tone: "success", title: "已切换分支" });
      await V.reload();
      renderHistory(p, V, app);
    } catch (e) { toast(e.message, { tone: "danger" }); }
  };
  $("#branch-root", p).onclick = () => branch(null);
  $$("[data-branch]", p).forEach((b) => (b.onclick = () => branch(b.dataset.branch)));
  $$("[data-rollback]", p).forEach((b) => (b.onclick = async () => {
    const sha = b.dataset.rollback;
    b.disabled = true;
    const plan = await api.get(`/api/sessions/${V.sid}/rollback-preview?sha=${encodeURIComponent(sha)}`).catch(() => null);
    b.disabled = false;
    const ok = await confirmDialog({
      title: "回滚工作区？", desc: `工作区文件将恢复到快照 ${sha.slice(0, 8)} 时的状态，快照之后新增的文件会被删除。会话历史不受影响。`,
      body: rollbackPlan(plan), confirmText: "回滚", danger: true, wide: !!plan?.enabled,
    });
    if (!ok) return;
    try {
      const r = await api.post(`/api/sessions/${V.sid}/rollback`, { sha: b.dataset.rollback });
      toast(`影响 ${r.changed.length} 个文件`, { tone: "success", title: "已回滚" });
      renderHistory(p, V, app);
    } catch (e) { toast(e.message, { tone: "danger", title: "回滚失败" }); }
  }));
}

/**
 * 回滚确认框里的改动清单（rollback-preview 的结果）：会被覆盖、删除、恢复的文件各列一段，
 * 快照之后人工改过的文件单独提醒：回滚会把这些手动修改一起抹掉。取不到预览时只留确认框的说明文字。
 */
function rollbackPlan(plan) {
  if (!plan?.enabled) return null;
  const box = h("div", { class: "rollback-plan" });
  if (plan.human?.length) {
    const c = h("div", { class: "callout warning" });
    c.innerHTML = `<span class="ic">${icon("alert", "sm")}</span><div class="callout-text">快照之后你手动改过 ${plan.human.length} 个文件，回滚会把这些修改一起抹掉：
      <span class="mono">${plan.human.slice(0, 5).map(esc).join("、")}${plan.human.length > 5 ? " 等" : ""}</span></div>`;
    box.append(c);
  }
  const LIMIT = 50;
  const groups = [["overwritten", "恢复成快照里的内容"], ["deleted", "快照之后新增，会被删除"], ["restored", "快照之后删掉的，会恢复"]];
  let total = 0;
  for (const [key, label] of groups) {
    const list = plan[key] || [];
    total += list.length;
    if (!list.length) continue;
    const sec = h("details", { class: "rollback-group" });
    sec.open = list.length <= 12;
    sec.innerHTML = `<summary>${esc(label)}<span class="badge outline">${list.length}</span></summary>
      <ul class="mono">${list.slice(0, LIMIT).map((x) => `<li>${esc(x.path)}${x.human ? ` <span class="badge warning">手动改过</span>` : ""}</li>`).join("")}
      ${list.length > LIMIT ? `<li class="muted">还有 ${list.length - LIMIT} 个没列出</li>` : ""}</ul>`;
    box.append(sec);
  }
  if (!total) box.append(h("p", { class: "muted" }, "工作区和这个快照一致：回滚不会改动任何文件。"));
  return box;
}

// ====================================================================== 小部件
const emptyHint = (t, d) => `<div class="empty-state"><span class="ic">${icon("info", "lg")}</span><h3>${esc(t)}</h3><p>${esc(d)}</p></div>`;
const errorHint = (msg) => `<div class="callout danger"><span class="ic">${icon("xCircle")}</span><div class="callout-text">加载失败：${esc(msg)}</div></div>`;
const skeleton = () => `<p class="muted" style="font-size:var(--fs-sm);display:flex;gap:8px;align-items:center"><span class="spinner"></span>加载中…</p>`;
export { RUN_STATUS };
