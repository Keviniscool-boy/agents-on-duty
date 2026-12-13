import { useEffect, useRef, useState } from "react";
import { api } from "./api.js";
import { useCustomerTickets } from "./useCustomerTickets.js";
import { useRefundProgress } from "./useRefundProgress.js";
import TicketConversation from "./TicketConversation.jsx";

const orderStatus = { delivered: "已签收", cancelled: "已取消", paid: "已支付", shipped: "已发货" };
const refundStatus = { pending_review: "待人工审核", cancelled: "已撤回", approved: "已批准", rejected: "已拒绝", completed: "已完成" };
const ticketStatus = { pending: "待处理", processing: "处理中", resolved: "已解决", cancelled: "已撤回", rejected: "已拒绝" };

export default function AfterSales({ user }) {
  const [orders, setOrders] = useState([]);
  const refundProgress = useRefundProgress();
  const refunds = refundProgress.refunds;
  const ticketQueue = useCustomerTickets();
  const tickets = ticketQueue.tickets;
  const [selected, setSelected] = useState("");
  const [reason, setReason] = useState("");
  const [applicationType, setApplicationType] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [informationId, setInformationId] = useState("");
  const [information, setInformation] = useState("");
  const [openTicketId, setOpenTicketId] = useState("");
  const requestKey = useRef("");

  useEffect(() => {
    let active = true;
    api("/api/orders").then((data) => { if (active) setOrders(data.orders || []); })
      .catch((err) => { if (active) setError(err.message); }).finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, []);

  const refundBusy = busy || refundProgress.writing || refundProgress.stale || refundProgress.loading;

  async function submit(event) {
    event.preventDefault();
    if (refundBusy) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const result = await refundProgress.mutate(() => api("/api/refunds", {
        method: "POST",
        headers: { "Idempotency-Key": requestKey.current },
        body: JSON.stringify({ order_id: selected, reason: reason.trim(), application_type: applicationType || null }),
      }));
      setNotice(result.reused ? "已返回现有退款申请。" : "申请已提交，等待人工审核。" );
      requestKey.current = "";
      setSelected("");
      setReason("");
      setApplicationType("");
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function cancel(id) {
    if (refundBusy) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const result = await refundProgress.mutate(() => api(`/api/refunds/${encodeURIComponent(id)}/cancel`, { method: "POST" }));
      setNotice(result.resume_pending ? "退款申请已撤回，会话恢复等待重试。" : "退款申请已撤回。");
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function submitInformation(event) {
    event.preventDefault();
    if (refundBusy || !informationAllowed) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await refundProgress.mutate(() => api(`/api/refunds/${encodeURIComponent(informationId)}/information`, {
        method: "POST", body: JSON.stringify({ content: information }),
      }));
      setInformation("");
      setInformationId("");
      setNotice("补充信息已提交，等待客服继续审核。");
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  const informationAllowed = refunds.some((refund) => refund.id === informationId && refund.status === "pending_review" && refund.ticket_status === "processing");

  function toggleTicketThread(ticketId) {
    if (!busy) setOpenTicketId((current) => current === ticketId ? "" : ticketId);
  }

  return (
    <section className="after-sales" aria-label="订单与售后">
      <header><h2>订单与售后</h2><p className="muted">演示订单，不涉及真实交易。</p></header>
      {error && <p className="error" role="alert">{error}</p>}
      {notice && <p className="after-sales-notice" role="status">{notice}</p>}
      {loading ? <p className="loading-state">正在加载订单...</p> : <>
        <h3>我的订单</h3>
        <div className="after-sales-list">
          {orders.map((order) => <article className="after-sales-row" key={order.order_id}>
            <div><strong>{order.product}</strong><p>{order.order_id}</p><span>{orderStatus[order.status] || order.status} · ¥{(order.amount_cents / 100).toFixed(2)}</span></div>
            {order.status === "delivered"
              ? <button className="text-button" disabled={refundBusy} onClick={() => { requestKey.current = crypto.randomUUID(); setSelected(order.order_id); setReason(""); setApplicationType(""); setError(""); setNotice(""); }}>申请退款</button>
              : <span className="muted">{order.status === "cancelled" ? "已取消订单不支持退款申请" : "仅已签收订单可申请退款"}</span>}
          </article>)}
          {orders.length === 0 && <p className="muted">暂无订单</p>}
        </div>
        {selected && <form className="after-sales-form" onSubmit={submit}>
          <h3>退款申请</h3>
          <p>订单：{selected}</p>
          <label>售后类型<select required value={applicationType} onChange={(event) => { setApplicationType(event.target.value); requestKey.current = crypto.randomUUID(); }}><option value="">请选择</option><option value="no_reason">无理由退货</option><option value="quality_issue">商品质量问题</option></select></label>
          <p className="muted">普通商品无理由退货须在签收后 7 天内申请；质量问题由客服审核。</p>
          <label>退款原因<textarea required maxLength={500} value={reason} onChange={(event) => setReason(event.target.value)} rows={3} /></label>
          <div className="after-sales-actions"><button className="primary" disabled={refundBusy || !reason.trim()}>提交申请</button><button type="button" className="text-button" onClick={() => setSelected("")} disabled={busy}>取消</button></div>
        </form>}
        <h3>退款申请</h3>
        <p className="muted">页面可见时自动更新已加载申请的审核进度。新申请可刷新列表查看。</p>
        <button type="button" className="text-button" disabled={busy || refundProgress.updating || refundProgress.writing} onClick={refundProgress.refresh}>刷新退款列表</button>
        {refundProgress.loading && <p className="muted">正在加载退款申请...</p>}
        {refundProgress.error && <p className="error" role="alert">{refundProgress.stale ? "操作已成功，当前列表尚未更新，请刷新退款列表后继续。" : "退款进度更新失败，已有记录保留；后台更新失败时稍后自动重试，也可刷新列表。"} {refundProgress.error}</p>}
        <div className="after-sales-list">
          {refunds.map((refund) => <article className="after-sales-row" key={refund.id} data-status={refund.ticket_status === "processing" ? "need_info" : refund.status}>
            <div><strong>{refund.ticket_status === "processing" ? "待补充信息" : refundStatus[refund.status] || refund.status}</strong><p>{refund.id}</p><span>订单 {refund.order_id}</span><p>{refund.reason}</p>{refund.ticket_status === "processing" && <p>客服要求：{refund.requested_info}</p>}</div>
            {refund.status === "pending_review" && <div className="after-sales-actions">{refund.ticket_status === "processing" && <button type="button" className="text-button" disabled={refundBusy} onClick={() => { if (informationId !== refund.id) { setInformationId(refund.id); setInformation(""); } }}>补充信息</button>}<button className="text-button" disabled={refundBusy} onClick={() => cancel(refund.id)}>撤回申请</button></div>}
            {refund.session_id && refund.resume_status && <p className="muted">{refund.resume_status === "done" ? "会话回复已恢复" : "申请状态已保存，会话回复待恢复"}</p>}
            {refund.status === "cancelled" && refund.resume_status && refund.resume_status !== "done" && <button type="button" className="text-button" disabled={refundBusy} onClick={() => cancel(refund.id)}>重试会话恢复</button>}
          </article>)}
          {!refundProgress.loading && !refundProgress.error && refunds.length === 0 && <p className="muted">暂无退款申请</p>}
        </div>
        <h3>我的工单</h3>
        <p className="muted">页面可见时自动更新已加载工单的进度和最新客服回复。新提交的工单可刷新列表查看。</p>
        <button className="text-button" disabled={busy || ticketQueue.loading} onClick={ticketQueue.refresh}>刷新工单列表</button>
        {ticketQueue.error && <p className="error" role="alert">{ticketQueue.error}</p>}
        {ticketQueue.updateError && <p className="error" role="alert">进度更新失败：{ticketQueue.updateError}。现有记录保留，稍后自动重试。 <button type="button" className="text-button" onClick={ticketQueue.retry}>重试更新</button></p>}
        {ticketQueue.loading && <p className="muted">正在加载工单...</p>}
        <div className="after-sales-list">
          {tickets.map((ticket) => <article className="after-sales-row" key={ticket.ticket_id} data-status={ticket.status}>
            <div>
              <strong>{ticketStatus[ticket.status] || ticket.status}</strong>
              <p>{ticket.ticket_id}</p>
              <span>{ticket.title}</span>
              <p className="muted">创建于 {new Date(ticket.created_at).toLocaleString("zh-CN")}</p>
              {ticket.assigned_to && <p>负责客服：{ticket.assigned_to}</p>}
              {ticket.latest_reply && <div className="panel-card" aria-label="最新客服回复">
                <strong>最新客服回复</strong>
                <p>{ticket.latest_reply.content.slice(0, 160)}{ticket.latest_reply.content.length > 160 ? "…" : ""}</p>
                <span className="muted">{new Date(ticket.latest_reply.created_at).toLocaleString("zh-CN")}</span>
              </div>}
              <button type="button" className="text-button" disabled={busy} onClick={() => toggleTicketThread(ticket.ticket_id)}>
                {openTicketId === ticket.ticket_id ? "收起对话" : ticket.status === "resolved" ? "查看对话" : "查看对话 / 追问"}
              </button>
            </div>
            {openTicketId === ticket.ticket_id && <TicketConversation key={ticket.ticket_id} ticketId={ticket.ticket_id} user={user} onBusyChange={setBusy} onTicketChange={ticketQueue.update} />}
          </article>)}
          {!ticketQueue.loading && !ticketQueue.error && tickets.length === 0 && <p className="muted">暂无工单；在对话中发送"转人工"即可创建。</p>}
        </div>
        {ticketQueue.cursor && <button className="text-button" disabled={busy || ticketQueue.loading} onClick={ticketQueue.loadMore}>加载更多工单</button>}
        {informationId && <form className="after-sales-form" onSubmit={submitInformation}>
          {!informationAllowed && <p className="muted">该申请当前不需要补充信息，草稿已保留，可关闭此表单。</p>}
          <label>补充信息<textarea required maxLength={1000} rows={3} value={information} onChange={(event) => setInformation(event.target.value)} /></label>
          <div className="after-sales-actions"><button className="primary" disabled={refundBusy || !informationAllowed || !information.trim()}>提交信息</button><button type="button" className="text-button" disabled={busy} onClick={() => setInformationId("")}>取消</button></div>
        </form>}
      </>}
    </section>
  );
}
