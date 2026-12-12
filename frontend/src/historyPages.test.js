import test from "node:test";
import assert from "node:assert/strict";
import { prependHistoryPage } from "./historyPages.js";

test("older pages prepend in chronological order without losing current reply state", () => {
  const current = [{ history_id: "chat:3", content: "now", status: "completed" }];
  const page = [{ history_id: "chat:1", content: "old" }, { history_id: "chat:3", content: "now", status: "pending" }];
  assert.deepEqual(prependHistoryPage(current, page), [page[0], current[0]]);
  assert.equal(current.length, 1);
});

test("identical content remains distinct across messages and history sources", () => {
  const current = [{ history_id: "chat:1", content: "你好" }];
  const older = [{ history_id: "handoff:1", content: "你好" }, { history_id: "chat:2", content: "你好" }];
  assert.equal(prependHistoryPage(current, older).length, 3);
});

test("stable client message identity prevents retry duplicates", () => {
  const current = [{ message_id: "m1", content: "retry", status: "failed" }];
  assert.deepEqual(prependHistoryPage(current, [{ history_id: "chat:12", message_id: "m1", content: "retry", status: "pending" }]), current);
});
