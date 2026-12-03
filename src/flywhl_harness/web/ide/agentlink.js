// 工作台与 agent 会话的联动里不碰 DOM 的部分（node 单测直接导入）：
// - agent 活动标记：会话视图（整页或工作台右栏）把 Run SSE 里 write / edit 的 tool_start、tool_end 发到这里，
//   对应项目的工作台订阅后给文件树的行和编辑器标签打标记。只在内存里，刷新页面就没了；
// - @文件补全的触发判断与插入格式（只插入文本引用，不带文件内容）；
// - ⌘L 发送选区的代码块格式；
// - “粘贴到终端”的命令检查：多行、控制字符、不可见的格式字符一律拒绝。

const WRITERS = new Set(["write", "edit"]);
export const EDITING_MAX = 120_000;   // 收不到 tool_end（视图在半路被关掉）时，“正在修改”最多保留这么久
export const EDITED_FOR = 90_000;     // 改完以后“刚修改过”的标记保留这么久

const bus = new Set();
/** 订阅所有项目的 agent 文件活动；返回取消订阅的函数 */
export function onAgentActivity(fn) { bus.add(fn); return () => bus.delete(fn); }

/**
 * 会话视图收到 Run 事件时调用。phase：start（tool_start）、end（tool_end）、run_end。
 * 只转发 write / edit：路径在 tool_start 的 args.path（模型写的原样），tool_end 的 details.path（工作区相对路径，以它为准）。
 */
export function agentEvent(pid, sid, phase, d = {}) {
  if (!pid) return;
  if (phase !== "run_end" && !WRITERS.has(d.name)) return;
  const ev = { pid, sid, phase, call: d.call_id || null, path: null, ok: true };
  if (phase === "start") ev.path = d.args?.path ?? null;
  else if (phase === "end") {
    const det = d.details || d.message?.details || {};
    ev.path = det.path ?? null;
    ev.ok = !(d.is_error ?? d.message?.is_error);
  }
  for (const fn of bus) {
    try { fn(ev); } catch (e) { console.error("agent 活动订阅出错", e); }
  }
}

/** 把模型写的路径归一成项目内的相对路径；在项目外、写法可疑时返回 null（不标记总比标错好） */
export function relPath(root, p) {
  if (typeof p !== "string" || !p || p.includes("\0") || p.startsWith("~")) return null;
  let s = p;
  if (s.startsWith("/")) {
    const r = String(root || "").replace(/\/+$/, "");
    if (!r || !s.startsWith(r + "/")) return null;
    s = s.slice(r.length + 1);
  }
  const out = [];
  for (const seg of s.split("/")) {
    if (!seg || seg === ".") continue;
    if (seg === "..") { if (!out.length) return null; out.pop(); }
    else out.push(seg);
  }
  return out.length ? out.join("/") : null;
}

/**
 * 一个项目的 agent 活动：path → { state: "editing" | "edited", sid }。
 * 目录本身不单独记，markOf(目录) 在它下面有标记时返回 "inside"（折叠着的目录也看得出来）。
 */
export class AgentActivity {
  constructor(pid, root, { now = () => Date.now(), timers = globalThis } = {}) {
    this.pid = pid;
    this.root = root;
    this.now = now;
    this.timers = timers;
    this.calls = new Map();     // call_id → { path, prev }
    this.marks = new Map();     // path → { state, sid, until, timer }
    this.dirs = new Map();      // 目录 → 下面有几条标记
    this.listeners = new Set();
    this.off = onAgentActivity((ev) => { if (ev.pid === this.pid) this.apply(ev); });
  }

  onChange(fn) { this.listeners.add(fn); return () => this.listeners.delete(fn); }

