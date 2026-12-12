import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api.js";
import { readTicketPage } from "./ticketDelivery.js";
import { ticketPageFingerprint, watchTicketQueue } from "./queueUpdates.js";

export function useTicketQueue(path, { watch = false } = {}) {
  const [tickets, setTickets] = useState([]);
  const [cursor, setCursor] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [updatesAvailable, setUpdatesAvailable] = useState(false);
  const [updateError, setUpdateError] = useState("");
  const version = useRef(0);
  const reading = useRef(false);
  const active = useRef(null);
  const firstPage = useRef(null);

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
      firstPage.current = page;
      setUpdatesAvailable(false);
      setUpdateError("");
    } catch (err) {
      if (version.current === request) setError(err.message);
    } finally {
      if (version.current === request) { reading.current = false; setLoading(false); }
    }
  }, [path]);

  useEffect(() => {
    setTickets([]);
    setCursor(null);
    firstPage.current = null;
    setUpdatesAvailable(false);
    setUpdateError("");
    refresh();
    return () => { ++version.current; reading.current = false; active.current?.abort(); };
  }, [refresh]);

  useEffect(() => {
    if (!watch) return;
    return watchTicketQueue({
      read: async (controller) => {
        if (reading.current || !firstPage.current) return null;
        const request = version.current;
        try {
          const page = await readTicketPage((signal) => api(path, { signal }), controller);
          return { page, request };
        } catch (err) {
          if (request === version.current) throw err;
          return null;
        }
      },
      onPage: (result) => {
        if (!result || result.request !== version.current || !firstPage.current) return;
        setUpdatesAvailable(ticketPageFingerprint(result.page) !== ticketPageFingerprint(firstPage.current));
        setUpdateError("");
      },
      onError: (err) => setUpdateError(err.message),
    });
  }, [path, watch]);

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
    if (firstPage.current) firstPage.current = { ...firstPage.current,
      tickets: firstPage.current.tickets.map((item) => item.ticket_id === ticket.ticket_id ? ticket : item) };
  }, []);

  return { tickets, cursor, loading, error, updatesAvailable, updateError, refresh, loadMore, update };
}
