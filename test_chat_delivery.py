"""Accepted messages survive agent failure; retries reuse a durable turn."""

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

import api.main as api_main
from auth.security import get_current_user


class Turns:
    def __init__(self):
        self.turns = {}
        self.messages = []
        self.session_messages = {}

    def _append(self, session, message):
        self.messages.append(message)
        self.session_messages.setdefault(session, []).append(message)

    def get_messages(self, session, last_n=20):
        return deepcopy(self.session_messages.get(session, [])[-last_n:])

    def get_chat_turn(self, session, user, message_id):
        return deepcopy(self.turns.get((session, user, message_id)))

    def accept_chat_turn(self, session, user, message_id, content):
        key = (session, user, message_id)
        if key not in self.turns:
            self.turns[key] = {"content": content, "status": "pending", "response": None}
            self._append(session, {"role": "user", "content": content,
                                  "message_id": message_id, "status": "pending"})
        self.turns[key]["status"] = "pending"
        return self.get_chat_turn(*key)

    def finish_chat_turn(self, session, user, message_id, response):
        turn = self.turns[(session, user, message_id)]
        if turn["status"] != "completed":
            self._append(session, {"role": "assistant", "content": response["response"]})
        turn.update(status="completed", response=deepcopy(response))

    def fail_chat_turn(self, session, user, message_id):
        turn = self.turns.get((session, user, message_id))
        if turn and turn["status"] != "completed":
            turn["status"] = "failed"
        for message in self.session_messages.get(session, []):
            if message.get("message_id") == message_id and turn:
                message["status"] = turn["status"]


@pytest.fixture
def delivery(monkeypatch):
    turns = Turns()
    graph = SimpleNamespace(aget_state=AsyncMock(return_value=SimpleNamespace(tasks=[], values={}, next=())))
    memory = SimpleNamespace(
        refresh_history_cache=AsyncMock(),
        get_history=AsyncMock(side_effect=lambda *a, **k: deepcopy(turns.messages)),
        add_message=AsyncMock(),
    )
    owners = {}
    monkeypatch.setattr(api_main, "mysql_store", turns)
    monkeypatch.setattr(api_main, "graph", graph)
    monkeypatch.setattr(api_main, "short_term_memory", memory)
    monkeypatch.setattr(api_main, "working_memory", SimpleNamespace(update=lambda *a, **k: None))
    monkeypatch.setattr(api_main, "session_exists", lambda s: s in owners)
    monkeypatch.setattr(api_main, "save_session_owner", lambda s, u: owners.setdefault(s, u))
    monkeypatch.setattr(api_main, "user_owns_session", lambda s, u: owners.get(s) == u)
    monkeypatch.setattr(api_main, "has_pending_handoff", lambda *a: False)
    monkeypatch.setattr(api_main, "has_pending_refund", lambda *a: False)
    monkeypatch.setattr(api_main, "list_handoff_messages", lambda *a: [])
    monkeypatch.setattr(api_main, "claim_session_turn", lambda *a: True)
    monkeypatch.setattr(api_main, "release_session_turn", lambda *a: None)

    def current_user(request: Request):
        return {"id": request.headers.get("X-Test-User", "u1"), "username": "test"}

    api_main.app.dependency_overrides[get_current_user] = current_user
    yield turns, graph, TestClient(api_main.app)
    api_main.app.dependency_overrides.pop(get_current_user, None)


def result():
    return {"final_response": "stored answer", "intent": "fallback", "current_agent": "fallback",
            "compliance_passed": True, "compliance_reason": "", "sub_results": {}}


@pytest.mark.parametrize("endpoint", ["/api/chat", "/api/chat/stream"])
def test_context_budget_failure_is_explicit_and_original_message_remains_retryable(delivery, endpoint):
    import json
    from memory.model_context import ContextBudgetExceeded, CONTEXT_LIMIT_MESSAGE
    turns, graph, client = delivery
    graph.ainvoke = AsyncMock(side_effect=ContextBudgetExceeded(CONTEXT_LIMIT_MESSAGE))
    async def stream(*args, **kwargs):
        raise ContextBudgetExceeded(CONTEXT_LIMIT_MESSAGE)
        yield
    graph.astream = stream
    response = client.post(endpoint, json={"message": "original business request", "session_id": "budget-error", "message_id": "budget-1"})
    if endpoint.endswith("/stream"):
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert response.status_code == 200
        assert events[-1] == {"event": "error", "code": "context_budget_exceeded", "message": CONTEXT_LIMIT_MESSAGE}
        assert not any(e["event"] == "final" for e in events)
    else:
        assert response.status_code == 413 and response.json()["detail"] == CONTEXT_LIMIT_MESSAGE
    assert len(turns.messages) == 1 and turns.messages[0]["content"] == "original business request"
    assert turns.turns[("budget-error", "u1", "budget-1")]["status"] == "failed"


