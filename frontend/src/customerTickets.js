import { readTicketPage } from "./ticketDelivery.js";

// Progress snapshots never remove loaded rows or move the pagination boundary.
function mergeTicket(current, incoming) {
  const currentTime = current.updated_at || current.created_at || "";
  const incomingTime = incoming.updated_at || incoming.created_at || "";
  const ticket = incomingTime >= currentTime ? { ...current, ...incoming } : current;
  const latestReply = (incoming.latest_reply?.id || 0) > (current.latest_reply?.id || 0)
    ? incoming.latest_reply : current.latest_reply;
  return { ...ticket, latest_reply: latestReply || null };
}

export function createCustomerTickets({ readPage, readUpdates, onChange }) {
  let state = { tickets: [], cursor: null, loading: false, error: "", updateError: "" };
  let initialized = false, stopped = false, version = 0, active = null;
  function publish(patch) {
    if (!stopped) { state = { ...state, ...patch }; onChange(state); }
  }

  async function run(mode, controller = new AbortController()) {
    if (stopped || (active && mode !== "refresh") || (mode === "more" && !state.cursor)) return;
    active?.abort();
    active = controller;
    const request = ++version;
    const sync = mode === "sync" && initialized;
    const current = () => !stopped && version === request && !controller.signal.aborted;
    if (!sync) publish({ loading: true, error: "" });
    try {
      if (sync) {
        const ids = state.tickets.map((ticket) => ticket.ticket_id);
        const incoming = await readTicketPage(async (signal) => {
          const tickets = [];
          for (let offset = 0; offset < ids.length; offset += 100) {
            if (signal.aborted) throw new Error("更新已取消");
            const page = await readUpdates(ids.slice(offset, offset + 100), signal);
            tickets.push(...page.tickets);
          }
          return tickets;
        }, controller);
        if (!current()) return;
        const byId = new Map(incoming.map((ticket) => [ticket.ticket_id, ticket]));
        publish({ tickets: state.tickets.map((ticket) => byId.has(ticket.ticket_id)
          ? mergeTicket(ticket, byId.get(ticket.ticket_id)) : ticket), updateError: "" });
      } else {
        const page = await readTicketPage((signal) => readPage(mode === "more" ? state.cursor : null, signal), controller);
        if (!current()) return;
        const previous = new Map(state.tickets.map((ticket) => [ticket.ticket_id, ticket]));
        publish({ tickets: mode === "more"
          ? [...state.tickets, ...page.tickets.filter((ticket) => !previous.has(ticket.ticket_id))]
          : page.tickets.map((ticket) => previous.has(ticket.ticket_id) ? mergeTicket(previous.get(ticket.ticket_id), ticket) : ticket),
        cursor: page.next_cursor, updateError: "" });
        initialized = true;
      }
    } catch (error) {
      // A timeout aborts too, but is a visible failure. Replaced/unmounted work is silent.
      if (!stopped && request === version && (!controller.signal.aborted || error.name === "TimeoutError")) {
        publish(sync ? { updateError: error.message } : { error: error.message });
        if (mode === "sync") throw error;
      }
    } finally {
      if (!stopped && request === version) { active = null; if (!sync) publish({ loading: false }); }
    }
  }

  return {
    refresh: () => run("refresh"),
    loadMore: () => run("more"),
    synchronize: (controller) => run("sync", controller),
    update(ticket) {
      publish({ tickets: state.tickets.map((item) => item.ticket_id === ticket.ticket_id ? mergeTicket(item, ticket) : item) });
    },
    dispose() { stopped = true; ++version; active?.abort(); },
  };
}
