"""Authentication and audit storage must not monopolize the event loop."""
import asyncio
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from langchain_core.messages import AIMessage

import api.main as api
from test_async_storage import BlockedStore, assert_loop_progresses


def test_concurrent_fallback_login_attempts_cannot_exceed_limit(monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    class DelayedAppend(deque):
        def append(self, item):
            if not entered.is_set():
                entered.set()
                assert release.wait(2)
            super().append(item)

    monkeypatch.setattr(api, "_get_rate_limit_redis", lambda: None)
    monkeypatch.setattr(api, "LOGIN_MAX_ATTEMPTS", 1)
    attempts = defaultdict(DelayedAppend)
    monkeypatch.setattr(api, "_login_attempts", attempts)

    def attempt():
        try:
            api._check_login_rate_limit("fixture-ip", "fixture-user")
            return 200
        except api.HTTPException as error:
            return error.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(attempt)
        assert entered.wait(1)
        second = pool.submit(attempt)
        try:
            second.result(timeout=0.1)
        except TimeoutError:
            pass
        finally:
            release.set()
        assert sorted([first.result(), second.result()]) == [200, 429]
    assert len(attempts["fixture-ip:fixture-user"]) == 1


def test_concurrent_rate_limit_initialization_publishes_one_client(monkeypatch):
    import redis
    entered = threading.Event()
    release = threading.Event()
    clients = []

    class Client:
        def ping(self):
            entered.set()
            assert release.wait(2)

    def create(*args, **kwargs):
        client = Client()
        clients.append(client)
        return client

    monkeypatch.setenv("REDIS_URL", "redis://fixture:6379/0")
    monkeypatch.setattr(api, "_rate_limit_redis", None)
    monkeypatch.setattr(api, "_rate_limit_redis_failed", False)
    monkeypatch.setattr(redis.Redis, "from_url", create)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(api._get_rate_limit_redis)
        assert entered.wait(1)
        second = pool.submit(api._get_rate_limit_redis)
        try:
            second.result(timeout=0.1)
        except TimeoutError:
            pass
        finally:
            release.set()
        assert first.result() is second.result()
    assert len(clients) == 1


@pytest.fixture(autouse=True)
def isolated_storage(tmp_path, monkeypatch):
    import auth.database as auth
    monkeypatch.setattr(auth, "DATABASE_PATH", tmp_path / "auth.db")
    monkeypatch.setenv("AFTER_SALES_DB_PATH", str(tmp_path / "after-sales.sqlite3"))
    monkeypatch.setenv("JWT_SECRET_KEY", "async-auth-fixture-secret-at-least-32-bytes")
    auth.init_database()


@pytest.mark.parametrize("action", ["login", "rate-limit", "register", "logout"])
def test_health_responds_while_auth_store_is_waiting(monkeypatch, action):
    block = BlockedStore()
    monkeypatch.setattr(api, "_check_login_rate_limit", lambda *a: None)
    monkeypatch.setattr(api, "get_user_by_username", lambda *a: None)
    if action == "rate-limit":
        monkeypatch.setattr(api, "_check_login_rate_limit", block)
    elif action == "logout":
        monkeypatch.setattr(api, "revoke_token", block)
    else:
        monkeypatch.setattr(api, "get_user_by_username", block)
    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
            path = "login" if action == "rate-limit" else action
            headers = {}
            if action == "logout":
                headers["Authorization"] = "Bearer " + api.create_access_token("u", "fixture")
            task = asyncio.create_task(client.post("/api/auth/" + path, headers=headers,
                json={"username": "async_fixture", "password": "fixture-password"}))
            try:
                assert await asyncio.to_thread(block.entered.wait, 1)
                health = await client.get("/health")
                assert health.status_code == 200
                assert not block.finished.is_set(), "auth storage held up unrelated HTTP work"
            finally:
                block.release.set()
                result = await task
            assert result.status_code == {"login": 401, "rate-limit": 401, "register": 201, "logout": 200}[action]
    asyncio.run(exercise())


@pytest.mark.parametrize("kind", ["node", "model", "tool"])
def test_audit_does_not_block_unrelated_coroutines(monkeypatch, kind):
    from tracing import admin_audit
    from tracing import llm as llm_module
    from tracing.admin_audit import trace_scope
    from tracing.otel_config import trace_agent_call
    block = BlockedStore()
    monkeypatch.setattr(admin_audit, "record_event", block)
    monkeypatch.setattr(llm_module, "record_event", block)
    if kind == "node":
        @trace_agent_call("async-audit-fixture")
        async def invoke():
            return {}
    elif kind == "model":
        model = llm_module.TracedChatModel(SimpleNamespace(ainvoke=AsyncMock(return_value=AIMessage(content="ok"))), "fixture")
        invoke = model.ainvoke
    else:
        from agents.ticket_handler import TicketHandlerAgent
        agent = TicketHandlerAgent(None, None)
        monkeypatch.setattr(agent, "_call_with_retry", AsyncMock(return_value=({"ticket_id": "TK-FIXTURE", "status": "pending"}, 0)))
        async def invoke():
            return await agent._create_handoff_ticket({"user_id": "u", "session_id": "s"}, "转人工")
    async def operation():
        with trace_scope("async-audit-trace", "u", "s"):
            await invoke()
    asyncio.run(assert_loop_progresses(operation(), block))


def test_cancelled_local_handoff_waits_for_tool_write(monkeypatch):
    from agents.ticket_handler import TicketHandlerAgent
    block = BlockedStore({"ticket_id": "TK-FIXTURE", "status": "pending"})
    agent = TicketHandlerAgent(None, None)
    monkeypatch.setattr(agent, "_local_tool", block)
    async def exercise():
        task = asyncio.create_task(agent._create_handoff_ticket({"user_id": "u", "session_id": "s"}, "转人工"))
        try:
            assert await asyncio.to_thread(block.entered.wait, 1)
            assert not block.finished.is_set()
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done(), "local tool could finish writing after its caller exited"
        finally:
            block.release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
    asyncio.run(exercise())


@pytest.mark.parametrize("stage", ["session-list", "history-owner", "exists", "owner", "save-owner"])
def test_session_storage_keeps_loop_available(monkeypatch, stage):
    block = BlockedStore([] if stage == "session-list" else None if stage == "save-owner" else True)
    monkeypatch.setattr(api, "mysql_store", SimpleNamespace(
        get_chat_turn=lambda *a: None,
        accept_chat_turn=lambda *a: {"status": "pending"},
    ))
    monkeypatch.setattr(api, "short_term_memory", SimpleNamespace(refresh_history_cache=AsyncMock()))
    monkeypatch.setattr(api, "session_exists", block if stage == "exists" else lambda *a: True)
    monkeypatch.setattr(api, "user_owns_session", block if stage in {"owner", "history-owner"} else lambda *a: True)
    monkeypatch.setattr(api, "save_session_owner", block if stage == "save-owner" else lambda *a: None)
    monkeypatch.setattr(api, "list_user_sessions", block if stage == "session-list" else lambda *a: [])
    monkeypatch.setattr(api, "_session_history", AsyncMock(return_value=[]))
    monkeypatch.setattr(api, "graph", SimpleNamespace(aget_state=AsyncMock(return_value=SimpleNamespace(tasks=[], values={}))))
    if stage == "session-list":
        operation = api.get_sessions({"id": "u"})
    elif stage == "history-owner":
        operation = api.get_history("s", {"id": "u"})
    else:
        operation = api._prepare_chat(api.ChatRequest(message="你好", session_id="s"), {"id": "u"})
    asyncio.run(assert_loop_progresses(operation, block))


def test_mcp_ticket_storage_keeps_loop_available(monkeypatch):
    import mcp_tools.order_server as server
    block = BlockedStore({"ticket_id": "TK-FIXTURE"})
    monkeypatch.setattr(server, "create_or_get_ticket", block)
    asyncio.run(assert_loop_progresses(server.ticket_create("fixture", "fixture"), block))
