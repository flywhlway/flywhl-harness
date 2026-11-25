// 打开着的文本文件的缓冲区（TextDoc）。同一个文件在两栏里打开时共用一份：任一栏的编辑同步到另一栏。
//
// 状态：
//   干净 —— 与上次加载 / 保存的磁盘版本一致；磁盘变了就静默重载（保留光标）。
//   未保存（dirty）—— 内容存成草稿（drafts.js），标签显示圆点。
//   冲突（conflict）—— 保存时返回 412，或者有未保存修改时磁盘版本变了 / 文件被删了：等人选“对比 / 覆盖 / 放弃”。
//
// 内容用 CodeMirror 的 Text 保存，行尾按服务端检测的结果切分（crlf 用 "\r\n"，其余用 "\n"，混用时 "\r" 留在行里），
// 取文本一律用 sliceString(…, lineBreak)，所以 CRLF、混合行尾都逐字节保留；BOM 由写接口按原样保留。
import { loadCM } from "./cm.js";
import { dropDraft, getDraft, moveDrafts, putDraft } from "./drafts.js";

const DRAFT_DELAY = 400;

/** 一个工作台（项目）里所有打开着的文本缓冲区，按路径索引，按查看器引用计数 */
export class DocRegistry {
  constructor(wb) {
    this.wb = wb;
    this.docs = new Map();
    this.listeners = new Set();
  }

  /** 查看器拿一份（引用 +1），不用了调 release */
  get(path) {
    let d = this.docs.get(path);
    if (!d) { d = new TextDoc(this, path); this.docs.set(path, d); }
    d.refs++;
    return d;
  }

  find(path) { return this.docs.get(path) || null; }

  release(doc) {
    doc.refs = Math.max(0, doc.refs - 1);
    if (!doc.refs && !doc.dirty && this.docs.get(doc.path) === doc) { doc.close(); this.docs.delete(doc.path); }
  }

  /** 选了“不保存”：丢掉修改和草稿。还有查看器开着这个文件时回到磁盘版本，否则直接释放 */
  discard(path) {
    const d = this.docs.get(path);
    dropDraft(this.wb.pid, path);
    if (!d) return;
    if (d.refs) { d.discard().catch(() => d.forget()); return; }
    d.forget();
    d.close();
    this.docs.delete(path);
  }

  dirty() { return [...this.docs.values()].filter((d) => d.dirty); }

  onState(fn) { this.listeners.add(fn); return () => this.listeners.delete(fn); }
  emit(doc, type) { for (const fn of this.listeners) fn(doc, type); }

  /** 改名或移动（目录改名时它下面的文件一起）：缓冲区与草稿跟着换路径 */
  rename(from, to) {
    for (const [p, d] of [...this.docs]) {
      if (p !== from && !p.startsWith(from + "/")) continue;
      this.docs.delete(p);
      d.path = to + p.slice(from.length);
      this.docs.set(d.path, d);
    }
    moveDrafts(this.wb.pid, from, to);
  }
}

export class TextDoc {
  constructor(reg, path) {
    this.reg = reg;
    this.path = path;
    this.refs = 0;
    this.loaded = false;
    this.dirty = false;
    this.deleted = false;
    this.conflict = null;     // { reason: "save" | "external" | "draft" | "deleted", disk: { text, etag, eol, size } | null }
    this.saving = null;       // 正在进行的保存（Promise）
    this.editors = new Set();
    this.listeners = new Set();
  }

  get wb() { return this.reg.wb; }
  get text() { return this.doc.sliceString(0, this.doc.length, this.lineBreak); }

  on(fn) { this.listeners.add(fn); return () => this.listeners.delete(fn); }
  emit(type) {
    for (const fn of this.listeners) fn(type, this);
    this.reg.emit(this, type);
  }

  attach(ed) { this.editors.add(ed); }
  detach(ed) { this.editors.delete(ed); }

  toText(str, lineBreak = this.lineBreak) {
    return this.cm.EditorState.create({ doc: str, extensions: this.cm.EditorState.lineSeparator.of(lineBreak) }).doc;
  }

