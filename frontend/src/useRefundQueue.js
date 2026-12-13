import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api.js";
import { createRefundQueue } from "./refundQueue.js";
import { watchTicketQueue } from "./queueUpdates.js";

export function useRefundQueue({ watch, status = "", query = "" }) {
  const [state, setState] = useState({ refunds: [], loading: true, error: "", updatesAvailable: false, updateError: "" });
  const list = useRef(null);
  useEffect(() => {
    setState({ refunds: [], cursor: null, loading: true, error: "", updatesAvailable: false, updateError: "" });
    const controller = createRefundQueue({
      readQueue: (signal, before) => api(`/api/workbench/refunds/page?status=${encodeURIComponent(status)}&query=${encodeURIComponent(query)}${before ? `&before=${encodeURIComponent(before)}` : ""}`, { signal }),
      readRevision: (signal) => api("/api/workbench/refunds/updates", { signal }),
      onChange: setState,
    });
    list.current = controller;
    controller.refresh();
    return () => controller.dispose();
  }, [status, query]);
  useEffect(() => {
    if (!watch) return;
    return watchTicketQueue({ read: (controller) => list.current.check(controller), onPage() {}, onError() {} });
  }, [watch]);
  const refresh = useCallback(() => list.current.refresh(), []);
  const loadMore = useCallback(() => list.current.loadMore(), []);
  return { ...state, refresh, loadMore };
}
