"""Exercise API history reconstruction against real persistent graph checkpoints."""

import asyncio
from types import SimpleNamespace

import pytest
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

import api.main as api_main
from agents.supervisor import create_supervisor_graph


@pytest.fixture(autouse=True)
def isolated_turn_store(monkeypatch):
    from unittest.mock import AsyncMock
    from test_chat_delivery import Turns
    monkeypatch.setattr(api_main, "mysql_store", Turns())
    monkeypatch.setattr(api_main.short_term_memory, "refresh_history_cache", AsyncMock())


@pytest.mark.parametrize("restart_between_turns", [False, True])
def test_chat_history_replaces_checkpoint_messages(tmp_path, monkeypatch, restart_between_turns):
    history = []

    async def session_history(*args, **kwargs):
        return list(history[-20:])

    class NoModel:
        async def ainvoke(self, *args, **kwargs):
            raise AssertionError("greetings must not call a model")

    monkeypatch.setattr(api_main, "_session_history", session_history)
    monkeypatch.setattr(api_main, "session_exists", lambda *_: True)
    monkeypatch.setattr(api_main, "user_owns_session", lambda *_: True)
    monkeypatch.setattr(api_main, "save_session_owner", lambda *_: None)
    monkeypatch.setattr(api_main, "has_pending_handoff", lambda *_: False)
    monkeypatch.setattr(api_main, "has_pending_refund", lambda *_: False)
    memory = SimpleNamespace(get_context=lambda *_: {}, update=lambda *a, **kw: None)
    user = {"id": "history-user", "username": "history-test"}
    session_id = "isolated-history"
    database = str(tmp_path / "checkpoints.sqlite3")

    async def turn(graph):
        monkeypatch.setattr(api_main, "graph", graph)
        previous = list(history[-20:])
        _, initial, config = await api_main._prepare_chat(
            api_main.ChatRequest(message="你好", session_id=session_id), user
        )
        result = await graph.ainvoke(initial, config=config)
        state = await graph.aget_state(config)
        assert [message.content for message in state.values["messages"]] == [
            *[message["content"] for message in previous], "你好"
        ]
        history.extend([
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": result["final_response"]},
        ])

    def build(checkpointer):
        return create_supervisor_graph(NoModel(), None, memory, None, checkpointer)

    async def exercise():
        if restart_between_turns:
            for _ in range(12):
                async with AsyncSqliteSaver.from_conn_string(database) as saver:
                    await turn(build(saver))
        else:
            async with AsyncSqliteSaver.from_conn_string(database) as saver:
                graph = build(saver)
                for _ in range(12):
                    await turn(graph)

    asyncio.run(exercise())


def test_model_window_stays_bounded_when_many_human_notices_exist(monkeypatch):
    from unittest.mock import AsyncMock
    from langchain_core.messages import HumanMessage, AIMessage

    messages = [{"role": "user", "content": f"hot-{i}", "timestamp": "2026-12-01T00:00:00+00:00"} for i in range(20)]
    notices = [{"role": "assistant", "content": f"notice-{i}", "timestamp": "2026-12-02T00:00:00+00:00"} for i in range(25)]
    monkeypatch.setattr(api_main, "short_term_memory", SimpleNamespace(
        max_turns=20, get_history=AsyncMock(return_value=messages), refresh_history_cache=AsyncMock(),
    ))
    monkeypatch.setattr(api_main, "list_handoff_messages", lambda *a: notices)
    monkeypatch.setattr(api_main, "session_exists", lambda *a: True)
    monkeypatch.setattr(api_main, "user_owns_session", lambda *a: True)
    monkeypatch.setattr(api_main, "save_session_owner", lambda *a: None)
    monkeypatch.setattr(api_main, "has_pending_handoff", lambda *a: False)
    monkeypatch.setattr(api_main, "has_pending_refund", lambda *a: False)
    monkeypatch.setattr(api_main, "graph", SimpleNamespace(aget_state=AsyncMock(return_value=SimpleNamespace(tasks=[], values={}, next=()))))
    _, state, _ = asyncio.run(api_main._prepare_chat(
        api_main.ChatRequest(message="你好", session_id="window-test"), {"id": "owner"}
    ))
    context = [m.content for m in state["messages"] if isinstance(m, (HumanMessage, AIMessage))]
    assert context == [*[f"notice-{i}" for i in range(5, 25)], "你好"]
