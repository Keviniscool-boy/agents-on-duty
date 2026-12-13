import { useEffect, useRef, useState } from "react";
import { api } from "./api.js";
import { createCustomerTickets } from "./customerTickets.js";
import { watchTicketQueue } from "./queueUpdates.js";

export function useCustomerTickets() {
  const [state, setState] = useState({ tickets: [], cursor: null, loading: true, error: "", updateError: "" });
  const list = useRef(null);
  useEffect(() => {
    const controller = createCustomerTickets({
      readPage: (cursor, signal) => api(`/api/tickets/page${cursor ? `?before=${encodeURIComponent(cursor)}` : ""}`, { signal }),
      readUpdates: (ids, signal) => api(`/api/tickets/updates?${new URLSearchParams(ids.map((id) => ["ticket_id", id]))}`, { signal }),
      onChange: setState,
    });
    list.current = controller;
    controller.refresh();
    const stop = watchTicketQueue({ read: (control) => controller.synchronize(control), onPage() {}, onError() {} });
    return () => { stop(); controller.dispose(); };
  }, []);
  return { ...state, refresh: () => list.current?.refresh(), loadMore: () => list.current?.loadMore(),
    retry: () => list.current?.synchronize().catch(() => {}), update: (ticket) => list.current?.update(ticket) };
}
