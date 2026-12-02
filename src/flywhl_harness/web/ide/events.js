// 文件变更事件：同一浏览器的多个标签页共用一条 SSE 连接。
//
// - 选主：Web Locks。拿到锁的标签页是“主”，由它连 /api/events?client=<id>，把每条消息经 BroadcastChannel 转给其他标签页；
//   主关闭后锁自动释放，下一个排队的标签页接手并重新订阅。
// - 订阅：每个标签页把自己想看的目录和文件（按项目）广播出来，主把所有标签页的需求合并后调 /api/events/<id>/subscribe。
// - 降级：浏览器不支持 Web Locks 或 BroadcastChannel（例如经 --expose 用 http 访问，非安全上下文）时，每个标签页各连各的。
//
// 消息类型：fs（变更）、project（项目打开 / 关闭 / 信任变化）、lagged（服务端队列溢出：该全量刷新了）、hello（连上）。
// 连接状态：hello 只在连上时来一次，后打开的标签页错过了它；主在收到需求（打开时和每 30 秒的心跳）时回报一次状态，断线时也广播。
// 订阅回执：watch() 返回的 Promise 在包含这次声明的订阅生效后兑现（见 watchack.js），调用方据此核对刚纳入订阅的目录和文件。
import { Acks } from "./watchack.js";

const CHANNEL = "flywhl-fs-events";
const LOCK = "flywhl-fs-events-leader";
const MAX_DIRS = 2000, MAX_FILES = 500;   // 与服务端上限一致
const rid = (n) => [...crypto.getRandomValues(new Uint8Array(n))].map((b) => b.toString(16).padStart(2, "0")).join("");
const tab = rid(6);

const listeners = new Map();   // pid → Set(fn)；"*" 收所有项目
const wants = new Map();       // 本标签页：pid → Map(key → {dirs, files})
const others = new Map();      // 主才用：标签页 → { seen, seq, wants: {pid: {dirs, files}} }
const acks = new Acks();       // 本标签页的声明版本号，和等订阅生效的人
let bc = null, leader = false, es = null, client = null, mode = null;
let started = false, subTimer = 0, wantTimer = 0, connected = false;
const statusFns = new Set();

function setStatus(c, m) {
  connected = c;
  if (m) mode = m;
  for (const fn of statusFns) fn({ connected, mode });
}
/** 主：把连接状态告诉其他标签页（还没连上过时不报，免得把“连接中”说成“已断开”） */
function postStatus() { if (leader && mode) bc?.postMessage({ t: "status", connected, mode }); }

function deliver(msg) {
  if (msg.type === "hello") setStatus(true, msg.mode);
  const fns = [...(listeners.get(msg.pid) || []), ...(listeners.get("*") || [])];
  for (const fn of fns) { try { fn(msg); } catch (e) { console.error(e); } }
}

function myWants() {
  const out = {};
  for (const [pid, byKey] of wants) {
    const dirs = new Set(), files = new Set();
    for (const w of byKey.values()) { w.dirs?.forEach((d) => dirs.add(d)); w.files?.forEach((f) => files.add(f)); }
    out[pid] = { dirs: [...dirs], files: [...files] };
  }
  return out;
}

function scheduleSubscribe() {
  clearTimeout(subTimer);
  subTimer = setTimeout(subscribeAll, 80);
}

/** 主：把所有标签页的需求按项目合并后提交（超过上限时截断——服务端也会截） */
async function subscribeAll() {
  if (!leader || !client) return;
  const now = Date.now();
  const merged = new Map();
  const add = (all) => {
    for (const [pid, w] of Object.entries(all)) {
      const m = merged.get(pid) || { dirs: new Set(), files: new Set() };
      w.dirs.forEach((d) => m.dirs.add(d));
      w.files.forEach((f) => m.files.add(f));
      merged.set(pid, m);
    }
  };
  // 这次提交算进了哪些声明：本标签页到 mine 为止，其他标签页到它们最近一次报上来的版本为止。
  // 和读需求在同一段同步代码里取，中间没有 await，两者对得上
  const mine = acks.seq;
  const tabs = {};
  add(myWants());
  for (const [id, o] of others) { if (now - o.seen > 75000) others.delete(id); else { add(o.wants); tabs[id] = o.seq; } }
  for (const [pid, m] of merged) {
    try {
      const resp = await fetch(`/api/events/${client}/subscribe`, {
        method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pid, dirs: [...m.dirs].slice(0, MAX_DIRS), files: [...m.files].slice(0, MAX_FILES) }),
      });
      if (!resp.ok) continue;   // 服务端不认这个客户端了：等重连后的 hello 重新订阅，那时再兑现
      const ready = (await resp.json().catch(() => ({}))).ready !== false;
      acks.settle(pid, mine, ready);
      bc?.postMessage({ t: "synced", pid, tabs, ready });
    } catch { /* 断线时 EventSource 会重连，重连后的 hello 会触发重新订阅 */ }
  }
}

