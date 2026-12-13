import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api.js";
import { createRefundQueue } from "./refundQueue.js";
import { watchTicketQueue } from "./queueUpdates.js";

export function useRefundQueue({ watch }) {
  const [state, setState] = useState({ refunds: [], loading: true, error: "", updatesAvailable: false, updateError: "" });
  const list = useRef(null);
  useEffect(() => {
    const controller = createRefundQueue({
      readQueue: (signal) => api("/api/workbench/refunds", { signal }),
      readRevision: (signal) => api("/api/workbench/refunds/updates", { signal }),
      onChange: setState,
    });
    list.current = controller;
    controller.refresh();
    return () => controller.dispose();
  }, []);
  useEffect(() => {
    if (!watch) return;
    return watchTicketQueue({ read: (controller) => list.current.check(controller), onPage() {}, onError() {} });
  }, [watch]);
  const refresh = useCallback(() => list.current.refresh(), []);
  return { ...state, refresh };
}
