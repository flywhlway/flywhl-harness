// Markdown 行内渲染：占位符不能落进链接地址（图片、行内代码换回 HTML 后会把 href 属性提前闭合）
import { test } from "node:test";
import assert from "node:assert/strict";
import { md } from "../../src/flywhl_harness/web/md.js";

const hrefs = (html) => [...html.matchAll(/href="([^"]*)"/g)].map((m) => m[1]);

test("图片或行内代码夹在链接地址里时不生成链接", () => {
  for (const src of ["[t](https://x/![a](b))", "[t](https://x/`c`)"]) {
    const html = md(src);
    assert.ok(!/<a [^>]*href="https:\/\/x\/</.test(html), html);
    for (const h of hrefs(html)) assert.ok(!/[<>\u0000\u0001]/.test(h), h);
  }
});

test("普通外链照常渲染", () => {
  const html = md("看 [文档](https://example.com/a?b=1) 和 `code`");
  assert.deepEqual(hrefs(html), ["https://example.com/a?b=1"]);
  assert.match(html, /<code>code<\/code>/);
});
