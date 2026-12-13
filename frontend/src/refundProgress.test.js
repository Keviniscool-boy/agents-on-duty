import test from "node:test";
import assert from "node:assert/strict";
import { createRefundProgress } from "./refundProgress.js";

test("customer receives information requests and review outcomes without reloading the list", async () => {
  let state, status = "processing", lists = 0;
  const progress = createRefundProgress({
    readList: async () => { ++lists; return { refunds: [{ id: "one", status: "pending_review", ticket_status: "pending" }] }; },
    readUpdates: async (ids) => {
      assert.deepEqual(ids, ["one"]);
      return { refunds: [{ id: "one", status: status === "resolved" ? "approved" : "pending_review", ticket_status: status, requested_info: "Photo please" }] };
    }, onChange: (value) => { state = value; },
  });
  await progress.refresh();
  await progress.synchronize();
  assert.equal(state.refunds[0].requested_info, "Photo please");
  assert.equal(state.refunds[0].ticket_status, "processing");
  status = "resolved";
  await progress.synchronize();
  assert.equal(state.refunds[0].status, "approved");
  assert.equal(lists, 1);
  progress.dispose();
});

test("confirmed write remains successful when refresh fails, and repeated writes wait for a manual refresh", async () => {
  let state, offline = false, writes = 0;
  const progress = createRefundProgress({
    readList: async () => {
      if (offline) throw new Error("offline");
      return { refunds: [{ id: "one", status: "pending_review" }] };
    }, readUpdates: assert.fail, onChange: (value) => { state = value; },
  });
  await progress.refresh();
  offline = true;
  const result = await progress.mutate(async () => { ++writes; return { id: "one", status: "cancelled" }; });
  assert.equal(result.status, "cancelled");
  assert.equal(state.stale, true);
  assert.equal(state.error, "offline");
  assert.equal(state.refunds[0].status, "pending_review");
  await assert.rejects(progress.mutate(async () => { ++writes; }), /更新退款列表/);
  await progress.synchronize();
  assert.equal(writes, 1);
  offline = false;
  await progress.refresh();
  assert.equal(state.stale, false);
  assert.equal(state.error, "");
  progress.dispose();
});

test("a write invalidates a late old snapshot and does not run overlapping background reads", async () => {
  let state, release, oldSignal, lists = 0, updates = 0;
  const progress = createRefundProgress({
    readList: async () => ({ refunds: [{ id: "one", status: ++lists === 1 ? "pending_review" : "cancelled" }] }),
    readUpdates: (ids, signal) => { ++updates; oldSignal = signal; return new Promise((resolve) => { release = resolve; }); },
    onChange: (value) => { state = value; },
  });
  await progress.refresh();
  const old = progress.synchronize();
  await progress.synchronize();
  assert.equal(updates, 1);
  await progress.mutate(async () => {
    await progress.synchronize();
    await progress.refresh();
    assert.equal(lists, 1);
    return { status: "cancelled" };
  });
  assert.equal(oldSignal.aborted, true);
  release({ refunds: [{ id: "one", status: "pending_review" }] });
  await old;
  assert.equal(state.refunds[0].status, "cancelled");
  assert.equal(state.writing, false);
  progress.dispose();
});

test("large lists use bounded batches, applying no partial result when one read fails", async () => {
  let state, failed = true, calls = 0;
  const rows = Array.from({ length: 205 }, (_, id) => ({ id: String(id), ticket_status: "pending" }));
  const progress = createRefundProgress({
    readList: async () => ({ refunds: rows }),
    readUpdates: async (ids) => {
      ++calls;
      assert.ok(ids.length <= 100);
      if (calls === 2 && failed) throw new Error("offline");
      return { refunds: ids.map((id) => ({ id, ticket_status: "processing" })) };
    }, onChange: (value) => { state = value; },
  });
  await progress.refresh();
  await assert.rejects(progress.synchronize(), /offline/);
  assert.ok(state.refunds.every((row) => row.ticket_status === "pending"));
  failed = false;
  calls = 0;
  await progress.synchronize();
  assert.equal(calls, 3);
  assert.equal(state.refunds.length, 205);
  assert.ok(state.refunds.every((row) => row.ticket_status === "processing"));
  assert.equal(state.error, "");
  progress.dispose();
});

test("hiding and leaving cancel background reads silently and ignore late snapshots", async () => {
  let state, release, changes = 0;
  const progress = createRefundProgress({
    readList: async () => ({ refunds: [{ id: "one", status: "pending_review" }] }),
    readUpdates: () => new Promise((resolve) => { release = resolve; }),
    onChange: (value) => { ++changes; state = value; },
  });
  await progress.refresh();
  const controller = new AbortController();
  const hidden = progress.synchronize(controller);
  controller.abort(Symbol("hidden"));
  release({ refunds: [{ id: "one", status: "approved" }] });
  await hidden;
  assert.equal(state.refunds[0].status, "pending_review");
  assert.equal(state.error, "");
  const leaving = progress.synchronize();
  progress.dispose();
  const before = changes;
  release({ refunds: [{ id: "one", status: "approved" }] });
  await leaving;
  assert.equal(changes, before);
});

test("a timed out update preserves refunds and releases the next retry", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  let state, reads = 0;
  const progress = createRefundProgress({
    readList: async () => ({ refunds: [{ id: "one", status: "pending_review" }] }),
    readUpdates: (ids, signal) => ++reads === 1
      ? new Promise((resolve, reject) => signal.addEventListener("abort", () => reject(new Error("aborted")), { once: true }))
      : Promise.resolve({ refunds: [{ id: "one", status: "approved" }] }),
    onChange: (value) => { state = value; },
  });
  await progress.refresh();
  const timeout = assert.rejects(progress.synchronize(), { name: "TimeoutError" });
  t.mock.timers.tick(15000);
  await timeout;
  assert.match(state.error, /退款进度超时/);
  assert.equal(state.refunds[0].status, "pending_review");
  await progress.synchronize();
  assert.equal(state.refunds[0].status, "approved");
  progress.dispose();
});
