// 配置表单的取值转换：输入框留空表示不设置；类型、范围不对给出中文提示；冲突后在新版本上重放改动
import { test } from "node:test";
import assert from "node:assert/strict";
import { diffKeys, display, matches, parseText, rebase, same, sourceOf, toText } from "../../src/flywhl_harness/web/lib/configform.js";

const int = { key: "budget.max_turns", kind: "int", lo: 1, default: 40 };
const ratio = { key: "context.compact_threshold", kind: "float", lo: 0, lo_open: true, hi: 1, default: 0.8 };

test("数字：留空是不设置，范围和格式都检查", () => {
  assert.deepEqual(parseText(int, "  "), { unset: true });
  assert.deepEqual(parseText(int, " 12 "), { value: 12 });
  assert.match(parseText(int, "1.5").error, /整数/);
  assert.match(parseText(int, "0").error, /不能小于 1/);
  assert.deepEqual(parseText(ratio, "0.5"), { value: 0.5 });
  assert.match(parseText(ratio, "0").error, /要大于 0/);
  assert.match(parseText(ratio, "1.2").error, /不能大于 1/);
  assert.match(parseText(ratio, "abc").error, /数字/);
});

test("列表按行拆、JSON 要和默认值同一形状、提示词保留原样", () => {
  const backends = { key: "web.backends", kind: "list", choices: ["deepseek", "bocha"], default: ["deepseek"] };
  assert.deepEqual(parseText(backends, "deepseek\n\n bocha \n"), { value: ["deepseek", "bocha"] });
  assert.match(parseText(backends, "google").error, /不认识：google/);
  const hooks = { key: "hooks", kind: "json", default: [] };
  assert.deepEqual(parseText(hooks, '[{"event":"stop"}]'), { value: [{ event: "stop" }] });
  assert.match(parseText(hooks, "{}").error, /数组/);
  assert.match(parseText(hooks, "[").error, /JSON 格式不对/);
  const prompt = { key: "system_prompt", kind: "text" };
  assert.deepEqual(parseText(prompt, "  第一行\n第二行\n"), { value: "  第一行\n第二行\n" });
});

test("开关与枚举只认给定的取值", () => {
  assert.deepEqual(parseText({ kind: "bool" }, "false"), { value: false });
  assert.match(parseText({ kind: "enum", choices: [null, "enabled", "disabled"] }, "maybe").error, /enabled、disabled/);
});

test("回显与展示", () => {
  assert.equal(toText({ kind: "list" }, ["a", "b"]), "a\nb");
  assert.equal(toText({ kind: "json" }, { a: 1 }), '{\n  "a": 1\n}');
  assert.equal(toText(int, undefined), "");
  assert.equal(display({ key: "budget.max_cost_usd", kind: "float" }, null), "不限");
  assert.equal(display({ kind: "bool" }, true), "开");
  assert.equal(display({ kind: "json" }, { m: {}, n: {} }), "m、n");
  assert.equal(display({ kind: "secret" }, "sk-x"), "<已隐藏>");
});

test("改动比较不看对象键的顺序", () => {
  assert.ok(same({ a: 1, b: [1, { c: 2, d: 3 }] }, { b: [1, { d: 3, c: 2 }], a: 1 }));
  assert.deepEqual(diffKeys({ a: 1, b: { x: 1, y: 2 } }, { b: { y: 2, x: 1 }, c: 3 }), ["a", "c"]);
});

test("冲突后在新版本上重放：只重放这里改过的键，别处的改动保留", () => {
  const before = { model: "a", "budget.max_turns": 10, temperature: 0.2 };
  const draft = { model: "b", temperature: 0.2 };                      // 改了 model，删了 max_turns
  const theirs = { model: "a", "budget.max_turns": 10, temperature: 0.7, "web.enabled": true };
  assert.deepEqual(rebase(before, draft, theirs), { model: "b", temperature: 0.7, "web.enabled": true });
});

test("来源取优先级最高的一层；筛选匹配名字、键名和说明", () => {
  assert.equal(sourceOf({ hooks: ["user", "project"] }, "hooks"), "project");
  assert.equal(sourceOf({}, "model"), "default");
  const f = { key: "budget.max_turns", label: "最多轮次", help: "一次运行最多几轮" };
  assert.ok(matches(f, "MAX_TURNS") && matches(f, "轮次") && matches(f, "一次运行") && !matches(f, "沙箱"));
});