def test_reference_survives_history_window_and_checkpoint_restarts_then_queries_real_order(delivery, monkeypatch, tmp_path):
    import json
    import re
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
    from agents.supervisor import create_supervisor_graph
    from storage.after_sales import list_orders
    from memory.model_context import ContextPolicy, estimate_input

    monkeypatch.setenv("AFTER_SALES_DB_PATH", str(tmp_path / "orders.sqlite3"))
    monkeypatch.setenv("MODEL_CONTEXT_TOKENS", "12000")
    monkeypatch.setenv("MODEL_MAX_OUTPUT_TOKENS", "1024")
    monkeypatch.setenv("MODEL_CONTEXT_SAFETY_TOKENS", "512")
    order = list_orders("u1")[0]["order_id"]
    turns, _, _ = delivery
    calls = []

    class ScriptedModel:
        def __init__(self, tools=None):
            self.tools = tools or []
        def bind_tools(self, tools, **kwargs):
            return ScriptedModel(tools)
        async def ainvoke(self, messages):
            calls.append((messages, self.tools))
            if "只能返回以下三个标签" in messages[0].content:
                return AIMessage(content="ticket_handler")
            if "Assistant answer:\n" in messages[-1].content:
                return AIMessage(content=json.dumps({"passed": True, "risk_level": "low"}))
            if isinstance(messages[-1], ToolMessage):
                return AIMessage(content="已经查询订单，请以本次系统结果为准。")
            user_text = next(m.content for m in reversed(messages) if isinstance(m, HumanMessage))
            match = re.search(r"DEMO-[A-Za-z0-9_-]+", user_text)
            if not match:
                hint = next(m for m in messages if m.name == "conversation_reference")
                match = re.search(r"DEMO-[A-Za-z0-9_-]+", hint.content)
            return AIMessage(content="", tool_calls=[{"name": "order_query", "args": {"order_id": match.group()}, "id": f"call-{len(calls)}"}])

    memory = SimpleNamespace(get_context=lambda *_: {"last_response": "huge untrusted working text" * 20000}, update=lambda *a, **k: None)
    database = str(tmp_path / "context-checkpoints.sqlite3")
    user = {"id": "u1", "username": "test"}
    async def send(index, text):
        # 每次都关闭并重建 SQLite checkpointer，证明不是进程中碰巧留存。
        async with AsyncSqliteSaver.from_conn_string(database) as saver:
            graph = create_supervisor_graph(ScriptedModel(), None, memory, None, saver)
            monkeypatch.setattr(api_main, "graph", graph)
            return await api_main._chat_locked(api_main.ChatRequest(message=text, session_id="long-budget", message_id=f"long-{index}"), user)

    async def exercise():
        await send(0, f"查询订单 {order}")
        for i in range(1, 14):
            await send(i, "写一段小说" + "长对话原文" * 600)
        response = await send(14, "刚才那个订单的物流进度")
        assert response.order_cards[0]["order_id"] == order
    asyncio.run(exercise())
    assert len(turns.messages) == 30 and order in turns.messages[0]["content"]
    assert all(order not in m["content"] for m in turns.messages[-20:-1])
    assert any(any(m.name == "conversation_reference" and order in m.content for m in messages) for messages, _ in calls)
    assert all(estimate_input(messages, tools) <= ContextPolicy.from_env().input_tokens for messages, tools in calls)
    assert all("huge untrusted working text" not in str(messages) for messages, _ in calls)


