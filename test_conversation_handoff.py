"""Public HTTP contracts for in-conversation human service."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

import api.main as app_module
from auth.security import get_current_user
from tools import ticket_store


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(ticket_store, "STORE_PATH", tmp_path / "tickets.db")
    monkeypatch.setenv("AFTER_SALES_DB_PATH", str(tmp_path / "sales.db"))
    monkeypatch.setattr(app_module, "user_owns_session", lambda session, user: session == "conversation" and user == "customer")
    def identity(request: Request):
        return {"id": request.headers.get("X-User", "customer"), "username": "Tester", "role": request.headers.get("X-Role", "user")}
    app_module.app.dependency_overrides[get_current_user] = identity
    yield TestClient(app_module.app)
    app_module.app.dependency_overrides.pop(get_current_user, None)


def make_ticket():
    return ticket_store.create_or_get_ticket(title="转人工", description="需要人工处理", category="handoff", user_id="customer", session_id="conversation", idempotency_key="handoff:customer:conversation")


def test_session_handoff_survives_reload_and_exposes_staff_progress(client):
    url = "/api/sessions/conversation/handoff"
    assert client.get(url).json() == {"ticket": None}
    ticket = make_ticket()
    assert client.get(url).json()["ticket"]["ticket_id"] == ticket["ticket_id"]
    staff = {"X-User": "staff", "X-Role": "agent"}
    assert client.post(f"/api/workbench/tickets/{ticket['ticket_id']}/claim", headers=staff).status_code == 200
    assert client.post(f"/api/workbench/tickets/{ticket['ticket_id']}/messages", headers=staff, json={"content": "我来帮您处理", "message_id": "staff-reply"}).status_code == 200
    restored = TestClient(app_module.app).get(url).json()["ticket"]
    assert restored["status"] == "processing"
    assert restored["assigned_to_id"] == "staff"
    assert client.post(f"/api/tickets/{ticket['ticket_id']}/messages", json={"content": "谢谢，请核对订单", "message_id": "customer-reply"}).status_code == 200
    assert client.get(url, headers={"X-User": "stranger"}).status_code == 403
    assert client.get("/api/sessions/unknown/handoff").status_code == 403
    assert client.get(url).headers["Cache-Control"] == "no-store"


def test_two_staff_cannot_both_claim_or_reply_as_owner(client):
    ticket_id = make_ticket()["ticket_id"]
    barrier = Barrier(2)
    def claim(staff):
        barrier.wait(timeout=5)
        return staff, client.post(f"/api/workbench/tickets/{ticket_id}/claim", headers={"X-User": staff, "X-Role": "agent"})
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(claim, ["staff-a", "staff-b"]))
    assert sorted(result.status_code for _, result in results) == [200, 409]
    loser = next(staff for staff, result in results if result.status_code == 409)
    assert client.post(f"/api/workbench/tickets/{ticket_id}/messages", headers={"X-User": loser, "X-Role": "agent"}, json={"content": "不能冒充负责客服"}).status_code == 409


def test_staff_context_is_paged_and_only_follows_the_validated_ticket_session(client, monkeypatch):
    from storage.mysql_store import MySQLStore
    store = MySQLStore()
    store.self_check()
    session = "context-" + uuid4().hex
    monkeypatch.setattr(app_module, "mysql_store", store)
    monkeypatch.setattr(app_module, "user_owns_session", lambda s, u: s == session and u == "customer")
    ticket = ticket_store.create_or_get_ticket(title="人工服务", description="帮忙", category="handoff", user_id="customer", session_id=session, idempotency_key=session)
    path = f"/api/workbench/tickets/{ticket['ticket_id']}/context/page"
    staff = {"X-User": "staff", "X-Role": "agent"}
    try:
        for index in range(25):
            store.add_message(session, "customer", {"role": "user", "content": f"原始问题-{index}"})
        assert client.get(path).status_code == 403
        page = client.get(path, headers=staff, params={"limit": 20}).json()
        assert len(page["messages"]) == 20 and page["has_more"]
        earlier = client.get(path, headers=staff, params={"limit": 20, "before": page["next_cursor"]}).json()
        assert [m["content"] for m in earlier["messages"] + page["messages"]] == [f"原始问题-{index}" for index in range(25)]
        assert client.get(path, headers=staff, params={"before": "broken"}).status_code == 400
        monkeypatch.setattr(app_module, "user_owns_session", lambda s, u: False)
        assert client.get(path, headers=staff).status_code == 409
    finally:
        store.clear_messages(session)
        store.close()


def test_new_ai_turns_are_blocked_but_saved_handoff_confirmation_can_replay(client, monkeypatch):
    make_ticket()
    monkeypatch.setattr(app_module, "graph", SimpleNamespace())
    monkeypatch.setattr(app_module, "session_exists", lambda s: True)
    monkeypatch.setattr(app_module, "save_session_owner", lambda *args: None)
    monkeypatch.setattr(app_module, "mysql_store", SimpleNamespace(get_chat_turn=lambda *args: None))
    body = {"message": "新问题", "session_id": "conversation", "message_id": "question"}
    response = client.post("/api/chat", json=body)
    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "human_service_active"
    saved_response = {"response": "已转人工", "session_id": "conversation", "message_id": "question", "intent": "ticket_handler", "current_agent": "ticket_handler", "compliance_passed": True, "compliance_reason": "固定话术"}
    monkeypatch.setattr(app_module, "mysql_store", SimpleNamespace(get_chat_turn=lambda *args: {"status": "completed", "content": "新问题", "response": saved_response}))
    replay = client.post("/api/chat", json=body)
    assert replay.status_code == 200
    assert replay.json()["response"] == "已转人工"
