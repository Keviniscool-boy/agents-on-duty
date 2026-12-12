import test from "node:test";
import assert from "node:assert/strict";
import { createActionHistory } from "./actionHistory.js";

const actions = (first, last) => Array.from({ length: last - first + 1 }, (_, i) => ({ id: first + i, action: "claim" }));
const page = (first, last, cursor = null) => ({ actions: actions(first, last), has_more: cursor !== null, next_cursor: cursor });
function history(readPage) {
  let state;
  return { controller: createActionHistory({ readPage, onChange: (value) => { state = value; } }), state: () => state };
}

test("loading older actions and catching up new ones never truncates the loaded timeline", async () => {
  const reads = [];
  const h = history(async (query) => {
    reads.push(query);
    return reads.length === 1 ? page(111, 140, 111) : reads.length === 2 ? page(81, 110, 81) : page(141, 145);
  });
  await h.controller.refresh();
  await h.controller.loadOlder();
  await h.controller.refresh();
  assert.deepEqual(reads, [{ limit: 30 }, { limit: 30, before: 111 }, { limit: 100, after: 140 }]);
  assert.deepEqual(h.state().actions.map((a) => a.id), actions(81, 145).map((a) => a.id));
  assert.equal(h.state().cursor, 81);
});

test("a revision received during an initial read is checked after that read finishes", async () => {
  let release, reads = 0;
  const h = history(async () => {
    ++reads;
    return reads === 1 ? new Promise((resolve) => { release = resolve; }) : page(11, 11);
  });
  const initial = h.controller.refresh();
  await h.controller.refresh();
  assert.equal(reads, 1);
  release(page(1, 10));
  await initial;
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(reads, 2);
  assert.deepEqual(h.state().actions.map((a) => a.id), actions(1, 11).map((a) => a.id));
});

test("a failed older page retains records and its cursor for the same retry", async () => {
  let reads = 0;
  const h = history(async () => {
    ++reads;
    if (reads === 2) throw new Error("offline");
    return reads === 1 ? page(31, 60, 31) : page(1, 30);
  });
  await h.controller.refresh();
  await h.controller.loadOlder();
  assert.equal(h.state().actions.length, 30);
  assert.equal(h.state().cursor, 31);
  assert.equal(h.state().error, "offline");
  await h.controller.loadOlder();
  assert.equal(h.state().actions.length, 60);
  assert.equal(h.state().cursor, null);
  assert.equal(h.state().error, "");
});

test("unmount cancels the owned read and ignores its late result", async () => {
  let release, control, changes = 0;
  const controller = createActionHistory({ readPage: async (query, owner) => {
    control = owner;
    return new Promise((resolve) => { release = resolve; });
  }, onChange: () => { ++changes; } });
  const pending = controller.refresh();
  controller.stop();
  const before = changes;
  assert.equal(control.signal.aborted, true);
  release(page(1, 3));
  await pending;
  assert.equal(changes, before);
});

test("catchup is bounded and can continue later without losing the older cursor", async () => {
  let reads = 0;
  const h = history(async ({ after }) => {
    ++reads;
    return reads === 1 ? page(31, 60, 31) : reads <= 11 ? page(after + 1, after + 100, after + 100) : page(after + 1, after + 2);
  });
  await h.controller.refresh();
  await h.controller.refresh();
  assert.equal(reads, 11);
  assert.equal(h.state().newerRemaining, true);
  assert.equal(h.state().actions.length, 1030);
  assert.equal(h.state().cursor, 31);
  await h.controller.refresh();
  assert.equal(h.state().newerRemaining, false);
  assert.equal(h.state().actions.length, 1032);
});

test("invalid or non advancing pages fail visibly without advancing the timeline", async () => {
  let reads = 0;
  const h = history(async () => ++reads === 1 ? page(31, 60, 31) : page(61, 62, 60));
  await h.controller.refresh();
  await h.controller.refresh();
  assert.equal(h.state().actions.length, 30);
  assert.match(h.state().error, /游标/);
  assert.equal(h.state().cursor, 31);
});
