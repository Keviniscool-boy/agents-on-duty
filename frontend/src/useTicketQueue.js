import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api.js";
import { readTicketPage } from "./ticketDelivery.js";

export function useTicketQueue(path) {
  const [tickets, setTickets] = useState([]);
  const [cursor, setCursor] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const version = useRef(0);
  const reading = useRef(false);
  const active = useRef(null);

  const refresh = useCallback(async () => {
    const request = ++version.current;
    active.current?.abort();
    const controller = new AbortController();
    active.current = controller;
    reading.current = true;
    setLoading(true);
    setError("");
    try {
      const page = await readTicketPage((signal) => api(path, { signal }), controller);
      if (version.current !== request) return;
      setTickets(page.tickets || []);
      setCursor(page.next_cursor);
    } catch (err) {
      if (version.current === request) setError(err.message);
    } finally {
      if (version.current === request) { reading.current = false; setLoading(false); }
    }
  }, [path]);

  useEffect(() => {
    setTickets([]);
    setCursor(null);
    refresh();
    return () => { ++version.current; reading.current = false; active.current?.abort(); };
  }, [refresh]);

  async function loadMore() {
    if (!cursor || reading.current) return;
    const request = version.current;
    const controller = new AbortController();
    active.current = controller;
    reading.current = true;
    setLoading(true);
    setError("");
    try {
      const page = await readTicketPage((signal) => api(`${path}${path.includes("?") ? "&" : "?"}before=${encodeURIComponent(cursor)}`, { signal }), controller);
      if (version.current !== request) return;
      setTickets((current) => {
        const seen = new Set(current.map((ticket) => ticket.ticket_id));
        return [...current, ...(page.tickets || []).filter((ticket) => !seen.has(ticket.ticket_id))];
      });
      setCursor(page.next_cursor);
    } catch (err) {
      if (version.current === request) setError(err.message);
    } finally {
      if (version.current === request) { reading.current = false; setLoading(false); }
    }
  }

  const update = useCallback((ticket) => {
    setTickets((current) => current.map((item) => item.ticket_id === ticket.ticket_id ? ticket : item));
  }, []);

  return { tickets, cursor, loading, error, refresh, loadMore, update };
}
