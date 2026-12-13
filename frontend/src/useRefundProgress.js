import { useEffect, useRef, useState } from "react";
import { api } from "./api.js";
import { createRefundProgress } from "./refundProgress.js";
import { watchTicketQueue } from "./queueUpdates.js";

export function useRefundProgress() {
  const [state, setState] = useState({ refunds: [], loading: true, updating: false, writing: false, stale: false, error: "" });
  const list = useRef(null);
  useEffect(() => {
    const progress = createRefundProgress({
      readList: (signal) => api("/api/refunds", { signal }),
      readUpdates: (ids, signal) => api(`/api/refunds/updates?${new URLSearchParams(ids.map((id) => ["refund_id", id]))}`, { signal }),
      onChange: setState,
    });
    list.current = progress;
    progress.refresh();
    const stop = watchTicketQueue({ read: (controller) => progress.synchronize(controller), onPage() {}, onError() {} });
    return () => { stop(); progress.dispose(); };
  }, []);
  return { ...state, refresh: () => list.current?.refresh(), mutate: (write) => list.current.mutate(write) };
}
