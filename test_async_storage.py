"""A slow synchronous store must let unrelated async work run before it returns."""
import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from agents.supervisor import SupervisorNode
from memory.short_term import ShortTermMemory


@pytest.fixture(autouse=True)
def isolated_auth_database(tmp_path, monkeypatch):
    import auth.database as auth
    monkeypatch.setattr(auth, "DATABASE_PATH", tmp_path / "auth.db")
    auth.init_database()


class BlockedStore:
    def __init__(self, result=None):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.result = result

    def __call__(self, *args, **kwargs):
        self.entered.set()
        try:
            # Safety net for the old implementation, which blocks the event loop.
            self.release.wait(2)
            return self.result
        finally:
            self.finished.set()


async def assert_loop_progresses(operation, block):
    task = asyncio.create_task(operation)
    try:
        assert await asyncio.to_thread(block.entered.wait, 1)
        assert not block.finished.is_set(), "event loop only resumed after synchronous storage finished"
    finally:
        block.release.set()
        await task


@pytest.mark.parametrize("action", ["add", "read", "clear"])
def test_short_term_mysql_does_not_block_other_coroutines(monkeypatch, action):
    import memory.short_term as module
    block = BlockedStore([{"role": "user", "content": "saved"}])
    mysql = SimpleNamespace(add_message=block, get_messages=block, clear_messages=block)
    monkeypatch.setattr(module, "mysql_store", mysql)
    memory = ShortTermMemory(redis_url="")
    monkeypatch.setattr(memory, "_get_redis", AsyncMock(return_value=None))
    operations = {"add": lambda: memory.add_message("s", "user", "hello", "u"),
                  "read": lambda: memory.get_history("s"),
                  "clear": lambda: memory.clear_history("s")}
    asyncio.run(assert_loop_progresses(operations[action](), block))


@pytest.mark.parametrize("action", ["read", "write"])
def test_supervisor_memory_does_not_block_other_coroutines(action):
    block = BlockedStore({} if action == "read" else None)
    memory = SimpleNamespace(get_context=block if action == "read" else lambda sid: {},
                             update=block if action == "write" else lambda *a, **k: None)
    model = SimpleNamespace(ainvoke=AsyncMock(return_value=AIMessage(content="fallback")))
    operation = SupervisorNode(model, memory).route_decision(
        {"session_id": "s", "user_id": "u", "messages": [HumanMessage(content="unclassified request")]}
    )
    asyncio.run(assert_loop_progresses(operation, block))


def test_final_response_memory_does_not_block_other_coroutines(monkeypatch):
    import api.main as api
    block = BlockedStore()
    monkeypatch.setattr(api, "working_memory", SimpleNamespace(update=block))
    monkeypatch.setattr(api, "short_term_memory", SimpleNamespace(add_message=AsyncMock()))
    result = {"final_response": "hello", "intent": "fallback", "current_agent": "fallback",
              "compliance_passed": True, "compliance_reason": ""}
    asyncio.run(assert_loop_progresses(api._finalize_chat("s", "u", "hi", result), block))


