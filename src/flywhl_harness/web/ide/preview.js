// 标签页里的查看器：按类型选预览方式。
//   图片（适配窗口 / 100%、棋盘格背景、尺寸）· SVG（<img> 显示，可看源码）· PDF（iframe 指向 /raw）· 音视频（原生控件）
//   CSV/TSV（RFC 4180，≤5MB，虚拟行、表头固定）· JSON（≤5MB，可折叠的虚拟树，解析失败退回文本）
//   Markdown（md.js 渲染，可切源码）· HTML（默认源码，可切沙箱渲染）· 文本与代码（CodeMirror）
//   5–50MB 文本分段只读 · >50MB 只给信息和下载 · 二进制前 4KB 十六进制 · 敏感文件：deny 不打开，ask 先遮住、确认后才读
//
// 能按文本保存的（UTF-8、≤5MB、不在 .git 里）用可编辑的编辑器，内容属于 TextDoc（doc.js），两栏打开同一文件时共用；
// Markdown、表格、JSON 的渲染视图也用缓冲区里的内容（没保存的修改也看得到）。
// 保存冲突时查看器顶部出现冲突条：对比并合并 / 用我的版本覆盖 / 放弃我的修改。
// ctx.snap 不为空时是快照对比标签：快照里的版本对照磁盘上的当前版本，只读。
//
// 查看器接口：{ el, kind, ready, reload(), gotoLine?(line, col, len), focus(), dispose(), setDeleted(bool), save(), openHistory() }
import { esc, h } from "../lib/dom.js";
import { icon } from "../lib/icons.js";
import { snapLabel } from "../lib/meta.js";
import { announce, confirmDialog, openMenu, toast } from "../lib/ui.js";
import { md } from "../md.js";
import { paths } from "./fsapi.js";
import { readOnlyView } from "./cm.js";
import { mergeView, snapshotDiff } from "./diffview.js";
import { getDraft } from "./drafts.js";
import { editorView } from "./editor.js";

const IMAGE = new Set(["png", "jpg", "jpeg", "gif", "webp", "avif", "bmp", "ico"]);
const AUDIO = new Set(["mp3", "wav", "ogg", "oga", "m4a", "flac", "aac", "opus"]);
const VIDEO = new Set(["mp4", "m4v", "webm", "ogv", "mov"]);
const DELIM = { csv: ",", tsv: "\t" };
const JSON_EXT = new Set(["json", "webmanifest", "ipynb", "geojson"]);
const MD_EXT = new Set(["md", "markdown", "mdx"]);
const HTML_EXT = new Set(["html", "htm", "xhtml"]);
const STRUCT_MAX = 5 * 1024 * 1024;

/** 只看扩展名就能决定的类型：不用先读内容 */
export function kindOf(path) {
  const ext = paths.ext(path);
  if (IMAGE.has(ext)) return "image";
  if (ext === "svg") return "svg";
  if (ext === "pdf") return "pdf";
  if (AUDIO.has(ext)) return "audio";
  if (VIDEO.has(ext)) return "video";
  if (DELIM[ext]) return "table";
  if (JSON_EXT.has(ext)) return "json";
  if (MD_EXT.has(ext)) return "markdown";
  if (HTML_EXT.has(ext)) return "html";
  return "text";
}

