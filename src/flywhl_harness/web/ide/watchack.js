// 订阅回执：让“先读内容、后订阅”之间的磁盘改动不被漏掉。
//
// 页面先列目录、读文件，再把想看的范围报给服务端；订阅生效之前的改动没有事件。
// 所以每次声明范围（events.js 的 watch()）都拿一个递增的版本号和一个 Promise：
// 包含这次声明的订阅在服务端生效后 Promise 兑现，调用方这时把刚纳入订阅的目录和文件再核对一遍。
// 多标签页时订阅由“主”统一提交，它在回执里带上各标签页的声明已经算到哪个版本。
const MAX_WAITERS = 500;

export class Acks {
  constructor() {
    this.seq = 0;
    this.waiters = [];   // { pid, seq, resolve }
  }

  /** 声明变了：返回 { seq, promise }。promise 兑现为 true；服务端没等到监听就绪、或者等的人太多被挤掉时为 false */
  next(pid) {
    const seq = ++this.seq;
    let resolve;
    const promise = new Promise((r) => { resolve = r; });
    this.waiters.push({ pid, seq, resolve });
    // 订阅一直提交不上去（服务停了）时不让等待无限堆积：最早的先放掉
    while (this.waiters.length > MAX_WAITERS) this.waiters.shift().resolve(false);
    return { seq, promise };
  }

  /** 项目 pid 的订阅已经生效，其中包含到 seq 为止的声明 */
  settle(pid, seq, ok = true) {
    const rest = [];
    for (const w of this.waiters) {
      if (w.pid === pid && w.seq <= seq) w.resolve(ok);
      else rest.push(w);
    }
    this.waiters = rest;
  }

  pending(pid) { return this.waiters.filter((w) => w.pid === pid).length; }
}

/** next 里有而 prev（Set）里没有的：刚纳入订阅、还没核对过的 */
export function added(prev, next) {
  return next.filter((x) => !prev.has(x));
}

/** 核对一个打开着的文件：磁盘上现在的 stat 和打开时的对不上，就当作一次变更。没变返回 null */
export function diskChange(path, opened, now) {
  if (!now) return { path, kind: "removed" };
  if (!opened || opened.mtime_ns !== now.mtime_ns || opened.size !== now.size) return { path, kind: "modified", size: now.size, mtime_ns: now.mtime_ns };
  return null;
}
