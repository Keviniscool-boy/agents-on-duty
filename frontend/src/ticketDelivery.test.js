import test from "node:test";
import assert from "node:assert/strict";
import { mergeTicketMessages, catchUpTicketMessages, confirmsPendingReply, readTicketPage } from "./ticketDelivery.js";

test("overlapping old and new pages merge by server id without collapsing equal content", () => {
  const current = [{ id: 3, content: "same" }, { id: 4, content: "same" }];
  const next = mergeTicketMessages(current, [{ id: 2, content: "older" }, { id: 3, content: "same", message_id: "stable" }]);
  assert.deepEqual(next.map((m) => m.id), [2, 3, 4]);
  assert.equal(next[1].message_id, "stable");
  assert.equal(current[0].message_id, undefined);
});

test("catchup drains all pages after disconnect, including an initially empty thread", async () => {
  const calls = [], received = [];
  await catchUpTicketMessages(async (after) => {
    calls.push(after);
    return after === 0 ? { messages: [1, 2], has_more: true, next_cursor: 2 }
      : after === 2 ? { messages: [3, 4], has_more: true, next_cursor: 4 }
      : { messages: [5], has_more: false, next_cursor: null };
  }, 0, (page) => received.push(...page.messages));
  assert.deepEqual(calls, [0, 2, 4]);
  assert.deepEqual(received, [1, 2, 3, 4, 5]);
});

test("catchup fails visibly on network errors or non advancing cursors", async () => {
  await assert.rejects(catchUpTicketMessages(async () => { throw new Error("offline"); }, 9, () => {}), /offline/);
  await assert.rejects(catchUpTicketMessages(async () => ({ has_more: true, next_cursor: 9 }), 9, () => {}), /游标/);
});

test("legacy messages without an id never acknowledge an absent pending reply", () => {
  const legacy = { id: 1, sender_role: "user", sender_name: "Kevin", content: "hello" };
  assert.equal(confirmsPendingReply(null, legacy, "user", "Kevin"), false);
  assert.equal(confirmsPendingReply({}, legacy, "user", "Kevin"), false);
  const pending = { message_id: "stable", content: "hello" };
  const saved = { ...legacy, message_id: "stable" };
  assert.equal(confirmsPendingReply(pending, saved, "user", "Kevin"), true);
  assert.equal(confirmsPendingReply(pending, saved, "agent", "Kevin"), false);
  assert.equal(confirmsPendingReply(pending, { ...saved, content: "different" }, "user", "Kevin"), false);
});

test("a stalled read times out and a subsequent catchup still uses the last continuous cursor", async () => {
  const cursors = [];
  await assert.rejects(catchUpTicketMessages((after) => {
    cursors.push(after);
    return readTicketPage((signal) => new Promise((resolve, reject) => {
      signal.addEventListener("abort", () => reject(new Error("aborted")), { once: true });
    }), new AbortController(), 5);
  }, 42, () => assert.fail("a timed out read must not apply a page")), /超时/);
  const messages = [];
  await catchUpTicketMessages(async (after) => {
    cursors.push(after);
    return { messages: [{ id: 43 }], has_more: false };
  }, 42, (page) => messages.push(...page.messages));
  assert.deepEqual(cursors, [42, 42]);
  assert.deepEqual(messages, [{ id: 43 }]);
});