@pytest.mark.parametrize("stage", ["memory", "confirmation"])
@pytest.mark.parametrize("cancel_mode", ["native", "repeated", "anyio"])
def test_cancelled_chat_keeps_session_lock_until_write_finishes(monkeypatch, cancel_mode, stage):
    import anyio
    import api.main as api
    block = BlockedStore()
    released = []
    monkeypatch.setattr(api, "working_memory", SimpleNamespace(update=block if stage == "memory" else lambda *a, **k: None))
    monkeypatch.setattr(api, "short_term_memory", SimpleNamespace(add_message=AsyncMock(), refresh_history_cache=AsyncMock()))
    monkeypatch.setattr(api, "mysql_store", SimpleNamespace(finish_chat_turn=block))
    monkeypatch.setattr(api, "claim_session_turn", lambda *a: True)
    monkeypatch.setattr(api, "release_session_turn", lambda *a: released.append(block.finished.is_set()))
    async def execute(request, user):
        result = {"final_response": "hello", "intent": "fallback", "current_agent": "fallback",
                  "compliance_passed": True, "compliance_reason": ""}
        return await api._finalize_chat("s", "u", "hi", result, "m" if stage == "confirmation" else None)
    monkeypatch.setattr(api, "_chat_locked", execute)
    async def exercise():
        scope_holder = []
        async def call():
            if cancel_mode == "anyio":
                with anyio.CancelScope() as scope:
                    scope_holder.append(scope)
                    await api.chat(api.ChatRequest(message="hi", session_id="s"), {"id": "u"})
                assert scope.cancelled_caught
            else:
                await api.chat(api.ChatRequest(message="hi", session_id="s"), {"id": "u"})
        task = asyncio.create_task(call())
        try:
            assert await asyncio.to_thread(block.entered.wait, 1)
            assert not block.finished.is_set()
            if cancel_mode == "anyio":
                scope_holder[0].cancel()
            else:
                task.cancel()
            await asyncio.sleep(0)
            if cancel_mode == "repeated":
                task.cancel()
                await asyncio.sleep(0)
            assert not released, "session lock released while a worker was still writing"
        finally:
            block.release.set()
            if cancel_mode == "anyio":
                await task
            else:
                with pytest.raises(asyncio.CancelledError):
                    await task
        assert released == [True]
    asyncio.run(exercise())


@pytest.mark.parametrize("stream", [False, True])
def test_cancel_during_session_lock_acquisition_releases_late_acquisition(monkeypatch, stream):
    import api.main as api
    block = BlockedStore(True)
    owned = set()
    def claim(session, token):
        result = block()
        owned.add(token)
        return result
    monkeypatch.setattr(api, "claim_session_turn", claim)
    monkeypatch.setattr(api, "release_session_turn", lambda session, token: owned.discard(token))
    monkeypatch.setattr(api, "_chat_locked", AsyncMock())
    monkeypatch.setattr(api, "_prepare_chat", AsyncMock())
    async def exercise():
        function = api.chat_stream if stream else api.chat
        task = asyncio.create_task(function(api.ChatRequest(message="hi", session_id="s"), {"id": "u"}))
        try:
            assert await asyncio.to_thread(block.entered.wait, 1)
            assert not block.finished.is_set()
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done(), "cancel returned while acquisition could still create an orphan lock"
        finally:
            block.release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
    asyncio.run(exercise())
    assert not owned


@pytest.mark.parametrize("stream", [False, True])
def test_contended_session_does_not_release_another_token(monkeypatch, tmp_path, stream):
    import sqlite3
    from contextlib import closing
    from fastapi import HTTPException
    import api.main as api
    from storage.after_sales import claim_session_turn
    path = tmp_path / "after_sales.sqlite3"
    monkeypatch.setenv("AFTER_SALES_DB_PATH", str(path))
    assert claim_session_turn("s", "other-request")
    failed = AsyncMock()
    monkeypatch.setattr(api, "_mark_chat_failed", failed)
    async def exercise():
        with pytest.raises(HTTPException) as error:
            function = api.chat_stream if stream else api.chat
            await function(api.ChatRequest(message="hi", session_id="s"), {"id": "u"})
        assert error.value.status_code == 409
    asyncio.run(exercise())
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT token FROM session_turn_locks WHERE session_id='s'").fetchone() == ("other-request",)
    failed.assert_not_awaited()


def test_worker_retains_request_context_and_propagates_storage_failure():
    from storage.async_io import call_storage
    from tracing.admin_audit import current_trace, trace_scope
    def store():
        assert current_trace() == {"trace_id": "trace", "actor_id": "u", "session_id": "s"}
        raise RuntimeError("storage failed")
    async def exercise():
        with trace_scope("trace", "u", "s"):
            with pytest.raises(RuntimeError, match="storage failed"):
                await call_storage(store)
        assert current_trace() is None
    asyncio.run(exercise())
