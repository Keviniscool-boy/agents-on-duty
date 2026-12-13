import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { API_URL, api, logout, INTENT_CLASS, INTENT_LABELS } from "./api.js";
import { renderSafeMarkdown, plainText } from "./markdown.js";
import { readChatStream } from "./chatDelivery.js";
import { requestErrorMessage } from "./recoveryFeedback.js";
import { prependHistoryPage } from "./historyPages.js";
import AfterSales from "./AfterSales.jsx";
import WorkbenchPanel from "./WorkbenchPanel.jsx";
import AdminPanel from "./AdminPanel.jsx";
import TicketConversation from "./TicketConversation.jsx";
import { readTicketPage } from "./ticketDelivery.js";

const ORDER_STATUS_LABELS = {
  delivered: "已签收",
  cancelled: "已取消",
  paid: "已支付",
  shipped: "已发货",
};

function OrderCards({ cards }) {
  if (!Array.isArray(cards) || cards.length === 0) return null;
  return (
    <div className="order-cards">
      {cards.map((order) => (
        <div className="order-card" key={order.order_id}>
          <div className="order-card-head">
            <strong>{order.product}</strong>
            <span className={`chip ${order.status === "cancelled" ? "fail" : "pass"}`}>
              {ORDER_STATUS_LABELS[order.status] || order.status}
            </span>
          </div>
          <p className="muted">{order.order_id}</p>
          <span>金额 ¥{((order.amount_cents ?? 0) / 100).toFixed(2)}</span>
          {order.delivered_at && (
            <p className="muted">签收时间 {new Date(order.delivered_at).toLocaleString("zh-CN")}</p>
          )}
        </div>
      ))}
    </div>
  );
}

function formatMeta(value, fallback = "—") {
  if (value === null || value === undefined || value === "") return fallback;
  return String(value);
}

function MetricTable({ title, rows }) {
  return (
    <section className="panel-card">
      <h3>{title}</h3>
      <dl className="kv-list">
        {rows.map(([key, value]) => (
          <div className="kv-row" key={key}>
            <dt>{key}</dt>
            <dd>{formatMeta(value)}</dd>
          </div>
        ))}
      </dl>
    </section>
  );
}

function OpsPanel() {
  const [tab, setTab] = useState("tools");
  const [tools, setTools] = useState(null);
  const [metrics, setMetrics] = useState(null);
  const [error, setError] = useState("");

  useEffect(() => {
    let cancelled = false;
    setError("");
    if (tab === "tools" && tools === null) {
      api("/api/tools")
        .then((data) => !cancelled && setTools(data.tools || []))
        .catch((err) => !cancelled && setError(err.message));
    }
    if (tab === "metrics" && metrics === null) {
      api("/api/metrics")
        .then((data) => !cancelled && setMetrics(data.agent_metrics || {}))
        .catch((err) => !cancelled && setError(err.message));
    }
    return () => {
      cancelled = true;
    };
  }, [tab, tools, metrics]);

  return (
    <aside className="ops-panel">
      <div className="ops-tabs" role="tablist">
        <button
          className={tab === "tools" ? "active" : ""}
          onClick={() => setTab("tools")}
          role="tab"
          aria-selected={tab === "tools"}
        >
          MCP 工具
        </button>
        <button
          className={tab === "metrics" ? "active" : ""}
          onClick={() => setTab("metrics")}
          role="tab"
          aria-selected={tab === "metrics"}
        >
          运行指标
        </button>
      </div>
      <div className="ops-body">
        {error && <p className="error">{error}</p>}
        {tab === "tools" &&
          (tools === null ? (
            <p className="loading-state">正在加载工具列表...</p>
          ) : tools.length === 0 ? (
            <p className="loading-state">暂无可用工具</p>
          ) : (
            tools.map((tool) => (
              <section className="panel-card" key={tool.name}>
                <h3>
                  <code>{tool.name}</code>
                </h3>
                <p className="muted">{tool.description || "暂无描述"}</p>
              </section>
            ))
          ))}
        {tab === "metrics" &&
          (metrics === null ? (
            <p className="loading-state">正在加载指标...</p>
          ) : Object.keys(metrics).length === 0 ? (
            <p className="loading-state">暂无指标；服务重启后计数从零开始。</p>
          ) : (
            Object.entries(metrics).map(([agent, summary]) =>
              typeof summary === "object" && summary !== null ? (
                <MetricTable
                  key={agent}
                  title={agent}
                  rows={Object.entries(summary)}
                />
              ) : (
                <MetricTable key={agent} title={agent} rows={[["值", summary]]} />
              ),
            )
          ))}
      </div>
    </aside>
  );
}

