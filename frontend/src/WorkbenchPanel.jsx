import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api.js";
import { useTicketQueue } from "./useTicketQueue.js";
import TicketConversation from "./TicketConversation.jsx";
import { readTicketPage } from "./ticketDelivery.js";
import { resumeNotice } from "./recoveryFeedback.js";
import TicketActionHistory from "./TicketActionHistory.jsx";
import { useRefundQueue } from "./useRefundQueue.js";
import ConversationContext from "./ConversationContext.jsx";

const refundStatus = {
  pending_review: "待人工审核",
  cancelled: "已撤回",
  approved: "已批准",
  rejected: "已拒绝",
  completed: "已完成",
};
const actionLabel = { approve: "批准", reject: "拒绝", need_info: "要求补充" };
const ticketStatusLabel = {
  pending: "待处理",
  created: "待处理",
  processing: "处理中",
  resolved: "已解决",
};

function fmtTime(value) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "—" : date.toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
}

export default function WorkbenchPanel({ user }) {
  const [queue, setQueue] = useState("refunds");
  const [refundFilter, setRefundFilter] = useState("");
  const [refundQuery, setRefundQuery] = useState("");
  const [refundSearch, setRefundSearch] = useState("");
  const refundQueue = useRefundQueue({ watch: queue === "refunds", status: refundFilter, query: refundQuery });
  const refunds = refundQueue.refunds;
  const [ticketFilter, setTicketFilter] = useState("");
  const [assignment, setAssignment] = useState("all");
  const ticketQueue = useTicketQueue(`/api/workbench/tickets/page?status=${ticketFilter}&assignment=${assignment}`, { watch: queue === "tickets" });
  const tickets = ticketQueue.tickets;
  const [conversationRefresh, setConversationRefresh] = useState(0);
  const [detail, setDetail] = useState(null);
  const [selectedTicket, setSelectedTicket] = useState(null);
  const selectedTicketIdRef = useRef(null);
  const ticketReadVersionRef = useRef(0);
  const selectedRefundIdRef = useRef(null);
  const refundReadVersionRef = useRef(0);
  const refundReadRef = useRef(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailStale, setDetailStale] = useState(false);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const refreshTicketMessages = useCallback(async () => {
    const ticketId = selectedTicketIdRef.current;
    if (!ticketId) return;
    const version = ++ticketReadVersionRef.current;
    const data = await readTicketPage((signal) => api(`/api/workbench/tickets/${encodeURIComponent(ticketId)}/messages/page?after=0&limit=1&include_actions=false`, { signal }));
    if (selectedTicketIdRef.current !== ticketId || version !== ticketReadVersionRef.current) return;
    setSelectedTicket(data.ticket);
  }, []);

  const openDetail = useCallback(async (refundId) => {
    const changed = selectedRefundIdRef.current !== refundId;
    selectedRefundIdRef.current = refundId;
    const version = ++refundReadVersionRef.current;
    refundReadRef.current?.abort();
    const controller = new AbortController();
    refundReadRef.current = controller;
    setError("");
    if (changed) { setDetail(null); setNote(""); setNotice(""); }
    setDetailLoading(true);
    try {
      const data = await readTicketPage((signal) => api(`/api/workbench/refunds/${encodeURIComponent(refundId)}?include_history=false`, { signal }), controller);
      if (version !== refundReadVersionRef.current || controller.signal.aborted) return false;
      setDetail(data);
      setDetailStale(false);
      return true;
    } catch (err) {
      if (version === refundReadVersionRef.current && (!controller.signal.aborted || err.name === "TimeoutError")) {
        setError(err.name === "TimeoutError" ? "读取退款详情超时，请刷新重试" : err.message);
        setDetailStale(true);
      }
      return false;
    } finally {
      if (version === refundReadVersionRef.current) { setDetailLoading(false); refundReadRef.current = null; }
    }
  }, []);

  useEffect(() => () => { ++refundReadVersionRef.current; refundReadRef.current?.abort(); }, []);

  const loadList = useCallback(async () => {
    if (queue === "refunds") {
      const page = await refundQueue.refresh();
      if (!page) return false;
      return selectedRefundIdRef.current ? openDetail(selectedRefundIdRef.current) : true;
    }
    await ticketQueue.refresh();
    await refreshTicketMessages();
    setConversationRefresh((value) => value + 1);
    return true;
  }, [queue, refundQueue.refresh, openDetail, ticketQueue.refresh, refreshTicketMessages]);

  async function decide(action) {
    if (busy || !pending) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const result = await api(`/api/workbench/refunds/${encodeURIComponent(detail.refund.id)}/decision`, {
        method: "POST",
        body: JSON.stringify({ action, note: note.trim(), expected_revision: detail.refund.review_revision }),
      });
      setNote("");
      setDetailStale(true);
      const refreshed = await loadList();
      setNotice(action === "need_info" ? "已要求客户补充信息。" : result.resume_pending || result.resumed
        ? resumeNotice({ resumed: result.resumed, pending: result.resume_pending, retry_after: result.resume_retry_after }) : "状态已更新。");
      if (!refreshed) setError("决定已保存，最新队列或详情读取失败，请刷新后继续审核。");
    } catch (err) {
      if (err.status === 409) setDetailStale(true);
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  const reviewable = detail?.refund.status === "pending_review" && detail.refund.ticket_status === "pending" && (!detail.session_id || detail.thread_paused);
  const refundActionBusy = busy || detailLoading || detailStale || refundQueue.loading;
  const pending = !refundActionBusy && !refundQueue.updatesAvailable && reviewable;

  async function retryResume() {
    if (refundActionBusy || !detail) return;
    setBusy(true);
    setError("");
    try {
      const result = await api(`/api/workbench/refunds/${encodeURIComponent(detail.refund.id)}/resume`, { method: "POST" });
      setDetailStale(true);
      const refreshed = await openDetail(detail.refund.id);
      setNotice(resumeNotice(result));
      if (!refreshed) setError("恢复请求已处理，最新详情读取失败，请刷新。");
    } catch (err) { setError(err.message); } finally { setBusy(false); }
  }

  async function retryPreparation() {
    if (refundActionBusy || !detail) return;
    setBusy(true);
    setError("");
    try {
      await api(`/api/workbench/refunds/${encodeURIComponent(detail.refund.id)}/prepare`, { method: "POST" });
      setDetailStale(true);
      const refreshed = await openDetail(detail.refund.id);
      setNotice("已建立人工审核暂停点。");
      if (!refreshed) setError("暂停点已建立，最新详情读取失败，请刷新。");
    } catch (err) { setError(err.message); } finally { setBusy(false); }
  }

  async function openTicket(ticket) {
    if (busy) return;
    selectedTicketIdRef.current = ticket.ticket_id;
    setSelectedTicket(ticket);
    setError("");
    setNotice("");
    try {
      await refreshTicketMessages();
    } catch (err) {
      if (selectedTicketIdRef.current === ticket.ticket_id) setError(err.message);
    }
  }

  async function updateTicketStatus(action) {
    if (busy || !selectedTicket) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const result = await api(
        `/api/workbench/tickets/${encodeURIComponent(selectedTicket.ticket_id)}/${action === "resolved" ? "status" : action}`,
        { method: "POST", ...(action === "resolved" ? { body: JSON.stringify({ status: "resolved" }) } : {}) },
      );
      setSelectedTicket(result.ticket);
      setNotice(action === "resolved" ? "工单已标记为解决。" : action === "release" ? "工单已释放，其他客服可以认领。" : "认领成功，由你负责跟进。");
      try { await loadList(); } catch { setError("操作已保存，最新队列读取失败，请刷新。"); }
    } catch (err) {
      setError(err.message);
      await refreshTicketMessages().catch(() => {});
    } finally {
      setBusy(false);
    }
  }

  const ownsTicket = selectedTicket?.status === "processing" && selectedTicket.assigned_to_id === user?.id;
  const canClaimTicket = selectedTicket && selectedTicket.status !== "resolved" && !selectedTicket.assigned_to_id;

  return (
    <section className="after-sales" aria-label="客服工作台">
      <header><h2>客服工作台</h2><p className="muted">处理退款审核和用户提交的人工工单。</p></header>
      {error && <p className="error" role="alert">{error}</p>}
      {notice && <p className="after-sales-notice" role="status">{notice}</p>}
      <nav className="ops-tabs" aria-label="客服队列">
        <button disabled={busy} className={queue === "refunds" ? "active" : ""} onClick={() => setQueue("refunds")}>退款申请{refundQueue.updatesAvailable ? " · 有更新" : ""}</button>
        <button disabled={busy} className={queue === "tickets" ? "active" : ""} onClick={() => setQueue("tickets")}>人工工单{ticketQueue.updatesAvailable ? " · 有更新" : ""}</button>
        <button disabled={busy || (queue === "refunds" && (refundQueue.loading || detailLoading))} onClick={() => loadList().catch((err) => setError(err.message))}>刷新</button>
      </nav>
      {queue === "refunds" && <>
      <h3>退款申请</h3>
      <form className="after-sales-actions" onSubmit={(event) => { event.preventDefault(); setRefundQuery(refundSearch.trim()); }}>
        <label>退款状态 <select disabled={busy || detailLoading} value={refundFilter} onChange={(event) => setRefundFilter(event.target.value)}>
          <option value="">全部状态</option><option value="reviewable">待客服审核</option><option value="waiting_customer">待客户补充</option><option value="pending_review">所有未结申请</option><option value="approved">已批准</option><option value="rejected">已拒绝</option><option value="cancelled">已撤回</option><option value="completed">已完成</option>
        </select></label>
        <label>查找退款 <input maxLength={128} value={refundSearch} disabled={busy} onChange={(event) => setRefundSearch(event.target.value)} placeholder="完整退款号 / 订单号 / 用户 ID" /></label>
        <button type="submit" className="text-button" disabled={busy}>查询</button>
        <button type="button" className="text-button" disabled={busy} onClick={() => { setRefundSearch(""); setRefundQuery(""); setRefundFilter(""); }}>重置筛选</button>
      </form>
      <p className="muted">页面可见时自动检查新申请、客户补充材料与审核状态变化。</p>
      {refundQueue.updatesAvailable && <p className="after-sales-notice" role="status">退款队列有新申请、补充材料或状态变化。更新后继续审核，当前选择与备注保留。 <button type="button" className="text-button" disabled={busy || refundQueue.loading || detailLoading} onClick={loadList}>更新退款队列</button></p>}
      {refundQueue.updateError && <p className="error" role="alert">检查退款队列更新失败：{refundQueue.updateError}。现有列表与草稿保留，稍后自动重试。</p>}
      {refundQueue.error && <p className="error" role="alert">{refundQueue.error}</p>}
      {refundQueue.loading && <p className="muted">正在加载退款队列...</p>}
      {detailLoading && <p className="muted">正在更新退款详情...</p>}
      {detailStale && detail && <p className="muted">当前详情尚未更新，请刷新后继续操作。</p>}
      <div className="after-sales-list">
        {refunds.map((refund) => (
          <article className={`after-sales-row ${detail?.refund.id === refund.id ? "active" : ""}`} key={refund.id} data-status={refund.status}>
            <button className="text-button" disabled={busy} onClick={() => openDetail(refund.id)}>
              <strong>{refund.status === "pending_review" && refund.ticket_status === "processing" ? "待客户补充" : refundStatus[refund.status] || refund.status}</strong>
              <p>{refund.id}</p>
              <span>{refund.username || refund.user_id} · {fmtTime(refund.created_at)} · 订单 {refund.order_id} · {refund.reason}</span>
            </button>
          </article>
        ))}
        {!refundQueue.loading && !refundQueue.error && refunds.length === 0 && <p className="muted">暂无退款申请</p>}
      </div>
      {refundQueue.cursor && <button className="text-button" disabled={busy || refundQueue.loading} onClick={refundQueue.loadMore}>加载更多退款</button>}

      {detail && (
        <>
          <h3>申请详情</h3>
          <section className="panel-card">
            <p><strong>{detail.refund.id}</strong> · {refundStatus[detail.refund.status] || detail.refund.status}</p>
            <p>客户：{detail.refund.username || detail.refund.user_id}</p>
            <p>订单：{detail.refund.order_id}（{detail.refund.product}，¥{(detail.refund.amount_cents / 100).toFixed(2)}）</p>
            <p>退款原因：{detail.refund.reason}</p>
            <p>申请类型：{({ no_reason: "无理由退货", quality_issue: "质量问题" })[detail.refund.application_type] || "待确认"}</p>
            <p>规则判定：{detail.refund.policy_reason || "历史申请，未记录"} {detail.refund.policy_ref && `（${detail.refund.policy_ref}）`}</p>
            {pending && detail.thread_paused && <p className="muted">Agent 流程已暂停在人工审核节点，等待你的决定。</p>}
            {detail.handoff && (
              <>
                <p className="muted">Agent 交接摘要：{detail.handoff.agent_summary}</p>
                <p className="muted">用户原话：{detail.handoff.user_request}</p>
              </>
            )}
          </section>

          <ConversationContext key={`refund-context:${detail.refund.id}`} path={`/api/workbench/refunds/${encodeURIComponent(detail.refund.id)}/context/page`} />

          {detail.handoff?.tool_results?.length > 0 && <>
            <h3>工具结果</h3>
            <section className="panel-card">
              {detail.handoff.tool_results.map((item, index) => <div key={index}>
                <strong>{item.tool}</strong>
                <pre className="workbench-evidence">{JSON.stringify(item.result, null, 2)}</pre>
              </div>)}
            </section>
          </>}
          {detail.handoff?.knowledge_sources?.length > 0 && <>
            <h3>知识来源</h3>
            <section className="panel-card">
              {detail.handoff.knowledge_sources.map((item, index) => <p key={index}><strong>{item.source}</strong>：{item.content}</p>)}
            </section>
          </>}

          {detail.customer_updates?.length > 0 && <><h3>客户补充</h3><section className="panel-card">{detail.customer_updates.map((update, index) => <p key={index}>{update.content}</p>)}</section></>}
          {detail.refund.ticket_status === "processing" && <p className="muted">等待客户补充信息。</p>}
          {detail.session_id && detail.refund.status === "pending_review" && !detail.thread_paused && <button className="text-button" disabled={refundActionBusy} onClick={retryPreparation}>重试建立人工审核</button>}
          {detail.handoff_event && detail.handoff_event.status !== "done" && <>
            <p className="muted" role="status">{resumeNotice({ pending: true, retry_after: detail.handoff_event.retry_after })}</p>
            <button className="text-button" disabled={refundActionBusy} onClick={retryResume}>重试会话恢复</button>
          </>}

          {reviewable && (
            <>
              <h3>人工决定</h3>
              <form className="after-sales-form" onSubmit={(event) => { event.preventDefault(); decide("need_info"); }}>
                <label>备注 / 追问内容<textarea rows={2} maxLength={500} value={note} onChange={(event) => setNote(event.target.value)} /></label>
                <div className="after-sales-actions">
                  <button type="button" className="primary" disabled={!pending} onClick={() => decide("approve")}>批准</button>
                  <button type="button" className="text-button" disabled={!pending} onClick={() => decide("reject")}>拒绝</button>
                  <button type="submit" className="text-button" disabled={!pending || !note.trim()}>要求补充信息</button>
                </div>
              </form>
            </>
          )}

          {detail.actions?.length > 0 && (
            <>
              <h3>操作记录</h3>
              <section className="panel-card">
                {detail.actions.map((action) => (
                  <p key={action.id}>
                    <strong>{actionLabel[action.action] || action.action}</strong> · {action.operator || action.operator_id} ·{" "}
                    {new Date(action.created_at).toLocaleString("zh-CN")}
                    {action.note && <> · {action.note}</>}
                  </p>
                ))}
              </section>
            </>
          )}
        </>
      )}
      </>}

      {queue === "tickets" && <>
        <h3>用户提交的人工工单</h3>
        <p className="muted">页面可见时自动检查队列更新。</p>
        {ticketQueue.updatesAvailable && <p className="after-sales-notice" role="status">队列有新工单或状态变化。 <button className="text-button" disabled={busy || ticketQueue.loading} onClick={ticketQueue.refresh}>更新工单列表</button></p>}
        {ticketQueue.updateError && <p className="error" role="alert">检查队列更新失败：{ticketQueue.updateError}。现有列表保留，稍后自动重试。</p>}
        <div className="after-sales-actions">
          <label>工单状态 <select disabled={busy} value={ticketFilter} onChange={(event) => { setTicketFilter(event.target.value); setSelectedTicket(null); selectedTicketIdRef.current = null; }}>
            <option value="">全部状态</option><option value="pending">待处理</option><option value="processing">处理中</option><option value="resolved">已解决</option>
          </select></label>
          <label>负责人 <select disabled={busy} value={assignment} onChange={(event) => { setAssignment(event.target.value); setSelectedTicket(null); selectedTicketIdRef.current = null; }}>
            <option value="all">全部工单</option><option value="unassigned">未认领</option><option value="mine">我负责的</option>
          </select></label>
        </div>
        {ticketQueue.error && <p className="error" role="alert">{ticketQueue.error} <button className="text-button" onClick={ticketQueue.refresh}>重试队列</button></p>}
        {ticketQueue.loading && <p className="muted">正在加载工单...</p>}
        <div className="after-sales-list">
          {tickets.map((ticket) => (
            <article className={`after-sales-row ${selectedTicket?.ticket_id === ticket.ticket_id ? "active" : ""}`} key={ticket.ticket_id}>
              <button className="text-button" disabled={busy} onClick={() => openTicket(ticket)}>
                <strong>{ticketStatusLabel[ticket.status] || ticket.status} · {ticket.ticket_id}</strong>
                <p>{ticket.title}</p>
                <span>{ticket.username || ticket.user_id || "旧工单"} · {fmtTime(ticket.created_at)} · {ticket.category}</span>
                <p className="muted">{ticket.assigned_to_id ? `负责人：${ticket.assigned_to || ticket.assigned_to_id}${ticket.assigned_to_id === user?.id ? "（我）" : ""}` : ticket.status === "resolved" ? "已结单" : "待认领"}</p>
              </button>
            </article>
          ))}
          {!ticketQueue.loading && !ticketQueue.error && tickets.length === 0 && <p className="muted">暂无人工工单</p>}
        </div>

        {ticketQueue.cursor && <button className="text-button" disabled={busy || ticketQueue.loading} onClick={ticketQueue.loadMore}>加载更多工单</button>}

        {selectedTicket && <>
          <h3>工单详情</h3>
          <section className="panel-card">
            <p><strong>{selectedTicket.ticket_id}</strong> · {ticketStatusLabel[selectedTicket.status] || selectedTicket.status}</p>
            <p>客户：{selectedTicket.username || selectedTicket.user_id || "旧工单（未记录用户）"}</p>
            {selectedTicket.session_id && <p>会话：{selectedTicket.session_id}</p>}
            <p>分类：{selectedTicket.category} · 优先级：{selectedTicket.priority}</p>
            <p>提交时间：{selectedTicket.created_at ? new Date(selectedTicket.created_at).toLocaleString("zh-CN") : "—"}</p>
            <p>标题：{selectedTicket.title}</p>
            <p>用户描述：{selectedTicket.description}</p>
            <p>负责人：{selectedTicket.assigned_to || selectedTicket.assigned_to_id || "未认领"}</p>
            {selectedTicket.claimed_at && <p>认领时间：{fmtTime(selectedTicket.claimed_at)}</p>}
          </section>

          <h3>工单对话</h3>
          <ConversationContext key={`ticket-context:${selectedTicket.ticket_id}`} path={`/api/workbench/tickets/${encodeURIComponent(selectedTicket.ticket_id)}/context/page`} />
          <TicketConversation key={selectedTicket.ticket_id} ticketId={selectedTicket.ticket_id} user={user} staff refreshKey={conversationRefresh} onBusyChange={setBusy}
            onTicketChange={(ticket) => { setSelectedTicket(ticket); ticketQueue.update(ticket); }} />

          {selectedTicket.status !== "resolved" && <div className="after-sales-actions">
            {canClaimTicket && <button className="primary" disabled={busy} onClick={() => updateTicketStatus("claim")}>认领并开始处理</button>}
            {ownsTicket && <button className="primary" disabled={busy} onClick={() => updateTicketStatus("resolved")}>标记已解决</button>}
            {selectedTicket.status === "processing" && (ownsTicket || user?.role === "admin") && <button className="text-button" disabled={busy} onClick={() => updateTicketStatus("release")}>{ownsTicket ? "释放工单" : "管理员释放工单"}</button>}
          </div>}

          <TicketActionHistory key={`history:${selectedTicket.ticket_id}`} ticketId={selectedTicket.ticket_id} revision={selectedTicket.updated_at || selectedTicket.created_at} refreshKey={conversationRefresh} />
        </>}
      </>}
    </section>
  );
}