@pytest.mark.parametrize("endpoint", ["/api/chat", "/api/chat/stream"])
@pytest.mark.parametrize("rewrite_passes", [True, False])
def test_real_graph_delivers_only_reviewed_text(delivery, monkeypatch, endpoint, rewrite_passes):
    """真实图 → 同步/SSE → 持久化：不能在检查后再拼回敏感引用。"""
    import json
    from test_final_response_compliance import PASS, ScriptedLLM, knowledge_graph

    turns, _, client = delivery
    unsafe = "请联系 13800138000。"
    safe = "请通过官方渠道办理退货。"
    llm = ScriptedLLM([safe, PASS] if rewrite_passes else [unsafe, unsafe])
    graph = knowledge_graph(monkeypatch, llm, [{"source": "退货政策", "content": unsafe}])
    monkeypatch.setattr(api_main, "graph", graph)
    response = client.post(endpoint, json={"message": "退款政策", "session_id": "final-review", "message_id": "review-1"})
    assert response.status_code == 200
    if endpoint.endswith("/stream"):
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert not any(event["event"] == "error" for event in events)
        body = next(event for event in events if event["event"] == "final")
        assert "13800138000" not in response.text
    else:
        body = response.json()
    assert body["compliance_passed"] is rewrite_passes
    assert "13800138000" not in body["response"]
    assert turns.messages[-1]["content"] == body["response"]
    if rewrite_passes:
        assert body["response"] == safe
    else:
        from agents.compliance_checker import COMPLIANCE_BLOCKED_REPLY
        assert body["response"] == COMPLIANCE_BLOCKED_REPLY


@pytest.mark.parametrize("endpoint", ["/api/chat", "/api/chat/stream"])
def test_failure_is_saved_and_retry_is_idempotent(delivery, endpoint):
    turns, graph, client = delivery
    calls = []

    async def invoke(*args, **kwargs):
        assert len(turns.messages) == 1, "user message must be durable before execution"
        calls.append(args[0])
        if len(calls) == 1:
            raise RuntimeError("agent unavailable")
        return result()

    async def stream(*args, **kwargs):
        response = await invoke(*args, **kwargs)
        yield {"synthesize": response}

    graph.ainvoke = invoke
    graph.astream = stream
    payload = {"message": "hello", "session_id": "s1", "message_id": "m1"}
    first = client.post(endpoint, json=payload)
    if endpoint == "/api/chat":
        assert first.status_code == 500
    else:
        assert '"event": "error"' in first.text
    history = client.get("/api/history/s1").json()["messages"]
    assert len(history) == 1
    assert history[0]["content"] == "hello"
    assert history[0]["message_id"] == "m1"
    assert history[0]["status"] == "failed"
    second = client.post(endpoint, json=payload)
    assert second.status_code == 200
    assert "stored answer" in second.text
    assert len(turns.messages) == 2
    assert [m.content for m in calls[1]["messages"] if getattr(m, "type", "") == "human"] == ["hello"]
    # Lost final response / browser retry: replay the saved response without executing tools.
    third = client.post(endpoint, json=payload)
    assert third.status_code == 200
    assert "stored answer" in third.text
    assert len(calls) == 2
    assert len(turns.messages) == 2


def test_message_id_cannot_change_content_or_owner(delivery):
    turns, graph, client = delivery
    graph.ainvoke = AsyncMock(return_value=result())
    payload = {"message": "hello", "session_id": "s1", "message_id": "m1"}
    assert client.post("/api/chat", json=payload).status_code == 200
    assert client.post("/api/chat", json={**payload, "message": "changed"}).status_code == 409
    assert client.post("/api/chat", json=payload, headers={"X-Test-User": "other"}).status_code == 403
    assert graph.ainvoke.await_count == 1


@pytest.mark.parametrize("endpoint", ["/api/chat", "/api/chat/stream"])
def test_unavailable_durable_store_prevents_agent_execution(delivery, monkeypatch, endpoint):
    turns, graph, client = delivery
    from storage.mysql_store import MySQLUnavailableError

    def unavailable(*args):
        raise MySQLUnavailableError("test database unavailable")

    graph.ainvoke = AsyncMock()
    graph.astream = AsyncMock()
    monkeypatch.setattr(turns, "accept_chat_turn", unavailable)
    response = client.post(endpoint, json={"message": "hello", "session_id": "s1", "message_id": "m1"})
    assert response.status_code == 503
    assert turns.messages == []
    graph.ainvoke.assert_not_called()
    graph.astream.assert_not_called()


@pytest.mark.parametrize("endpoint", ["/api/chat", "/api/chat/stream"])
@pytest.mark.parametrize("extra", [{}, {"message_id": None}])
def test_omitting_message_id_does_not_bypass_durable_acceptance(delivery, monkeypatch, endpoint, extra):
    turns, graph, client = delivery
    from storage.mysql_store import MySQLUnavailableError
    def unavailable(*args):
        raise MySQLUnavailableError("fixture database unavailable")
    monkeypatch.setattr(turns, "accept_chat_turn", unavailable)
    graph.ainvoke = AsyncMock(return_value=result())
    stream_calls = []
    async def stream(*args, **kwargs):
        stream_calls.append(args)
        yield {"synthesize": result()}
    graph.astream = stream
    response = client.post(endpoint, json={"message": "hello", "session_id": "s1", **extra})
    assert response.status_code == 503
    assert response.headers.get("X-Message-Id")
    assert not turns.messages
    graph.ainvoke.assert_not_called()
    assert not stream_calls