  /** 第一次拿到磁盘内容（read 接口的返回）。有草稿就恢复草稿：基于的版本变了直接进入冲突 */
  async init(r, { reveal = false } = {}) {
    this.cm = await loadCM();
    if (this.loaded) { this.sync(r); return; }
    this.reveal = reveal;
    this.sensitive = !!r.sensitive;
    this.setDisk(r);
    const d = getDraft(this.wb.pid, this.path);
    if (d && d.text !== r.text) {
      this.doc = this.toText(d.text);
      this.restored = true;
      if (d.etag !== r.etag) {
        this.base = d.base ?? null;   // 基线没存下来（太大）：合并时退化为两方对比
        this.baseDoc = this.toText(d.base ?? r.text);
        this.etag = d.etag;
        this.conflict = { reason: "draft", disk: diskOf(r) };
      }
    } else if (d) dropDraft(this.wb.pid, this.path);
    this.loaded = true;
    this.updateDirty();
  }

  /** 文件已经不在磁盘上，但有草稿（刷新前没保存，之后文件被删了）：按“已删除”恢复，保存时重新创建 */
  async initDeleted(d) {
    this.cm = await loadCM();
    if (this.loaded) return;
    this.setDisk({ text: d.base ?? "", etag: null, eol: eolOf(d.text), bom: false, size: 0 });
    this.doc = this.toText(d.text);
    this.size = d.text.length;
    this.deleted = true;
    this.restored = true;
    this.loaded = true;
    this.updateDirty();
  }

  setDisk(r) {
    this.etag = r.etag;
    this.eol = r.eol;
    this.bom = r.bom;
    this.size = r.size;
    this.lineBreak = r.eol === "crlf" ? "\r\n" : "\n";
    this.base = r.text;
    this.doc = this.baseDoc = this.toText(r.text);
  }

  /** 某个编辑器里的修改：同步给其他编辑器，更新未保存状态，排一次草稿 */
  edit(changes, from) {
    this.doc = changes.apply(this.doc);
    for (const ed of this.editors) if (ed !== from) ed.applyRemote(changes);
    this.updateDirty();
    this.scheduleDraft();
    this.emit("change");
  }

  updateDirty() {
    const was = this.dirty;
    this.dirty = this.doc !== this.baseDoc && (this.doc.length !== this.baseDoc.length || !this.doc.eq(this.baseDoc));
    if (was !== this.dirty) this.emit("dirty");
  }

  scheduleDraft() {
    clearTimeout(this.draftTimer);
    this.draftTimer = setTimeout(() => this.writeDraft(), DRAFT_DELAY);
  }

  writeDraft() {
    clearTimeout(this.draftTimer);
    if (this.dirty) putDraft(this.wb.pid, this.path, { text: this.text, etag: this.etag, base: this.base }, { sensitive: this.sensitive });
    else dropDraft(this.wb.pid, this.path);
  }

  /** 用磁盘内容替换缓冲区（干净时的静默重载、放弃修改、保存合并结果之后） */
  reset(r) {
    const oldBreak = this.lineBreak;
    this.setDisk(r);
    this.conflict = null;
    for (const ed of this.editors) ed.replaceAll(this.doc, oldBreak !== this.lineBreak ? this.lineBreak : null);
    this.updateDirty();
    this.writeDraft();
    this.emit("reset");
  }

  /** 查看器重新读到了磁盘内容（外部修改、重新打开）：版本没变就什么都不做 */
  sync(r) {
    if (!this.loaded) return;
    // 自己保存时推送的变更可能比保存的响应先到：等保存结束再比（那时 ETag 已经是新的）
    if (this.saving) { this.saving.then(() => this.sync(r), () => this.sync(r)); return; }
    this.deleted = false;
    if (r.etag === this.etag) return;
    if (this.conflict?.disk?.etag === r.etag) return;
    if (!this.dirty && !this.conflict) { this.reset(r); return; }
    this.conflict = { reason: this.conflict?.reason === "draft" ? "draft" : "external", disk: diskOf(r) };
    this.emit("conflict");
  }

  /** 文件在磁盘上没了（或回来了）：内容留着，保存时重新创建；不算冲突 */
  markDeleted(on) {
    if (this.deleted === on) return;
    this.deleted = on;
    this.emit("state");
  }

