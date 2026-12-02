// 未保存内容的草稿：内存里一份（标签被释放、文件改名时不丢），1MB 以内的再备份到 sessionStorage（刷新页面后还在）。
// 敏感文件只留在内存里，绝不写进 sessionStorage / localStorage。
// 草稿记录：{ text, etag（基于哪个磁盘版本改的）, base（那个版本的内容，放得下才存）, at }
const PERSIST_MAX = 1024 * 1024;
const mem = new Map();   // `${pid}\u0000${path}` → 草稿
const key = (pid, path) => `${pid}\u0000${path}`;
const storeKey = (pid, path) => `flywhl-ide:${pid}:draft:${path}`;
const enc = new TextEncoder();

function storage() {
  try { return window.sessionStorage; } catch { return null; }   // 隐私模式下可能抛错
}

export function getDraft(pid, path) {
  const m = mem.get(key(pid, path));
  if (m) return m;
  const raw = storage()?.getItem(storeKey(pid, path));
  if (!raw) return null;
  try { const d = JSON.parse(raw); mem.set(key(pid, path), d); return d; } catch { return null; }
}

export const hasDraft = (pid, path) => mem.has(key(pid, path)) || !!storage()?.getItem(storeKey(pid, path));

/** sensitive：不落盘，只在内存 */
export function putDraft(pid, path, draft, { sensitive = false } = {}) {
  const d = { ...draft, at: Date.now() };
  mem.set(key(pid, path), d);
  const st = storage();
  if (!st) return;
  const bytes = (s) => (s == null ? 0 : s.length > PERSIST_MAX ? Infinity : enc.encode(s).length);
  const textBytes = bytes(d.text);
  if (sensitive || textBytes > PERSIST_MAX) { st.removeItem(storeKey(pid, path)); return; }
  // 基线放不下就不带：合并时退化为两方对比
  const rec = textBytes + bytes(d.base) > PERSIST_MAX ? { ...d, base: null } : d;
  try { st.setItem(storeKey(pid, path), JSON.stringify(rec)); } catch { st.removeItem(storeKey(pid, path)); }
}

export function dropDraft(pid, path) {
  mem.delete(key(pid, path));
  storage()?.removeItem(storeKey(pid, path));
}

/** 文件改名或移动：草稿跟着走（目录改名时它下面的都换） */
export function moveDrafts(pid, from, to) {
  const st = storage();
  const prefix = `flywhl-ide:${pid}:draft:`;
  const hit = (p) => p === from || p.startsWith(from + "/");
  for (const [k, d] of [...mem]) {
    const [kp, p] = k.split("\u0000");
    if (kp !== pid || !hit(p)) continue;
    mem.delete(k);
    mem.set(key(pid, to + p.slice(from.length)), d);
  }
  if (!st) return;
  for (let i = st.length - 1; i >= 0; i--) {
    const k = st.key(i);
    if (!k?.startsWith(prefix) || !hit(k.slice(prefix.length))) continue;
    const v = st.getItem(k);
    st.removeItem(k);
    st.setItem(prefix + to + k.slice(prefix.length + from.length), v);
  }
}