  apply(ev) {
    if (ev.phase === "start") {
      const path = relPath(this.root, ev.path);
      if (!path) return;
      const cur = this.marks.get(path);
      this.calls.set(ev.call, { path, prev: cur?.state === "edited" ? cur : null });
      this.set(path, "editing", ev.sid, EDITING_MAX);
    } else if (ev.phase === "end") {
      const c = this.calls.get(ev.call);
      this.calls.delete(ev.call);
      const path = relPath(this.root, ev.path) || c?.path;
      if (c && path && c.path !== path) this.clear(c.path);   // 开始时的写法和最后落盘的路径不同：以落盘的为准
      if (!path) return;
      if (ev.ok) this.set(path, "edited", ev.sid, EDITED_FOR);
      else if (c?.prev) this.set(path, "edited", c.prev.sid, Math.max(0, c.prev.until - this.now()));
      else if (this.marks.get(path)?.state === "editing") this.clear(path);
    } else if (ev.phase === "run_end") {
      const gone = [];
      for (const [p, m] of this.marks) if (m.sid === ev.sid && m.state === "editing") gone.push(p);
      for (const p of gone) this.clear(p);
    }
  }

  set(path, state, sid, ttl) {
    const old = this.marks.get(path);
    if (old) this.timers.clearTimeout(old.timer);
    const timer = this.timers.setTimeout(() => this.clear(path), ttl);
    this.marks.set(path, { state, sid, until: this.now() + ttl, timer });
    if (!old) this.countDirs(path, 1);
    this.emit(path);
  }

  clear(path) {
    const m = this.marks.get(path);
    if (!m) return;
    this.timers.clearTimeout(m.timer);
    this.marks.delete(path);
    this.countDirs(path, -1);
    this.emit(path);
  }

  countDirs(path, d) {
    for (let i = path.lastIndexOf("/"); i > 0; i = path.lastIndexOf("/", i - 1)) {
      const dir = path.slice(0, i);
      const n = (this.dirs.get(dir) || 0) + d;
      if (n > 0) this.dirs.set(dir, n); else this.dirs.delete(dir);
    }
  }

  /** "editing" / "edited"（文件）、"inside"（目录下面有）、null */
  markOf(path) {
    const m = this.marks.get(path);
    if (m) return m.state;
    return this.dirs.has(path) ? "inside" : null;
  }

  emit(path) { for (const fn of this.listeners) fn(path); }

  dispose() {
    this.off();
    for (const m of this.marks.values()) this.timers.clearTimeout(m.timer);
    this.marks.clear();
    this.dirs.clear();
    this.listeners.clear();
  }
}

/** 文件树的行、编辑器标签上的标记（HTML 片段，文字是固定的）：正在修改（动画点）、刚修改过（实心点）、目录下面有（空心点） */
/** decorative：外层元素的 aria-label 已经带上这段说明（编辑器标签），标记本身对读屏隐藏，免得名称和可见内容对不上 */
export function agentBadge(mark, { decorative = false } = {}) {
  const text = { editing: "agent 正在修改", edited: "agent 刚修改过", inside: "里面有 agent 刚修改的文件" }[mark];
  if (!text) return "";
  const a11y = decorative ? `aria-hidden="true"` : `role="img" aria-label="${text}"`;
  return `<span class="wb-agent ${mark}" ${a11y} data-tip="${text}"></span>`;
}

