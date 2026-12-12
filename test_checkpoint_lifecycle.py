"""Checkpoint acquisition and shutdown must finish their owned SQLite work."""
import asyncio
import threading

import aiosqlite
import anyio
import pytest
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

import agents.supervisor as supervisor


@pytest.fixture
def connections(tmp_path, monkeypatch):
    handles = []
    connect = aiosqlite.connect
    def record(*args, **kwargs):
        connection = connect(*args, **kwargs)
        handles.append(connection)
        return connection
    monkeypatch.setattr(aiosqlite, "connect", record)
    monkeypatch.setattr(supervisor, "CHECKPOINT_PATH", tmp_path / "checkpoint.sqlite3")
    monkeypatch.setattr(supervisor, "_CHECKPOINT_CONN", None)
    return handles


@pytest.mark.parametrize("stage", ["open", "setup", "close"])
@pytest.mark.parametrize("mode", ["native", "repeated", "anyio"])
def test_cancelled_checkpoint_drains_owned_operation_and_closes_connection(connections, monkeypatch, stage, mode):
    import sqlite3
    entered = threading.Event()
    release = threading.Event()
    real_connect = sqlite3.connect
    if stage == "open":
        def delayed_connect(*args, **kwargs):
            entered.set()
            assert release.wait(3)
            return real_connect(*args, **kwargs)
        monkeypatch.setattr(sqlite3, "connect", delayed_connect)

    async def exercise():
        unpause = asyncio.Event()
        scopes = []
        original_get = AsyncSqliteSaver.aget_tuple
        if stage == "setup":
            async def delayed_get(self, *args, **kwargs):
                entered.set()
                await unpause.wait()
                return await original_get(self, *args, **kwargs)
            monkeypatch.setattr(AsyncSqliteSaver, "aget_tuple", delayed_get)
        if stage == "close":
            await supervisor.create_sqlite_checkpointer()
            original_close = connections[0].close
            async def delayed_close():
                entered.set()
                await unpause.wait()
                await original_close()
            monkeypatch.setattr(connections[0], "close", delayed_close)

        async def invoke():
            operation = supervisor.close_checkpoint if stage == "close" else supervisor.create_sqlite_checkpointer
            if mode == "anyio":
                with anyio.CancelScope() as scope:
                    scopes.append(scope)
                    await operation()
                assert scope.cancelled_caught
            else:
                await operation()

        task = asyncio.create_task(invoke())
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            if mode == "anyio":
                scopes[0].cancel()
            else:
                task.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
            if mode == "repeated":
                task.cancel()
                for _ in range(5):
                    await asyncio.sleep(0)
            assert not task.done(), "checkpoint operation was abandoned during cancellation"
            release.set()
            unpause.set()
            if mode == "anyio":
                await task
            else:
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert supervisor._CHECKPOINT_CONN is None
            for connection in connections:
                # Pinned aiosqlite worker: checking the worker is test instrumentation.
                await asyncio.to_thread(connection._thread.join, 1)
                assert not connection._thread.is_alive()
        finally:
            release.set()
            unpause.set()
            await asyncio.gather(task, return_exceptions=True)
            for connection in connections:
                await connection.close()
            supervisor._CHECKPOINT_CONN = None

    asyncio.run(exercise())


def test_failed_open_drains_the_library_stop_acknowledgement(connections, monkeypatch, tmp_path):
    """aiosqlite 0.22.1 schedules a stop future when SQLite open fails."""
    from aiosqlite.core import _STOP_RUNNING_SENTINEL
    monkeypatch.setattr(supervisor, "CHECKPOINT_PATH", tmp_path)
    stopped = []
    real_stop = aiosqlite.Connection.stop
    def record_stop(self):
        future = real_stop(self)
        if future is not None:
            stopped.append(future)
        return future
    monkeypatch.setattr(aiosqlite.Connection, "stop", record_stop)

    async def exercise():
        loop = asyncio.get_running_loop()
        call_threadsafe = loop.call_soon_threadsafe
        def delayed_ack(callback, *args, context=None):
            if args and args[-1] is _STOP_RUNNING_SENTINEL:
                return call_threadsafe(lambda: loop.call_later(.03, callback, *args), context=context)
            return call_threadsafe(callback, *args, context=context)
        monkeypatch.setattr(loop, "call_soon_threadsafe", delayed_ack)
        try:
            with pytest.raises(RuntimeError, match="Persistent checkpoint"):
                await supervisor.create_sqlite_checkpointer()
            assert stopped
            assert all(future.done() for future in stopped), "SQLite stop callback can outlive its event loop"
            assert supervisor._CHECKPOINT_CONN is None
        finally:
            if stopped:
                await asyncio.gather(*stopped, return_exceptions=True)
    asyncio.run(exercise())
