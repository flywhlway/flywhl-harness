// 快速打开的模糊匹配：子序列匹配，命中路径段开头、驼峰边界、连续字符时加分；能在文件名里匹配完的，分数翻倍；最近用过的再加权。
// 不依赖 DOM，主线程和 Worker 都能用。5 万条路径每次按键要在 30ms 内算完：先用子序列快速淘汰，只给命中的算分，
// 只保留前 limit 名（不整体排序）；查询是上一次的延长时，只在上一次命中的里面找。

const SEP = new Set([47, 95, 45, 46, 32]);   // / _ - . 空格

/** 预处理：小写、文件名起点。返回的数组可以反复搜索 */
export function prepare(list) {
  return list.map((path) => ({ path, lower: path.toLowerCase(), name: path.lastIndexOf("/") + 1 }));
}

function isSubseq(q, s, from) {
  let j = 0;
  for (let i = from; i < s.length && j < q.length; i++) if (s.charCodeAt(i) === q.charCodeAt(j)) j++;
  return j === q.length;
}

/** 在 s[from:] 里给 q 找一组位置并打分：先正向找到最早的结尾，再反向收紧成最短的窗口，然后逐字加分 */
function scoreAt(q, item, from) {
  const s = item.lower, orig = item.path;
  let j = 0, end = -1;
  for (let i = from; i < s.length; i++) if (s.charCodeAt(i) === q.charCodeAt(j) && ++j === q.length) { end = i; break; }
  if (end < 0) return null;
  let start = end;
  j = q.length - 1;
  for (let i = end; i >= from; i--) if (s.charCodeAt(i) === q.charCodeAt(j)) { start = i; if (--j < 0) break; }
  const pos = [];
  let score = 0, prev = -2;
  j = 0;
  for (let i = start; i <= end && j < q.length; i++) {
    if (s.charCodeAt(i) !== q.charCodeAt(j)) continue;
    let bonus = 1;
    const pc = i > 0 ? s.charCodeAt(i - 1) : 47;
    if (i === from || pc === 47) bonus += 9;                       // 路径段开头
    else if (SEP.has(pc)) bonus += 7;                               // _ - . 后面
    else if (orig[i] !== s[i] && orig[i - 1] === s[i - 1]) bonus += 7;   // 驼峰边界：前一个小写、这个大写
    if (prev === i - 1) bonus += 5;                                 // 连续
    else if (prev >= 0) score -= Math.min(3, (i - prev - 1) * 0.2);  // 跳过的字符
    score += bonus;
    pos.push(i);
    prev = i;
    j++;
  }
  score -= (end - start + 1 - q.length) * 0.05;
  return { score, pos };
}

function scoreItem(q, item) {
  if (item.lower.length - item.name >= q.length && isSubseq(q, item.lower, item.name)) {
    const r = scoreAt(q, item, item.name);
    if (r) { r.score *= 2; r.score += item.name === 0 ? 0 : 1; return r; }
  }
  const r = scoreAt(q, item, 0);
  return r;
}

let cache = { items: null, q: "", hits: null };

/**
 * items：prepare() 的结果；recent：路径 → 名次（0 最近）。返回 [{ path, score, pos }]，最多 limit 条。
 * 查询里的空格忽略（"src app" 等同 "srcapp"），大小写不敏感。
 */
export function search(items, query, { limit = 50, recent = null } = {}) {
  const q = query.toLowerCase().replace(/\s+/g, "");
  if (!q) return [];
  const base = cache.items === items && cache.q && q.startsWith(cache.q) ? cache.hits : items;
  const hits = [];
  const top = [];
  let min = -Infinity;
  for (let k = 0; k < base.length; k++) {
    const it = base[k];
    if (it.lower.length < q.length || !isSubseq(q, it.lower, 0)) continue;
    hits.push(it);
    const r = scoreItem(q, it);
    if (!r) continue;
    const rank = recent?.get(it.path);
    let score = r.score + (rank != null ? Math.max(0, 12 - rank * 0.25) : 0) - it.path.length * 0.01;
    if (top.length >= limit && score <= min) continue;
    const entry = { path: it.path, score, pos: r.pos };
    let lo = 0, hi = top.length;   // 按分数降序插入（二分）
    while (lo < hi) { const mid = (lo + hi) >> 1; if (top[mid].score >= score) lo = mid + 1; else hi = mid; }
    top.splice(lo, 0, entry);
    if (top.length > limit) top.pop();
    min = top.length >= limit ? top[top.length - 1].score : -Infinity;
  }
  cache = { items, q, hits };
  return top;
}

/** “路径:行号” 或 “:行号” */
export function parseQuery(raw) {
  const m = /^(.*?)(?::(\d+)(?::(\d+))?)?\s*$/.exec(raw.trim());
  return { text: m[1], line: m[2] ? +m[2] : null, col: m[3] ? +m[3] : null };
}
