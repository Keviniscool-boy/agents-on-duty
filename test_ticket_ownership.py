"""客服认领、状态流转与回复必须在同一个数据库事务内检查负责人。"""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

import api.main as api_main
from auth.security import get_current_user
from tools import ticket_store as store


@pytest.fixture
def ticket(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "STORE_PATH", tmp_path / "tickets.sqlite3")
    return store.create_or_get_ticket(title="转人工", description="请协助", user_id="customer")


def test_two_staff_claim_same_ticket_only_one_wins(ticket):
    ready = Barrier(2)

    def claim(staff):
        ready.wait()
        try:
            return store.update_ticket_status(ticket["ticket_id"], "processing", staff, staff)
        except store.TicketConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, ("alice", "bob")))
    winners = [result for result in results if result]
    assert len(winners) == 1
    assert store.get_ticket(ticket["ticket_id"])["assigned_to_id"] == winners[0]["assigned_to_id"]
    assert [a["action"] for a in store.list_ticket_actions(ticket["ticket_id"])] == ["claim"]


def test_claim_is_idempotent_and_other_staff_cannot_reply_resolve_or_release(ticket):
    tid = ticket["ticket_id"]
    claimed = store.update_ticket_status(tid, "processing", "alice", "小张")
    assert store.update_ticket_status(tid, "processing", "alice", "小张") == claimed
    for action in (
        lambda: store.update_ticket_status(tid, "resolved", "bob", "小李"),
        lambda: store.release_ticket(tid, "bob", "小李"),
        lambda: store.add_ticket_message(tid, "agent", "冒领回复", "小李", operator_id="bob"),
    ):
        with pytest.raises(store.TicketConflict):
            action()
    assert store.list_ticket_messages(tid) == []
    assert store.get_ticket(tid)["assigned_to_id"] == "alice"
    assert len(store.list_ticket_actions(tid)) == 1


def test_release_reclaim_resolve_and_persisted_action_history(ticket):
    tid = ticket["ticket_id"]
    with pytest.raises(store.TicketConflict):
        store.update_ticket_status(tid, "resolved", "alice", "小张")
    with pytest.raises(store.TicketConflict):
        store.add_ticket_message(tid, "agent", "未认领回复", "小张", operator_id="alice")
    store.update_ticket_status(tid, "processing", "alice", "小张")
    released = store.release_ticket(tid, "admin", "管理员", is_admin=True)
    assert released["status"] == "pending" and released["assigned_to_id"] == ""
    # 原负责人页面没有刷新，也不能再发送回复。
    with pytest.raises(store.TicketConflict):
        store.add_ticket_message(tid, "agent", "过期页面回复", "小张", operator_id="alice")
    store.update_ticket_status(tid, "processing", "bob", "小李")
    store.add_ticket_message(tid, "agent", "已核实", "小李", operator_id="bob")
    done = store.update_ticket_status(tid, "resolved", "bob", "小李")
    assert store.update_ticket_status(tid, "resolved", "bob", "小李") == done
    for change in (
        lambda: store.update_ticket_status(tid, "processing", "bob", "小李"),
        lambda: store.release_ticket(tid, "admin", "管理员", is_admin=True),
        lambda: store.add_ticket_message(tid, "agent", "结单后回复", "小李", operator_id="bob"),
    ):
        with pytest.raises(store.TicketConflict):
            change()
    actions = store.list_ticket_actions(tid)
    assert [a["action"] for a in actions] == ["claim", "release", "claim", "resolve"]
    assert actions[1]["operator_id"] == "admin" and actions[1]["previous_owner_id"] == "alice"
    assert store.list_user_tickets("customer")["tickets"][0]["assigned_to"] == "小李"


def test_legacy_processing_ticket_keeps_previous_handler_as_owner(ticket):
    legacy = {**ticket, "status": "processing", "handled_by_id": "alice", "handled_by": "小张"}
    for key in ("assigned_to_id", "assigned_to", "claimed_at"):
        legacy.pop(key, None)
    with store._connect() as db:
        db.execute("UPDATE ticket_idempotency SET result_json=?", (json.dumps(legacy),))
    assert store.get_ticket(ticket["ticket_id"])["assigned_to_id"] == "alice"
    with pytest.raises(store.TicketConflict):
        store.update_ticket_status(ticket["ticket_id"], "processing", "bob", "小李")
    store.release_ticket(ticket["ticket_id"], "alice", "小张")
    assert store.get_ticket(ticket["ticket_id"])["assigned_to_id"] == ""


