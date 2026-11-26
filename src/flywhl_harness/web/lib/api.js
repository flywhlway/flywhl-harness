// HTTP 客户端：同源请求自动带上访问令牌 cookie；错误统一抛出带中文说明的 ApiError。
// 多项目：当前在非默认项目里时，控制面的 /api/… 改走 /api/p/<项目>/…（服务端两处挂的是同一份路由）。
// 项目清单、目录补全、文件变更事件、配置（用户配置对所有项目生效，按 ?project= 指定看哪个项目）是全局接口，不改写；已经写明 /api/p/<项目>/… 的路径（工作台按项目常驻）也不改写。
// 视图照常写 /api/…，切换项目只改这里的前缀。

export class ApiError extends Error {
  /** data 是服务端的错误体：文件接口带机器可读的 code（412 冲突时还有 etag、size），界面按 code 决定怎么提示 */
  constructor(message, status, data = {}) { super(message); this.status = status; this.code = data.code || ""; this.data = data; }
}

let scope = "";
const GLOBAL = /^\/api\/(projects|dirs|events|config|p)(\/|\?|$)/;

/** 切换当前项目：pid 为空表示默认项目（沿用 /api/…） */
export function setScope(pid) { scope = pid ? `/api/p/${encodeURIComponent(pid)}` : ""; }

/** 按当前项目改写接口路径：EventSource、下载链接这类不经过 req() 的地方也要用它 */
export function apiUrl(path) {
  return scope && path.startsWith("/api/") && !GLOBAL.test(path) ? scope + path.slice(4) : path;
}

const isRaw = (b) => b instanceof Blob || b instanceof ArrayBuffer || ArrayBuffer.isView(b);

async function req(method, path, body, { timeout = 30000, signal } = {}) {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), timeout);
  signal?.addEventListener("abort", () => ctl.abort(), { once: true });
  const raw = body != null && isRaw(body);   // 上传：原始字节走 application/octet-stream，不用 multipart
  let r;
  try {
    r = await fetch(apiUrl(path), {
      method,
      headers: body ? { "Content-Type": raw ? "application/octet-stream" : "application/json" } : undefined,
      body: body ? (raw ? body : JSON.stringify(body)) : undefined,
      signal: ctl.signal,
      credentials: "same-origin",
    });
  } catch (e) {
    if (signal?.aborted) throw new ApiError("已取消", 0, { code: "aborted" });
    throw new ApiError(e.name === "AbortError" ? "请求超时，请稍后重试" : "无法连接到 flywhl 服务，请确认服务仍在运行", 0);
  } finally {
    clearTimeout(timer);
  }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) {
    const detail = typeof data.detail === "string" ? data.detail : Array.isArray(data.detail) ? data.detail.map((d) => d.msg).join("；") : "";
    if (r.status === 401) throw new ApiError("访问令牌无效或已失效：请使用启动时打印的链接重新打开", 401);
    throw new ApiError(detail || `请求失败（HTTP ${r.status}）`, r.status, data);
  }
  return data;
}

export const api = {
  get: (p, o) => req("GET", p, null, o),
  post: (p, b, o) => req("POST", p, b || {}, o),
  patch: (p, b, o) => req("PATCH", p, b || {}, o),
  put: (p, b, o) => req("PUT", p, b || {}, o),
  del: (p, o) => req("DELETE", p, null, o),
  /** 下载附件（导出的 Markdown 等）：先取回再保存，出错时给出说明，而不是把浏览器带到一个 JSON 错误页 */
  async download(path, fallbackName) {
    let r;
    try { r = await fetch(apiUrl(path), { credentials: "same-origin" }); }
    catch { throw new ApiError("无法连接到 flywhl 服务，请确认服务仍在运行", 0); }
    if (!r.ok) throw new ApiError(r.status === 401 ? "访问令牌无效或已失效" : `下载失败（HTTP ${r.status}）`, r.status);
    const m = /filename\*=UTF-8''([^;]+)/i.exec(r.headers.get("content-disposition") || "");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(await r.blob());
    a.download = m ? decodeURIComponent(m[1]) : fallbackName;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 4000);
  },
};
