import { useEffect, useRef, useState } from "react";
import { api } from "./api.js";
import { readTicketPage } from "./ticketDelivery.js";
import { prependHistoryPage } from "./historyPages.js";

export default function ConversationContext({ path }) {
  const [messages, setMessages] = useState([]), [cursor, setCursor] = useState(null);
  const [loading, setLoading] = useState(false), [error, setError] = useState("");
  const active = useRef(null), version = useRef(0), initialized = useRef(false);
  async function read(before = null) {
    active.current?.abort();
    const controller = new AbortController(), request = ++version.current;
    active.current = controller;
    setLoading(true); setError("");
    try {
      const page = await readTicketPage((signal) => api(`${path}${before ? `?before=${encodeURIComponent(before)}` : ""}`, { signal }), controller);
      if (request !== version.current || controller.signal.aborted) return;
      setMessages((current) => before ? prependHistoryPage(current, page.messages || []) : page.messages || []);
      setCursor(page.next_cursor || null); initialized.current = true;
    } catch (err) {
      if (request === version.current && (!controller.signal.aborted || err.name === "TimeoutError")) setError(err.message);
    } finally { if (request === version.current) setLoading(false); }
  }
  useEffect(() => {
    initialized.current = false; setMessages([]); setCursor(null); read();
    return () => { ++version.current; active.current?.abort(); };
  }, [path]);
  return <section className="panel-card" aria-label="关联会话上下文">
    <h3>关联聊天记录</h3>
    <p className="muted">按页显示客户与 Agent 的原始记录，供接续处理参考。</p>
    {error && <p className="error" role="alert">{error} <button className="text-button" onClick={() => read(initialized.current ? cursor : null)}>重试会话记录</button></p>}
    {cursor && <button className="text-button" disabled={loading} onClick={() => read(cursor)}>加载更早会话记录</button>}
    {loading && <p className="muted">正在读取会话记录...</p>}
    {messages.map((message, index) => <p key={message.history_id || message.message_id || index}><strong>{message.role === "user" ? "客户" : "Agent"}：</strong>{message.content}</p>)}
    {!loading && !error && messages.length === 0 && <p className="muted">未关联聊天记录，申请信息见详情。</p>}
  </section>;
}
