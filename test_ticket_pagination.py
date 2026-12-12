"""工单队列、对话的游标遍历及回复幂等，均使用真实临时 SQLite。"""

from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

import api.main as api_main
from auth.security import get_current_user
from tools import ticket_store as store


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "STORE_PATH", tmp_path / "tickets.sqlite3")
    return store.create_or_get_ticket(title="分页工单", description="验收", user_id="customer", idempotency_key="first")


def test_queue_pages_cover_more_than_two_hundred_tickets_and_survive_new_arrival(seeded):
    for i in range(205):
        store.create_or_get_ticket(title=str(i), description="x", user_id="customer", idempotency_key=f"page-{i:03}")
    expected = {t["ticket_id"] for t in store.list_tickets(limit=300)}
    page = store.read_ticket_page(user_id="customer", limit=17)
    seen = [t["ticket_id"] for t in page["tickets"]]
    store.create_or_get_ticket(title="new", description="x", user_id="other")
    while page["has_more"]:
        page = store.read_ticket_page(user_id="customer", limit=17, before=page["next_cursor"])
        seen.extend(t["ticket_id"] for t in page["tickets"])
    assert len(seen) == 206 and set(seen) == expected
    assert page["next_cursor"] is None


def test_cursor_scopes_filters_and_legacy_owner_are_preserved(seeded):
    tid = seeded["ticket_id"]
    store.update_ticket_status(tid, "processing", "alice", "Alice")
    other = store.create_or_get_ticket(title="second", description="x", user_id="customer")
    page = store.read_ticket_page(user_id="customer", limit=1)
    with pytest.raises(ValueError):
        store.read_ticket_page(user_id="other", before=page["next_cursor"])
    with pytest.raises(ValueError):
        store.read_ticket_page(user_id="customer", before="bad!")
    assert store.read_ticket_page(operator_id="alice", assignment="mine")["tickets"][0]["ticket_id"] == tid
    assert store.read_ticket_page(operator_id="bob", assignment="mine")["tickets"] == []
    assert [t["ticket_id"] for t in store.read_ticket_page(operator_id="alice", assignment="unassigned")["tickets"]] == [other["ticket_id"]]
    with store._connect() as db:
        legacy = {**seeded, "status": "processing", "handled_by_id": "alice", "handled_by": "Alice"}
        for key in ("assigned_to_id", "assigned_to", "claimed_at"):
            legacy.pop(key, None)
        db.execute("UPDATE ticket_idempotency SET result_json=? WHERE idempotency_key='first'", (json.dumps(legacy),))
    assert len(store.read_ticket_page(operator_id="alice", assignment="mine", status="processing")["tickets"]) == 1


def test_message_pages_cover_older_and_catch_up_newer_without_cross_ticket_leaks(seeded):
    tid = seeded["ticket_id"]
    for i in range(135):
        store.add_ticket_message(tid, "user", f"msg-{i}")
    first = store.read_ticket_messages_page(tid, limit=30)
    assert first["messages"][0]["content"] == "msg-105"
    collected = first["messages"]
    page = first
    while page["has_more"]:
        page = store.read_ticket_messages_page(tid, limit=30, before=page["next_cursor"])
        collected = page["messages"] + collected
    assert [m["content"] for m in collected] == [f"msg-{i}" for i in range(135)]
    latest_id = collected[-1]["id"]
    foreign = store.create_or_get_ticket(title="foreign", description="x", user_id="other")
    store.add_ticket_message(foreign["ticket_id"], "user", "secret")
    for i in range(75):
        store.add_ticket_message(tid, "user", f"new-{i}")
    caught = []
    while True:
        page = store.read_ticket_messages_page(tid, limit=13, after=latest_id)
        caught.extend(page["messages"])
        if not page["has_more"]:
            break
        latest_id = page["next_cursor"]
    assert [m["content"] for m in caught] == [f"new-{i}" for i in range(75)]


def test_duplicate_reply_replays_after_release_or_resolution_and_different_text_conflicts(seeded):
    tid = seeded["ticket_id"]
    store.update_ticket_status(tid, "processing", "alice", "Alice")
    first = store.add_ticket_message(tid, "agent", "reply", "Alice", operator_id="alice", message_id="stable-1")
    store.release_ticket(tid, "alice", "Alice")
    assert store.add_ticket_message(tid, "agent", "reply", "Alice", operator_id="alice", message_id="stable-1") == first
    store.update_ticket_status(tid, "processing", "bob", "Bob")
    store.update_ticket_status(tid, "resolved", "bob", "Bob")
    assert store.add_ticket_message(tid, "agent", "reply", "Alice", operator_id="alice", message_id="stable-1") == first
    with pytest.raises(store.TicketConflict):
        store.add_ticket_message(tid, "agent", "different", "Alice", operator_id="alice", message_id="stable-1")
    assert len(store.list_ticket_messages(tid)) == 1
    assert store.read_ticket_messages_page(tid)["messages"][0]["message_id"] == "stable-1"


