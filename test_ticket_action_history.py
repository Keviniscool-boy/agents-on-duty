"""Complete staff action history, using actual ticket transactions and SQLite."""

import sqlite3

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

import api.main as api
from auth.security import get_current_user
from tools import ticket_store as store


@pytest.fixture
def ticket(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "STORE_PATH", tmp_path / "tickets.sqlite3")
    return store.create_or_get_ticket(title="交接记录", description="验收", user_id="customer")


def cycle(ticket_id, count, operator="staff"):
    for _ in range(count):
        store.update_ticket_status(ticket_id, "processing", operator, operator)
        store.release_ticket(ticket_id, operator, operator)


def test_full_history_survives_the_legacy_cap_and_new_actions_between_pages(ticket):
    tid = ticket["ticket_id"]
    cycle(tid, 61)
    assert len(store.list_ticket_actions(tid)) == 100
    page = store.read_ticket_actions_page(tid, limit=17)
    newest = page["actions"][-1]["id"]
    actions = page["actions"]
    store.update_ticket_status(tid, "processing", "new-staff", "New Staff")
    while page["has_more"]:
        page = store.read_ticket_actions_page(tid, limit=17, before=page["next_cursor"])
        actions = page["actions"] + actions
    assert len(actions) == 122
    assert len({action["id"] for action in actions}) == 122
    assert [action["action"] for action in actions] == ["claim", "release"] * 61
    assert actions[0]["previous_owner_id"] == ""
    assert actions[1]["previous_owner_id"] == "staff"
    assert page["next_cursor"] is None
    fresh = store.read_ticket_actions_page(tid, after=newest)
    assert len(fresh["actions"]) == 1
    assert fresh["actions"][0]["operator"] == "New Staff"
    assert not fresh["has_more"] and fresh["next_cursor"] is None


def test_actions_use_indexed_id_order_even_with_tied_times_and_other_ticket_ids(ticket):
    tid = ticket["ticket_id"]
    cycle(tid, 3)
    foreign = store.create_or_get_ticket(title="foreign", description="secret", user_id="other")
    cycle(foreign["ticket_id"], 2, operator="secret-operator")
    cycle(tid, 3)
    with store._connect() as db:
        db.execute("UPDATE ticket_actions SET created_at='same-time'")
        plan = db.execute("EXPLAIN QUERY PLAN SELECT id FROM ticket_actions WHERE ticket_id=? AND id < ? ORDER BY id DESC LIMIT 4", (tid, 999)).fetchall()
    assert "idx_ticket_actions_ticket" in str(plan)
    found, after = [], 0
    while True:
        page = store.read_ticket_actions_page(tid, limit=3, after=after)
        found.extend(page["actions"])
        if not page["has_more"]:
            break
        assert page["next_cursor"] > after
        after = page["next_cursor"]
    assert len(found) == 12 and len({action["id"] for action in found}) == 12
    assert all(action["operator"] == "staff" for action in found)
    assert [action["id"] for action in found] == sorted(action["id"] for action in found)


@pytest.fixture
def client(ticket):
    def identity(request: Request):
        return {"id": "customer", "username": "tester", "role": request.headers.get("X-Role", "user")}
    api.app.dependency_overrides[get_current_user] = identity
    result = TestClient(api.app)
    try:
        yield result
    finally:
        result.close()
        api.app.dependency_overrides.pop(get_current_user, None)


def test_action_history_api_is_staff_only_and_checks_existence(ticket, client):
    path = f"/api/workbench/tickets/{ticket['ticket_id']}/actions/page"
    assert client.get(path).status_code == 403
    for role in ("agent", "admin"):
        response = client.get(path, headers={"X-Role": role})
        assert response.status_code == 200
        assert response.json() == {"actions": [], "has_more": False, "next_cursor": None}
    assert client.get("/api/workbench/tickets/missing/actions/page", headers={"X-Role": "agent"}).status_code == 404


@pytest.mark.parametrize("query,expected", [
    ("limit=0", 422), ("limit=101", 422), ("before=0", 422),
    ("after=-1", 422), ("after=9223372036854775808", 422), ("before=2&after=0", 400),
])
def test_action_history_rejects_invalid_bounds(ticket, client, query, expected):
    response = client.get(f"/api/workbench/tickets/{ticket['ticket_id']}/actions/page?{query}", headers={"X-Role": "agent"})
    assert response.status_code == expected


def test_action_history_storage_failure_is_explicit(ticket, client, monkeypatch):
    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("test unavailable")
    monkeypatch.setattr(api, "read_ticket_actions_page", unavailable)
    response = client.get(f"/api/workbench/tickets/{ticket['ticket_id']}/actions/page", headers={"X-Role": "agent"})
    assert response.status_code == 503
    assert "处理记录" in response.json()["detail"]


def test_new_client_can_read_messages_without_the_legacy_truncated_action_copy(ticket, client, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("new clients read the separate action history")
    monkeypatch.setattr(api, "list_ticket_actions", forbidden)
    response = client.get(f"/api/workbench/tickets/{ticket['ticket_id']}/messages/page?include_actions=false", headers={"X-Role": "agent"})
    assert response.status_code == 200 and "actions" not in response.json()
