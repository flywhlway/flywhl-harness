// 文件接口的客户端：工作台按项目常驻，所以一律写明 /api/p/<项目>/fs/…（不跟着当前项目的前缀走）。
// 错误是 ApiError：status、code（not_found / sensitive / conflict …）和服务端错误体 data。
import { api, ApiError } from "../lib/api.js";

/** 把参数拼成查询串：null / undefined / false 不带，true 写成 1 */
export function qs(params) {
  const u = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v != null && v !== false) u.set(k, v === true ? "1" : String(v));
  return u.toString();
}

export function fsApi(pid) {
  const base = `/api/p/${encodeURIComponent(pid)}/fs`;
  const get = (op, params, opts) => api.get(`${base}/${op}?${qs(params)}`, opts);
  return {
    pid,
    base,
    /** opts.gitDir === false：不列 .git（文件树默认） */
    list: (path, cursor = null, opts = {}) => get("list", { path, cursor, limit: 500, git_dir: opts.gitDir === false ? 0 : null }, opts),
    /** 项目 git 仓库里未提交的改动：{ git, files: {路径: "M"|"A"|"U"|"D"|"C"}, untracked_dirs, truncated, skipped? } */
    gitStatus: () => api.get(`${base}/git-status`, { timeout: 20000 }),
    stat: (path, reveal = false) => get("stat", { path, reveal }),
    read: (path, { offset, length, reveal, at } = {}, opts) => get("read", { path, offset, length, reveal, at }, opts),
    files: () => api.get(`${base}/files`, { timeout: 60000 }),
    search: (params, opts) => get("search", params, { timeout: 30000, ...opts }),
    diff: (path, against) => get("diff", { path, against }),
    /** 改动过这个文件的快照（新的在前）：{ path, snapshots: [{ sha, ts, message }] } */
    history: (path, limit = 30) => get("history", { path, limit }),
    /** 原始字节的地址：图片、音视频、PDF 直接用它当 src；download=1 让浏览器保存 */
    rawUrl: (path, { download, reveal, render } = {}) => `${base}/raw?${qs({ path, download, reveal, render })}`,
    zipUrl: (path) => `${base}/zip?${qs({ path })}`,
    write: (path, text, baseEtag, extra = {}) => api.put(`${base}/write`, { path, text, base_etag: baseEtag, ...extra }),
    mkdir: (path) => api.post(`${base}/mkdir`, { path }),
    create: (path) => api.post(`${base}/create`, { path }),
    rename: (path, to, overwrite = false) => api.post(`${base}/rename`, { path, to, overwrite }),
    move: (paths, to, overwrite = false) => api.post(`${base}/move`, { paths, to, overwrite }),
    copy: (paths, to, overwrite = false) => api.post(`${base}/copy`, { paths, to, overwrite }),
    remove: (paths) => api.post(`${base}/delete`, { paths }),
    trash: () => api.get(`${base}/trash`),
    restore: (trashId, conflict = "rename") => api.post(`${base}/trash/restore`, { trash_id: trashId, conflict }),
    purge: (trashId) => api.post(`${base}/trash/purge`, { trash_id: trashId }),
    upload: (path, blob, overwrite = false) => api.put(`${base}/upload?${qs({ path, overwrite })}`, blob, { timeout: 120000 }),
    /** 读前 n 个字节（十六进制预览）：用 Range，不把整个二进制文件拉下来 */
    async head(path, n = 4096, reveal = false) {
      let r;
      try { r = await fetch(`${base}/raw?${qs({ path, reveal })}`, { headers: { Range: `bytes=0-${n - 1}` }, credentials: "same-origin" }); }
      catch { throw new ApiError("无法连接到 flywhl 服务", 0); }
      if (!r.ok && r.status !== 206) throw new ApiError(`读取失败（HTTP ${r.status}）`, r.status);
      return new Uint8Array(await r.arrayBuffer()).slice(0, n);
    },
  };
}

/** 路径工具：一律是相对项目根、/ 分隔，根是 "" */
export const paths = {
  parent: (p) => (p.includes("/") ? p.slice(0, p.lastIndexOf("/")) : ""),
  name: (p) => p.slice(p.lastIndexOf("/") + 1),
  join: (dir, name) => (dir ? `${dir}/${name}` : name),
  ext: (p) => { const n = p.slice(p.lastIndexOf("/") + 1); const i = n.lastIndexOf("."); return i > 0 ? n.slice(i + 1).toLowerCase() : ""; },
  /** p 是否就是 dir 或在 dir 里面 */
  within: (p, dir) => !dir || p === dir || p.startsWith(dir + "/"),
  ancestors(p) { const out = []; let d = this.parent(p); while (d) { out.unshift(d); d = this.parent(d); } return out; },
  /** Markdown 里的相对地址 → 项目内路径；越过根或带协议时返回 null */
  resolve(fromDir, rel) {
    if (/^[a-z][\w+.-]*:/i.test(rel) || rel.startsWith("//") || rel.startsWith("#")) return null;
    let s = rel.split(/[?#]/)[0];
    try { s = decodeURIComponent(s); } catch { /* 保留原样 */ }
    const parts = s.startsWith("/") ? [] : fromDir ? fromDir.split("/") : [];
    for (const seg of s.split("/")) {
      if (!seg || seg === ".") continue;
      if (seg === "..") { if (!parts.length) return null; parts.pop(); } else parts.push(seg);
    }
    return parts.join("/") || null;
  },
};