def test_same_number_concurrent_replies_insert_once_and_failed_request_record_rolls_back(seeded):
    tid = seeded["ticket_id"]
    def reply(_):
        return store.add_ticket_message(tid, "user", "hello", "Customer", operator_id="customer", message_id="same")
    with ThreadPoolExecutor(max_workers=3) as pool:
        responses = list(pool.map(reply, range(3)))
    assert len({m["id"] for m in responses}) == 1
    with store._connect() as db:
        db.execute("CREATE TRIGGER fail_request BEFORE INSERT ON ticket_message_requests BEGIN SELECT RAISE(ABORT, 'test failure'); END")
    with pytest.raises(sqlite3.IntegrityError):
        store.add_ticket_message(tid, "user", "unsaved", operator_id="customer", message_id="failed")
    assert len(store.list_ticket_messages(tid)) == 1


def test_api_pages_enforce_ownership_roles_cursor_arguments_and_reply_identity(seeded):
    def identity(request: Request):
        return {"id": request.headers.get("X-Id", "customer"), "username": "tester", "role": request.headers.get("X-Role", "user")}
    api_main.app.dependency_overrides[get_current_user] = identity
    try:
        client = TestClient(api_main.app)
        tid = seeded["ticket_id"]
        assert client.get("/api/tickets/page").status_code == 200
        assert client.get("/api/workbench/tickets/page").status_code == 403
        assert client.get("/api/workbench/tickets/page?assignment=mine", headers={"X-Role": "agent"}).status_code == 200
        assert client.get("/api/workbench/tickets/page?assignment=anyone", headers={"X-Role": "agent"}).status_code == 422
        assert client.get("/api/tickets/page?limit=0").status_code == 422
        assert client.get("/api/tickets/page?before=bad!").status_code == 400
        assert client.get(f"/api/tickets/{tid}/messages/page?after=0").status_code == 200
        assert client.get(f"/api/tickets/{tid}/messages/page", headers={"X-Id": "other"}).status_code == 403
        assert client.get(f"/api/tickets/{tid}/messages/page?before=1&after=2").status_code == 400
        path = f"/api/tickets/{tid}/messages"
        body = {"content": "hello", "message_id": "client-stable"}
        a = client.post(path, json=body)
        b = client.post(path, json=body)
        assert a.status_code == b.status_code == 200 and a.json() == b.json()
        assert client.post(path, json={**body, "content": "changed"}).status_code == 409
        assert client.post(path, json={**body, "message_id": "bad id"}).status_code == 422
        page = client.get(f"/api/tickets/{tid}/messages/page").json()
        assert page["messages"][0]["message_id"] == "client-stable"
    finally:
        api_main.app.dependency_overrides.pop(get_current_user, None)


def test_tied_timestamps_legacy_data_and_indexed_queries(seeded):
    # 旧工单字段不齐，创建时间相同，也不能重复或漏掉。
    with store._connect() as db:
        db.execute("UPDATE ticket_idempotency SET result_json=? WHERE idempotency_key='first'", (json.dumps({**seeded, "created_at": ""}),))
        for i in range(8):
            db.execute("INSERT INTO ticket_idempotency VALUES (?, ?)", (f"old-{i}", json.dumps({"ticket_id": f"OLD-{i}", "user_id": "customer", "created_at": None if i % 2 else ""})))
    collected, cursor = [], None
    while True:
        page = store.read_ticket_page(user_id="customer", limit=2, before=cursor)
        collected.extend(t["ticket_id"] for t in page["tickets"])
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(collected) == len(set(collected)) == 9
    with store._connect() as db:
        plans = db.execute(f"EXPLAIN QUERY PLAN SELECT result_json FROM ticket_idempotency WHERE {store._USER}=? ORDER BY {store._CREATED} DESC, idempotency_key DESC LIMIT ?", ("customer", 30)).fetchall()
    assert any("idx_ticket_page_user" in row[-1] for row in plans)


def test_lost_confirmation_after_commit_retries_saved_reply_once(seeded, monkeypatch):
    api_main.app.dependency_overrides[get_current_user] = lambda: {"id": "customer", "username": "Customer", "role": "user"}
    original = api_main.add_ticket_message
    calls = 0
    def interrupted(*args, **kwargs):
        nonlocal calls
        saved = original(*args, **kwargs)
        calls += 1
        if calls == 1:
            raise sqlite3.OperationalError("simulated lost confirmation after commit")
        return saved
    monkeypatch.setattr(api_main, "add_ticket_message", interrupted)
    try:
        client = TestClient(api_main.app)
        path = f"/api/tickets/{seeded['ticket_id']}/messages"
        body = {"message_id": "lost-confirmation", "content": "请保留这条原文"}
        assert client.post(path, json=body).status_code == 503
        retry = client.post(path, json=body)
        assert retry.status_code == 200
        assert retry.json()["message"]["message_id"] == "lost-confirmation"
        assert len(store.list_ticket_messages(seeded["ticket_id"])) == 1
    finally:
        api_main.app.dependency_overrides.pop(get_current_user, None)