export const sizeText = (n) => (n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(1)} MB`);

/** 快照时间（秒）→ 11-26 10:02:03 */
export const snapTime = (ts) => new Date(ts * 1000).toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });

const CONFLICT_TEXT = {
  save: "没有保存：文件在你打开之后被改过（可能是 agent 改的）。",
  external: "文件在磁盘上被改过，而这里有没保存的修改。",
  draft: "恢复了刷新页面前没保存的修改，但文件在那之后被改过。",
  deleted: "没有保存：文件已经在磁盘上删除。",
};

function parseJson(text) {
  try { return { ok: true, value: JSON.parse(text) }; } catch (e) { return { ok: false, error: e.message }; }
}

/**
 * 创建查看器。ctx：{ fs, docs（DocRegistry）, open(path, opts), openDiff(path, snap), entry(path), reveal（本标签已确认显示 ask 档内容）, snap }
 * 返回的 el 立即可以挂上去；内容异步加载（ready 是第一次加载的 Promise）。
 */
export function createViewer(path, ctx) {
  const el = h("div", { class: "wb-viewer" });
  const bar = h("div", { class: "wb-viewbar" });
  const crumbs = h("nav", { class: "wb-crumbs", "aria-label": "文件路径" });
  crumbs.innerHTML = path.split("/").map((s, i, a) => `<span class="${i === a.length - 1 ? "cur" : ""}">${esc(s)}</span>`).join(`<span class="sep" aria-hidden="true">${icon("chevronRight", "sm")}</span>`);
  const tools = h("div", { class: "wb-viewtools", role: "toolbar", "aria-label": "查看方式" });
  const cbar = h("div", { class: "wb-conflict", hidden: true, role: "region", "aria-label": "保存冲突" });
  const banner = h("div", { class: "wb-banner", hidden: true, role: "status" });
  const body = h("div", { class: "wb-viewbody" });
  bar.append(crumbs, tools);
  el.append(bar, cbar, banner, body);
  const name = paths.name(path);
  let unDoc = null, rerenderTimer = 0;

  const v = {
    el, kind: ctx.snap ? "diff" : kindOf(path), path, inner: null, reveal: !!ctx.reveal, deleted: false, doc: null,
    async reload() { await load(true); },
    gotoLine(line, col, len) { v.pendingLine = [line, col, len]; v.inner?.gotoLine?.(line, col, len); },
    focus() { (v.inner?.focus ? v.inner.focus() : body.focus?.()); },
    dispose() { clearTimeout(rerenderTimer); v.inner?.dispose?.(); v.inner = null; releaseDoc(); },
    setDeleted(on) {
      v.deleted = on;
      el.classList.toggle("deleted", on);
      v.doc?.markDeleted(on);
      showBanner(on ? { tone: "warning", text: v.doc ? "这个文件已在磁盘上删除。这里还是删除前的内容，保存会重新创建它。"
        : v.read ? "这个文件已在磁盘上删除，这里显示的是删除前的内容。" : "这个文件已在磁盘上删除。" } : null);
    },
    save: (opts) => save(opts),
    openHistory: (anchor) => openHistory(anchor),
  };
  body.tabIndex = -1;
  if (v.kind === "diff") el.classList.add("wb-diff");

  function showBanner(b) {
    banner.hidden = !b;
    if (b) { banner.className = `wb-banner ${b.tone || "info"}`; banner.innerHTML = `${icon(b.tone === "warning" ? "alert" : "info", "sm")}<span>${esc(b.text)}</span>`; }
  }

  function setTools(buttons) {
    tools.innerHTML = "";
    for (const b of buttons) {
      if (b === "sep") { tools.append(h("span", { class: "wb-tool-sep", role: "separator" })); continue; }
      if (b.text) { tools.append(h("span", { class: "wb-tool-info" }, b.text)); continue; }
      const btn = h("button", { class: `btn ghost sm${b.pressed ? " on" : ""}`, type: "button", "aria-pressed": b.pressed != null ? String(!!b.pressed) : null, "data-tip": b.tip || b.label, "aria-label": b.label, "data-act": b.act || null, "aria-haspopup": b.menu ? "menu" : null });
      // 栏窄时（见 style.css 的 @container wb-viewer）文字隐藏、只留图标，悬停提示和 aria-label 仍给出名称
      btn.innerHTML = `${b.icon ? icon(b.icon, "sm") : ""}<span>${esc(b.label)}</span>`;
      btn.onclick = b.run;
      tools.append(btn);
    }
  }

  const raw = (extra = {}) => ctx.fs.rawUrl(path, { reveal: v.reveal, ...extra });
  const download = { label: "下载", icon: "download", run: () => { const a = h("a", { href: raw({ download: true }), download: "" }); document.body.append(a); a.click(); a.remove(); } };
  const historyBtn = { label: "历史", icon: "history", act: "history", menu: true, tip: "与快照对比", run: (e) => openHistory(e.currentTarget) };
  /** 敏感文件、.git 里的文件不看快照（服务端也会拒绝） */
  const canHistory = () => !v.read?.sensitive && !v.stat?.sensitive && !v.stat?.readonly;
  const extras = () => (canHistory() ? [historyBtn] : []);

  function mount(inner) {
    v.inner?.dispose?.();
    body.innerHTML = "";
    v.inner = inner;
    if (inner?.el) body.append(inner.el);
    if (v.pendingLine && inner?.gotoLine) inner.gotoLine(...v.pendingLine);
  }

  function notice({ iconName = "file", title, text = "", actions = [] }) {
    const box = h("div", { class: "empty-state wb-notice" });
    box.innerHTML = `<span class="ic">${icon(iconName, "lg")}</span><h3>${esc(title)}</h3>${text ? `<p>${esc(text)}</p>` : ""}`;
    const row = h("div", { class: "row-actions" });
    for (const a of actions) {
      const b = h("button", { class: `btn${a.primary ? " primary" : ""}`, type: "button" });
      b.innerHTML = `${a.icon ? icon(a.icon) : ""}${esc(a.label)}`;
      b.onclick = a.run;
      row.append(b);
    }
    if (actions.length) box.append(row);
    mount({ el: box, focus: () => box.querySelector("button")?.focus() });
  }

  async function statOrExplain(isReload) {
    try {
      // 文件树已经知道是敏感文件时不发请求：结论一样，只是省掉一次 403（浏览器会把它记到控制台里）
      const known = ctx.entry?.(path)?.sensitive;
      if (known === "deny" || (known === "ask" && !v.reveal)) throw Object.assign(new Error(""), { code: "sensitive", data: { level: known } });
      return await ctx.fs.stat(path, v.reveal);
    } catch (e) {
      if (e.code === "sensitive" && e.data?.level === "ask") {
        setTools([]);
        notice({ iconName: "lock", title: "这个文件可能含密钥", text: "内容默认遮住。确认身边没有旁人、也不在共享屏幕后再显示；内容只留在这个标签页里，没保存的修改也不会写进浏览器存储。",
          actions: [{ label: "显示内容", icon: "eye", primary: true, run: () => { v.reveal = true; load(); } }] });
      } else if (e.code === "sensitive") {
        setTools([]);
        notice({ iconName: "lock", title: "凭证文件，控制台不打开", text: "这是 agent 的凭证拒绝清单里的位置（SSH 私钥、云厂商凭证等）。需要查看时请在终端里操作。" });
      } else if (e.code === "outside") {
        setTools([]);
        notice({ iconName: "external", title: "指向项目之外", text: e.message });
      } else if (e.status === 404 && isReload && v.doc?.loaded) {
        v.setDeleted(true);   // 编辑过程中文件没了：保留编辑器里的内容，不换成提示页
      } else if (e.status === 404 && ctx.docs && (ctx.docs.find(path)?.loaded || getDraft(ctx.fs.pid, path))) {
        restoreDeleted();     // 文件没了但还有没保存的内容：照样打开，保存时重新创建
      } else if (e.status === 404) {
        notice({ iconName: "alert", title: "文件不存在", text: "可能已经被删除或改名。" });
      } else notice({ iconName: "alert", title: "无法打开", text: e.message, actions: [{ label: "重试", icon: "refresh", run: () => load() }] });
      return null;
    }
  }

  // ------------------------------------------------------------------ 缓冲区
  const editable = (r) => !!ctx.docs && !r.binary && !r.truncated && !r.too_large && r.encoding === "utf-8" && !r.readonly && !v.stat?.readonly;
  const textOf = (r) => (v.doc?.loaded ? v.doc.text : r.text);

  function bindDoc() {
    if (v.doc) return;
    v.doc = ctx.docs.get(path);
    unDoc = v.doc.on(onDoc);
  }

  function releaseDoc() {
    if (!v.doc) return;
    unDoc?.();
    unDoc = null;
    ctx.docs.release(v.doc);
    v.doc = null;
    el.classList.remove("dirty");
    cbar.hidden = true;
  }

  function onDoc(type) {
    if (type === "change") {   // 另一栏里改了：渲染视图跟着更新（防抖）
      if (v.mode === "rendered" && v.rerender) { clearTimeout(rerenderTimer); rerenderTimer = setTimeout(() => v.rerender?.(), 300); }
      return;
    }
    if (type === "reload") { load(true); return; }
    if (type === "saved" && v.deleted) v.setDeleted(false);   // 保存把删掉的文件重新创建了
    if (type === "reset" && v.mode === "rendered" && v.rerender) v.rerender();
    renderState();
  }

  /** 冲突条（以及合并时的合并条） */
  function renderState() {
    const d = v.doc;
    el.classList.toggle("dirty", !!d?.dirty);
    const c = d?.conflict;
    const merging = v.inner?.kind === "merge";
    if (!c && merging) { leaveMerge(); return; }   // 合并结果已保存 / 已放弃
    cbar.hidden = !c;
    cbar.innerHTML = "";
    if (!c) return;
    const text = h("div", { class: "wb-conflict-text" });
    const row = h("div", { class: "wb-conflict-actions" });
    const btn = (label, ic, run, cls = "") => {
      const b = h("button", { class: `btn sm${cls}`, type: "button" });
      b.innerHTML = `${icon(ic, "sm")}<span>${esc(label)}</span>`;
      b.onclick = run;
      row.append(b);
    };
    if (merging) {
      const s = v.inner.summary;
      const msg = s.threeWay
        ? `已自动合并磁盘上的 ${s.merged} 处改动${s.conflicts ? `；${s.conflicts} 处两边都改了，先放的是你的版本（标黄）` : "，没有冲突"}。左边是磁盘上的版本，点中间的箭头把那一块搬到右边；右边可以直接改。`
        : "没有可用的基线，不能自动合并：右边是你的版本，点中间的箭头逐块改用左边磁盘上的版本。";
      text.innerHTML = `${icon("branch", "sm")}<span>${esc(msg)}</span>`;
      btn("保存合并结果", "check", () => saveMerged(v.inner.text()), " primary");
      btn("上一处", "chevronUp", () => v.inner.prev());
      btn("下一处", "chevronDown", () => v.inner.next());
      btn("返回编辑", "x", () => leaveMerge());
    } else {
      const extra = c.disk && c.disk.text == null ? " 磁盘上的新版本不能在这里对比（二进制、超过 5MB 或不是 UTF-8）。" : "";
      text.innerHTML = `${icon("alert", "sm")}<span>${esc(CONFLICT_TEXT[c.reason] + extra)}</span>`;
      if (c.reason === "deleted") btn("重新创建", "filePlus", () => save({ overwrite: true }), " primary");
      else {
        if (c.disk?.text != null) btn("对比并合并", "branch", () => enterMerge(), " primary");
        btn("用我的版本覆盖", "filePen", () => save({ overwrite: true }));
      }
      btn("放弃我的修改", "undo", () => discard(), " danger-outline");
    }
    cbar.append(text, row);
  }

  async function save({ overwrite = false } = {}) {
    const d = v.doc;
    if (v.kind === "diff") { announce("对比视图不能保存"); return null; }
    if (!d) return true;   // 只读的内容：没什么可保存的
    if (v.inner?.kind === "merge") return saveMerged(v.inner.text());
    if (d.conflict && !overwrite) { cbar.querySelector("button")?.focus(); announce("保存有冲突，先在顶部选择怎么处理"); return null; }
    if (!d.dirty && !d.deleted && !overwrite) return true;
    try {
      const res = await d.save({ overwrite });
      if (res) announce(`已保存 ${name}`);
      return res;
    } catch (e) {
      toast(e.message, { tone: "danger", title: `保存 ${name} 失败` });
      return null;
    }
  }

  async function saveMerged(text) {
    const d = v.doc, prevDisk = v.inner?.disk;
    try {
      const res = await d.saveMerged(text);
      if (res) { announce(`已保存合并结果：${name}`); return res; }
      if (d.conflict?.disk?.text != null && prevDisk) {
        // 合并期间磁盘又变了：以刚才对比的磁盘版本为基线，把合并结果和最新版本再合一次
        toast("文件在合并期间又被改过，已按最新的版本重新合并。", { tone: "warning" });
        await enterMerge({ base: prevDisk.text, mine: text });
      }
      return null;
    } catch (e) {
      toast(e.message, { tone: "danger", title: `保存 ${name} 失败` });
      return null;
    }
  }

  async function discard() {
    const d = v.doc;
    if (!d) return;
    const ok = await confirmDialog({ title: `放弃对 ${name} 的修改？`, desc: "没保存的修改会丢掉，不能撤销。", confirmText: "放弃修改", danger: true });
    if (!ok) return;
    try { await d.discard(); } catch (e) { toast(e.message, { tone: "danger", title: "无法读取磁盘上的版本" }); }
  }

  async function enterMerge({ base, mine } = {}) {
    const d = v.doc, disk = d?.conflict?.disk;
    if (disk?.text == null) return;
    const host = h("div", { class: "wb-code wb-merge" });
    mount({ el: host });
    const m = await mergeView(host, { path, base: base !== undefined ? base : d.base, mine: mine ?? d.text, disk });
    if (v.inner?.el !== host) { m.dispose(); return; }
    m.disk = disk;
    v.inner = m;
    setTools([{ text: "对比并合并" }]);
    renderState();
    m.focus();
  }

  function leaveMerge() {
    if (v.inner?.kind !== "merge") return;
    v.inner.dispose();
    v.inner = null;
    body.innerHTML = "";
    if (v.read) render(v.read);
    renderState();
  }

  async function openHistory(anchor) {
    anchor ||= tools.querySelector('[data-act="history"]') || crumbs;
    let list;
    try { list = (await ctx.fs.history(path)).snapshots || []; }
    catch (e) { toast(e.code === "no_snapshots" ? "这个项目没有启用快照。" : e.message, { tone: "warning" }); return; }
    if (!list.length) { toast("还没有快照记录过这个文件的改动。"); return; }
    openMenu(anchor, [{ head: "与快照对比（快照里的版本 ↔ 当前）" },
      ...list.map((s) => ({ label: snapTime(s.ts), desc: snapLabel(s.message) || s.sha.slice(0, 10), icon: "history", onSelect: () => ctx.openDiff?.(path, s) }))],
    { label: `${name} 的快照` });
  }

  async function restoreDeleted() {
    bindDoc();
    if (!v.doc.loaded) await v.doc.initDeleted(getDraft(ctx.fs.pid, path));
    v.setDeleted(true);
    const r = { text: v.doc.text, eol: v.doc.eol, size: v.doc.size, encoding: "utf-8", bom: false };
    v.read = r;
    renderState();
    render(r);
  }

  // ------------------------------------------------------------------ 加载
  async function load(isReload = false) {
    if (v.kind === "diff") return loadDiff();
    const st = await statOrExplain(isReload);
    if (!st) return;
    v.stat = st;
    const bust = `&v=${st.mtime_ns}`;   // 外部修改后换地址，浏览器才会重新取
    const k = v.kind;
    if (k === "image" || k === "svg") return mountImage(raw() + bust, st, k === "svg");
    if (k === "pdf") { setTools([{ text: sizeText(st.size) }, download]); return mount(frame(raw() + bust, `PDF 预览：${name}`)); }
    if (k === "audio" || k === "video") {
      setTools([{ text: sizeText(st.size) }, download]);
      const m = h(k, { class: `wb-media ${k}`, controls: true, preload: "metadata", src: raw() + bust });
      const wrap = h("div", { class: "wb-media-wrap" }, m);
      m.addEventListener("error", () => showBanner({ tone: "warning", text: "浏览器无法播放这个格式，可以下载后用本机播放器打开。" }));
      return mount({ el: wrap, focus: () => m.focus(), dispose: () => { m.pause(); m.removeAttribute("src"); m.load(); } });
    }
    let r;
    try { r = await ctx.fs.read(path, { reveal: v.reveal }); }
    catch (e) {
      if (e.status === 404 && isReload && v.doc?.loaded) { v.setDeleted(true); return; }
      notice({ iconName: "alert", title: "无法读取", text: e.message, actions: [{ label: "重试", icon: "refresh", run: () => load() }] });
      return;
    }
    v.read = r;
    if (editable(r)) {
      bindDoc();
      await v.doc.init(r, { reveal: v.reveal });
      if (v.deleted) v.doc.markDeleted(true);
      renderState();
    } else releaseDoc();
    if (v.inner?.kind === "merge") return;   // 合并中：不打断（冲突条会跟着更新）
    return render(r, isReload);
  }

  /** 按类型挂视图（内容已经读到） */
  function render(r, isReload = false) {
    const k = v.kind;
    if (r.too_large) {
      setTools([download]);
      return notice({ iconName: "file", title: `文件太大（${sizeText(r.size)}）`, text: "超过 50MB 的文件只显示信息，可以下载后查看，或在终端里用 less、tail 看。", actions: [{ ...download, primary: true }] });
    }
    if (r.binary) return mountHex(v.stat, r);
    if (r.truncated) return mountChunks(r);
    if (r.encoding !== "utf-8") showBanner({ tone: "warning", text: "这个文件不是 UTF-8 编码，按替换字符显示，只读。" });
    else if (!v.deleted) showBanner(null);
    // 空文件直接进源码：新建的 .md / .csv / .json 打开就能写，不用先对着一片空白的预览找编辑入口
    const first = (mode) => (r.size ? mode : "source");
    if (k === "markdown") return mountToggle(r, first("rendered"), { rendered: { label: "预览", icon: "eye", make: () => markdownView(textOf(r)) } });
    if (k === "html") return mountToggle(r, "source", { rendered: { label: "沙箱渲染", icon: "globe", make: () => htmlFrame(v.stat) } });
    if (k === "table" && r.size <= STRUCT_MAX) return mountToggle(r, first("rendered"), { rendered: { label: "表格", icon: "layers", make: () => tableView(textOf(r), DELIM[paths.ext(path)]) } });
    if (k === "json" && r.size <= STRUCT_MAX) {
      const p = parseJson(textOf(r));
      if (!p.ok && r.size && !(isReload && v.mode)) { showBanner({ tone: "warning", text: `JSON 解析失败（${p.error}），按文本显示。` }); return mountCode(r); }
      return mountToggle(r, isReload && v.mode ? v.mode : first("rendered"), { rendered: { label: "树", icon: "layers", make: () => {
        const q = parseJson(textOf(r));
        return q.ok ? jsonView(q.value) : { el: h("div", { class: "empty-state wb-notice" }, `当前内容不是合法的 JSON（${q.error}），切到源码查看。`) };
      } } });
    }
    return mountCode(r);
  }

  const codeInfo = (r) => {
    const eol = v.doc?.eol || r.eol;
    return { text: `${sizeText(v.doc?.size ?? r.size)}${eol === "crlf" ? " · CRLF" : eol === "mixed" ? " · 混合行尾" : ""}${r.bom ? " · BOM" : ""}${v.doc ? "" : " · 只读"}` };
  };

  /** 渲染视图与源码之间切换（工具栏上两个按钮，当前的一个按下） */
  function mountToggle(r, initial, views) {
    const choose = async (mode) => {
      v.mode = mode;
      const all = [{ id: "rendered", ...views.rendered }, { id: "source", label: "源码", icon: "file" }];
      setTools([{ text: sizeText(r.size) }, ...all.map((x) => ({ label: x.label, icon: x.icon, pressed: x.id === mode, run: () => choose(x.id) })), "sep", ...extras(), download]);
      if (mode === "source") { v.rerender = null; await mountCode(r, true); return; }
      v.rerender = () => {
        const sc = v.inner?.el?.querySelector?.(".wb-table") || v.inner?.el;
        const top = sc?.scrollTop || 0;
        mount(views.rendered.make());
        const next = v.inner?.el?.querySelector?.(".wb-table") || v.inner?.el;
        if (next) requestAnimationFrame(() => { next.scrollTop = top; });
      };
      mount(views.rendered.make());
    };
    return choose(v.mode || initial);
  }

  async function mountCode(r, keepTools = false) {
    if (!keepTools) setTools([codeInfo(r), "sep", ...extras(), download]);
    if (v.doc) {
      if (v.inner?.kind === "edit") return;
      const host = h("div", { class: "wb-code" });
      mount({ el: host });
      const ed = await editorView(host, v.doc, { path });
      if (v.inner?.el !== host || !v.doc) { ed.dispose(); return; }   // 加载期间换了视图或释放了缓冲区
      v.inner = ed;
      if (v.pendingLine) ed.gotoLine(...v.pendingLine);
      return;
    }
    if (v.inner?.view && v.inner.kind === "code") { v.inner.setText(r.text); return; }
    const host = h("div", { class: "wb-code" });
    mount({ el: host });
    const cv = await readOnlyView(host, r.text, { path, eol: r.eol, size: r.size });
    if (v.inner?.el !== host) { cv.dispose(); return; }
    cv.el = host;
    cv.kind = "code";
    v.inner = cv;
    if (v.pendingLine) cv.gotoLine(...v.pendingLine);
  }

  // ------------------------------------------------------------------ 快照对比
  async function loadDiff() {
    const snap = ctx.snap;
    const label = `快照 ${snapTime(snap.ts)}`;
    let a, b;
    try { a = await ctx.fs.read(path, { at: snap.sha }); }
    catch (e) {
      // 快照里没有这个文件：是快照之后才建的（agent 新建文件时的执行前快照就是这样），左边按空文件对比
      if (e.status !== 404) { setTools([]); notice({ iconName: "alert", title: "读不到快照里的版本", text: e.message }); return; }
      a = { text: "", missing: true };
    }
    try { b = await ctx.fs.read(path); }
    catch (e) {
      if (e.status !== 404) { setTools([]); notice({ iconName: "alert", title: "读不到当前版本", text: e.message }); return; }
      b = { text: "", missing: true };
    }
    if (a.text == null || b.text == null || a.binary || b.binary || a.truncated || b.truncated) {
      setTools([]);
      notice({ iconName: "file", title: "不能按文本对比", text: "快照里的版本或当前版本是二进制、超过 5MB，或者不是 UTF-8。" });
      return;
    }
    showBanner(b.missing ? { tone: "warning", text: "当前文件已删除：右边是空的。" }
      : a.missing ? { tone: "info", text: "快照时这个文件还不存在：左边是空的。" } : null);
    const top = v.inner?.mv?.b?.scrollDOM?.scrollTop || 0;
    const host = h("div", { class: "wb-code wb-merge" });
    mount({ el: host });
    const d = await snapshotDiff(host, { path, left: { text: a.text, label: `${label} 里的版本（只读）` }, right: { text: b.text, label: "磁盘上的当前版本（只读）" } });
    if (v.inner?.el !== host) { d.dispose(); return; }
    v.inner = d;
    d.mv.b.scrollDOM.scrollTop = top;
    setTools([{ text: `${label} ↔ 当前 · ${d.changed ? `${d.changed} 处差异` : "没有差异"}` },
      { label: "上一处", icon: "chevronUp", run: () => d.prev() }, { label: "下一处", icon: "chevronDown", run: () => d.next() },
      "sep", { label: "打开文件", icon: "file", run: () => ctx.open(path, { preview: false, focus: true }) }]);
  }

  function mountImage(src, st, isSvg) {
    let fit = true, mode = "image";
    const img = h("img", { src, alt: paths.name(path), draggable: "false" });
    const stage = h("div", { class: "wb-image fit checker", tabindex: "0", "aria-label": `图片：${paths.name(path)}` }, img);
    const stageView = { el: stage, focus: () => stage.focus() };
    const render = () => setTools([
      { text: `${img.naturalWidth ? `${img.naturalWidth} × ${img.naturalHeight} · ` : ""}${sizeText(st.size)}` },
      ...(mode === "image" ? [
        { label: "适配窗口", icon: "monitor", pressed: fit, run: () => { fit = true; stage.classList.add("fit"); render(); } },
        { label: "100%", icon: "search", pressed: !fit, run: () => { fit = false; stage.classList.remove("fit"); render(); } },
      ] : []),
      ...(isSvg ? ["sep",
        { label: "图像", icon: "eye", pressed: mode === "image", run: () => { mode = "image"; mount(stageView); render(); } },
        { label: "源码", icon: "file", pressed: mode === "source", run: async () => {
          let r;
          try { r = await ctx.fs.read(path, { reveal: v.reveal }); } catch (e) { showBanner({ tone: "warning", text: e.message }); return; }
          mode = "source"; await mountCode(r, true); render();
        } },
      ] : []),
      "sep", download,
    ]);
    img.addEventListener("load", render);
    img.addEventListener("error", () => showBanner({ tone: "warning", text: "浏览器无法显示这张图片。" }));
    render();
    mount(stageView);
  }

  function frame(src, title) {
    const f = h("iframe", { class: "wb-frame", src, title });
    return { el: f, focus: () => f.focus() };
  }

  function htmlFrame(st) {
    const wrap = h("div", { class: "wb-frame-wrap" });
    const note = h("div", { class: "wb-banner info" });
    note.innerHTML = `${icon("shield", "sm")}<span>沙箱渲染：脚本不执行，表单不能提交，相对路径的图片和样式不会加载。</span>`;
    // 只给 allow-same-origin，不给 allow-scripts / allow-forms / allow-popups：脚本、表单、弹窗都被拦。
    // 不能用 sandbox=""：那样导航时 iframe 就是不透明源，服务端的 frame-ancestors 'self' 和 X-Frame-Options 会把它拦成空白。
    // 文档的源照样是不透明的：响应头里的 CSP sandbox（不带任何 allow-*）会再把它沙箱一次。
    const f = h("iframe", { class: "wb-frame", sandbox: "allow-same-origin", src: raw({ render: true }) + `&v=${st.mtime_ns}`, title: `HTML 沙箱预览：${paths.name(path)}`, referrerpolicy: "no-referrer" });
    wrap.append(note, f);
    return { el: wrap, focus: () => f.focus() };
  }

  function markdownView(text) {
    const dir = paths.parent(path);
    const box = h("div", { class: "wb-md md", tabindex: "0" });
    box.innerHTML = md(text, {
      image: (src) => { const p = paths.resolve(dir, src); return p ? ctx.fs.rawUrl(p, { reveal: false }) : null; },
      link: (href) => paths.resolve(dir, href),
    });
    box.addEventListener("click", (e) => {
      const a = e.target.closest("[data-open-path]");
      if (a) { e.preventDefault(); ctx.open(a.dataset.openPath, { preview: false }); }
    });
    return { el: box, focus: () => box.focus() };
  }

  async function mountChunks(first) {
    const total = first.size;
    let cur = first;
    const starts = [0];
    const go = async (offset) => {
      try { cur = await ctx.fs.read(path, { offset, reveal: v.reveal }); }
      catch (e) { showBanner({ tone: "warning", text: e.message }); return; }
      render();
    };
    const render = async () => {
      const [a, b] = cur.range;
      const pct = (x) => Math.round((x / total) * 100);
      showBanner({ tone: "info", text: `文件较大（${sizeText(total)}），分段只读显示：当前是第 ${fmtNum(a)}–${fmtNum(b)} 字节（${pct(a)}%–${pct(b)}%）。` });
      setTools([
        { label: "上一段", icon: "chevronUp", run: () => { const i = starts.indexOf(a); if (i > 0) go(starts[i - 1]); else if (a > 0) go(Math.max(0, a - 1024 * 1024)); } },
        { label: "下一段", icon: "chevronDown", run: () => { if (b < total) { if (!starts.includes(b)) starts.push(b); go(b); } } },
        { label: "末尾", icon: "arrowDown", run: () => go(Math.max(0, total - 1024 * 1024)) },
        "sep", download,
      ]);
      if (v.inner?.kind === "code") v.inner.setText(cur.text);
      else {
        const host = h("div", { class: "wb-code" });
        mount({ el: host });
        const cv = await readOnlyView(host, cur.text, { path, size: Infinity });
        cv.el = host; cv.kind = "code"; v.inner = cv;
      }
    };
    await render();
  }

  async function mountHex(st) {
    let bytes;
    try { bytes = await ctx.fs.head(path, 4096, v.reveal); }
    catch (e) { notice({ iconName: "alert", title: "无法读取", text: e.message }); return; }
    setTools([{ text: `二进制 · ${sizeText(st.size)}` }, download]);
    showBanner({ tone: "info", text: `二进制文件：显示前 ${bytes.length} 字节的十六进制。` });
    const lines = [];
    for (let i = 0; i < bytes.length; i += 16) {
      const row = bytes.slice(i, i + 16);
      const hex = [...row].map((b) => b.toString(16).padStart(2, "0")).join(" ").padEnd(47, " ");
      const ascii = [...row].map((b) => (b >= 32 && b < 127 ? String.fromCharCode(b) : "·")).join("");
      lines.push(`${i.toString(16).padStart(8, "0")}  ${hex}  ${ascii}`);
    }
    const pre = h("pre", { class: "wb-hex", tabindex: "0", "aria-label": "十六进制内容" });
    pre.textContent = lines.join("\n");
    mount({ el: pre, focus: () => pre.focus() });
  }

  v.ready = load().catch(() => {});
  return v;
}

const fmtNum = (n) => n.toLocaleString("zh-CN");

// ====================================================================== CSV / TSV
/** RFC 4180：引号里的分隔符、换行和 "" 转义；行尾 CRLF 或 LF */
export function parseDelimited(text, delim = ",", maxRows = 200000) {
  const rows = [];
  let row = [], field = "", i = 0, q = false;
  const n = text.length;
  if (text.charCodeAt(0) === 0xfeff) i = 1;
  while (i < n) {
    const c = text[i];
    if (q) {
      if (c === '"') { if (text[i + 1] === '"') { field += '"'; i += 2; continue; } q = false; i++; continue; }
      field += c; i++; continue;
    }
    if (c === '"' && field === "") { q = true; i++; continue; }
    if (c === delim) { row.push(field); field = ""; i++; continue; }
    if (c === "\r" || c === "\n") {
      row.push(field); field = ""; rows.push(row); row = [];
      if (c === "\r" && text[i + 1] === "\n") i++;
      i++;
      if (rows.length >= maxRows) return { rows, truncated: true };
      continue;
    }
    field += c; i++;
  }
  if (field !== "" || row.length) { row.push(field); rows.push(row); }
  return { rows, truncated: false };
}

function tableView(text, delim) {
  const { rows, truncated } = parseDelimited(text, delim);
  const head = rows[0] || [], data = rows.slice(1);
  const cols = Math.min(200, Math.max(head.length, ...data.slice(0, 200).map((r) => r.length), 0));
  const widths = [];
  for (let c = 0; c < cols; c++) {
    let w = (head[c] || "").length;
    for (const r of data.slice(0, 200)) w = Math.max(w, (r[c] || "").length);
    widths.push(Math.max(56, Math.min(320, w * 8 + 20)));
  }
  const tpl = `56px ${widths.map((w) => `${w}px`).join(" ")}`;
  const RH = 26;
  const box = h("div", { class: "wb-table", tabindex: "0", role: "table", "aria-label": "表格预览", "aria-rowcount": String(data.length + 1) });
  const headEl = h("div", { class: "wb-trow head", role: "row", style: `grid-template-columns:${tpl}` });
  headEl.innerHTML = `<span class="num" role="columnheader">#</span>` + Array.from({ length: cols }, (_, c) => `<span role="columnheader" title="${esc(head[c] || "")}">${esc(head[c] || "")}</span>`).join("");
  const spacer = h("div", { class: "wb-tspacer", style: `height:${data.length * RH}px` });
  const layer = h("div", { class: "wb-tlayer" });
  box.append(headEl, spacer);
  spacer.append(layer);
  let raf = 0;
  const render = () => {
    raf = 0;
    const top = Math.max(0, box.scrollTop - RH), hgt = box.clientHeight;
    const first = Math.max(0, Math.floor(top / RH) - 20), last = Math.min(data.length, Math.ceil((top + hgt) / RH) + 20);
    let html = "";
    for (let i = first; i < last; i++) {
      const r = data[i];
      html += `<div class="wb-trow" role="row" aria-rowindex="${i + 2}" style="top:${i * RH}px;grid-template-columns:${tpl}"><span class="num" role="rowheader">${i + 1}</span>`
        + Array.from({ length: cols }, (_, c) => `<span role="cell">${esc(r[c] ?? "")}</span>`).join("") + "</div>";
    }
    layer.innerHTML = html;   // 每个单元格都经过 esc()
  };
  box.addEventListener("scroll", () => { if (!raf) raf = requestAnimationFrame(render); }, { passive: true });
  requestAnimationFrame(render);
  const wrap = h("div", { class: "wb-table-wrap" }, box);
  if (truncated || cols < head.length) {
    const note = h("div", { class: "wb-banner info" });
    note.innerHTML = `${icon("info", "sm")}<span>${truncated ? "行数太多，只显示前 20 万行。" : ""}${cols < head.length ? "列数超过 200，只显示前 200 列。" : ""}</span>`;
    wrap.prepend(note);
  }
  new ResizeObserver(() => { if (!raf) raf = requestAnimationFrame(render); }).observe(box);
  return { el: wrap, focus: () => box.focus() };
}

