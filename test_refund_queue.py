"""Workbench queue changes follow committed business actions, including older requests."""

import pytest
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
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


def test_refund_pages_filter_before_pagination_and_bind_cursor_to_filters(isolated):
    requests = []
    for index in range(5):
        user = f"customer-{index}"
        order = store.list_orders(user)[0]
        requests.append(store.apply_refund(user, order["order_id"], "Broken", str(index)))
    store.record_refund_decision(requests[0]["id"], "reject", "Outside scope", "staff")
    first = store.read_refund_page(limit=2, status="pending_review")
    assert len(first["refunds"]) == 2 and first["has_more"]
    second = store.read_refund_page(limit=2, status="pending_review", before=first["next_cursor"])
    assert len(second["refunds"]) == 2 and not second["has_more"]
    assert len({r["id"] for r in first["refunds"] + second["refunds"]}) == 4
    with pytest.raises(ValueError):
        store.read_refund_page(status="rejected", before=first["next_cursor"])
    exact = store.read_refund_page(query=requests[0]["id"])
    assert [r["id"] for r in exact["refunds"]] == [requests[0]["id"]]
    assert store.read_refund_page(query="%") ["refunds"] == []
    assert store.read_refund_page(status="waiting_customer")["refunds"] == []
    store.record_refund_decision(requests[1]["id"], "need_info", "Photo", "staff")
    assert [r["id"] for r in store.read_refund_page(status="waiting_customer")["refunds"]] == [requests[1]["id"]]


def test_stale_review_and_concurrent_same_decision_cannot_be_accepted_twice(isolated):
    order = store.list_orders("customer")[0]
    refund = store.apply_refund("customer", order["order_id"], "Broken", "one")
    version = store.get_refund_review(refund["id"])["review_revision"]
    barrier = Barrier(2)
    def decide(operator):
        barrier.wait(timeout=5)
        return store.record_refund_decision(refund["id"], "approve", "Same note", operator, expected_revision=version)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(decide, ["staff-a", "staff-b"]))
    assert sum("error" not in result for result in results) == 1
    assert next(result["error"] for result in results if "error" in result) == "review_conflict"
    assert len(store.list_refund_actions(refund["id"])) == 1


def test_http_filter_validation_and_stale_material_review(isolated):
    import api.main as api_main
    from auth.security import get_current_user
    client = TestClient(api_main.app)
    order = store.list_orders("customer")[0]
    refund = store.apply_refund("customer", order["order_id"], "Damaged", "one")
    base = f"/api/workbench/refunds/{refund['id']}"
    try:
        api_main.app.dependency_overrides[get_current_user] = lambda: {"id": "customer", "username": "Customer", "role": "user"}
        assert client.get("/api/workbench/refunds/page").status_code == 403
        api_main.app.dependency_overrides[get_current_user] = lambda: {"id": "staff", "username": "Staff", "role": "agent"}
        for params in [{"limit": 101}, {"status": "unknown"}, {"query": "a" * 129}]:
            assert client.get("/api/workbench/refunds/page", params=params).status_code == 422
        assert client.get("/api/workbench/refunds/page?before=broken").status_code == 400
        page = client.get("/api/workbench/refunds/page", params={"query": refund["id"]})
        assert page.status_code == 200 and page.headers["Cache-Control"] == "no-store"
        old = client.get(base, params={"include_history": False}).json()["refund"]["review_revision"]
        assert client.post(base + "/decision", json={"action": "need_info", "note": "Photo", "expected_revision": old}).status_code == 200
        store.provide_refund_information("customer", refund["id"], "New photo description")
        stale = client.post(base + "/decision", json={"action": "approve", "expected_revision": old})
        assert stale.status_code == 409 and stale.json()["detail"]["error"] == "review_conflict"
        detail = client.get(base).json()
        assert detail["refund"]["status"] == "pending_review"
        assert detail["customer_updates"][0]["content"] == "New photo description"
        assert detail["refund"]["review_revision"] != old
        assert client.post(base + "/decision", json={"action": "approve", "expected_revision": detail["refund"]["review_revision"]}).status_code == 200
    finally:
        api_main.app.dependency_overrides.pop(get_current_user, None)
