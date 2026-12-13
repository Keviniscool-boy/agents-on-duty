"""Refund progress is scoped to the signed-in customer and bounded IDs."""

import sqlite3

import pytest
from fastapi.testclient import TestClient

import api.main as api_main
from auth.security import get_current_user
from storage import after_sales as store


@pytest.fixture
def refund(tmp_path, monkeypatch):
    monkeypatch.setenv("AFTER_SALES_DB_PATH", str(tmp_path / "refunds.sqlite3"))
    order = store.list_orders("customer")[0]
    return store.apply_refund("customer", order["order_id"], "Damaged", "one")


def test_customer_reads_review_information_and_terminal_outcome(refund):
    rid = refund["id"]
    store.record_refund_decision(rid, "need_info", "Please describe the damage", "staff")
    current = store.read_refund_updates("customer", [rid])[0]
    assert current["ticket_status"] == "processing"
    assert current["requested_info"] == "Please describe the damage"
    store.provide_refund_information("customer", rid, "Broken screen")
    assert store.read_refund_updates("customer", [rid])[0]["ticket_status"] == "pending"
    store.record_refund_decision(rid, "approve", "Eligible", "staff")
    current = store.read_refund_updates("customer", [rid])[0]
    assert current["status"] == "approved"
    assert current["ticket_status"] == "resolved"
    assert store.list_refunds("customer") == [current]


def test_refund_updates_api_hides_foreign_ids_and_rejects_unbounded_reads(refund, monkeypatch):
    client = TestClient(api_main.app)
    params = [("refund_id", refund["id"]), ("refund_id", "RF-MISSING")]
    assert client.get("/api/refunds/updates", params=params).status_code == 401
    api_main.app.dependency_overrides[get_current_user] = lambda: {"id": "customer"}
    try:
        response = client.get("/api/refunds/updates", params=params)
        assert response.status_code == 200
        assert [r["id"] for r in response.json()["refunds"]] == [refund["id"]]
        api_main.app.dependency_overrides[get_current_user] = lambda: {"id": "other"}
        assert client.get("/api/refunds/updates", params=params).json() == {"refunds": []}
        api_main.app.dependency_overrides[get_current_user] = lambda: {"id": "customer"}
        assert client.get("/api/refunds/updates").status_code == 422
        assert client.get("/api/refunds/updates", params=[("refund_id", "x")] * 101).status_code == 422
        for invalid in ["", "x" * 129]:
            assert client.get("/api/refunds/updates", params={"refund_id": invalid}).status_code == 400

        def unavailable():
            raise sqlite3.OperationalError("private database path")
        monkeypatch.setattr(store, "_connect", unavailable)
        response = client.get("/api/refunds/updates", params=params)
        assert response.status_code == 503
        assert "private database path" not in response.text
    finally:
        api_main.app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.parametrize("action,expected", [("reject", "rejected"), ("cancel", "cancelled")])
def test_terminal_progress_distinguishes_saved_decision_and_completed_resume(refund, action, expected):
    # A chat-linked request creates a real outbox event when decided or cancelled.
    store.cancel_refund("customer", refund["id"])
    linked = store.apply_refund("customer", refund["order_id"], "Broken", "linked", "session")
    rid = linked["id"]
    if action == "cancel":
        store.cancel_refund("customer", rid)
    else:
        store.record_refund_decision(rid, action, "Not eligible", "staff")
    current = store.read_refund_updates("customer", [rid])[0]
    assert current["status"] == expected
    assert current["resume_status"] == "pending"
    event = store.claim_handoff(rid)
    assert store.read_refund_updates("customer", [rid])[0]["resume_status"] == "running"
    assert store.finish_handoff(event["id"], event["claimed_at"], "Review outcome")
    assert store.read_refund_updates("customer", [rid])[0]["resume_status"] == "done"
