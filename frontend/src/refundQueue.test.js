import test from "node:test";
import assert from "node:assert/strict";
import { createRefundQueue } from "./refundQueue.js";

test("refund paging appends without duplicates and retains its cursor after failure", async () => {
  let state, fail = true;
  const queue = createRefundQueue({
    readQueue: async (_signal, before) => {
      if (!before) return { refunds: [{ id: "new" }], revision: "one", next_cursor: "older" };
      assert.equal(before, "older");
      if (fail) throw new Error("offline");
      return { refunds: [{ id: "new" }, { id: "old" }], revision: "two", next_cursor: null };
    },
    readRevision: async () => ({ revision: "two" }), onChange: (value) => { state = value; },
  });
  await queue.refresh();
  await queue.loadMore();
  assert.equal(state.cursor, "older");
  assert.deepEqual(state.refunds, [{ id: "new" }]);
  fail = false;
  await queue.loadMore();
  assert.deepEqual(state.refunds, [{ id: "new" }, { id: "old" }]);
  assert.equal(state.cursor, null);
  assert.equal(state.updatesAvailable, true);
  await queue.refresh();
  assert.equal(state.cursor, "older");
  queue.dispose();
});

test("queue changes signal an update without replacing the operator's list", async () => {
  let state, revision = "first", reads = 0;
  const queue = createRefundQueue({
    readQueue: async () => { ++reads; return { refunds: [{ id: revision }], revision }; },
    readRevision: async () => ({ revision }), onChange: (value) => { state = value; },
  });
  await queue.refresh();
  revision = "second";
  await queue.check();
  assert.equal(state.updatesAvailable, true);
  assert.deepEqual(state.refunds, [{ id: "first" }]);
  assert.equal(reads, 1);
  await queue.refresh();
  assert.deepEqual(state.refunds, [{ id: "second" }]);
  assert.equal(state.updatesAvailable, false);
  queue.dispose();
});

test("network failures retain the queue and update notice, with a successful retry", async () => {
  let state, offline = false, revision = "one";
  const queue = createRefundQueue({
    readQueue: async () => { if (offline) throw new Error("offline"); return { refunds: [{ id: revision }], revision }; },
    readRevision: async () => { if (offline) throw new Error("offline"); return { revision }; },
    onChange: (value) => { state = value; },
  });
  await queue.refresh();
  revision = "two";
  await queue.check();
  offline = true;
  await assert.rejects(queue.check(), /offline/);
  assert.equal(state.updatesAvailable, true);
  assert.equal(state.updateError, "offline");
  assert.equal(await queue.refresh(), undefined);
  assert.equal(state.error, "offline");
  assert.deepEqual(state.refunds, [{ id: "one" }]);
  offline = false;
  await queue.refresh();
  assert.equal(state.updatesAvailable, false);
  assert.equal(state.error, "");
  assert.equal(state.updateError, "");
  queue.dispose();
});

test("manual refresh invalidates an old check, and concurrent checks are skipped", async () => {
  let state, release, signal, revision = "one", reads = 0;
  const queue = createRefundQueue({
    readQueue: async () => ({ refunds: [{ id: revision }], revision }),
    readRevision: (control) => { ++reads; signal = control; return new Promise((resolve) => { release = resolve; }); },
    onChange: (value) => { state = value; },
  });
  await queue.check();
  assert.equal(reads, 0);
  await queue.refresh();
  const old = queue.check();
  await queue.check();
  assert.equal(reads, 1);
  revision = "two";
  await queue.refresh();
  assert.equal(signal.aborted, true);
  release({ revision: "one" });
  await old;
  assert.equal(state.updatesAvailable, false);
  assert.deepEqual(state.refunds, [{ id: "two" }]);
  queue.dispose();
});

test("hidden and unmounted views ignore late results without reporting failures", async () => {
  let state, release, changes = 0;
  const queue = createRefundQueue({
    readQueue: async () => ({ refunds: [{ id: "one" }], revision: "one" }),
    readRevision: () => new Promise((resolve) => { release = resolve; }),
    onChange: (value) => { ++changes; state = value; },
  });
  await queue.refresh();
  const controller = new AbortController();
  const hidden = queue.check(controller);
  controller.abort(Symbol("hidden"));
  release({ revision: "two" });
  await hidden;
  assert.equal(state.updateError, "");
  assert.equal(state.updatesAvailable, false);
  const leaving = queue.check();
  queue.dispose();
  const before = changes;
  release({ revision: "two" });
  await leaving;
  assert.equal(changes, before);
});

test("timed out checks are visible and a later check can recover", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  let state, reads = 0;
  const queue = createRefundQueue({
    readQueue: async () => ({ refunds: [{ id: "one" }], revision: "one" }),
    readRevision: (signal) => ++reads === 1
      ? new Promise((resolve, reject) => signal.addEventListener("abort", () => reject(new Error("aborted")), { once: true }))
      : Promise.resolve({ revision: "two" }),
    onChange: (value) => { state = value; },
  });
  await queue.refresh();
  const timeout = assert.rejects(queue.check(), { name: "TimeoutError" });
  t.mock.timers.tick(15000);
  await timeout;
  assert.match(state.updateError, /退款队列超时/);
  assert.deepEqual(state.refunds, [{ id: "one" }]);
  await queue.check();
  assert.equal(state.updatesAvailable, true);
  assert.equal(state.updateError, "");
  queue.dispose();
});
