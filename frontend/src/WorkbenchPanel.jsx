import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api.js";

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
  const [refunds, setRefunds] = useState([]);
  const [tickets, setTickets] = useState([]);
  const [detail, setDetail] = useState(null);
  const [selectedTicket, setSelectedTicket] = useState(null);
  const [ticketMessages, setTicketMessages] = useState([]);
  const [ticketActions, setTicketActions] = useState([]);
  const selectedTicketIdRef = useRef(null);
  const ticketReadVersionRef = useRef(0);
  const [ticketReply, setTicketReply] = useState("");
  const [queue, setQueue] = useState("refunds");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const refreshTicketMessages = useCallback(async () => {
    const ticketId = selectedTicketIdRef.current;
    if (!ticketId) return;
    const version = ++ticketReadVersionRef.current;
    const data = await api(`/api/workbench/tickets/${encodeURIComponent(ticketId)}/messages`);
    if (selectedTicketIdRef.current !== ticketId || version !== ticketReadVersionRef.current) return;
    setSelectedTicket(data.ticket);
    setTicketMessages(data.messages || []);
    setTicketActions(data.actions || []);
  }, []);

  const loadList = useCallback(async () => {
    const [refundData, ticketData] = await Promise.all([
      api("/api/workbench/refunds"),
      api("/api/workbench/tickets"),
    ]);
    setRefunds(refundData.refunds || []);
    setTickets(ticketData.tickets || []);
    await refreshTicketMessages();
  }, [refreshTicketMessages]);

  useEffect(() => {
    loadList().catch((err) => setError(err.message));
  }, [loadList]);

  async function openDetail(refundId) {
    setError("");
    setNotice("");
    try {
      const data = await api(`/api/workbench/refunds/${encodeURIComponent(refundId)}`);
      setDetail(data);
      setNote("");
    } catch (err) {
      setError(err.message);
    }
  }

  async function decide(action) {
    if (busy || !detail) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const result = await api(`/api/workbench/refunds/${encodeURIComponent(detail.refund.id)}/decision`, {
        method: "POST",
        body: JSON.stringify({ action, note: note.trim() }),
      });
      setNote("");
      await loadList();
      await openDetail(detail.refund.id);
      setNotice(action === "need_info" ? "已要求客户补充信息。" : result.resume_pending ? "审核已保存，会话恢复等待重试。" : result.resumed ? "流程已恢复，客户可查看答复。" : "状态已更新。");
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  const pending = detail?.refund.status === "pending_review" && detail.refund.ticket_status === "pending" && (!detail.session_id || detail.thread_paused);

  async function retryResume() {
    if (busy || !detail) return;
    setBusy(true);
    setError("");
    try {
      const result = await api(`/api/workbench/refunds/${encodeURIComponent(detail.refund.id)}/resume`, { method: "POST" });
      await openDetail(detail.refund.id);
      setNotice(result.pending ? "恢复尚未完成，请稍后重试。" : "会话已恢复。");
    } catch (err) { setError(err.message); } finally { setBusy(false); }
  }

  async function retryPreparation() {
    if (busy || !detail) return;
    setBusy(true);
    setError("");
    try {
      await api(`/api/workbench/refunds/${encodeURIComponent(detail.refund.id)}/prepare`, { method: "POST" });
      await openDetail(detail.refund.id);
      setNotice("已建立人工审核暂停点。");
    } catch (err) { setError(err.message); } finally { setBusy(false); }
  }

  async function openTicket(ticket) {
    if (busy) return;
    selectedTicketIdRef.current = ticket.ticket_id;
    setSelectedTicket(ticket);
    setTicketMessages([]);
    setTicketActions([]);
    setTicketReply("");
    setError("");
    setNotice("");
    try {
      await refreshTicketMessages();
    } catch (err) {
      if (selectedTicketIdRef.current === ticket.ticket_id) setError(err.message);
    }
  }

  async function replyTicket() {
    if (busy || !selectedTicket || !ticketReply.trim()) return;
    setBusy(true);
    setError("");
    try {
      await api(`/api/workbench/tickets/${encodeURIComponent(selectedTicket.ticket_id)}/messages`, {
        method: "POST",
        body: JSON.stringify({ content: ticketReply.trim() }),
      });
      setTicketReply("");
      setNotice("已回复客户；客户可在「我的工单」中查看。");
      try { await refreshTicketMessages(); } catch { setError("回复已发送，最新记录读取失败，请刷新。"); }
    } catch (err) {
      setError(err.message);
      await refreshTicketMessages().catch(() => {});
    } finally {
      setBusy(false);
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
        <button className={queue === "refunds" ? "active" : ""} onClick={() => setQueue("refunds")}>退款申请</button>
        <button className={queue === "tickets" ? "active" : ""} onClick={() => setQueue("tickets")}>人工工单</button>
        <button disabled={busy} onClick={() => loadList().catch((err) => setError(err.message))}>刷新</button>
      </nav>
      {queue === "refunds" && <>
      <h3>退款申请</h3>
      <div className="after-sales-list">
        {refunds.map((refund) => (
          <article className={`after-sales-row ${detail?.refund.id === refund.id ? "active" : ""}`} key={refund.id} data-status={refund.status}>
            <button className="text-button" onClick={() => openDetail(refund.id)}>
              <strong>{refundStatus[refund.status] || refund.status}</strong>
              <p>{refund.id}</p>
              <span>{refund.username || refund.user_id} · {fmtTime(refund.created_at)} · 订单 {refund.order_id} · {refund.reason}</span>
            </button>
          </article>
        ))}
        {refunds.length === 0 && <p className="muted">暂无退款申请</p>}
      </div>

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
            {detail.thread_paused && <p className="muted">Agent 流程已暂停在人工审核节点，等待你的决定。</p>}
            {detail.handoff && (
              <>
                <p className="muted">Agent 交接摘要：{detail.handoff.agent_summary}</p>
                <p className="muted">用户原话：{detail.handoff.user_request}</p>
              </>
            )}
          </section>

          {detail.history?.length > 0 && (
            <>
              <h3>会话历史</h3>
              <section className="panel-card">
                {detail.history.slice(-6).map((message, index) => (
                  <p key={index}><strong>{message.role === "user" ? "客户" : "Agent"}：</strong>{message.content}</p>
                ))}
              </section>
            </>
          )}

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
          {detail.session_id && detail.refund.status === "pending_review" && !detail.thread_paused && <button className="text-button" disabled={busy} onClick={retryPreparation}>重试建立人工审核</button>}
          {detail.handoff_event && detail.handoff_event.status !== "done" && <button className="text-button" disabled={busy} onClick={retryResume}>重试会话恢复</button>}

          {pending && (
            <>
              <h3>人工决定</h3>
              <form className="after-sales-form" onSubmit={(event) => { event.preventDefault(); decide("need_info"); }}>
                <label>备注 / 追问内容<textarea rows={2} maxLength={500} value={note} onChange={(event) => setNote(event.target.value)} /></label>
                <div className="after-sales-actions">
                  <button type="button" className="primary" disabled={busy} onClick={() => decide("approve")}>批准</button>
                  <button type="button" className="text-button" disabled={busy} onClick={() => decide("reject")}>拒绝</button>
                  <button type="submit" className="text-button" disabled={busy || !note.trim()}>要求补充信息</button>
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
          {tickets.length === 0 && <p className="muted">暂无人工工单</p>}
        </div>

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
          <section className="panel-card ticket-thread">
            {ticketMessages.length === 0 && <p className="muted">暂无对话。回复后客户可在「我的工单」中看到。</p>}
            {ticketMessages.map((message) => (
              <div key={message.id} className={`ticket-msg ${message.sender_role}`}>
                <span className="ticket-msg-meta">{message.sender_role === "agent" ? `客服 ${message.sender_name || ""}` : `客户 ${message.sender_name || ""}`} · {fmtTime(message.created_at)}</span>
                <p>{message.content}</p>
              </div>
            ))}
          </section>
          {!ownsTicket && <p className="muted">{selectedTicket.status === "resolved" ? "工单已解决，仅供查看。" : selectedTicket.assigned_to_id ? "此工单由其他客服负责，可查看对话；需要调整时请联系负责人或管理员释放。" : "认领工单后即可回复客户并标记解决。"}</p>}
          {ownsTicket && <form className="after-sales-form" onSubmit={(event) => { event.preventDefault(); replyTicket(); }}>
            <label>回复客户<textarea rows={2} maxLength={2000} value={ticketReply} onChange={(event) => setTicketReply(event.target.value)} placeholder="回复将显示在客户的「我的工单」里" /></label>
            <div className="after-sales-actions">
              <button type="submit" className="primary" disabled={busy || !ticketReply.trim()}>发送回复</button>
            </div>
          </form>}

          {selectedTicket.status !== "resolved" && <div className="after-sales-actions">
            {canClaimTicket && <button className="primary" disabled={busy} onClick={() => updateTicketStatus("claim")}>认领并开始处理</button>}
            {ownsTicket && <button className="primary" disabled={busy} onClick={() => updateTicketStatus("resolved")}>标记已解决</button>}
            {selectedTicket.status === "processing" && (ownsTicket || user?.role === "admin") && <button className="text-button" disabled={busy} onClick={() => updateTicketStatus("release")}>{ownsTicket ? "释放工单" : "管理员释放工单"}</button>}
          </div>}

          {ticketActions.length > 0 && <><h3>处理记录</h3><section className="panel-card">
            {ticketActions.map((action) => <p key={action.id}>{({ claim: "认领工单", release: "释放工单", resolve: "标记解决" })[action.action] || action.action} · {action.operator || action.operator_id} · {fmtTime(action.created_at)}</p>)}
          </section></>}
        </>}
      </>}
    </section>
  );
}
