// 错误展示文本：从服务端接在后面的响应体里取出 message，取不出就原样显示
import { test } from "node:test";
import assert from "node:assert/strict";
import { branchLabel, costLabel, errorText, snapLabel } from "../../src/flywhl_harness/web/lib/meta.js";

test("OpenAI 风格的错误体只留 message 和不重复的 code", () => {
  const raw = '[rate_limit HTTP 429] {"error":{"message":"最多保留两个工具会话","type":"invalid_request_error","code":"tool_session_limit","param":null}}';
  assert.equal(errorText(raw), "[rate_limit HTTP 429] 最多保留两个工具会话（tool_session_limit）");
  assert.equal(errorText('[auth HTTP 401] {"error":{"message":"invalid_api_key: 密钥无效","code":"invalid_api_key"}}'),
    "[auth HTTP 401] invalid_api_key: 密钥无效");
});

test("其他常见形状：error 是字符串、detail、顶层 message", () => {
  assert.equal(errorText('[server HTTP 500] {"error":"上游挂了"}'), "[server HTTP 500] 上游挂了");
  assert.equal(errorText('[bad_request HTTP 400] {"detail":"参数不对"}'), "[bad_request HTTP 400] 参数不对");
  assert.equal(errorText('{"message":"只有正文"}'), "只有正文");
});

test("截断的 JSON、纯文本、空值原样返回", () => {
  const cut = '[server HTTP 502] {"error":{"message":"很长的一段被截断';
  assert.equal(errorText(cut), cut);
  assert.equal(errorText("连接被重置"), "连接被重置");
  assert.equal(errorText('[x] {"error":{"type":"no_message"}}'), '[x] {"error":{"type":"no_message"}}');
  assert.equal(errorText(null), "");
  assert.equal(errorText('[x] {"a":1} 结尾还有字'), '[x] {"a":1} 结尾还有字');
});

test("快照显示名：工具调用和手动修改换成可读的说法，其他原样", () => {
  assert.equal(snapLabel("before edit exec-26dec016-84f1"), "edit 之前");
  assert.equal(snapLabel("before human edit"), "手动修改之前");
  assert.equal(snapLabel("restore a654fe3f78"), "回滚到 a654fe3f");
  assert.equal(snapLabel("自定义说明"), "自定义说明");
  assert.equal(snapLabel(undefined), "");
});

test("费用为 0 时不显示 $0：多半是没配单价或者没回传用量", () => {
  assert.equal(costLabel(0).text, "—");
  assert.equal(costLabel(undefined).text, "—");
  assert.match(costLabel(0).title, /单价/);
  assert.equal(costLabel(0.5).text, "$0.500");
  assert.equal(costLabel(0.001).text, "<$0.01");
});

test("分支树条目：注入消息显示种类名，角色换成中文", () => {
  assert.equal(branchLabel({ label: "user: <system-reminder>\n本次运行曾暂停", kind_meta: "resume_note" }), "恢复说明");
  assert.equal(branchLabel({ label: "user: 顺便统计行数", kind_meta: "steer" }), "插话：顺便统计行数");
  assert.equal(branchLabel({ label: "assistant:  [ls]" }), "模型：[ls]");
  assert.equal(branchLabel({ label: "tool: 1 库存", kind: "message" }), "工具：1 库存");
  assert.equal(branchLabel({ label: "user: <system-reminder>其他提醒" }), "你：其他提醒");
  assert.equal(branchLabel({ label: "压缩摘要（压缩前约 9 tokens）", kind: "compaction" }), "压缩摘要（压缩前约 9 tokens）");
  assert.equal(branchLabel({ label: "", kind: "label" }), "label");
});
