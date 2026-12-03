// 快捷键显示文字：spec 用 Mac 符号书写，Mac 上连写，其他平台换成 Ctrl+Shift+F 这种写法
import { test } from "node:test";
import assert from "node:assert/strict";
import { keyLabel } from "../../src/flywhl_harness/web/lib/dom.js";

test("Mac 上符号连写", () => {
  assert.equal(keyLabel("⌘ ⇧ F", true), "⌘⇧F");
  assert.equal(keyLabel("⌘ L", true), "⌘L");
  assert.equal(keyLabel("⌃ `", true), "⌃`");
});

test("其他平台换成键名并用 + 连接，不再出现 ⇧ 和粘连的 CtrlL", () => {
  assert.equal(keyLabel("⌘ ⇧ F", false), "Ctrl+Shift+F");
  assert.equal(keyLabel("⌘ L", false), "Ctrl+L");
  assert.equal(keyLabel("⌃ ⇧ `", false), "Ctrl+Shift+`");
  assert.equal(keyLabel("⌘ ⌥ S", false), "Ctrl+Alt+S");
  assert.equal(keyLabel("⌘ ⌫", false), "Ctrl+Backspace");
  assert.equal(keyLabel("⌘ \\", false), "Ctrl+\\");
});

test("备选按法用 / 分隔，各自转换；单个键原样保留", () => {
  assert.equal(keyLabel("⌘ W / ⌥ W", false), "Ctrl+W / Alt+W");
  assert.equal(keyLabel("⌘ W / ⌥ W", true), "⌘W / ⌥W");
  assert.equal(keyLabel("Space / Enter", false), "Space / Enter");
  assert.equal(keyLabel("F2", false), "F2");
  assert.equal(keyLabel("/", false), "/");
});