@pytest.mark.parametrize("endpoint", ["/api/chat", "/api/chat/stream"])
def test_generated_retry_ids_are_available_on_cross_origin_preparation_error(delivery, monkeypatch, endpoint):
    turns, graph, client = delivery
    from storage.mysql_store import MySQLUnavailableError
    def unavailable(*args):
        raise MySQLUnavailableError("fixture read unavailable")
    monkeypatch.setattr(turns, "get_chat_turn", unavailable)
    response = client.post(endpoint, json={"message": "hello"}, headers={"Origin": "http://localhost:8080"})
    assert response.status_code == 503
    assert response.headers["X-Message-Id"] and response.headers["X-Session-Id"]
    exposed = response.headers["access-control-expose-headers"].lower()
    assert "x-message-id" in exposed and "x-session-id" in exposed
    assert not turns.messages


@pytest.mark.parametrize("endpoint", ["/api/chat", "/api/chat/stream"])
def test_generated_message_id_is_returned_and_replays_the_saved_turn(delivery, endpoint):
    turns, graph, client = delivery
    graph.ainvoke = AsyncMock(return_value=result())
    calls = []
    async def stream(*args, **kwargs):
        calls.append(args)
        yield {"synthesize": result()}
    graph.astream = stream
    response = client.post(endpoint, json={"message": "hello", "session_id": "s1"})
    assert response.status_code == 200
    if endpoint.endswith("stream"):
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        message_id = events[0]["message_id"]
        assert events[-1]["message_id"] == message_id
    else:
        message_id = response.json()["message_id"]
    assert message_id and len(turns.messages) == 2
    replay = client.post(endpoint, json={"message": "hello", "session_id": "s1", "message_id": message_id})
    assert replay.status_code == 200 and message_id in replay.text
    assert len(turns.messages) == 2
    assert len(calls) == (1 if endpoint.endswith("stream") else 0)
    assert graph.ainvoke.await_count == (0 if endpoint.endswith("stream") else 1)


@pytest.mark.parametrize("endpoint", ["/api/chat", "/api/chat/stream"])
def test_generated_id_survives_agent_failure_and_can_retry(delivery, endpoint):
    turns, graph, client = delivery
    graph.ainvoke = AsyncMock(side_effect=RuntimeError("fixture agent unavailable"))
    async def stream(*args, **kwargs):
        raise RuntimeError("fixture agent unavailable")
        yield  # pragma: no cover - keeps the async generator protocol
    graph.astream = stream
    response = client.post(endpoint, json={"message": "hello", "session_id": "s1"})
    if endpoint.endswith("stream"):
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        message_id = events[0]["message_id"]
        assert events[-1]["event"] == "error"
    else:
        assert response.status_code == 500
        message_id = response.headers["X-Message-Id"]
    assert len(turns.messages) == 1
    assert turns.messages[0]["message_id"] == message_id
    graph.ainvoke = AsyncMock(return_value=result())
    async def success(*args, **kwargs):
        yield {"synthesize": result()}
    graph.astream = success
    assert client.post(endpoint, json={"message": "hello", "session_id": "s1", "message_id": message_id}).status_code == 200
    assert len(turns.messages) == 2


def test_replay_supplies_message_id_for_responses_saved_before_id_was_returned(delivery):
    turns, graph, client = delivery
    turns.accept_chat_turn("s1", "u1", "original-id", "hello")
    turns.finish_chat_turn("s1", "u1", "original-id", api_main.ChatResponse(
        response="old answer", session_id="s1", intent="fallback", current_agent="fallback",
        compliance_passed=True, compliance_reason="",
    ).model_dump(exclude={"message_id"}))
    response = client.post("/api/chat", json={"message": "hello", "session_id": "s1", "message_id": "original-id"})
    assert response.status_code == 200 and response.json()["message_id"] == "original-id"
    assert len(turns.messages) == 2