def test_reply_and_admin_release_serialize_without_post_release_reply(ticket):
    tid = ticket["ticket_id"]
    store.update_ticket_status(tid, "processing", "alice", "小张")
    ready = Barrier(2)

    def reply():
        ready.wait()
        try:
            return store.add_ticket_message(tid, "agent", "回复", "小张", operator_id="alice")
        except store.TicketConflict:
            return None

    def release():
        ready.wait()
        return store.release_ticket(tid, "admin", "管理员", is_admin=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        message_future = pool.submit(reply)
        release_future = pool.submit(release)
        message = message_future.result()
        released = release_future.result()
    assert released["status"] == "pending"
    if message:
        release_time = store.list_ticket_actions(tid)[-1]["created_at"]
        assert message["created_at"] <= release_time
    assert len(store.list_ticket_messages(tid)) == (1 if message else 0)


def test_api_roles_ownership_conflicts_and_user_visibility(ticket):
    def identity(request: Request):
        return {"id": request.headers.get("X-Id", "alice"), "username": "staff", "role": request.headers.get("X-Role", "agent")}

    api_main.app.dependency_overrides[get_current_user] = identity
    try:
        client = TestClient(api_main.app)
        base = f"/api/workbench/tickets/{ticket['ticket_id']}"
        assert client.post(base + "/claim", headers={"X-Role": "user"}).status_code == 403
        assert client.post(base + "/release", headers={"X-Role": "user"}).status_code == 403
        assert client.post(base + "/claim").json()["ticket"]["assigned_to_id"] == "alice"
        other = {"X-Id": "bob"}
        assert client.post(base + "/claim", headers=other).status_code == 409
        assert client.post(base + "/messages", headers=other, json={"content": "x"}).status_code == 409
        assert client.post(base + "/status", headers=other, json={"status": "resolved"}).status_code == 409
        assert client.post(base + "/release", headers=other).status_code == 409
        detail = client.get(base + "/messages").json()
        assert detail["ticket"]["assigned_to_id"] == "alice"
        assert detail["actions"][0]["action"] == "claim"
        assert client.post(base + "/release", headers={"X-Id": "admin", "X-Role": "admin"}).status_code == 200
        assert client.post(base + "/messages", json={"content": "stale"}).status_code == 409
        assert client.post(base + "/claim", headers=other).status_code == 200
        assert client.post(base + "/messages", headers=other, json={"content": "已核实"}).status_code == 200
        assert client.post(base + "/status", headers=other, json={"status": "resolved"}).status_code == 200
        visible = client.get(f"/api/tickets/{ticket['ticket_id']}", headers={"X-Id": "customer", "X-Role": "user"}).json()
        assert visible["ticket"]["status"] == "resolved" and visible["messages"][0]["content"] == "已核实"
        assert client.post(f"/api/tickets/{ticket['ticket_id']}/messages", headers={"X-Id": "customer", "X-Role": "user"}, json={"content": "结单后追问"}).status_code == 409
        assert len(store.list_ticket_messages(ticket["ticket_id"])) == 1
        assert client.post("/api/workbench/tickets/TK-missing/claim").status_code == 404
        assert client.post("/api/workbench/tickets/TK-missing/release").status_code == 404
    finally:
        api_main.app.dependency_overrides.pop(get_current_user, None)


def test_failed_audit_insert_rolls_back_assignment(ticket):
    with store._connect() as db:
        db.execute("CREATE TRIGGER reject_action BEFORE INSERT ON ticket_actions BEGIN SELECT RAISE(ABORT, 'simulated audit failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="simulated audit failure"):
        store.update_ticket_status(ticket["ticket_id"], "processing", "alice", "小张")
    saved = store.get_ticket(ticket["ticket_id"])
    assert saved["status"] == "pending" and saved["assigned_to_id"] == ""
    assert store.list_ticket_actions(ticket["ticket_id"]) == []