function TraceChips({ meta }) {
  if (!meta) return null;
  const intentLabel = INTENT_LABELS[meta.current_agent] || meta.current_agent;
  const intentClass = INTENT_CLASS[meta.current_agent] || "info";
  return (
    <div className="trace-chips">
      <span className={`chip ${intentClass}`} title="本轮命中的 Agent">
        {intentLabel}
      </span>
      {meta.awaiting_human ? (
        <span className="chip info" title="等待客服审核">等待人工</span>
      ) : meta.compliance_passed ? (
        <span className="chip pass" title="已通过合规审查">
          ✓ 合规
        </span>
      ) : (
        <span className="chip fail" title={meta.compliance_reason || "未通过合规审查"}>
          ⚠ 未过合规
        </span>
      )}
    </div>
  );
}

export default function ChatView({ user, onLogout }) {
  const sessionStorageKey = `smart-cs-session:${user.id}`;
  const [sessionId, setSessionId] = useState(() => sessionStorage.getItem(sessionStorageKey) || crypto.randomUUID());
  const [handoffTicket, setHandoffTicket] = useState(null);
  const [handoffLoading, setHandoffLoading] = useState(() => !!sessionStorage.getItem(sessionStorageKey));
  const [handoffError, setHandoffError] = useState("");
  const handoffReadRef = useRef(null), handoffVersionRef = useRef(0);
  const [sessions, setSessions] = useState([]);
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [loadingHistory, setLoadingHistory] = useState(false);
  const [historyLoadFailed, setHistoryLoadFailed] = useState(false);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [historyCursor, setHistoryCursor] = useState(null);
  const [historyError, setHistoryError] = useState("");
  const [error, setError] = useState("");
  const [showOps, setShowOps] = useState(false);
  const [showAfterSales, setShowAfterSales] = useState(false);
  const [showWorkbench, setShowWorkbench] = useState(false);
  const [showAdmin, setShowAdmin] = useState(false);
  const isAgent = user.role === "agent" || user.role === "admin";
  const [showNav, setShowNav] = useState(false);
  const [streamStatus, setStreamStatus] = useState("");
  const messagesEndRef = useRef(null);
  const messagesContainerRef = useRef(null);
  const scrollAnchorRef = useRef(null);
  const sendingRef = useRef(false);
  const historyVersionRef = useRef(0);
  const historyReadRef = useRef(null);
  const loadingOlderRef = useRef(false);

  const refreshSessions = useCallback(async () => {
    const data = await api("/api/sessions");
    setSessions(data.sessions || []);
  }, []);

  const refreshHandoff = useCallback(async (id, { allowMissing = false } = {}) => {
    handoffReadRef.current?.abort();
    const controller = new AbortController(), version = ++handoffVersionRef.current;
    handoffReadRef.current = controller;
    setHandoffLoading(true); setHandoffError("");
    try {
      const result = await readTicketPage((signal) => api(`/api/sessions/${encodeURIComponent(id)}/handoff`, { signal }), controller);
      if (version !== handoffVersionRef.current || controller.signal.aborted) return;
      setHandoffTicket(result.ticket);
    } catch (err) {
      if (version === handoffVersionRef.current && (!controller.signal.aborted || err.name === "TimeoutError")) {
        if (allowMissing && err.status === 403) setHandoffTicket(null);
        else setHandoffError("人工服务状态读取失败，请重试后继续发送。");
      }
    } finally { if (version === handoffVersionRef.current) setHandoffLoading(false); }
  }, []);

  useEffect(() => () => {
    ++handoffVersionRef.current; handoffReadRef.current?.abort();
    ++historyVersionRef.current; historyReadRef.current?.abort();
  }, []);

  const loadHistory = useCallback(async (id) => {
    if (sendingRef.current) return;
    const version = ++historyVersionRef.current;
    historyReadRef.current?.abort();
    const controller = new AbortController();
    historyReadRef.current = controller;
    loadingOlderRef.current = false;
    scrollAnchorRef.current = null;
    setLoadingOlder(false);
    setHistoryError("");
    setShowAfterSales(false);
    setShowWorkbench(false);
    setShowNav(false);
    setLoadingHistory(true);
    setHistoryLoadFailed(false);
    setError("");
    // Bind both history and human state to the selected session before either read.
    // A failed read must never leave another conversation's messages on this ticket.
    setSessionId(id);
    setMessages([]);
    setHistoryCursor(null);
    sessionStorage.setItem(sessionStorageKey, id);
    setHandoffTicket(null);
    const handoffRead = refreshHandoff(id);
    try {
      const data = await readTicketPage((signal) => api(`/api/history/${encodeURIComponent(id)}/messages`, { signal }), controller);
      if (version !== historyVersionRef.current) return;
      setSessionId(id);
      setMessages(data.messages || []);
      setHistoryCursor(data.next_cursor || null);
      sessionStorage.setItem(sessionStorageKey, id);
    } catch (err) {
      if (version === historyVersionRef.current) {
        setHistoryLoadFailed(true);
        setError("当前会话记录读取失败，请重试。已保存的消息不会被删除。");
      }
    } finally {
      await handoffRead;
      if (version === historyVersionRef.current) setLoadingHistory(false);
    }
  }, [refreshHandoff, sessionStorageKey]);

  useEffect(() => {
    const saved = sessionStorage.getItem(sessionStorageKey);
    if (saved) loadHistory(saved);
  }, [loadHistory, sessionStorageKey]);

  async function loadOlderHistory() {
    if (!historyCursor || sendingRef.current || loadingHistory || loadingOlderRef.current) return;
    const version = historyVersionRef.current;
    loadingOlderRef.current = true;
    setLoadingOlder(true);
    setHistoryError("");
    try {
      const data = await api(`/api/history/${encodeURIComponent(sessionId)}/messages?before=${encodeURIComponent(historyCursor)}`);
      if (version !== historyVersionRef.current) return;
      const container = messagesContainerRef.current;
      if (container) scrollAnchorRef.current = { height: container.scrollHeight, top: container.scrollTop };
      setMessages((current) => prependHistoryPage(current, data.messages || []));
      setHistoryCursor(data.next_cursor || null);
    } catch (err) {
      if (version === historyVersionRef.current) setHistoryError(err.message);
    } finally {
      if (version === historyVersionRef.current) {
        loadingOlderRef.current = false;
        setLoadingOlder(false);
      }
    }
  }

  useEffect(() => {
    refreshSessions().catch((err) => setError(err.message));
    const expireHandler = () => onLogout();
    window.addEventListener("auth-expired", expireHandler);
    return () => window.removeEventListener("auth-expired", expireHandler);
  }, [onLogout, refreshSessions]);

  useLayoutEffect(() => {
    const anchor = scrollAnchorRef.current;
    const container = messagesContainerRef.current;
    if (anchor && container) {
      container.scrollTop = anchor.top + container.scrollHeight - anchor.height;
      scrollAnchorRef.current = null;
      return;
    }
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, busy, streamStatus]);

  async function sendMessage(message, { messageId } = {}) {
    message = (message ?? "").trim();
    if (!message || sendingRef.current || loadingHistory || historyLoadFailed || loadingOlderRef.current || handoffTicket || handoffLoading || handoffError) return;
    sendingRef.current = true;
    const id = messageId || crypto.randomUUID();
    const requestSession = sessionId;
    setInput("");
    setError("");
    setBusy(true);
    setMessages((old) => messageId
      ? old.map((item) => item.message_id === id ? { ...item, status: "pending" } : item)
      : [...old, { role: "user", content: message, message_id: id, status: "pending" }]);
    setStreamStatus("正在连接...");
    // 连接/流式看门狗：后端无响应或流中断时主动中止，
    // 避免界面永远停在"正在连接"而没有任何错误与重试入口。
    // 连接超时 20s；流建立后每收到数据就重置 90s 静默计时（< 服务端 120s 兜底）。
    const controller = new AbortController();
    let responseReceived = false;
    let lastActivity = Date.now();
    const watchdog = setInterval(() => {
      const budget = responseReceived ? 90000 : 20000;
      if (Date.now() - lastActivity > budget) {
        controller.abort();
      }
    }, 2000);
    try {
      // 优先走 SSE 流式端点，实时展示 Agent 处理阶段。
      const response = await fetch(`${API_URL}/api/chat/stream`, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message, session_id: requestSession, message_id: id }),
        signal: controller.signal,
      });
      responseReceived = true;
      lastActivity = Date.now();
      if (response.status === 401) {
        // B11：SSE 通道与 api() 保持一致的过期处理——广播登出。
        window.dispatchEvent(new Event("auth-expired"));
        throw new Error("登录已过期，请重新登录");
      }
      if (!response.ok || !response.body) {
        const data = await response.json().catch(() => ({}));
        throw new Error(requestErrorMessage(data.detail, response.headers.get("Retry-After")));
      }

      const data = await readChatStream(response.body, setStreamStatus, () => {
        lastActivity = Date.now();
      });
      setMessages((old) => [
        ...old.map((item) => item.message_id === id ? { ...item, status: "completed" } : item),
        {
          role: "assistant",
          content: data.response,
          meta: {
            current_agent: data.current_agent,
            intent: data.intent,
            compliance_passed: data.compliance_passed,
            compliance_reason: data.compliance_reason,
            awaiting_human: data.awaiting_human,
            order_cards: data.order_cards || [],
          },
        },
      ]);
      // A session-list error must not turn a confirmed answer into a failed send.
      refreshSessions().catch(() => setError("回复已保存，会话列表暂时无法刷新"));
      sessionStorage.setItem(sessionStorageKey, requestSession);
      await refreshHandoff(requestSession);
    } catch (err) {
      // 流式失败：保留本轮用户消息，明确报错并提供重试入口。
      const timedOut = err?.name === "AbortError";
      setMessages((old) => old.map((item) => item.message_id === id ? { ...item, status: "failed" } : item));
      setError(timedOut ? "连接超时或中断，请点击重试" : err.message || "请求失败，请稍后重试");
      // The ticket may have been committed before the stream confirmation was lost.
      await refreshHandoff(requestSession, { allowMissing: true });
    } finally {
      clearInterval(watchdog);
      sendingRef.current = false;
      setBusy(false);
      setStreamStatus("");
    }
  }

  function send(event) {
    event.preventDefault();
    sendMessage(input);
  }

  function newConversation() {
    if (sendingRef.current) return;
    historyReadRef.current?.abort();
    setHistoryLoadFailed(false);
    ++historyVersionRef.current;
    loadingOlderRef.current = false;
    scrollAnchorRef.current = null;
    setLoadingOlder(false);
    setHistoryCursor(null);
    setHistoryError("");
    setLoadingHistory(false);
    setShowAfterSales(false);
    setShowWorkbench(false);
    setShowNav(false);
    ++handoffVersionRef.current;
    handoffReadRef.current?.abort();
    setHandoffTicket(null); setHandoffError(""); setHandoffLoading(false);
    sessionStorage.removeItem(sessionStorageKey);
    setSessionId(crypto.randomUUID());
    setMessages([]);
    setError("");
  }

  const currentTitle = useMemo(() => {
    const session = sessions.find((item) => item.session_id === sessionId);
    return plainText(session?.title) || "新会话";
  }, [sessionId, sessions]);

  return (
    <main className="app-shell">
      <header className="topbar">
        <div className="topbar-brand">
          <strong>Smart CS</strong>
          <span className="status-dot" />
          在线
        </div>
        <div className="user-menu">
          {/* 顶部导航：标签固定 + 高亮当前视图，消除"返回会话/会话"文字重复；
              运维面板仅客服/管理员可见（后端同样做了角色校验）。 */}
          {user.role === "admin" && (
            <button
              className={`text-button inverse ${showAdmin ? "active" : ""}`}
              onClick={() => {
                setShowAfterSales(false);
                setShowWorkbench(false);
                setShowNav(false);
                setShowOps(false);
                setShowAdmin((v) => !v);
              }}
            >
              管理员
            </button>
          )}
          {isAgent && (
            <button
              className={`text-button inverse ${showWorkbench ? "active" : ""}`}
              onClick={() => {
                setShowAdmin(false);
                setShowAfterSales(false);
                setShowNav(false);
                setShowOps(false);
                setShowWorkbench((v) => !v);
              }}
            >
              客服工作台
            </button>
          )}
          <button
            className={`text-button inverse ${showAfterSales ? "active" : ""}`}
            onClick={() => {
              setShowAdmin(false);
              setShowWorkbench(false);
              setShowNav(false);
              setShowOps(false);
              setShowAfterSales((v) => !v);
            }}
          >
            订单售后
          </button>
          {/* 个人会话侧栏只属于普通用户；客服/管理员面对客户的是工作台队列。 */}
          {!isAgent && (
            <button
              className={`text-button inverse ${showNav ? "active" : ""}`}
              onClick={() => {
                setShowAdmin(false);
                setShowWorkbench(false);
                setShowAfterSales(false);
                setShowOps(false);
                setShowNav((v) => !v);
              }}
            >
              会话
            </button>
          )}
          {isAgent && (
            <button className="text-button inverse" onClick={() => setShowOps((v) => !v)}>
              {showOps ? "隐藏面板" : "运维面板"}
            </button>
          )}
          <span className="user-badge">{user.username[0].toUpperCase()}</span>
          <span>{user.username}</span>
          <button
            className="text-button inverse"
            onClick={async () => {
              await logout();
              onLogout();
            }}
          >
            退出登录
          </button>
        </div>
      </header>
      <section className={`workspace ${showNav ? "open-nav" : ""}`}>
        {/* 管理/客服工作视图占满整行；客服/管理员也不显示个人会话侧栏。 */}
        {!showAdmin && !showWorkbench && !isAgent && (
        <aside className="sidebar">
          <div className="side-heading">
            <span>我的会话</span>
            <button className="icon-button" title="新建会话" onClick={newConversation} disabled={busy}>
              +
            </button>
          </div>
          {!sessions.some((item) => item.session_id === sessionId) && <button
            className="session-item active"
            disabled={busy}
          >
            <span className="session-title">{currentTitle}</span>
            <span>当前会话</span>
          </button>}
          <div className="session-list">
            {sessions.map((session) => (
              <button
                className={`session-item ${
                  session.session_id === sessionId ? "active" : ""
                }`}
                key={session.session_id}
                onClick={() => loadHistory(session.session_id)}
                disabled={busy}
              >
                <span className="session-title">{plainText(session.title) || "历史会话"}</span>
                <span>{new Date(session.created_at).toLocaleDateString("zh-CN")}</span>
              </button>
            ))}
          </div>
          <div className="side-footer">
            当前会话
            <br />
            <code>{sessionId.slice(0, 18)}...</code>
          </div>
        </aside>
        )}

        {showAdmin && user.role === "admin" ? <AdminPanel /> : showWorkbench && isAgent ? <WorkbenchPanel user={user} /> : showAfterSales ? <AfterSales user={user} /> : <section className="chat-panel">
          <div className="chat-heading">
            <div>
              <h2>{handoffTicket ? "人工服务" : "智能客服"}</h2>
              <p className="chat-subtitle">{currentTitle}</p>
              {handoffTicket && <p className="muted" role="status">{handoffTicket.ticket_id} · {handoffTicket.status === "resolved" ? "服务已结束" : handoffTicket.assigned_to_id ? `客服 ${handoffTicket.assigned_to || ""} 正在跟进` : "等待客服接入，可先留言"}</p>}
            </div>
          </div>
          <div className="messages" ref={messagesContainerRef}>
            {loadingHistory && <div className="loading-state">正在加载会话...</div>}
            {!loadingHistory && historyCursor && (
              <div className="history-pagination">
                <button className="text-button" onClick={loadOlderHistory} disabled={busy || loadingOlder}>
                  {loadingOlder ? "正在加载更早消息..." : historyError ? "重试加载更早消息" : "加载更早消息"}
                </button>
                {historyError && <p className="error" role="alert">{historyError}</p>}
              </div>
            )}
            {!loadingHistory && !historyLoadFailed && !handoffTicket && messages.length === 0 && (
              <div className="empty-state">
                <h3>有什么可以帮你？</h3>
                <p>可以咨询产品政策、查询订单或提交工单。</p>
                <div className="suggestions">
                  <button onClick={() => sendMessage("商品签收后几天内可以申请退货？")} disabled={busy}>
                    退货政策
                  </button>
                  <button onClick={() => sendMessage("查询我的订单")} disabled={busy}>
                    我的订单
                  </button>
                  <button onClick={() => sendMessage("开户需要准备什么？")} disabled={busy}>
                    开户流程
                  </button>
                </div>
              </div>
            )}
            {!loadingHistory &&
              messages.map((message, index) => (
                <div className={`message-row ${message.role}`} key={message.history_id || message.message_id || `${index}-${message.content.slice(0, 24)}`}>
                  <div className="avatar">
                    {message.role === "user" ? user.username[0].toUpperCase() : "AI"}
                  </div>
                  <div className="bubble-wrap">
                    {message.role === "assistant" ? (
                      <>
                        {/* 安全 Markdown：先转义 HTML，再白名单渲染 code/粗体/列表。 */}
                        <div className="bubble" dangerouslySetInnerHTML={{ __html: renderSafeMarkdown(message.content) }} />
                        <OrderCards cards={message.meta?.order_cards} />
                      </>
                    ) : (
                      <div className="bubble">{message.content}</div>
                    )}
                    {message.role === "assistant" && (
                      <TraceChips meta={message.meta} />
                    )}
                    {message.role === "user" && message.message_id &&
                      ["failed", "pending"].includes(message.status) && !busy && !handoffTicket && (
                      <div className="muted">
                        尚未确认回复
                        <button className="text-button retry-button" disabled={loadingHistory || loadingOlder}
                          onClick={() => sendMessage(message.content, { messageId: message.message_id })}>
                          重试此消息
                        </button>
                      </div>
                    )}
                  </div>
                </div>
              ))}
            {busy && (
              <div className="message-row assistant">
                <div className="avatar">AI</div>
                <div className="bubble-wrap">
                  <div className="bubble status-bubble">
                    <span className="status-spinner" />
                    {streamStatus || "正在处理"}
                    <span className="typing-dots">
                      <span>.</span>
                      <span>.</span>
                      <span>.</span>
                    </span>
                  </div>
                </div>
              </div>
            )}
            {handoffTicket && <div className="inline-human-service">
              <h3>人工服务对话</h3>
              <p className="muted">你之前的问题会提供给客服。这里的留言直接发送给客服，不调用 AI。</p>
              <TicketConversation embedded scrollContainerRef={messagesContainerRef} key={handoffTicket.ticket_id} ticketId={handoffTicket.ticket_id} user={user} onBusyChange={setBusy} onTicketChange={setHandoffTicket} />
              {handoffTicket.status === "resolved" && <button className="text-button" onClick={newConversation}>开始新的智能会话</button>}
            </div>}
            <div ref={messagesEndRef} />
          </div>
          {handoffLoading && <p className="muted" role="status">正在确认人工服务状态...</p>}
          {handoffError && <p className="error" role="alert">{handoffError} <button className="text-button" onClick={() => refreshHandoff(sessionId)}>重试人工状态</button></p>}
          {!handoffTicket && <form className="composer" onSubmit={send}>
            <textarea
              value={input}
              onChange={(e) => setInput(e.target.value)}
              placeholder="输入你的问题，按 Enter 发送，Shift + Enter 换行"
              rows="1"
              disabled={handoffLoading || !!handoffError || loadingHistory || historyLoadFailed}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  send(e);
                }
              }}
            />
            <button className="send-button" disabled={busy || loadingHistory || historyLoadFailed || loadingOlder || handoffLoading || !!handoffError || !input.trim()} title="发送">
              ↑
            </button>
          </form>}
          {error && (
            <div className="composer-error" role="alert">
              <p className="error">{error}</p>
              {historyLoadFailed && <button className="text-button" disabled={loadingHistory} onClick={() => loadHistory(sessionId)}>重试当前会话</button>}
            </div>
          )}
          <p className="chat-footnote">
            {handoffTicket ? "人工服务消息在页面可见时自动更新" : "回答由 Agent 生成，请以系统记录和公开政策为准"}
          </p>
        </section>}

        {showOps && <OpsPanel />}
      </section>
    </main>
  );
}