@pytest.mark.parametrize("endpoint", ["/api/chat", "/api/chat/stream"])
def test_saved_response_replays_while_refund_is_pending(delivery, monkeypatch, endpoint):
    turns, graph, client = delivery
    payload = {"message": "refund", "session_id": "s1", "message_id": "m1"}
    turns.accept_chat_turn("s1", "u1", "m1", "refund")
    turns.finish_chat_turn("s1", "u1", "m1", {
        **api_main.ChatResponse(response="已提交人工审核", session_id="s1", intent="ticket_handler",
                                current_agent="ticket_handler", compliance_passed=False,
                                compliance_reason="", awaiting_human=True).model_dump(),
    })
    monkeypatch.setattr(api_main, "has_pending_refund", lambda *a: True)
    response = client.post(endpoint, json=payload)
    assert response.status_code == 200
    assert "已提交人工审核" in response.text
    graph.aget_state.assert_not_awaited()


@pytest.mark.parametrize("endpoint", ["/api/chat", "/api/chat/stream"])
def test_retry_recovers_completed_checkpoint_without_running_graph(delivery, endpoint):
    turns, graph, client = delivery
    turns.accept_chat_turn("s1", "u1", "m1", "hello")
    graph.aget_state.return_value = SimpleNamespace(tasks=[], next=(), values={
        **result(), "client_message_id": "m1",
    })
    response = client.post(endpoint, json={"message": "hello", "session_id": "s1", "message_id": "m1"})
    assert response.status_code == 200
    assert "stored answer" in response.text
    assert len(turns.messages) == 2


def test_retry_resumes_pending_node_and_keeps_prior_tool_results(delivery):
    turns, graph, client = delivery
    turns.accept_chat_turn("s1", "u1", "m1", "orders")
    order = {"order_id": "o1", "product": "test", "status": "paid", "amount_cents": 100}
    graph.aget_state.return_value = SimpleNamespace(tasks=[], next=("synthesize",), values={
        **result(), "client_message_id": "m1",
        "sub_results": {"ticket_handler_tool_results": [{"tool": "order_query", "result": order}]},
    })

    async def stream(initial, **kwargs):
        assert initial is None, "resume a saved node rather than run the whole turn again"
        yield {"synthesize": {"final_response": "订单已找到"}}

    graph.astream = stream
    response = client.post("/api/chat/stream", json={"message": "orders", "session_id": "s1", "message_id": "m1"})
    assert response.status_code == 200
    saved = turns.get_chat_turn("s1", "u1", "m1")["response"]
    assert saved["response"] == "订单已找到"
    assert saved["order_cards"] == [order]


@pytest.mark.parametrize("endpoint", ["/api/chat", "/api/chat/stream"])
def test_retry_recovers_interrupt_confirmation_before_pending_guards(delivery, monkeypatch, endpoint):
    turns, graph, client = delivery
    turns.accept_chat_turn("s1", "u1", "m1", "refund")
    graph.aget_state.return_value = SimpleNamespace(
        tasks=[SimpleNamespace(interrupts=("review",))], next=("human_review",),
        values={**result(), "client_message_id": "m1"},
    )
    monkeypatch.setattr(api_main, "has_pending_refund", lambda *a: True)
    response = client.post(endpoint, json={"message": "refund", "session_id": "s1", "message_id": "m1"})
    assert response.status_code == 200
    saved = turns.get_chat_turn("s1", "u1", "m1")["response"]
    assert saved["awaiting_human"] is True
    assert "人工审核" in saved["response"]


def test_disconnect_after_accepting_message_keeps_user_and_releases_lock(delivery, monkeypatch):
    turns, graph, _ = delivery
    released = []
    monkeypatch.setattr(api_main, "release_session_turn", lambda *args: released.append(args))

    async def disconnect():
        response = await api_main.chat_stream(
            api_main.ChatRequest(message="hello", session_id="s1", message_id="m1"),
            {"id": "u1", "username": "test"},
        )
        assert '"event": "session"' in await anext(response.body_iterator)
        await response.body_iterator.aclose()

    asyncio.run(disconnect())
    assert len(released) == 1
    assert len(turns.messages) == 1
    assert turns.get_chat_turn("s1", "u1", "m1")["status"] == "failed"


