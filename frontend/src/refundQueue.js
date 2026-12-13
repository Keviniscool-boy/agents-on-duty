import { readTicketPage } from "./ticketDelivery.js";

export function createRefundQueue({ readQueue, readRevision, onChange }) {
  let state = { refunds: [], cursor: null, loading: false, error: "", updatesAvailable: false, updateError: "" };
  let revision = null, stopped = false, version = 0, active = null;
  function publish(patch) {
    if (!stopped) { state = { ...state, ...patch }; onChange(state); }
  }
  async function read(full, controller = new AbortController(), append = false) {
    if (stopped || (!full && (active || revision === null))) return;
    if (append && (active || !state.cursor)) return;
    active?.abort();
    active = controller;
    const request = ++version;
    if (full) publish({ loading: true, error: "" });
    try {
      const result = await readTicketPage((signal) => full ? readQueue(signal, append ? state.cursor : null) : readRevision(signal), controller);
      if (stopped || request !== version || controller.signal.aborted) return;
      if (typeof result.revision !== "string" || !result.revision) throw new Error("退款队列版本无效，请重试刷新");
      if (full) {
        if (append) {
          const seen = new Set(state.refunds.map((row) => row.id));
          publish({ refunds: [...state.refunds, ...result.refunds.filter((row) => !seen.has(row.id))],
            cursor: result.next_cursor || null, updatesAvailable: state.updatesAvailable || revision !== result.revision });
        } else {
          revision = result.revision;
          publish({ refunds: result.refunds, cursor: result.next_cursor || null, updatesAvailable: false, updateError: "" });
        }
      } else publish({ updatesAvailable: revision !== result.revision, updateError: "" });
      return result;
    } catch (error) {
      if (!stopped && request === version && (!controller.signal.aborted || error.name === "TimeoutError")) {
        const message = error.name === "TimeoutError" ? "读取退款队列超时，请重试" : error.message;
        publish(full ? { error: message } : { updateError: message });
        if (!full) throw error;
      }
    } finally {
      if (!stopped && request === version) { active = null; if (full) publish({ loading: false }); }
    }
  }
  return { refresh: () => read(true), loadMore: () => read(true, undefined, true), check: (controller) => read(false, controller),
    dispose() { stopped = true; ++version; active?.abort(); } };
}
