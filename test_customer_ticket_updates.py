"""Customer progress snapshots use a real isolated ticket database."""

import pytest
import sqlite3
from fastapi import Request
from fastapi.testclient import TestClient
import api.main as api_main
from auth.security import get_current_user
from tools import ticket_store as store


@pytest.fixture
def ticket(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "STORE_PATH", tmp_path / "tickets.sqlite3")
    return store.create_or_get_ticket(title="Help", description="Support", user_id="customer")


def test_customer_snapshot_exposes_claim_reply_and_resolution_without_opening_thread(ticket):
    tid = ticket["ticket_id"]
    first = store.read_ticket_updates(user_id="customer", ticket_ids=[tid])["tickets"][0]
    assert first["status"] == "pending"
    assert first["latest_reply"] is None
    store.update_ticket_status(tid, "processing", "agent", "Alice")
    store.add_ticket_message(tid, "agent", "I will help.", "Alice", operator_id="agent")
    reply = store.add_ticket_message(tid, "agent", "Your issue is resolved.", "Alice", operator_id="agent")
    store.add_ticket_message(tid, "user", "Thank you", "Customer")
    store.update_ticket_status(tid, "resolved", "agent", "Alice")
    current = store.read_ticket_updates(user_id="customer", ticket_ids=[tid])["tickets"][0]
    assert current["status"] == "resolved"
    assert current["assigned_to"] == "Alice"
    assert current["latest_reply"] == {
        "id": reply["id"], "content": "Your issue is resolved.",
        "sender_name": "Alice", "created_at": reply["created_at"],
    }
    assert store.read_ticket_page(user_id="customer")["tickets"][0]["latest_reply"] == current["latest_reply"]


def test_updates_api_requires_identity_and_never_returns_foreign_tickets_or_replies(ticket):
    foreign = store.create_or_get_ticket(title="Private", description="Secret", user_id="other")
    store.update_ticket_status(foreign["ticket_id"], "processing", "agent", "Alice")
    store.add_ticket_message(foreign["ticket_id"], "agent", "Private reply", operator_id="agent")
    client = TestClient(api_main.app)
    assert client.get("/api/tickets/updates", params={"ticket_id": ticket["ticket_id"]}).status_code == 401
    def identity(request: Request):
        return {"id": request.headers.get("X-Id", "customer"), "username": "Customer", "role": "user"}
    api_main.app.dependency_overrides[get_current_user] = identity
    try:
        ids = [("ticket_id", t) for t in [ticket["ticket_id"], foreign["ticket_id"], "TK-MISSING"]]
        response = client.get("/api/tickets/updates", params=ids)
        assert response.status_code == 200
        assert [t["ticket_id"] for t in response.json()["tickets"]] == [ticket["ticket_id"]]
        assert "Private" not in response.text
        assert client.get("/api/tickets/updates", params=ids, headers={"X-Id": "nobody"}).json() == {"tickets": []}
        assert client.get("/api/tickets/updates").status_code == 422
        assert client.get("/api/tickets/updates", params=[("ticket_id", "x")] * 101).status_code == 422
        assert client.get("/api/tickets/updates", params={"ticket_id": "x" * 129}).status_code == 400
        with pytest.MonkeyPatch.context() as patch:
            def unavailable():
                raise sqlite3.OperationalError("unavailable")
            patch.setattr(store, "_connect", unavailable)
            failed = client.get("/api/tickets/updates", params=ids)
            assert failed.status_code == 503
            assert "unavailable" not in failed.text
    finally:
        api_main.app.dependency_overrides.pop(get_current_user, None)
