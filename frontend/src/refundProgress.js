import { readTicketPage } from "./ticketDelivery.js";

export function createRefundProgress({ readList, readUpdates, onChange }) {
  let state = { refunds: [], loading: true, updating: false, writing: false, stale: false, error: "" };
  let initialized = false, stopped = false, version = 0, active;
  function publish(patch) {
    if (!stopped) { state = { ...state, ...patch }; onChange(state); }
  }
  function invalidate() { ++version; active?.abort(); active = null; }

  async function read(sync, controller = new AbortController(), afterWrite = false) {
    if (stopped || (state.writing && !afterWrite) || (sync && (active || !initialized || state.stale))) return;
    invalidate();
    active = controller;
    const request = version;
    const bounded = sync && initialized && !state.stale;
    publish({ updating: true });
    try {
      const refunds = await readTicketPage(async (signal) => {
        if (!bounded) return (await readList(signal)).refunds;
        const rows = [], ids = state.refunds.map((refund) => refund.id);
        for (let i = 0; i < ids.length; i += 100) {
          if (signal.aborted) throw new Error("更新已取消");
          rows.push(...(await readUpdates(ids.slice(i, i + 100), signal)).refunds);
        }
        return rows;
      }, controller);
      if (stopped || request !== version || controller.signal.aborted) return;
      const byId = new Map(refunds.map((refund) => [refund.id, refund]));
      publish({ refunds: bounded ? state.refunds.map((refund) => byId.get(refund.id) || refund) : refunds,
        stale: false, error: "" });
      initialized = true;
    } catch (error) {
      if (!stopped && request === version && (!controller.signal.aborted || error.name === "TimeoutError")) {
        publish({ error: error.name === "TimeoutError" ? "读取退款进度超时，请重试更新" : error.message });
        if (sync) throw error;
      }
    } finally {
      if (!stopped && request === version) { active = null; publish({ loading: false, updating: false }); }
    }
  }

  return {
    refresh: () => read(false),
    synchronize: (controller) => read(true, controller),
    async mutate(write) {
      if (stopped || state.writing || state.stale) throw new Error("请先更新退款列表后重试");
      invalidate();
      publish({ writing: true, updating: false });
      try {
        const result = await write();
        // The write is confirmed even when the following read fails. Block repeat actions until resynchronized.
        publish({ stale: true });
        await read(false, new AbortController(), true);
        return result;
      } finally {
        publish({ writing: false });
      }
    },
    dispose() { stopped = true; invalidate(); },
  };
}