function connect() {
  client = "c" + rid(12);
  es = new EventSource(`/api/events?client=${client}`);
  es.onmessage = (e) => {
    let msg;
    try { msg = JSON.parse(e.data); } catch { return; }
    if (msg.type === "hello") scheduleSubscribe();   // 首次连上、断线重连（服务端宽限期过了会忘掉订阅）
    bc?.postMessage({ t: "ev", msg });
    deliver(msg);
  };
  es.onerror = () => { setStatus(false); postStatus(); };
}

function becomeLeader() {
  leader = true;
  connect();
  bc?.postMessage({ t: "leader" });   // 让其他标签页重新报上需求
}

function announce() {
  if (leader) { scheduleSubscribe(); return; }
  bc?.postMessage({ t: "want", tab, wants: myWants(), seq: acks.seq });
}

function start() {
  if (started) return;
  started = true;
  const shared = typeof BroadcastChannel === "function" && navigator.locks?.request;
  if (!shared) { becomeLeader(); return; }
  bc = new BroadcastChannel(CHANNEL);
  bc.onmessage = (e) => {
    const m = e.data || {};
    if (m.t === "ev") deliver(m.msg);
    else if (m.t === "leader" && !leader) announce();
    else if (m.t === "want" && leader) { others.set(m.tab, { seen: Date.now(), wants: m.wants, seq: m.seq || 0 }); scheduleSubscribe(); postStatus(); }
    else if (m.t === "synced" && !leader && m.tabs?.[tab] != null) acks.settle(m.pid, m.tabs[tab], m.ready !== false);
    else if (m.t === "status" && !leader) setStatus(m.connected, m.mode);
    else if (m.t === "bye" && leader) { others.delete(m.tab); scheduleSubscribe(); }
  };
  // 一直持有锁直到页面关闭：返回一个永不结束的 Promise
  navigator.locks.request(LOCK, () => { becomeLeader(); return new Promise(() => {}); });
  addEventListener("pagehide", () => bc?.postMessage({ t: "bye", tab }));
  setInterval(announce, 30000);   // 心跳：主据此清掉崩溃标签页留下的需求
  announce();
}

/** 订阅一个项目的事件；返回取消函数 */
export function onEvents(pid, fn) {
  start();
  if (!listeners.has(pid)) listeners.set(pid, new Set());
  listeners.get(pid).add(fn);
  return () => listeners.get(pid)?.delete(fn);
}

/**
 * 声明本标签页某个使用方（树、标签页……）想看的目录和文件；同一个 key 再调用会替换。
 * 返回的 Promise 在包含这次声明的订阅生效后兑现：在那之前磁盘上的改动没有事件，调用方要把刚纳入订阅的目录和文件再核对一遍。
 */
export function watch(pid, key, { dirs = [], files = [] } = {}) {
  start();
  if (!wants.has(pid)) wants.set(pid, new Map());
  wants.get(pid).set(key, { dirs, files });
  const { promise } = acks.next(pid);
  clearTimeout(wantTimer);
  wantTimer = setTimeout(announce, 60);
  return promise;
}

export function unwatch(pid, key) {
  wants.get(pid)?.delete(key);
  announce();
}

/** 连接状态（connected、mode：watchfiles / poll） */
export function onStatus(fn) { statusFns.add(fn); if (mode) fn({ connected, mode }); return () => statusFns.delete(fn); }

export const eventsInfo = () => ({ leader, client, mode, shared: !!bc, tabs: others.size + 1 });
