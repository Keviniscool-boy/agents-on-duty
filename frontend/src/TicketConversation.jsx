import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { api } from "./api.js";
import { catchUpTicketMessages, mergeTicketMessages, confirmsPendingReply, readTicketPage } from "./ticketDelivery.js";

export default function TicketConversation({ ticketId, user, staff = false, embedded = false, scrollContainerRef, refreshKey = 0, onTicketChange, onBusyChange }) {
  const base = `${staff ? "/api/workbench/tickets" : "/api/tickets"}/${encodeURIComponent(ticketId)}/messages`;
  const [ticket, setTicket] = useState(null);
  const [messages, setMessages] = useState([]);
  const [older, setOlder] = useState(null);
  const [loading, setLoading] = useState(true);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [readError, setReadError] = useState("");
  const [sendError, setSendError] = useState("");
  const [draft, setDraft] = useState("");
  const [pending, setPending] = useState(null);
  const latest = useRef(0), initialized = useRef(false), alive = useRef(true);
  const ticketVersion = useRef("");
  const pendingRef = useRef(null), sending = useRef(false), olderReading = useRef(false);
  const callbacks = useRef({ onTicketChange, onBusyChange });
  callbacks.current = { onTicketChange, onBusyChange };
  const refreshRef = useRef(null), container = useRef(null), anchor = useRef(null), stickBottom = useRef(true);
  const controllers = useRef(new Set());
  // Embedded human messages share ChatView's scroller; the inner list has no overflow.
  const scrollBox = () => embedded ? scrollContainerRef?.current : container.current;

  function apply(page, initial = false) {
    if (!alive.current) return;
    const box = scrollBox();
    if (!anchor.current) stickBottom.current = !box || box.scrollHeight - box.scrollTop - box.clientHeight < 60;
    const version = page.ticket.updated_at || page.ticket.created_at || "";
    if (version >= ticketVersion.current) {
      ticketVersion.current = version;
      setTicket(page.ticket);
      callbacks.current.onTicketChange?.(page.ticket, page.actions);
    }
    setMessages((current) => mergeTicketMessages(current, page.messages || []));
    for (const message of page.messages || []) {
      latest.current = Math.max(latest.current, message.id);
      if (confirmsPendingReply(pendingRef.current, message, staff ? "agent" : "user", user?.username)) {
        pendingRef.current = null;
        setPending(null);
        setSendError("");
      }
    }
    if (initial) setOlder(page.next_cursor);
  }

  async function read(query) {
    const controller = new AbortController();
    controllers.current.add(controller);
    const actionOption = staff ? `${query ? "&" : "?"}include_actions=false` : "";
    try { return await readTicketPage((signal) => api(`${base}/page${query}${actionOption}`, { signal }), controller); }
    finally { controllers.current.delete(controller); }
  }

  useEffect(() => {
    alive.current = true;
    let stopped = false, timer, polling = false, failures = 0;
    async function refresh() {
      if (stopped || polling) return;
      clearTimeout(timer);
      if (document.hidden) { timer = setTimeout(refresh, 5000); return; }
      polling = true;
      try {
        if (!initialized.current) {
          const page = await read("");
          if (stopped) return;
          apply(page, true);
          initialized.current = true;
        } else {
          await catchUpTicketMessages((after) => read(`?after=${after}&limit=100`), latest.current, (page) => { if (!stopped) apply(page); });
        }
        if (!stopped) { setReadError(""); failures = 0; }
      } catch (err) {
        if (!stopped) { setReadError(err.message); ++failures; }
      } finally {
        polling = false;
        if (!stopped) { setLoading(false); timer = setTimeout(refresh, Math.min(30000, 5000 * 2 ** failures)); }
      }
    }
    refreshRef.current = refresh;
    refresh();
    const onVisible = () => { if (!document.hidden) refresh(); };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      stopped = true;
      alive.current = false;
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisible);
      controllers.current.forEach((controller) => controller.abort());
    };
  }, [base]);

  useEffect(() => { if (refreshKey) refreshRef.current?.(); }, [refreshKey]);

  useLayoutEffect(() => {
    const box = scrollBox();
    if (!box) return;
    if (anchor.current) {
      box.scrollTop = anchor.current.top + box.scrollHeight - anchor.current.height;
      anchor.current = null;
    } else if (stickBottom.current) box.scrollTop = box.scrollHeight;
  }, [messages]);

  async function loadOlder() {
    if (!older || olderReading.current) return;
    olderReading.current = true;
    setLoadingOlder(true);
    try {
      const page = await read(`?before=${older}`);
      if (!alive.current) return;
      const box = scrollBox();
      if (box) anchor.current = { top: box.scrollTop, height: box.scrollHeight };
      apply(page);
      setOlder(page.next_cursor);
      setReadError("");
    } catch (err) { if (alive.current) setReadError(err.message); }
    finally { olderReading.current = false; if (alive.current) setLoadingOlder(false); }
  }

  async function send(retry = null) {
    if (sending.current) return;
    const message = retry || { message_id: crypto.randomUUID(), content: draft.trim() };
    if (!message.content) return;
    sending.current = true;
    callbacks.current.onBusyChange?.(true);
    pendingRef.current = message;
    setPending({ ...message, status: "sending" });
    setSendError("");
    if (!retry) setDraft("");
    const controller = new AbortController();
    controllers.current.add(controller);
    const timeout = setTimeout(() => controller.abort(), 15000);
    try {
      const result = await api(base, { method: "POST", body: JSON.stringify(message), signal: controller.signal });
      if (!alive.current) return;
      stickBottom.current = true;
      setMessages((current) => mergeTicketMessages(current, [result.message]));
      // latest 只由连续读取推进，不能跳过与本次发送同时到达的其他消息。
      pendingRef.current = null;
      setPending(null);
    } catch (err) {
      if (alive.current && pendingRef.current?.message_id === message.message_id) {
        setSendError(controller.signal.aborted ? "发送确认超时，请使用原回复重试" : err.message);
        setPending({ ...message, status: "failed" });
      }
    } finally {
      clearTimeout(timeout);
      controllers.current.delete(controller);
      sending.current = false;
      callbacks.current.onBusyChange?.(false);
      if (alive.current) refreshRef.current?.();
    }
  }

  const writable = ticket && ticket.status !== "resolved" && (!staff || ticket.status === "processing" && ticket.assigned_to_id === user?.id);
  return <section className="ticket-conversation" aria-label="工单对话">
    <div className="after-sales-actions">
      <button type="button" className="text-button" onClick={() => refreshRef.current?.()}>刷新对话</button>
      <span className="muted">页面可见时自动更新，断线后补取消息</span>
    </div>
    {readError && <p className="error" role="alert">{readError}；记录保留，正在重试更新。</p>}
    {loading && <p className="muted">正在加载对话...</p>}
    <div className={embedded ? "human-message-list" : "panel-card ticket-thread"} ref={container}>
      {older && <button type="button" className="text-button" disabled={loadingOlder} onClick={loadOlder}>{loadingOlder ? "正在加载..." : "加载更早对话"}</button>}
      {!loading && ticket && messages.length === 0 && <p className="muted">暂无对话。</p>}
      {messages.map((message) => embedded ? <div key={message.id} className={`message-row ${message.sender_role === "user" ? "user" : "assistant"}`}>
        <div className="avatar">{message.sender_role === "user" ? user.username[0].toUpperCase() : "客服"}</div>
        <div className="bubble-wrap">
          <span className="ticket-msg-meta">{message.sender_name} · {new Date(message.created_at).toLocaleString("zh-CN")}</span>
          <div className="bubble">{message.content}</div>
        </div>
      </div> : <div key={message.id} className={`ticket-msg ${message.sender_role}`}>
        <span className="ticket-msg-meta">{message.sender_role === "agent" ? "客服" : "客户"} {message.sender_name} · {new Date(message.created_at).toLocaleString("zh-CN")}</span>
        <p>{message.content}</p>
      </div>)}
    </div>
    {pending && <div className="panel-card" role="status">
      <p>{pending.content}</p>
      <p className="muted">{pending.status === "sending" ? "正在发送..." : "尚未确认发送，请使用原编号重试。"}</p>
      {pending.status === "failed" && <><button type="button" className="text-button" onClick={() => send(pendingRef.current)}>重试此回复</button><button type="button" className="text-button" onClick={() => { pendingRef.current = null; setPending(null); setSendError(""); }}>关闭重试提示</button></>}
    </div>}
    {sendError && <p className="error" role="alert">{sendError}</p>}
    {ticket?.status === "resolved" && <p className="muted">工单已解决，仅供查看。如需继续协助，请在新会话中发送“转人工”。</p>}
    {staff && ticket && !writable && ticket.status !== "resolved" && <p className="muted">{ticket.assigned_to_id ? "由其他客服负责，可查看对话。" : "认领工单后即可回复客户。"}</p>}
    {writable && <form className="after-sales-form" onSubmit={(event) => { event.preventDefault(); if (!pending) send(); }}>
      <label>{staff ? "回复客户" : "追问 / 补充说明"}<textarea required rows={2} maxLength={2000} value={draft} onChange={(event) => setDraft(event.target.value)} /></label>
      <button type="submit" className="primary" disabled={!!pending || !draft.trim()}>发送回复</button>
    </form>}
  </section>;
}