  /** ⌘S。overwrite：冲突时用磁盘当前版本的 ETag 覆盖（文件已删时重新创建） */
  save({ overwrite = false } = {}) {
    if (this.saving) return this.saving;
    const text = this.text, snap = this.doc;
    // 冲突时覆盖：以磁盘当前版本为准；文件已删：按新文件写（重新创建）
    const etag = overwrite && this.conflict ? (this.conflict.disk?.etag ?? null) : this.deleted ? null : this.etag;
    this.saving = (async () => {
      this.emit("saving");
      try {
        const res = await this.wb.fs.write(this.path, text, etag, { bom: this.bom, reveal: this.reveal });
        this.etag = res.etag;
        this.size = res.size;
        this.base = text;
        this.baseDoc = snap;
        this.conflict = null;
        this.deleted = false;
        this.restored = false;
        this.updateDirty();
        this.writeDraft();
        this.emit("saved");
        return res;
      } catch (e) {
        if (e.status === 412) { this.saving = null; await this.loadConflict(e.data?.etag ? "save" : "deleted"); return null; }
        throw e;
      } finally {
        this.saving = null;
        this.emit("state");
      }
    })();
    return this.saving;
  }

  /** 保存冲突：取磁盘当前版本，交给界面决定 */
  async loadConflict(reason) {
    let disk = null;
    try {
      const r = await this.wb.fs.read(this.path, { reveal: this.reveal });
      disk = diskOf(r);
    } catch (e) {
      if (e.status !== 404) throw e;
    }
    this.conflict = { reason: disk ? reason : "deleted", disk };
    this.emit("conflict");
  }

  /** 合并视图里“保存合并结果”：以磁盘版本的 ETag 写入 */
  saveMerged(text) {
    if (this.saving) return this.saving;
    const disk = this.conflict?.disk;
    this.saving = (async () => {
      this.emit("saving");
      try {
        const res = await this.wb.fs.write(this.path, text, disk?.etag ?? null, { bom: this.bom, reveal: this.reveal });
        this.saving = null;
        this.restored = false;
        this.reset({ text, etag: res.etag, eol: eolOf(text), bom: this.bom, size: res.size });
        this.emit("saved");
        return res;
      } catch (e) {
        if (e.status === 412) { this.saving = null; await this.loadConflict("save"); return null; }
        throw e;
      } finally {
        this.saving = null;
        this.emit("state");
      }
    })();
    return this.saving;
  }

  /** 放弃我的修改：回到磁盘版本（文件已删时只清掉未保存状态） */
  async discard() {
    const disk = this.conflict?.disk;
    if (disk?.text != null) { this.reset(disk); return; }
    if (this.deleted || this.conflict?.reason === "deleted") { this.forget(); return; }
    const r = await this.wb.fs.read(this.path, { reveal: this.reveal });
    if (diskOf(r).text == null) { this.forget(); this.emit("reload"); return; }   // 磁盘版本已经不能在编辑器里打开：让查看器重新选
    this.reset(r);
  }

  /** 当作已保存：清掉未保存状态与草稿，内容不动 */
  forget() {
    this.baseDoc = this.doc;
    this.base = this.loaded ? this.text : this.base;
    this.conflict = null;
    this.updateDirty();
    clearTimeout(this.draftTimer);
    dropDraft(this.wb.pid, this.path);
    this.emit("state");
  }

  close() { clearTimeout(this.draftTimer); }
}

/** 与服务端 _eol 相同的判定：只有 CRLF → crlf，两种都有 → mixed，其余 → lf */
export function eolOf(text) {
  const crlf = (text.match(/\r\n/g) || []).length;
  const lf = (text.match(/\n/g) || []).length - crlf;
  return crlf && !lf ? "crlf" : crlf && lf ? "mixed" : "lf";
}

/** read 返回里冲突处理要用的部分；超过 5MB、二进制、非 UTF-8 的磁盘版本只能覆盖或放弃，不能对比 */
function diskOf(r) {
  const comparable = !r.binary && !r.truncated && !r.too_large && r.encoding === "utf-8";
  return { text: comparable ? r.text : null, etag: r.etag, eol: r.eol, bom: r.bom, size: r.size };
}
