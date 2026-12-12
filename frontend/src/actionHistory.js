function checkedCursor(page, direction, boundary) {
  if (!Array.isArray(page.actions)) throw new Error("处理记录响应无效，请重试");
  let previous = 0;
  for (const action of page.actions) {
    if (!Number.isSafeInteger(action.id) || action.id <= previous
      || direction === "older" && action.id >= boundary
      || direction === "newer" && action.id <= boundary) {
      throw new Error("处理记录游标没有前进，请重试");
    }
    previous = action.id;
  }
  if (!page.has_more) return null;
  const edge = direction === "newer" ? page.actions.at(-1)?.id : page.actions[0]?.id;
  if (!edge || page.next_cursor !== edge) throw new Error("处理记录游标无效，请重试");
  return edge;
}

// One owner per mounted ticket; initial/older/newer reads share a serialized lane.
export function createActionHistory({ readPage, onChange }) {
  let state = { actions: [], cursor: null, loading: false, error: "", newerRemaining: false };
  let initialized = false, latest = 0, reading = false, stopped = false, refreshWanted = false, controller;
  const publish = (changes) => { state = { ...state, ...changes }; onChange(state); };
  function merge(incoming) {
    const byId = new Map(state.actions.map((action) => [action.id, action]));
    incoming.forEach((action) => byId.set(action.id, action));
    return [...byId.values()].sort((a, b) => a.id - b.id);
  }
  async function read(query) {
    controller = new AbortController();
    return readPage(query, controller);
  }
  async function run(older) {
    if (stopped || older && !state.cursor) return;
    if (reading) { if (!older) refreshWanted = true; return; }
    reading = true;
    publish({ loading: true, error: "" });
    try {
      if (!initialized || older) {
        const boundary = older ? state.cursor : null;
        const page = await read(older ? { limit: 30, before: boundary } : { limit: 30 });
        if (stopped) return;
        const cursor = checkedCursor(page, older ? "older" : "initial", boundary);
        latest = Math.max(latest, page.actions.at(-1)?.id || 0);
        initialized = true;
        publish({ actions: merge(page.actions), cursor });
      } else {
        // Bound a single catchup even if records keep arriving while it runs.
        for (let batch = 0; batch < 10; ++batch) {
          const page = await read({ limit: 100, after: latest });
          if (stopped) return;
          checkedCursor(page, "newer", latest);
          latest = Math.max(latest, page.actions.at(-1)?.id || 0);
          publish({ actions: merge(page.actions), newerRemaining: !!page.has_more });
          if (!page.has_more) break;
        }
      }
    } catch (error) {
      if (!stopped) publish({ error: error.message || "处理记录读取失败，请重试" });
    } finally {
      reading = false;
      controller = null;
      if (!stopped) {
        publish({ loading: false });
        if (refreshWanted) { refreshWanted = false; void run(false); }
      }
    }
  }
  return {
    refresh: () => run(false),
    loadOlder: () => run(true),
    stop: () => { stopped = true; controller?.abort(); },
  };
}
