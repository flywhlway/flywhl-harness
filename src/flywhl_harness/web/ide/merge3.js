// 行级三方合并（diff3）：保存冲突时，以“上次加载的内容”为基线，把我的修改和磁盘上的修改合在一起。
// 纯函数，不依赖 DOM（浏览器、Node 都能直接 import）。
//
// - 行按“内容 + 行尾”切分：CRLF、文件末尾有没有换行都原样保留。
// - 两边改的是不同位置：都采纳。两边改成了一样：采纳一份。
// - 两边改的位置重叠或紧挨着：算冲突，合并结果里先放“我的版本”，冲突列表交给界面让人逐块决定。
// - 改动太多（编辑距离超过上限）时不再细分，整段当成一处改动，宁可多报冲突也不错合。

/** 按 "\n" 切行，每行带着自己的行尾（"\r\n" 的 "\r" 留在行里） */
export function splitLines(text) {
  const out = [];
  let i = 0;
  while (i < text.length) {
    const j = text.indexOf("\n", i);
    if (j < 0) { out.push(text.slice(i)); break; }
    out.push(text.slice(i, j + 1));
    i = j + 1;
  }
  return out;
}

const MAX_EDITS = 2000;   // Myers 的编辑距离上限：超过就把中间整段当成一处改动

/**
 * 行数组 a → b 的改动块：[{ a0, a1, b0, b1 }]，表示 a[a0:a1] 换成了 b[b0:b1]（两边都可能为空）。
 * 先去掉公共前后缀，中间用 Myers O(ND)。
 */
export function diffLines(a, b) {
  let pre = 0;
  while (pre < a.length && pre < b.length && a[pre] === b[pre]) pre++;
  let suf = 0;
  while (suf < a.length - pre && suf < b.length - pre && a[a.length - 1 - suf] === b[b.length - 1 - suf]) suf++;
  const A = a.slice(pre, a.length - suf), B = b.slice(pre, b.length - suf);
  if (!A.length && !B.length) return [];
  if (!A.length || !B.length) return [{ a0: pre, a1: pre + A.length, b0: pre, b1: pre + B.length }];
  // 行内容换成整数，比较更快
  const ids = new Map();
  const id = (s) => { let v = ids.get(s); if (v === undefined) { v = ids.size; ids.set(s, v); } return v; };
  const x = Int32Array.from(A, id), y = Int32Array.from(B, id);
  const pairs = myers(x, y);
  if (!pairs) return [{ a0: pre, a1: pre + A.length, b0: pre, b1: pre + B.length }];
  const hunks = [];
  let i = 0, j = 0;
  for (const [pi, pj] of [...pairs, [A.length, B.length]]) {
    if (pi > i || pj > j) hunks.push({ a0: pre + i, a1: pre + pi, b0: pre + j, b1: pre + pj });
    i = pi + 1;
    j = pj + 1;
  }
  return hunks;
}

/** Myers 最短编辑脚本，返回匹配上的 [i, j] 对（升序）；编辑距离超过上限时返回 null */
function myers(a, b) {
  const n = a.length, m = b.length, max = n + m, off = max + 1;
  const v = new Int32Array(2 * max + 3);
  const trace = [];
  for (let d = 0; d <= Math.min(max, MAX_EDITS); d++) {
    for (let k = -d; k <= d; k += 2) {
      let x0 = (k === -d || (k !== d && v[off + k - 1] < v[off + k + 1])) ? v[off + k + 1] : v[off + k - 1] + 1;
      let y0 = x0 - k;
      while (x0 < n && y0 < m && a[x0] === b[y0]) { x0++; y0++; }
      v[off + k] = x0;
      if (x0 >= n && y0 >= m) {
        trace.push(v.slice(off - d, off + d + 1));
        return backtrack(trace, n, m);
      }
    }
    trace.push(v.slice(off - d, off + d + 1));   // 第 d 步结束时 k ∈ [-d, d] 的最远 x
  }
  return null;
}

function backtrack(trace, n, m) {
  const pairs = [];
  let x = n, y = m;
  for (let d = trace.length - 1; d > 0; d--) {
    const prev = trace[d - 1];
    const get = (k) => prev[k + d - 1];
    const k = x - y;
    const down = k === -d || (k !== d && get(k - 1) < get(k + 1));   // 上一步是插入（y+1）还是删除（x+1）
    const pk = down ? k + 1 : k - 1;
    const px = get(pk), py = px - pk;
    const sx = down ? px : px + 1, sy = down ? py + 1 : py;
    while (x > sx && y > sy) { x--; y--; pairs.push([x, y]); }
    x = px;
    y = py;
  }
  while (x > 0 && y > 0) { x--; y--; pairs.push([x, y]); }
  return pairs.reverse();
}

const same = (p, q) => p.length === q.length && p.every((s, i) => s === q[i]);

/**
 * 三方合并。返回 { text, conflicts: [{ line, base, mine, theirs }], merged }：
 *   text：合并结果（冲突处放我的版本）；line：冲突在 text 里的起始行（从 1 开始）；merged：自动采纳了几处磁盘上的改动。
 */
export function merge3(base, mine, theirs) {
  const B = splitLines(base), M = splitLines(mine), T = splitLines(theirs);
  const hunks = [
    ...diffLines(B, M).map((h) => ({ ...h, side: "mine" })),
    ...diffLines(B, T).map((h) => ({ ...h, side: "theirs" })),
  ].sort((p, q) => p.a0 - q.a0 || p.a1 - q.a1);
  const out = [], conflicts = [];
  let pos = 0, merged = 0, i = 0;
  while (i < hunks.length) {
    let lo = hunks[i].a0, hi = hunks[i].a1;
    const group = [hunks[i++]];
    while (i < hunks.length && hunks[i].a0 <= hi) {   // 重叠或紧挨着：一起处理
      hi = Math.max(hi, hunks[i].a1);
      group.push(hunks[i++]);
    }
    out.push(...B.slice(pos, lo));
    const side = (name, L) => {   // 这一侧在基线 [lo, hi) 上的样子
      const res = [];
      let p = lo;
      for (const h of group) {
        if (h.side !== name) continue;
        res.push(...B.slice(p, h.a0), ...L.slice(h.b0, h.b1));
        p = h.a1;
      }
      res.push(...B.slice(p, hi));
      return res;
    };
    const hasMine = group.some((h) => h.side === "mine"), hasTheirs = group.some((h) => h.side === "theirs");
    const m = side("mine", M), t = side("theirs", T);
    if (!hasTheirs || same(m, t)) out.push(...m);
    else if (!hasMine) { out.push(...t); merged++; }
    else {
      conflicts.push({ line: out.length + 1, base: B.slice(lo, hi).join(""), mine: m.join(""), theirs: t.join("") });
      out.push(...m);
    }
    pos = hi;
  }
  out.push(...B.slice(pos));
  return { text: out.join(""), conflicts, merged };
}
