import test from "node:test";
import assert from "node:assert/strict";
import { createCustomerTickets } from "./customerTickets.js";

test("customer sees claim, reply and resolution across loaded pages without losing pagination", async () => {
  let state, reads = 0;
  const list = createCustomerTickets({
    readPage: async () => ++reads === 1
      ? { tickets: [{ ticket_id: "new", status: "pending" }], next_cursor: "older" }
      : { tickets: [{ ticket_id: "old", status: "pending" }], next_cursor: "oldest" },
    readUpdates: async (ids) => {
      assert.deepEqual(ids, ["new", "old"]);
      return { tickets: [{ ticket_id: "old", status: "resolved", assigned_to: "Alice", latest_reply: { id: 19, content: "Done" } }] };
    },
    onChange: (value) => { state = value; },
  });
  await list.refresh();
  await list.loadMore();
  await list.synchronize();
  assert.deepEqual(state.tickets.map((t) => t.ticket_id), ["new", "old"]);
  assert.equal(state.tickets[1].status, "resolved");
  assert.equal(state.tickets[1].assigned_to, "Alice");
  assert.equal(state.tickets[1].latest_reply.content, "Done");
  assert.equal(state.cursor, "oldest");
  list.dispose();
});

test("hiding the page cancels a background read silently and a visible retry still works", async () => {
  let state, reads = 0;
  const list = createCustomerTickets({
    readPage: async () => ({ tickets: [{ ticket_id: "one", status: "pending" }], next_cursor: null }),
    readUpdates: (ids, signal) => ++reads === 1
      ? new Promise((resolve, reject) => signal.addEventListener("abort", () => reject(new Error("aborted")), { once: true }))
      : Promise.resolve({ tickets: [{ ticket_id: "one", status: "processing" }] }),
    onChange: (value) => { state = value; },
  });
  await list.refresh();
  const controller = new AbortController();
  const read = list.synchronize(controller);
  controller.abort(Symbol("hidden"));
  await read;
  assert.equal(state.updateError, "");
  assert.equal(state.tickets[0].status, "pending");
  await list.synchronize();
  assert.equal(state.tickets[0].status, "processing");
  list.dispose();
});

test("network and manual refresh failures retain rows and cursor, with a successful retry", async () => {
  let state, offline = false;
  const list = createCustomerTickets({
    readPage: async () => {
      if (offline) throw new Error("offline");
      return { tickets: [{ ticket_id: "one", status: "pending" }], next_cursor: "older" };
    },
    readUpdates: async () => {
      if (offline) throw new Error("offline");
      return { tickets: [{ ticket_id: "one", status: "processing" }] };
    },
    onChange: (value) => { state = value; },
  });
  await list.refresh();
  offline = true;
  await assert.rejects(list.synchronize(), /offline/);
  assert.equal(state.updateError, "offline");
  await list.refresh();
  assert.equal(state.error, "offline");
  assert.equal(state.tickets[0].status, "pending");
  assert.equal(state.cursor, "older");
  offline = false;
  await list.synchronize();
  assert.equal(state.updateError, "");
  assert.equal(state.tickets[0].status, "processing");
  list.dispose();
});

test("manual refresh cancels an older background request and ignores its late result", async () => {
  let state, resolve, control, pages = 0;
  const list = createCustomerTickets({
    readPage: async () => ({ tickets: [{ ticket_id: "one", status: ++pages === 1 ? "pending" : "resolved" }], next_cursor: null }),
    readUpdates: (ids, signal) => { control = signal; return new Promise((done) => { resolve = done; }); },
    onChange: (value) => { state = value; },
  });
  await list.refresh();
  const old = list.synchronize();
  await list.refresh();
  assert.equal(control.aborted, true);
  resolve({ tickets: [{ ticket_id: "one", status: "processing" }] });
  await old;
  assert.equal(state.tickets[0].status, "resolved");
  assert.equal(state.updateError, "");
  list.dispose();
});

test("an open conversation's newer status survives an older snapshot, retaining its reply preview", async () => {
  let state, resolve;
  const list = createCustomerTickets({
    readPage: async () => ({ tickets: [{ ticket_id: "one", status: "pending", updated_at: "2026-12-13T01:00:00Z", latest_reply: { id: 4, content: "Hello" } }], next_cursor: null }),
    readUpdates: () => new Promise((done) => { resolve = done; }),
    onChange: (value) => { state = value; },
  });
  await list.refresh();
  const read = list.synchronize();
  list.update({ ticket_id: "one", status: "resolved", updated_at: "2026-12-13T03:00:00Z" });
  resolve({ tickets: [{ ticket_id: "one", status: "processing", updated_at: "2026-12-13T02:00:00Z", latest_reply: { id: 5, content: "Done" } }] });
  await read;
  assert.equal(state.tickets[0].status, "resolved");
  assert.equal(state.tickets[0].latest_reply.content, "Done");
  list.dispose();
});

