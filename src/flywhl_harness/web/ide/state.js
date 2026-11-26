// 工作台状态：按项目分开、可订阅的小 store。
// localStorage 只存路径与视图状态（布局、展开的目录、打开的标签、最近文件），不存文件内容——内容以服务端为准。
import { store } from "../lib/dom.js";

const LIMITS = { expanded: 300, recent: 50 };

export const DEFAULT_LAYOUT = { side: 260, right: 380, bottom: 240, sideOpen: true, rightOpen: false, bottomOpen: false, sideView: "explorer", navHidden: false };

export function createState(pid) {
  const key = (k) => `flywhl-ide:${pid}:${k}`;
  const data = {
    layout: { ...DEFAULT_LAYOUT, ...store.get(key("layout"), {}) },
    expanded: new Set(store.get(key("expanded"), [])),
    tabs: store.get(key("tabs"), null),            // { groups: [{ tabs: [{path, preview}], active }], activeGroup }
    recent: store.get(key("recent"), []),          // 最近打开的文件，最新的在前
    terms: store.get(key("terms"), null),          // 终端标签与分栏：{ groups: [[tid, tid?]], current, active }，只有 id
  };
  const subs = new Map();
  const timers = {};
  const persist = (k) => {
    clearTimeout(timers[k]);
    timers[k] = setTimeout(() => {
      const v = data[k];
      if (k === "expanded") store.set(key(k), [...v].slice(-LIMITS.expanded));
      else store.set(key(k), v);
    }, 200);
  };
  return {
    pid,
    get: (k) => data[k],
    set(k, v) { data[k] = v; persist(k); for (const fn of subs.get(k) || []) fn(v); },
    /** 就地改（Set、对象）之后调用：保存并通知 */
    touch(k) { persist(k); for (const fn of subs.get(k) || []) fn(data[k]); },
    on(k, fn) { if (!subs.has(k)) subs.set(k, new Set()); subs.get(k).add(fn); return () => subs.get(k).delete(fn); },
    layout(patch) { data.layout = { ...data.layout, ...patch }; persist("layout"); for (const fn of subs.get("layout") || []) fn(data.layout); },
    pushRecent(path) {
      data.recent = [path, ...data.recent.filter((p) => p !== path)].slice(0, LIMITS.recent);
      persist("recent");
    },
    dropRecent(path) { data.recent = data.recent.filter((p) => p !== path && !p.startsWith(path + "/")); persist("recent"); },
  };
}