// ====================================================================== JSON
function jsonView(data) {
  const RH = 22;
  const open = new Set(["$"]);
  if (data && typeof data === "object") for (const k of Object.keys(data).slice(0, 50)) {
    const v = data[k];
    if (v && typeof v === "object" && (Array.isArray(v) ? v.length : Object.keys(v).length) <= 20) open.add(`$${Array.isArray(data) ? `[${k}]` : `.${k}`}`);
  }
  let rows = [], focus = 0;
  const flatten = () => {
    rows = [];
    const walk = (key, val, id, depth) => {
      const isObj = val !== null && typeof val === "object";
      const n = isObj ? (Array.isArray(val) ? val.length : Object.keys(val).length) : 0;
      rows.push({ key, val, id, depth, isObj, n });
      if (isObj && open.has(id)) {
        const arr = Array.isArray(val);
        let i = 0;
        for (const k of arr ? val.keys() : Object.keys(val)) {
          if (i++ >= 5000) { rows.push({ key: "…", val: `还有 ${n - 5000} 项没有显示`, id: `${id}…`, depth: depth + 1, isObj: false, more: true }); break; }
          walk(arr ? k : k, val[k], arr ? `${id}[${k}]` : `${id}.${k}`, depth + 1);
        }
      }
    };
    walk("$", data, "$", 0);
  };
  const preview = (r) => {
    if (r.more) return `<span class="j-more">${esc(r.val)}</span>`;
    if (r.isObj) return Array.isArray(r.val) ? `<span class="j-meta">[ ${r.n} 项 ]</span>` : `<span class="j-meta">{ ${r.n} 个键 }</span>`;
    if (typeof r.val === "string") return `<span class="j-s">"${esc(r.val.length > 400 ? r.val.slice(0, 400) + "…" : r.val)}"</span>`;
    if (typeof r.val === "number") return `<span class="j-n">${r.val}</span>`;
    if (typeof r.val === "boolean" || r.val === null) return `<span class="j-k">${String(r.val)}</span>`;
    return esc(String(r.val));
  };
  const box = h("div", { class: "wb-json", tabindex: "0", role: "tree", "aria-label": "JSON 结构" });
  const spacer = h("div", { class: "wb-tspacer" });
  const layer = h("div", { class: "wb-tlayer" });
  spacer.append(layer);
  box.append(spacer);
  let raf = 0;
  const render = () => {
    raf = 0;
    spacer.style.height = `${rows.length * RH}px`;
    const first = Math.max(0, Math.floor(box.scrollTop / RH) - 20), last = Math.min(rows.length, Math.ceil((box.scrollTop + box.clientHeight) / RH) + 20);
    let html = "";
    for (let i = first; i < last; i++) {
      const r = rows[i];
      const exp = r.isObj ? ` aria-expanded="${open.has(r.id)}"` : "";
      html += `<div class="wb-jrow${i === focus ? " focused" : ""}" role="treeitem" id="wbj-${i}" aria-level="${r.depth + 1}"${exp} data-i="${i}" style="top:${i * RH}px;--depth:${r.depth}">`
        + `<span class="wb-twisty">${r.isObj ? icon(open.has(r.id) ? "chevronDown" : "chevronRight", "sm") : ""}</span>`
        + `<span class="j-key">${esc(String(r.key))}</span><span class="j-colon">:</span> ${preview(r)}</div>`;
    }
    layer.innerHTML = html;   // 键和值都经过 esc()
    if (rows[focus]) box.setAttribute("aria-activedescendant", `wbj-${focus}`);
  };
  const refresh = () => { flatten(); focus = Math.min(focus, rows.length - 1); if (!raf) raf = requestAnimationFrame(render); };
  const toggle = (i, on) => { const r = rows[i]; if (!r?.isObj) return; if (on ?? !open.has(r.id)) open.add(r.id); else open.delete(r.id); refresh(); };
  const scrollTo = (i) => {
    const top = i * RH;
    if (top < box.scrollTop) box.scrollTop = top;
    else if (top + RH > box.scrollTop + box.clientHeight) box.scrollTop = top + RH - box.clientHeight;
  };
  box.addEventListener("scroll", () => { if (!raf) raf = requestAnimationFrame(render); }, { passive: true });
  box.addEventListener("click", (e) => { const row = e.target.closest(".wb-jrow"); if (!row) return; focus = +row.dataset.i; toggle(focus); });
  box.addEventListener("keydown", (e) => {
    const r = rows[focus];
    let handled = true;
    if (e.key === "ArrowDown") focus = Math.min(rows.length - 1, focus + 1);
    else if (e.key === "ArrowUp") focus = Math.max(0, focus - 1);
    else if (e.key === "Home") focus = 0;
    else if (e.key === "End") focus = rows.length - 1;
    else if (e.key === "ArrowRight") { if (r?.isObj && !open.has(r.id)) toggle(focus, true); else focus = Math.min(rows.length - 1, focus + 1); }
    else if (e.key === "ArrowLeft") {
      if (r?.isObj && open.has(r.id)) toggle(focus, false);
      else { for (let j = focus - 1; j >= 0; j--) if (rows[j].depth < r.depth) { focus = j; break; } }
    } else if (e.key === "Enter" || e.key === " ") toggle(focus);
    else handled = false;
    if (!handled) return;
    e.preventDefault();
    scrollTo(focus);
    if (!raf) raf = requestAnimationFrame(render);
  });
  refresh();
  new ResizeObserver(() => { if (!raf) raf = requestAnimationFrame(render); }).observe(box);
  return { el: box, focus: () => box.focus() };
}
