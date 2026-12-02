// xterm.js 的入口：终端本体和三个常驻插件；WebGL 渲染器较大，按需动态加载（失败时退回 DOM 渲染）。
export { Terminal } from "@xterm/xterm";
export { FitAddon } from "@xterm/addon-fit";
export { SearchAddon } from "@xterm/addon-search";
export { WebLinksAddon } from "@xterm/addon-web-links";

export const loadWebgl = () => import("@xterm/addon-webgl").then((m) => m.WebglAddon);
