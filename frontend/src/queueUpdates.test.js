import test from "node:test";
import assert from "node:assert/strict";
import { ticketPageFingerprint, watchTicketQueue } from "./queueUpdates.js";

const flush = () => new Promise((resolve) => setImmediate(resolve));
function visibility() {
  const listeners = new Set();
  return {
    hidden: false,
    addEventListener(event, listener) { assert.equal(event, "visibilitychange"); listeners.add(listener); },
    removeEventListener(event, listener) { listeners.delete(listener); },
    setHidden(hidden) { this.hidden = hidden; listeners.forEach((listener) => listener()); },
    get listeners() { return listeners.size; },
  };
}

test("queue snapshots detect new arrivals, ownership/status changes and page boundaries", () => {
  const page = { tickets: [{ ticket_id: "one", status: "pending", assigned_to_id: "", updated_at: "before" }], next_cursor: null };
  assert.equal(ticketPageFingerprint(page), ticketPageFingerprint(structuredClone(page)));
  for (const changed of [
    { ...page, tickets: [{ ticket_id: "new", status: "pending" }, ...page.tickets] },
    { ...page, tickets: [{ ...page.tickets[0], status: "resolved" }] },
    { ...page, tickets: [{ ...page.tickets[0], assigned_to_id: "other" }] },
    { ...page, tickets: [] },
    { ...page, next_cursor: "another-page" },
  ]) assert.notEqual(ticketPageFingerprint(page), ticketPageFingerprint(changed));
});

test("checking does not duplicate initial loading and reports the observed page", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const page = { tickets: [{ ticket_id: "incoming" }] };
  const observed = [];
  let reads = 0;
  const stop = watchTicketQueue({ visibility: visibility(), read: async () => { ++reads; return page; }, onPage: (value) => observed.push(value), onError: assert.fail });
  t.after(stop);
  assert.equal(reads, 0);
  t.mock.timers.tick(15000);
  await flush();
  assert.equal(reads, 1);
  assert.deepEqual(observed, [page]);
});

test("hidden pages abort reads and returning to the page checks immediately", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const view = visibility();
  let reads = 0, controller;
  const observed = [];
  const stop = watchTicketQueue({ visibility: view, read: (control) => {
    ++reads; controller = control;
    if (reads > 1) return Promise.resolve("fresh");
    return new Promise((resolve, reject) => control.signal.addEventListener("abort", () => reject(new Error("aborted")), { once: true }));
  }, onPage: (value) => observed.push(value), onError: assert.fail });
  t.after(stop);
  t.mock.timers.tick(15000);
  assert.equal(reads, 1);
  view.setHidden(true);
  assert.equal(controller.signal.aborted, true);
  await flush();
  t.mock.timers.tick(60000);
  assert.equal(reads, 1);
  view.setHidden(false);
  await flush();
  assert.equal(reads, 2);
  assert.deepEqual(observed, ["fresh"]);
});

test("slow checks never overlap; failures back off and success restores the interval", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const view = visibility();
  let reads = 0, fail;
  const errors = [];
  const stop = watchTicketQueue({ visibility: view, read: () => {
    ++reads;
    if (reads === 1) return new Promise((resolve, reject) => { fail = reject; });
    return Promise.resolve("recovered");
  }, onPage: () => {}, onError: (error) => errors.push(error.message) });
  t.after(stop);
  t.mock.timers.tick(15000);
  t.mock.timers.tick(60000);
  view.setHidden(false);
  assert.equal(reads, 1);
  fail(new Error("disconnected"));
  await flush();
  assert.deepEqual(errors, ["disconnected"]);
  t.mock.timers.tick(29999);
  assert.equal(reads, 1);
  t.mock.timers.tick(1);
  await flush();
  assert.equal(reads, 2);
  t.mock.timers.tick(15000);
  await flush();
  assert.equal(reads, 3);
});

test("unmount or filter replacement aborts old work and rejects its late result", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const view = visibility();
  let resolve, controller;
  const observed = [];
  const stop = watchTicketQueue({ visibility: view, read: (control) => {
    controller = control;
    return new Promise((done) => { resolve = done; });
  }, onPage: (value) => observed.push(value), onError: assert.fail });
  t.mock.timers.tick(15000);
  stop();
  assert.equal(controller.signal.aborted, true);
  assert.equal(view.listeners, 0);
  resolve("old-filter-result");
  await flush();
  t.mock.timers.tick(60000);
  assert.deepEqual(observed, []);
});

test("a request timeout is visible and backs off rather than being mistaken for page cleanup", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const errors = [];
  let reads = 0;
  const stop = watchTicketQueue({ visibility: visibility(), read: async (controller) => {
    ++reads;
    controller.abort();
    throw new Error("读取工单超时，请重试更新");
  }, onPage: assert.fail, onError: (error) => errors.push(error.message) });
  t.after(stop);
  t.mock.timers.tick(15000);
  await flush();
  assert.deepEqual(errors, ["读取工单超时，请重试更新"]);
  t.mock.timers.tick(15000);
  assert.equal(reads, 1);
});

test("returning before an aborted read settles schedules a fresh check without overlapping", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const view = visibility();
  let reads = 0, resolve;
  const observed = [];
  const stop = watchTicketQueue({ visibility: view, read: () => {
    ++reads;
    return reads === 1 ? new Promise((done) => { resolve = done; }) : Promise.resolve("fresh");
  }, onPage: (value) => observed.push(value), onError: assert.fail });
  t.after(stop);
  t.mock.timers.tick(15000);
  view.setHidden(true);
  view.setHidden(false);
  assert.equal(reads, 1);
  resolve("stale");
  await flush();
  t.mock.timers.tick(0);
  await flush();
  assert.equal(reads, 2);
  assert.deepEqual(observed, ["fresh"]);
});