// ====================================================================== @文件
// 前一个字符是这些（或者在开头）时，@ 才算开始引用文件；邮箱、装饰器里的 @ 不弹补全
const MENTION_LEAD = /[\s([{"'“‘（【《，。；：、！？,;:]/;

/** 光标前如果正在输入 @引用，返回 { start（@ 的位置）, query }；否则 null */
export function mentionAt(value, caret) {
  const head = value.slice(0, caret);
  const at = head.lastIndexOf("@");
  if (at < 0) return null;
  if (at > 0 && !MENTION_LEAD.test(head[at - 1])) return null;
  const query = head.slice(at + 1);
  if (/[\s`@]/.test(query) || query.length > 200) return null;
  return { start: at, query };
}

/** 插入到输入框里的引用：@路径 加一个空格；路径里有空白时用反引号括起来 */
export function formatMention(path) {
  return /\s/.test(path) && !path.includes("`") ? `@\`${path}\` ` : `@${path} `;
}

// ====================================================================== ⌘L 发送选区
/** 选区代码块：```<语言> <路径>:L10-L20。正文里有 ``` 时用更长的围栏，免得提前闭合 */
export function selectionBlock({ path, lang = "", text, from, to }) {
  const range = from === to ? `L${from}` : `L${from}-L${to}`;
  let fence = "```";
  while (text.includes(fence)) fence += "`";
  const body = text.endsWith("\n") ? text : text + "\n";
  return `${fence}${lang ? lang + " " : ""}${path}:${range}\n${body}${fence}\n`;
}

// ====================================================================== 粘贴到终端
// 目标：确认框里看到的就是真正粘贴进去的。所以按 Unicode 类别拒绝，而不是列举几个“危险字符”：
// - 控制字符：C0（含 Tab：没开括号粘贴的 shell 会把它当补全键）、DEL、C1；
// - 普通空格以外的空白（不换行空格、全角空格……）：看起来是空格，shell 却当成文字的一部分；
// - 看不见或会改变显示的字符：格式字符 Cf（零宽、双向文本控制、BOM、软连字符、标签字符）、
//   默认可忽略的字符（变体选择符、谚文填充符）、行 / 段分隔符、私用区、未分配码位、孤立代理项。
// 剩下的非 ASCII 字符（中文、希伯来文等）允许，但确认框会按码位逐个列出（revealNonAscii），
// 防止形近字和从右到左的文字让显示顺序和实际顺序不一致。
const CONTROL = /[\u0000-\u001f\u007f-\u009f]/;
const ODD_SPACE = /(?! )\p{Zs}/u;
const INVISIBLE = /[\p{Cf}\p{Zl}\p{Zp}\p{Co}\p{Cn}\p{Cs}\p{Default_Ignorable_Code_Point}\p{Bidi_Control}]/u;

/** 返回拒绝的原因；可以粘贴时返回空串 */
export function pasteRefusal(cmd) {
  if (typeof cmd !== "string" || !cmd.trim()) return "命令是空的";
  if (/[\r\n]/.test(cmd)) return "命令有多行：粘贴进终端时换行会让它直接执行，只能粘贴单行命令";
  if (CONTROL.test(cmd)) return "命令里有控制字符（比如 ESC、Tab），可能改变终端的行为，不能粘贴";
  if (ODD_SPACE.test(cmd)) return "命令里有不是普通空格的空白（比如不换行空格、全角空格）：看起来是空格，shell 却当成文字";
  if (INVISIBLE.test(cmd)) return "命令里有看不见的字符（零宽字符、双向文本控制符、变体选择符等），确认框里看到的可能和真正粘贴的不一样";
  if (cmd.length > 4000) return "命令太长（超过 4000 个字符），请复制后自己粘贴";
  return "";
}

/**
 * 命令里有非 ASCII 字符时，拆成片段给确认框逐个标出码位：ASCII 连续段是字符串，非 ASCII 字符是码位数字。
 * 全是 ASCII 时返回 null。用片段而不是拼成 "\u{...}" 文本，免得和命令里本来就写着的 \u{...} 混淆。
 */
export function revealNonAscii(cmd) {
  if (!/[^\x20-\x7e]/.test(cmd)) return null;
  const parts = [];
  for (const ch of cmd) {
    const cp = ch.codePointAt(0);
    if (cp >= 0x20 && cp <= 0x7e) {
      if (typeof parts.at(-1) === "string") parts[parts.length - 1] += ch;
      else parts.push(ch);
    } else parts.push(cp);
  }
  return parts;
}

/** 码位的写法：U+4F60 */
export const codePoint = (cp) => "U+" + cp.toString(16).toUpperCase().padStart(4, "0");
