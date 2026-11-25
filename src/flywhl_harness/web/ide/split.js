// 可拖拽的分隔条：指针拖动、键盘调整（role=separator，方向键 10px、Shift 加方向键 50px、Home / End 到最小 / 最大），
// 双击或 Enter 恢复默认。尺寸由调用方保存（get / set），这里只管交互与无障碍属性。
// 窗口变窄时只按上限“显示”（show），不改保存的偏好：窗口放大后面板回到原来的尺寸。
import { h } from "../lib/dom.js";

/**
 * axis: "x" 调宽度（竖直分隔条），"y" 调高度（水平分隔条）。
 * invert: 面板在分隔条的右边 / 下边时为 true（往左拖变宽）。
 */
export function splitter({ axis = "x", label, controls, get, set, show = set, min = 120, max = () => 800, def, invert = false, onCommit }) {
  const vertical = axis === "x";
  const el = h("div", {
    class: `wb-sep ${vertical ? "x" : "y"}`, role: "separator", tabindex: "0", "aria-label": label,
    "aria-orientation": vertical ? "vertical" : "horizontal", "aria-controls": controls || null,
  });
  const lim = () => [min, typeof max === "function" ? max() : max];
  let cur = get();   // 当前显示的尺寸（可能被窗口宽度夹小了）：拖拽和方向键都从它开始
  const apply = (v, persist = true) => {
    const [lo, hi] = lim();
    const n = Math.round(Math.max(lo, Math.min(hi, v)));
    (persist ? set : show)(n);
    cur = n;
    el.setAttribute("aria-valuenow", String(n));
    el.setAttribute("aria-valuemin", String(lo));
    el.setAttribute("aria-valuemax", String(Math.round(hi)));
    return n;
  };
  const commit = () => onCommit?.(get());
  el.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    el.setPointerCapture(e.pointerId);
    el.classList.add("dragging");
    document.documentElement.classList.add(vertical ? "wb-resizing-x" : "wb-resizing-y");
    const start = vertical ? e.clientX : e.clientY, from = cur;
    const move = (ev) => {
      const d = (vertical ? ev.clientX : ev.clientY) - start;
      apply(from + (invert ? -d : d));
    };
    const up = () => {
      el.removeEventListener("pointermove", move);
      el.classList.remove("dragging");
      document.documentElement.classList.remove("wb-resizing-x", "wb-resizing-y");
      commit();
    };
    el.addEventListener("pointermove", move);
    el.addEventListener("pointerup", up, { once: true });
    el.addEventListener("pointercancel", up, { once: true });
  });
  el.addEventListener("keydown", (e) => {
    const step = e.shiftKey ? 50 : 10;
    const grow = vertical ? (invert ? "ArrowLeft" : "ArrowRight") : (invert ? "ArrowUp" : "ArrowDown");
    const shrink = vertical ? (invert ? "ArrowRight" : "ArrowLeft") : (invert ? "ArrowDown" : "ArrowUp");
    const [lo, hi] = lim();
    let v = null;
    if (e.key === grow) v = cur + step;
    else if (e.key === shrink) v = cur - step;
    else if (e.key === "Home") v = lo;
    else if (e.key === "End") v = hi;
    else if (e.key === "Enter") v = def;
    if (v == null) return;
    e.preventDefault();
    apply(v);
    commit();
  });
  el.addEventListener("dblclick", () => { apply(def); commit(); });
  apply(get(), false);
  return { el, refresh: () => apply(get(), false) };
}
