"""Service resources must close on partial startup and exceptional shutdown."""
import asyncio
from types import SimpleNamespace

import pytest
import api.main as api


@pytest.mark.parametrize("failure", ["mysql", "init_auth", "model", "graph", "connect", "knowledge", "body", "close", "none"])
def test_lifespan_releases_acquired_resources_even_when_a_later_step_fails(monkeypatch, failure):
    events = []
    def record(name):
        events.append(name)
        if failure == name:
            raise RuntimeError(name + " failed")
    async def checkpoint():
        record("checkpoint")
        return object()
    async def close_checkpoint():
        record("checkpoint_close")
    async def connect():
        record("connect")
    async def close():
        record("close")
    async def load(*args):
        record("knowledge")
        return 0
    def graph(*args, **kwargs):
        record("graph")
        return object()
    monkeypatch.setattr(api, "assert_jwt_configured", lambda: None)
    monkeypatch.setattr(api, "mysql_store", SimpleNamespace(
        self_check=lambda: record("mysql"), close=lambda: record("mysql_close"),
    ))
    monkeypatch.setattr(api, "init_database", lambda: record("init_auth"))
    monkeypatch.setattr(api, "init_tracer", lambda **kwargs: None)
    monkeypatch.setattr(api, "_create_chat_model", lambda policy: record("model"))
    monkeypatch.setattr(api, "create_sqlite_checkpointer", checkpoint)
    monkeypatch.setattr(api, "close_checkpoint", close_checkpoint)
    monkeypatch.setattr(api, "create_supervisor_graph", graph)
    monkeypatch.setattr(api, "mcp_client", SimpleNamespace(connect=connect, close=close))
    monkeypatch.setattr(api, "long_term_memory", SimpleNamespace(
        load_knowledge_base=load, index_build_failed=False, documents=[],
    ))
    async def exercise():
        async with api.lifespan(api.app):
            assert api.graph is not None
            record("body")
    if failure == "none":
        asyncio.run(exercise())
    else:
        with pytest.raises(RuntimeError, match=failure + " failed"):
            asyncio.run(exercise())
    assert events.count("mysql_close") == 1
    assert events[-1] == "mysql_close"
    assert events.count("checkpoint_close") == (0 if failure in {"mysql", "init_auth", "model"} else 1)
    assert events.count("close") == (0 if failure in {"mysql", "init_auth", "model", "graph"} else 1)
    if "close" in events:
        assert events.index("close") < events.index("checkpoint_close")
    assert api.graph is None


@pytest.mark.parametrize("fail_body", [False, True])
def test_actual_mcp_and_checkpoint_close_and_reopen_across_lifespans(monkeypatch, tmp_path, fail_body):
    from pathlib import Path
    from langgraph.graph import START, END, StateGraph
    import agents.supervisor as supervisor
    from mcp_client.client import MCPClient
    client = MCPClient(str(Path(__file__).parent / "mcp_tools" / "order_server.py"))
    monkeypatch.setattr(supervisor, "CHECKPOINT_PATH", tmp_path / "checkpoints.sqlite3")
    monkeypatch.setattr(supervisor, "_CHECKPOINT_CONN", None)
    monkeypatch.setattr(api, "mcp_client", client)
    monkeypatch.setattr(api, "assert_jwt_configured", lambda: None)
    monkeypatch.setattr(api, "mysql_store", SimpleNamespace(self_check=lambda: None, close=lambda: None))
    monkeypatch.setattr(api, "init_database", lambda: None)
    monkeypatch.setattr(api, "init_tracer", lambda **kwargs: None)
    monkeypatch.setattr(api, "_create_chat_model", lambda policy: object())
    async def load(*args):
        return 0
    monkeypatch.setattr(api, "long_term_memory", SimpleNamespace(
        load_knowledge_base=load, index_build_failed=False, documents=[],
    ))
    def build(*args, checkpointer, **kwargs):
        builder = StateGraph(dict)
        builder.add_node("increment", lambda state: {"value": state["value"] + 1})
        builder.add_edge(START, "increment")
        builder.add_edge("increment", END)
        return builder.compile(checkpointer=checkpointer)
    monkeypatch.setattr(api, "create_supervisor_graph", build)
    async def exercise():
        config = {"configurable": {"thread_id": "lifecycle-roundtrip"}}
        for index in range(3):
            try:
                async with api.lifespan(api.app):
                    tools = await client.list_tools()
                    assert any(tool.name == "order_query" for tool in tools.tools)
                    if index:
                        assert (await api.graph.aget_state(config)).values == {"value": index}
                    assert await api.graph.ainvoke({"value": index}, config) == {"value": index + 1}
                    if fail_body:
                        raise RuntimeError("body interrupted")
            except RuntimeError as exc:
                assert fail_body and str(exc) == "body interrupted"
            assert client.session is None
            assert supervisor._CHECKPOINT_CONN is None
            assert api.graph is None
        # Read the final checkpoint after a separate SQLite connection is opened.
        saver = await supervisor.create_sqlite_checkpointer()
        try:
            assert (await saver.aget_tuple(config)).checkpoint["channel_values"]["__root__"] == {"value": 3}
        finally:
            await supervisor.close_checkpoint()
    asyncio.run(exercise())