@pytest.mark.parametrize("outcome", ["final", "error", "cached", "checkpoint"])
def test_stream_releases_lock_before_terminal_event(delivery, monkeypatch, outcome):
    turns, graph, _ = delivery
    released = []
    monkeypatch.setattr(api_main, "release_session_turn", lambda *a: released.append(a))
    async def stream(*args, **kwargs):
        if outcome == "error":
            raise RuntimeError("provider unavailable")
        yield {"synthesize": result()}
    graph.astream = stream
    if outcome in {"cached", "checkpoint"}:
        turns.accept_chat_turn("s1", "u1", "m1", "hello")
        if outcome == "cached":
            turns.finish_chat_turn("s1", "u1", "m1", api_main.ChatResponse(
                response="stored answer", session_id="s1", intent="fallback",
                current_agent="fallback", compliance_passed=True, compliance_reason="",
            ).model_dump())
        else:
            graph.aget_state.return_value = SimpleNamespace(tasks=[], next=(), values={
                **result(), "client_message_id": "m1",
            })
    async def exercise():
        response = await api_main.chat_stream(
            api_main.ChatRequest(message="hello", session_id="s1", message_id="m1"),
            {"id": "u1", "username": "test"},
        )
        try:
            async for event in response.body_iterator:
                if json.loads(event[6:])["event"] in {"final", "error"}:
                    assert len(released) == 1, "browser can send its next message immediately"
                    break
        finally:
            await response.body_iterator.aclose()
        assert len(released) == 1
    asyncio.run(exercise())


def test_cancelled_scope_disconnect_still_persists_failure_and_releases_lock(delivery, monkeypatch):
    import anyio
    turns, _, _ = delivery
    released = []
    monkeypatch.setattr(api_main, "release_session_turn", lambda *a: released.append(a))
    async def exercise():
        response = await api_main.chat_stream(
            api_main.ChatRequest(message="hello", session_id="s1", message_id="m1"),
            {"id": "u1", "username": "test"},
        )
        await anext(response.body_iterator)
        with anyio.CancelScope() as scope:
            scope.cancel()
            await response.body_iterator.aclose()
        assert len(released) == 1
        assert turns.get_chat_turn("s1", "u1", "m1")["status"] == "failed"
    asyncio.run(exercise())


@pytest.mark.parametrize("streaming", [False, True])
def test_retry_after_graph_restart_resumes_without_repeating_business_node(delivery, monkeypatch, tmp_path, streaming):
    from fastapi import HTTPException
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
    from langgraph.graph import END, START, StateGraph
    from agents.supervisor import AgentState

    turns, _, _ = delivery
    calls = {"business": 0, "answer": 0}
    order = {"order_id": "o1", "product": "test", "status": "paid", "amount_cents": 100}

    async def business(state):
        calls["business"] += 1
        return {"intent": "ticket_handler", "current_agent": "ticket_handler",
                "sub_results": {"ticket_handler_tool_results": [{"tool": "order_query", "result": order}]}}

    async def answer(state):
        calls["answer"] += 1
        if calls["answer"] == 1:
            raise RuntimeError("answer service unavailable after business node completed")
        return {"final_response": "订单已找到", "compliance_passed": True, "compliance_reason": ""}

    def build(saver):
        builder = StateGraph(AgentState)
        builder.add_node("business", business)
        builder.add_node("answer", answer)
        builder.add_edge(START, "business")
        builder.add_edge("business", "answer")
        builder.add_edge("answer", END)
        return builder.compile(checkpointer=saver)

    async def invoke():
        request = api_main.ChatRequest(message="orders", session_id="s1", message_id="m1")
        user = {"id": "u1", "username": "test"}
        if streaming:
            response = await api_main.chat_stream(request, user)
            return "".join([event async for event in response.body_iterator])
        return await api_main._chat_locked(request, user)

    async def exercise():
        database = str(tmp_path / "restart.sqlite3")
        async with AsyncSqliteSaver.from_conn_string(database) as saver:
            monkeypatch.setattr(api_main, "graph", build(saver))
            if streaming:
                assert '"event": "error"' in await invoke()
            else:
                with pytest.raises(HTTPException) as error:
                    await invoke()
                assert error.value.status_code == 500
        assert len(turns.messages) == 1
        # Reopen the durable checkpoint and rebuild the graph like a backend restart.
        async with AsyncSqliteSaver.from_conn_string(database) as saver:
            monkeypatch.setattr(api_main, "graph", build(saver))
            response = await invoke()
            if streaming:
                assert '"event": "final"' in response
            else:
                assert response.order_cards == [order]
        assert calls == {"business": 1, "answer": 2}
        assert len(turns.messages) == 2
        assert turns.get_chat_turn("s1", "u1", "m1")["response"]["order_cards"] == [order]

    asyncio.run(exercise())
