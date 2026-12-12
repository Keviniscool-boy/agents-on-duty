"""Real MySQL requests must have bounded, independent connection leases."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import ExitStack
import threading
from uuid import uuid4

import pymysql
import pytest

from storage.mysql_store import MySQLStore, MySQLUnavailableError


@pytest.fixture
def store():
    instance = MySQLStore()
    instance.self_check()
    try:
        yield instance
    finally:
        instance.close()


def test_waiting_sql_does_not_hold_up_another_session():
    store = MySQLStore()
    store.self_check()
    guard = pymysql.connect(**store._config())
    lock_name = "pool-" + uuid4().hex
    started = threading.Event()

    def wait_for_database():
        with store._cursor() as cursor:
            started.set()
            cursor.execute("SELECT GET_LOCK(%s, 3)", (lock_name,))
            assert cursor.fetchone()[0] == 1
            cursor.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))

    try:
        with guard.cursor() as cursor:
            cursor.execute("SELECT GET_LOCK(%s, 1)", (lock_name,))
            assert cursor.fetchone()[0] == 1
        with ThreadPoolExecutor(max_workers=2) as pool:
            slow = pool.submit(wait_for_database)
            assert started.wait(1)
            fast = pool.submit(store.load_working_context, "unrelated-" + uuid4().hex)
            try:
                assert fast.result(timeout=0.5) == {}
                assert not slow.done(), "database wait ended before independent session completed"
            except TimeoutError:
                pytest.fail("one waiting SQL blocked another session on the shared store")
            finally:
                with guard.cursor() as cursor:
                    cursor.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))
                slow.result(timeout=3)
    finally:
        guard.close()
        store.close()


def test_full_pool_rejects_within_wait_budget_and_recovers(store):
    with ExitStack() as leases:
        connection_ids = []
        for _ in range(4):
            cursor = leases.enter_context(store._cursor())
            cursor.execute("SELECT CONNECTION_ID()")
            connection_ids.append(cursor.fetchone()[0])
        assert len(set(connection_ids)) == 4
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(store.load_working_context, "full-pool")
            with pytest.raises(MySQLUnavailableError, match="checkout failed"):
                pending.result(timeout=1.5)
    # No permit leak, hidden overflow connection or permanent circuit after pressure.
    with store._cursor() as cursor:
        cursor.execute("SELECT CONNECTION_ID()")
        assert cursor.fetchone()[0] in connection_ids
    assert store.load_working_context("after-pressure-" + uuid4().hex) == {}


def test_same_store_concurrent_merges_keep_all_fields(store):
    session = "pool-merge-" + uuid4().hex
    barrier = threading.Barrier(8)
    def update(index):
        barrier.wait(timeout=3)
        return store.merge_working_context(session, "fixture", {f"key_{index}": index})
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(update, range(8)))
        assert store.load_working_context(session) == {f"key_{i}": i for i in range(8)}
    finally:
        store.clear_working(session)


def test_dead_idle_connection_is_replaced_before_business_sql(store):
    with store._cursor() as cursor:
        cursor.execute("SELECT CONNECTION_ID()")
        old_id = cursor.fetchone()[0]
    guard = pymysql.connect(**store._config())
    try:
        with guard.cursor() as cursor:
            cursor.execute("KILL CONNECTION %s", (old_id,))
        with store._cursor() as cursor:
            cursor.execute("SELECT CONNECTION_ID()")
            assert cursor.fetchone()[0] != old_id
    finally:
        guard.close()


def test_killed_transaction_is_not_replayed_and_next_lease_works(store):
    session = "pool-killed-" + uuid4().hex
    store.accept_chat_turn(session, "fixture", "message", "original")
    guard = pymysql.connect(**store._config())
    try:
        with pytest.raises(MySQLUnavailableError):
            with store._transaction_cursor() as cursor:
                cursor.execute("SELECT CONNECTION_ID()")
                connection_id = cursor.fetchone()[0]
                cursor.execute("UPDATE chat_turns SET status='completed' WHERE session_id=%s", (session,))
                with guard.cursor() as killer:
                    killer.execute("KILL CONNECTION %s", (connection_id,))
                cursor.execute("SELECT 1")
        assert store.get_chat_turn(session, "fixture", "message")["status"] == "pending"
        assert len(store.get_messages(session, 10)) == 1
        store.finish_chat_turn(session, "fixture", "message", {"response": "confirmed"})
        assert len(store.get_messages(session, 10)) == 2
    finally:
        guard.close()
        store.clear_messages(session)


def test_sql_timeout_discards_lease_and_next_query_succeeds(store):
    with pytest.raises(MySQLUnavailableError):
        with store._cursor() as cursor:
            cursor.execute("SELECT SLEEP(4)")
    assert store.load_working_context("after-timeout-" + uuid4().hex) == {}


def test_shutdown_closes_all_idle_connections_and_allows_reopen(store):
    with ExitStack() as leases:
        ids = []
        for _ in range(4):
            cursor = leases.enter_context(store._cursor())
            cursor.execute("SELECT CONNECTION_ID()")
            ids.append(cursor.fetchone()[0])
    store.close()
    guard = pymysql.connect(**store._config())
    try:
        with guard.cursor() as cursor:
            cursor.execute("SHOW PROCESSLIST")
            assert not set(ids).intersection(row[0] for row in cursor.fetchall())
        with store._cursor() as cursor:
            cursor.execute("SELECT CONNECTION_ID()")
            assert cursor.fetchone()[0] not in ids
    finally:
        guard.close()
