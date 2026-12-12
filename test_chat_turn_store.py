"""Durable chat turns against the same real MySQL service used by CI."""

import asyncio
from contextlib import contextmanager
from uuid import uuid4

import pymysql
import pytest

from storage.mysql_store import MySQLStore, MySQLUnavailableError


@pytest.fixture
def durable_store():
    store = MySQLStore()
    try:
        store.self_check()
    except MySQLUnavailableError:
        pytest.skip("MySQL unreachable; CI runs this against its MySQL service")
    session = f"test-delivery-{uuid4().hex}"
    try:
        yield store, session
    finally:
        store.clear_messages(session)
        if store._conn is not None:
            store._conn.close()


def test_accept_complete_and_replay_do_not_duplicate_messages(durable_store):
    store, session = durable_store
    assert store.accept_chat_turn(session, "u1", "m1", "原始问题")["status"] == "pending"
    assert store.get_messages(session, 10)[0]["content"] == "原始问题"
    store.fail_chat_turn(session, "u1", "m1")
    assert store.get_messages(session, 10)[0]["status"] == "failed"
    store.accept_chat_turn(session, "u1", "m1", "原始问题")
    assert len(store.get_messages(session, 10)) == 1
    assert store.accept_chat_turn(session, "u1", "m1", "改写问题")["conflict"]
    assert store.accept_chat_turn(session, "other", "m1", "原始问题")["conflict"]
    assert store.get_chat_turn(session, "other", "m1") is None
    answer = {"response": "原始回答", "order_cards": [{"order_id": "o1"}]}
    store.finish_chat_turn(session, "u1", "m1", answer)
    store.finish_chat_turn(session, "u1", "m1", {"response": "不应覆盖"})
    store.fail_chat_turn(session, "u1", "m1")
    assert store.get_chat_turn(session, "u1", "m1")["response"] == answer
    history = store.get_messages(session, 10)
    assert [m["role"] for m in history] == ["user", "assistant"]
    assert history[0]["status"] == "completed"


def inject_sql_failure(monkeypatch, store, fragment):
    original = store._cursor

    @contextmanager
    def failing_cursor():
        with original() as cursor:
            class Cursor:
                def execute(self, sql, *args):
                    if fragment in sql:
                        raise pymysql.OperationalError(1644, "injected transactional write failure")
                    return cursor.execute(sql, *args)

                def __getattr__(self, name):
                    return getattr(cursor, name)

            yield Cursor()

    monkeypatch.setattr(store, "_cursor", failing_cursor)


def test_accept_rolls_back_both_turn_and_user_on_partial_failure(durable_store, monkeypatch):
    store, session = durable_store
    with monkeypatch.context() as patch:
        inject_sql_failure(patch, store, "SET user_row_id")
        with pytest.raises(MySQLUnavailableError):
            store.accept_chat_turn(session, "u1", "m1", "hello")
    assert store.get_chat_turn(session, "u1", "m1") is None
    assert store.get_messages(session, 10) == []
    store.accept_chat_turn(session, "u1", "m1", "hello")
    assert len(store.get_messages(session, 10)) == 1


def test_finish_rolls_back_answer_and_status_together(durable_store, monkeypatch):
    store, session = durable_store
    store.accept_chat_turn(session, "u1", "m1", "hello")
    with monkeypatch.context() as patch:
        inject_sql_failure(patch, store, "SET status = 'completed'")
        with pytest.raises(MySQLUnavailableError):
            store.finish_chat_turn(session, "u1", "m1", {"response": "answer"})
    assert store.get_chat_turn(session, "u1", "m1")["status"] == "pending"
    assert len(store.get_messages(session, 10)) == 1
    store.finish_chat_turn(session, "u1", "m1", {"response": "answer"})
    assert len(store.get_messages(session, 10)) == 2


def test_history_cache_keeps_delivery_metadata_when_redis_is_down(durable_store, monkeypatch):
    store, session = durable_store
    import memory.short_term as short_term

    monkeypatch.setattr(short_term, "mysql_store", store)
    memory = short_term.ShortTermMemory(redis_url="redis://127.0.0.1:6399/0")

    async def run():
        store.accept_chat_turn(session, "u1", "m1", "hello")
        store.fail_chat_turn(session, "u1", "m1")
        await memory.refresh_history_cache(session)
        history = await memory.get_history(session)
        assert history[0]["message_id"] == "m1"
        assert history[0]["status"] == "failed"
        store.finish_chat_turn(session, "u1", "m1", {"response": "answer"})
        await memory.refresh_history_cache(session)
        history = await memory.get_history(session)
        assert len(history) == 2
        assert history[0]["status"] == "completed"

    asyncio.run(run())
