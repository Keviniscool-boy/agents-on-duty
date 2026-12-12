// Check the newest page without moving the operator's loaded list or selection.
export function ticketPageFingerprint(page) {
  return JSON.stringify([
    page.tickets.map((ticket) => [ticket.ticket_id, ticket.status, ticket.assigned_to_id || "", ticket.updated_at || ticket.created_at || ""]),
    page.next_cursor || null,
  ]);
}

export function watchTicketQueue({ read, onPage, onError, visibility = document }) {
  const inactive = Symbol("queue-inactive");
  let stopped = false, running = false, failures = 0, timer, controller, wakeWhenIdle = false;

  function schedule(delay) {
    clearTimeout(timer);
    if (!stopped && !visibility.hidden) timer = setTimeout(check, delay);
  }

  async function check() {
    if (stopped || running || visibility.hidden) return;
    clearTimeout(timer);
    running = true;
    const current = new AbortController();
    controller = current;
    try {
      const page = await read(current);
      if (!stopped && !current.signal.aborted) {
        failures = 0;
        onPage(page);
      }
    } catch (error) {
      if (!stopped && current.signal.reason !== inactive) {
        failures = Math.min(failures + 1, 2);
        onError(error);
      }
    } finally {
      running = false;
      if (controller === current) controller = null;
      const delay = wakeWhenIdle ? 0 : Math.min(60000, 15000 * 2 ** failures);
      wakeWhenIdle = false;
      schedule(delay);
    }
  }

  function onVisibility() {
    if (visibility.hidden) { clearTimeout(timer); controller?.abort(inactive); }
    else if (running && controller?.signal.reason === inactive) wakeWhenIdle = true;
    else check();
  }

  visibility.addEventListener("visibilitychange", onVisibility);
  schedule(15000);
  return () => {
    stopped = true;
    clearTimeout(timer);
    visibility.removeEventListener("visibilitychange", onVisibility);
    controller?.abort(inactive);
  };
}
