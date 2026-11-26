// 配置表单的取值转换：输入框里的文字 ↔ 配置值、展示文字、改动统计。纯函数，不碰 DOM，便于单测。
// 约定：输入框留空 = 不设置（沿用默认值或更低一层的配置），不是“设成空值”。

export const MASK = "<已隐藏>";
export const SOURCE = { default: "默认", user: "用户配置", project: "项目配置", env: "环境变量", cli: "命令行" };

/** 稳定序列化：对象按键排序，用来比较两个配置值是否相同 */
function canon(v) {
  if (Array.isArray(v)) return `[${v.map(canon).join(",")}]`;
  if (v && typeof v === "object") return `{${Object.keys(v).sort().map((k) => `${JSON.stringify(k)}:${canon(v[k])}`).join(",")}}`;
  return JSON.stringify(v ?? null);
}
export const same = (a, b) => canon(a) === canon(b);

/** 两份 {点分路径: 值} 之间改了哪些键 */
export function diffKeys(a, b) {
  return [...new Set([...Object.keys(a), ...Object.keys(b)])].filter((k) => !(k in a && k in b && same(a[k], b[k]))).sort();
}

/** 配置值 → 输入框里的文字 */
export function toText(f, v) {
  if (v === undefined || v === null) return "";
  if (f.kind === "list") return v.join("\n");
  if (f.kind === "json") return JSON.stringify(v, null, 2);
  if (f.kind === "bool") return v ? "true" : "false";
  return String(v);
}

function range(f, n) {
  if (f.lo != null && (f.lo_open ? n <= f.lo : n < f.lo)) return { error: f.lo_open ? `要大于 ${f.lo}` : `不能小于 ${f.lo}` };
  if (f.hi != null && n > f.hi) return { error: `不能大于 ${f.hi}` };
  return { value: n };
}

/** 输入框里的文字 → { value } | { unset: true } | { error } */
export function parseText(f, text) {
  const t = String(text ?? "");
  if (!t.trim()) return { unset: true };
  const s = t.trim();
  switch (f.kind) {
    case "int":
      return /^-?\d+$/.test(s) ? range(f, Number(s)) : { error: "请输入整数" };
    case "float":
      return /^-?(\d+\.?\d*|\.\d+)(e[-+]?\d+)?$/i.test(s) && Number.isFinite(Number(s)) ? range(f, Number(s)) : { error: "请输入数字" };
    case "bool":
      return s === "true" ? { value: true } : s === "false" ? { value: false } : { error: "只能是开或关" };
    case "enum":
      return (f.choices || []).includes(s) ? { value: s } : { error: `可选：${(f.choices || []).filter((c) => c != null).join("、")}` };
    case "list": {
      const items = t.split("\n").map((x) => x.trim()).filter(Boolean);
      const bad = f.choices?.length ? items.filter((x) => !f.choices.includes(x)) : [];
      return bad.length ? { error: `不认识：${bad.join("、")}（可选：${f.choices.join("、")}）` } : { value: items };
    }
    case "json": {
      let v;
      try { v = JSON.parse(s); } catch (e) { return { error: `JSON 格式不对：${e.message}` }; }
      const want = Array.isArray(f.default) ? "array" : "object";
      const got = Array.isArray(v) ? "array" : v === null ? "null" : typeof v;
      return got === want ? { value: v } : { error: want === "array" ? "要写成数组 [ … ]" : "要写成对象 { … }" };
    }
    case "text":
      return { value: t };   // 提示词保留首尾空白与换行
    default:
      return { value: s };
  }
}

const NONE = { "budget.max_total_tokens": "不限", "budget.max_cost_usd": "不限", "budget.max_wall_seconds": "不限",
  "context.context_window": "按模型表", model: "供应商默认模型", temperature: "供应商默认", thinking: "供应商默认",
  reasoning_effort: "供应商默认", base_url: "供应商默认地址", api_key_env: "供应商默认变量" };

/** 配置值的简短展示（生效值一栏） */
export function display(f, v) {
  if (v === undefined || v === null || v === "") return NONE[f.key] || "未设置";
  if (f.kind === "bool") return v ? "开" : "关";
  if (f.kind === "list") return v.length ? v.join("、") : "（空）";
  if (f.kind === "json") {
    const n = Array.isArray(v) ? v.length : Object.keys(v).length;
    return n ? (Array.isArray(v) ? `${n} 项` : Object.keys(v).join("、")) : "（空）";
  }
  if (f.kind === "secret") return MASK;
  const s = String(v);
  return s.length > 60 ? s.slice(0, 60) + "…" : s;
}

/** 来源链里最后（优先级最高）的一层 */
export const sourceOf = (sources, key) => (sources?.[key] || ["default"]).at(-1);

/** 筛选：按名字、键名、说明匹配，不分大小写 */
export function matches(f, q) {
  const s = q.trim().toLowerCase();
  return !s || [f.key, f.label, f.help].some((x) => String(x || "").toLowerCase().includes(s));
}

/** 冲突后的重做：在别处保存的新版本上重放这里改过的键 */
export function rebase(oldUser, draft, newUser) {
  const out = { ...newUser };
  for (const k of diffKeys(oldUser, draft)) {
    if (k in draft) out[k] = draft[k]; else delete out[k];
  }
  return out;
}
