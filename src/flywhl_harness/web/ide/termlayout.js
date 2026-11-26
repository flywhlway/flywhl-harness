// 集成终端的标签与分栏布局在刷新后恢复（纯函数，node 单测直接导入）。
// 本地只存终端 id 的排列（flywhl-ide:<pid>:terms），不存输出；终端本身以服务端列表为准：
// 已经回收的 id 丢掉，布局里没有的终端各占一个标签接在后面。

/**
 * list：服务端 GET /terms 的结果（[{ tid, ... }]，按创建时间排序）。
 * saved：上次保存的 { groups: [[tid, tid?], ...], current, active }，可以是 null 或坏数据。
 * 返回 { groups: [[info, info?], ...], current（标签下标，没有终端时是 -1）, active（当前标签里的栏） }。
 */
export function arrangeTerminals(list, saved) {
  const byId = new Map((Array.isArray(list) ? list : []).map((t) => [t.tid, t]));
  const used = new Set();
  const groups = [];
  let current = -1, active = 0;
  const savedGroups = Array.isArray(saved?.groups) ? saved.groups : [];
  savedGroups.forEach((ids, i) => {
    if (!Array.isArray(ids)) return;
    const panes = [];
    for (const id of ids) {
      if (panes.length < 2 && typeof id === "string" && byId.has(id) && !used.has(id)) { used.add(id); panes.push(byId.get(id)); }
    }
    if (!panes.length) return;
    if (i === saved.current) {
      current = groups.length;
      active = Math.max(0, Math.min(Number.isInteger(saved.active) ? saved.active : 0, panes.length - 1));
    }
    groups.push(panes);
  });
  for (const t of byId.values()) if (!used.has(t.tid)) groups.push([t]);
  if (current < 0 && groups.length) { current = groups.length - 1; active = 0; }
  return { groups, current, active };
}

/** 面板当前的排列，存进本地（只有 id） */
export function layoutOf(groups, current) {
  return { groups: groups.map((g) => g.panes.map((v) => v.tid)), current: groups.indexOf(current), active: current?.active || 0 };
}
