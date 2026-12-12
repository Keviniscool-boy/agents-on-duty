import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { api } from "./api.js";
import { readTicketPage } from "./ticketDelivery.js";
import { createActionHistory } from "./actionHistory.js";

const labels = { claim: "认领工单", release: "释放工单", resolve: "标记解决" };

export default function TicketActionHistory({ ticketId, revision, refreshKey }) {
  const [history, setHistory] = useState({ actions: [], cursor: null, loading: true, error: "", newerRemaining: false });
  const owner = useRef(null), box = useRef(null), anchor = useRef(null), stickBottom = useRef(true);
  const seenRevision = useRef(JSON.stringify([revision, refreshKey]));

  useEffect(() => {
    const current = createActionHistory({
      readPage: (query, controller) => readTicketPage((signal) => api(
        `/api/workbench/tickets/${encodeURIComponent(ticketId)}/actions/page?${new URLSearchParams(query)}`, { signal },
      ), controller),
      onChange: (next) => {
        if (next.error) anchor.current = null;
        if (box.current && !anchor.current) stickBottom.current = box.current.scrollHeight - box.current.scrollTop - box.current.clientHeight < 60;
        setHistory(next);
      },
    });
    owner.current = current;
    current.refresh();
    return () => { current.stop(); if (owner.current === current) owner.current = null; };
  }, [ticketId]);

  useEffect(() => {
    const value = JSON.stringify([revision, refreshKey]);
    if (seenRevision.current !== value) { seenRevision.current = value; owner.current?.refresh(); }
  }, [revision, refreshKey]);

  useLayoutEffect(() => {
    if (!box.current) return;
    if (anchor.current && history.actions[0]?.id < anchor.current.oldest) {
      box.current.scrollTop = anchor.current.top + box.current.scrollHeight - anchor.current.height;
      anchor.current = null;
    } else if (!anchor.current && stickBottom.current) box.current.scrollTop = box.current.scrollHeight;
  }, [history.actions]);

  function older() {
    if (history.loading || !box.current) return;
    anchor.current = { top: box.current.scrollTop, height: box.current.scrollHeight, oldest: history.actions[0]?.id };
    owner.current?.loadOlder();
  }

  return <section aria-label="工单处理记录">
    <h3>处理记录</h3>
    <div className="after-sales-actions">
      <button className="text-button" disabled={history.loading} onClick={() => owner.current?.refresh()}>{history.newerRemaining ? "继续同步新记录" : "刷新处理记录"}</button>
      <span className="muted">已加载 {history.actions.length} 条处理记录</span>
    </div>
    {history.error && <p className="error" role="alert">{history.error}；已加载记录保留，可重试读取。</p>}
    {history.loading && <p className="muted" role="status">正在读取处理记录...</p>}
    <div className="panel-card ticket-action-history" ref={box}>
      {history.cursor && <button className="text-button" disabled={history.loading} onClick={older}>加载更早处理记录</button>}
      {!history.loading && !history.error && history.actions.length === 0 && <p className="muted">暂无处理记录。</p>}
      {history.actions.map((action) => <p key={action.id} data-action-id={action.id}>
        {action.action === "release" && action.previous_owner_id && action.previous_owner_id !== action.operator_id ? "管理员释放工单" : labels[action.action] || action.action} · {action.operator || action.operator_id} · {new Date(action.created_at).toLocaleString("zh-CN")}
      </p>)}
    </div>
  </section>;
}