test("large loaded lists synchronize in bounded batches and a later batch failure applies nothing", async () => {
  let state, reads = 0, fail = true;
  const tickets = Array.from({ length: 205 }, (_, i) => ({ ticket_id: String(i), status: "pending" }));
  const list = createCustomerTickets({
    readPage: async (cursor) => ({ tickets: cursor ? tickets.slice(100) : tickets.slice(0, 100), next_cursor: cursor ? null : "older" }),
    readUpdates: async (ids) => {
      ++reads;
      assert.ok(ids.length <= 100);
      if (reads === 2 && fail) throw new Error("second batch failed");
      return { tickets: ids.map((id) => ({ ticket_id: id, status: "resolved" })) };
    },
    onChange: (value) => { state = value; },
  });
  await list.refresh();
  await list.loadMore();
  await assert.rejects(list.synchronize(), /second batch failed/);
  assert.equal(state.tickets.length, 205);
  assert.ok(state.tickets.every((ticket) => ticket.status === "pending"));
  fail = false;
  reads = 0;
  await list.synchronize();
  assert.equal(reads, 3);
  assert.ok(state.tickets.every((ticket) => ticket.status === "resolved"));
  list.dispose();
});

test("unmount cancels work and does not publish its late response", async () => {
  let changes = 0, resolve, signal;
  const list = createCustomerTickets({
    readPage: async () => ({ tickets: [{ ticket_id: "one" }], next_cursor: null }),
    readUpdates: (ids, control) => { signal = control; return new Promise((done) => { resolve = done; }); },
    onChange: () => { ++changes; },
  });
  await list.refresh();
  const reading = list.synchronize();
  const before = changes;
  list.dispose();
  assert.equal(signal.aborted, true);
  resolve({ tickets: [{ ticket_id: "one", status: "resolved" }] });
  await reading;
  assert.equal(changes, before);
});

test("initial failure is recoverable by the same background sync without duplicate concurrent reads", async () => {
  let state, reads = 0, release;
  const list = createCustomerTickets({
    readPage: async () => {
      if (++reads === 1) throw new Error("offline");
      return new Promise((done) => { release = done; });
    },
    readUpdates: assert.fail,
    onChange: (value) => { state = value; },
  });
  await list.refresh();
  const retry = list.synchronize();
  await list.loadMore();
  await list.synchronize();
  assert.equal(reads, 2);
  release({ tickets: [{ ticket_id: "one" }], next_cursor: null });
  await retry;
  assert.equal(state.error, "");
  assert.equal(state.tickets.length, 1);
  list.dispose();
});

test("a stalled snapshot times out visibly and releases the next retry", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  let state, reads = 0;
  const list = createCustomerTickets({
    readPage: async () => ({ tickets: [{ ticket_id: "one" }], next_cursor: null }),
    readUpdates: (ids, signal) => ++reads === 1
      ? new Promise((resolve, reject) => signal.addEventListener("abort", () => reject(new Error("aborted")), { once: true }))
      : Promise.resolve({ tickets: [{ ticket_id: "one", status: "resolved" }] }),
    onChange: (value) => { state = value; },
  });
  await list.refresh();
  const timeout = assert.rejects(list.synchronize(), { name: "TimeoutError" });
  t.mock.timers.tick(15000);
  await timeout;
  assert.match(state.updateError, /超时/);
  await list.synchronize();
  assert.equal(state.updateError, "");
  assert.equal(state.tickets[0].status, "resolved");
  list.dispose();
});

test("a delayed manual refresh cannot undo a newer status obtained from the open conversation", async () => {
  let state, release, pages = 0;
  const list = createCustomerTickets({
    readPage: async () => ++pages === 1
      ? { tickets: [{ ticket_id: "one", status: "pending", updated_at: "2026-12-13T01:00:00Z" }], next_cursor: null }
      : new Promise((resolve) => { release = resolve; }),
    readUpdates: assert.fail,
    onChange: (value) => { state = value; },
  });
  await list.refresh();
  const refreshing = list.refresh();
  list.update({ ticket_id: "one", status: "resolved", updated_at: "2026-12-13T03:00:00Z" });
  release({ tickets: [{ ticket_id: "one", status: "processing", updated_at: "2026-12-13T02:00:00Z" }], next_cursor: null });
  await refreshing;
  assert.equal(state.tickets[0].status, "resolved");
  list.dispose();
});
