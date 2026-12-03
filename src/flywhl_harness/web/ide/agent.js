// 工作台右栏的会话面板，以及从会话到工作台的跳转（快照对比、粘贴到终端）。
// 会话面板以紧凑模式复用 mountSession：会话接口的前缀跟着当前项目走，所以列出的、新建的都是当前项目的会话。
// 工作台隐藏时（切到别的页面或别的项目）卸掉会话视图、断开 SSE，再显示时重新挂上：
// 接口前缀已经换成别的项目时，留着的视图会把请求发错地方。
import { fmt, h, keyLabel, store } from "../lib/dom.js";
import { icon } from "../lib/icons.js";
import { RUN_STATUS } from "../lib/meta.js";
import { announce, dialog, openMenu, toast } from "../lib/ui.js";
import { mountSession } from "../views/session.js";
import { codePoint, pasteRefusal, revealNonAscii } from "./agentlink.js";
import { registerPanel, withWorkbench } from "./shell.js";

export function registerSessionPanel() {
  registerPanel("right", "session", (el, wb) => new SessionPanel(el, wb).api(), { title: "会话", icon: "chat", order: 10, shortcut: keyLabel("⌘ L") });
}

class SessionPanel {
  constructor(el, wb) {
    this.el = el;
    this.wb = wb;
    this.app = wb.app;
    this.key = `flywhl-ide:${wb.pid}:session`;
    this.sid = store.get(this.key, null);
    this.view = null;
    el.classList.add("wb-session");
    this.host = h("div", { class: "wb-session-host" });
    el.append(this.host);
    if (wb.visible) this.mount({ focus: false });
  }

  toolbar() {
    const pick = h("button", { class: "btn ghost icon", type: "button", "aria-label": "切换会话", "aria-haspopup": "menu", "aria-expanded": "false", "data-tip": "当前项目的会话" });
    pick.innerHTML = icon("chat");
    pick.onclick = () => this.pick(pick);
    const add = h("button", { class: "btn ghost icon", type: "button", "aria-label": "新建会话", "data-tip": "新建会话（落在当前项目）" });
    add.innerHTML = icon("compose");
    add.onclick = () => this.open(null);
    const page = h("button", { class: "btn ghost icon", type: "button", "aria-label": "在会话页打开", "data-tip": "在完整的会话页打开（有检查器）" });
    page.innerHTML = icon("external");
    page.onclick = () => this.app.navigate(this.app.link(this.sid ? "/s/" + encodeURIComponent(this.sid) : "/"));
    return [pick, add, page];
  }

  mount({ focus = true, pendingPrompt = null } = {}) {
    this.view?.dispose();
    this.host.innerHTML = "";
    const root = h("div", { class: "wb-session-root" });
    this.host.append(root);
    this.view = mountSession(root, this.app, this.sid, { compact: true, pendingPrompt, autoFocus: focus, toolbar: this.toolbar(),
      onOpen: (id, o = {}) => this.open(id, o) });
  }

  open(id, opts = {}) {
    this.sid = id || null;
    store.set(this.key, this.sid);
    this.mount({ focus: true, ...opts });
  }

  pick(anchor) {
    const list = this.app.sessions || [];
    const items = [{ head: `「${this.wb.name}」的会话` }];
    for (const s of list.slice(0, 40)) {
      const st = s.active_run ? "运行中" : RUN_STATUS[s.last_run?.status]?.label || "";
      items.push({ label: s.title || "未命名", icon: "chat", checked: s.id === this.sid,
        desc: [fmt.ago(s.updated_at), st].filter(Boolean).join(" · "), onSelect: () => this.open(s.id) });
    }
    if (!list.length) items.push({ label: "这个项目还没有会话", disabled: true });
    items.push("sep", { label: "新建会话", icon: "compose", onSelect: () => this.open(null) });
    openMenu(anchor, items, { align: "end", label: "切换会话" });
  }

  /** 工作台显示 / 隐藏：隐藏时卸掉会话视图（停 SSE），显示时重新挂上 */
  setVisible(on) {
    if (!on) { this.view?.dispose(); this.view = null; this.host.innerHTML = ""; }
    else if (!this.view) this.mount({ focus: false });
  }

  api() {
    return {
      focus: () => this.view?.focusComposer(),
      show: () => { if (!this.view && this.wb.visible) this.mount({ focus: false }); },
      dispose: () => { this.view?.dispose(); this.view = null; },
      wbVisible: (on) => this.setVisible(on),
      /** 把文本插进会话输入框（不发送） */
      insert: (text) => { if (!this.view) this.mount({ focus: true }); this.view.insertText(text); },
    };
  }
}

/** 会话里“在编辑器中对比”：切到工作台，打开 agent 改之前的快照和当前文件的 diff 标签 */
export function openSnapshotDiff(app, path, snap) {
  withWorkbench(app, (wb) => wb.editors.openDiff(path, snap));
}

/**
 * 会话里 bash 卡片的“粘贴到终端”：多行、控制字符、不可见字符直接拒绝；其余先弹确认框显示原命令，
 * 确认后写进当前终端的输入行，不回车——要不要执行由人自己按 Enter。
 */
export async function pasteToTerminal(app, cmd) {
  const why = pasteRefusal(cmd);
  if (why) { toast(why, { title: "没有粘贴到终端", tone: "warning", timeout: 8000 }); return false; }
  const term = app.info.capabilities?.terminal;
  if (!term?.enabled) { toast(term?.reason || "这个服务没有启用集成终端", { title: "终端不可用", tone: "warning" }); return false; }
  const body = h("div", {});
  const pre = h("pre", { class: "code-block paste-preview", dir: "ltr" });
  pre.textContent = cmd;
  body.append(pre);
  const parts = revealNonAscii(cmd);
  if (parts) {
    // 非 ASCII 字符逐个标出码位：形近字（西里尔字母 а 和拉丁字母 a）、从右到左的文字在上面看不出来
    const cps = h("pre", { class: "code-block paste-preview paste-reveal", dir: "ltr", "aria-label": "非 ASCII 字符按码位列出" });
    for (const x of parts) cps.append(typeof x === "string" ? document.createTextNode(x) : h("span", { class: "cp" }, codePoint(x)));
    body.append(h("p", { class: "paste-note" }, "命令里有非 ASCII 字符，下面按码位逐个标出，核对一下和你想要的一致："), cps);
  }
  const ok = await dialog({ title: "粘贴到终端？", iconName: "terminal",
    desc: "命令会写进当前终端的输入行，不会自动执行。看清楚再自己按 Enter。", body, confirmText: "粘贴" });
  if (!ok) return false;
  withWorkbench(app, async (wb) => {
    const api = wb.openPanel("bottom", "terminal");
    if (!api?.paste) { wb.terminalOff(); return; }
    const done = await api.paste(cmd);
    if (done) announce("命令已粘贴到终端的输入行，按 Enter 执行");
    else toast("当前终端已经结束：在终端里按 Enter 重新启动，或新开一个，再粘贴。", { title: "没有粘贴", tone: "warning" });
  });
  return true;
}

