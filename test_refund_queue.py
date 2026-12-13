"""Workbench queue changes follow committed business actions, including older requests."""

import pytest
import sqlite3
from fastapi.testclient import TestClient

from storage import after_sales as store


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AFTER_SALES_DB_PATH", str(tmp_path / "sales.sqlite3"))
    monkeypatch.setenv("AUTH_DATABASE_PATH", str(tmp_path / "auth.sqlite3"))
    from auth import database
    monkeypatch.setattr(database, "DATABASE_PATH", tmp_path / "auth.sqlite3")
    database.init_database()


def test_queue_revision_detects_new_requests_and_old_customer_updates(isolated):
    initial = store.read_refund_queue()
    assert initial["refunds"] == []
    revisions = [initial["revision"]]
    order = store.list_orders("customer")[0]
    first = store.apply_refund("customer", order["order_id"], "Damaged", "first")
    revisions.append(store.refund_queue_revision())
    second_order = store.list_orders("other")[0]
    store.apply_refund("other", second_order["order_id"], "Broken", "second")
    revisions.append(store.refund_queue_revision())
    store.record_refund_decision(first["id"], "need_info", "Photo please", "staff")
    revisions.append(store.refund_queue_revision())
    store.provide_refund_information("customer", first["id"], "Cracked screen")
    revisions.append(store.refund_queue_revision())
    queue = store.read_refund_queue()
    assert queue["revision"] == revisions[-1]
    assert {r["id"]: r["ticket_status"] for r in queue["refunds"]}[first["id"]] == "pending"
    assert len(set(revisions)) == 5


@pytest.mark.parametrize("action", ["approve", "reject", "cancel"])
def test_terminal_actions_change_marker_but_replays_and_rejected_writes_do_not(isolated, action):
    order = store.list_orders("customer")[0]
    request = store.apply_refund("customer", order["order_id"], "Broken", "one")
    previous = store.refund_queue_revision()
    assert store.apply_refund("customer", order["order_id"], "Broken", "one")["reused"]
    assert store.refund_queue_revision() == previous
    assert store.provide_refund_information("customer", request["id"], "Unrequested")["error"] == "invalid_state"
    assert store.refund_queue_revision() == previous
    write = lambda: store.cancel_refund("customer", request["id"]) if action == "cancel" else store.record_refund_decision(request["id"], action, "Reviewed", "staff")
    assert "error" not in write()
    current = store.refund_queue_revision()
    assert current != previous
    assert write()["reused"]
    assert store.refund_queue_revision() == current


def test_workbench_change_check_is_role_protected_small_and_reports_storage_failures(isolated, monkeypatch):
    import api.main as api_main
    from auth.security import get_current_user
    client = TestClient(api_main.app)
    paths = ["/api/workbench/refunds", "/api/workbench/refunds/updates"]
    for path in paths:
        assert client.get(path).status_code == 401
    try:
        for role in ["user", "agent", "admin"]:
            api_main.app.dependency_overrides[get_current_user] = lambda role=role: {"id": "operator", "role": role}
            for path in paths:
                result = client.get(path)
                assert result.status_code == (403 if role == "user" else 200)
                if role != "user":
                    assert result.headers["Cache-Control"] == "no-store"
            if role != "user":
                assert set(result.json()) == {"revision"}
                assert len(result.json()["revision"]) == 64
        def unavailable():
            raise sqlite3.OperationalError("private database path")
        monkeypatch.setattr(store, "_connect", unavailable)
        for path in paths:
            result = client.get(path)
            assert result.status_code == 503
            assert "private database path" not in result.text
    finally:
        api_main.app.dependency_overrides.pop(get_current_user, None)
