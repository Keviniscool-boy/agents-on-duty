import test from "node:test";
import assert from "node:assert/strict";
import { requestErrorMessage, resumeNotice } from "./recoveryFeedback.js";

test("busy requests retain the server error and show its retry delay", () => {
  const message = requestErrorMessage("会话正在处理", "253");
  assert.match(message, /会话正在处理/);
  assert.match(message, /253 秒/);
  assert.match(message, /保留原消息/);
  assert.equal(requestErrorMessage({ message: "不可访问" }), "不可访问");
});

test("invalid or absent delays do not invent a wait time", () => {
  for (const delay of [undefined, null, "", "-1", "abc", "Infinity", "1.5", "9007199254740992", 0]) {
    assert.equal(requestErrorMessage("失败", delay), "失败");
  }
});

test("resume success requires confirmation; pending and absent events stay distinct", () => {
  assert.match(resumeNotice({ resumed: true, pending: false }), /会话已恢复/);
  assert.match(resumeNotice({ resumed: false, pending: true, retry_after: 45 }), /45 秒/);
  assert.match(resumeNotice({ resumed: false, pending: true }), /尚未完成/);
  assert.match(resumeNotice({ resumed: false, pending: false }), /没有待恢复/);
  assert.doesNotMatch(resumeNotice({ resumed: false, pending: false }), /会话已恢复/);
});
