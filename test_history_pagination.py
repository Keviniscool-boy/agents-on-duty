"""完整原文读取与模型热窗口分离，存储验证使用 CI 同款真实 MySQL。"""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import api.main as api_main
from auth.security import get_current_user
from storage.mysql_store import MySQLStore


@pytest.fixture
def archive(tmp_path, monkeypatch):
    store = MySQLStore()
    store.self_check()
    session = f"history-{uuid4().hex}"
    monkeypatch.setenv("AFTER_SALES_DB_PATH", str(tmp_path / "after-sales.sqlite3"))
    monkeypatch.setattr(api_main, "mysql_store", store)
    monkeypatch.setattr(api_main, "user_owns_session", lambda s, u: s == session and u == "owner")
    api_main.app.dependency_overrides[get_current_user] = lambda: {"id": "owner", "username": "test"}
    try:
        yield store, session, TestClient(api_main.app)
    finally:
        api_main.app.dependency_overrides.pop(get_current_user, None)
        store.clear_messages(session)
        if store._conn is not None:
            store._conn.close()


def test_user_can_page_through_more_than_twenty_original_messages(archive, monkeypatch):
    store, session, client = archive
    monkeypatch.setattr(store, "_now", lambda: "2026-12-01 00:00:00")
    for index in range(61):
        store.add_message(session, "owner", {"role": "user", "content": f"original-{index}"})
    contents = []
    cursor = None
    while True:
        params = {"limit": 17, **({"before": cursor} if cursor else {})}
        response = client.get(f"/api/history/{session}/messages", params=params)
        assert response.status_code == 200
        page = response.json()
        contents = [m["content"] for m in page["messages"]] + contents
        assert len(page["messages"]) <= 17
        if not page["has_more"]:
            assert page["next_cursor"] is None
            break
        assert page["next_cursor"] != cursor
        cursor = page["next_cursor"]
    assert contents == [f"original-{index}" for index in range(61)]


def test_archive_includes_human_questions_and_completed_notifications(archive, monkeypatch):
    from datetime import datetime, timezone
    from storage import after_sales as sales

    store, session, client = archive
    now = datetime.now(timezone.utc).replace(microsecond=123456)
    monkeypatch.setattr(sales, "_now", lambda: now)
    store.add_message(session, "owner", {"role": "user", "content": "申请退款"})
    order = next(o for o in sales.list_orders("owner") if o["status"] == "delivered")
    refund = sales.apply_refund("owner", order["order_id"], "划痕", "archive-refund", session)
    sales.record_refund_decision(refund["id"], "need_info", "请补充照片", "staff")
    sales.provide_refund_information("owner", refund["id"], "已补充")
    sales.record_refund_decision(refund["id"], "approve", "确认", "staff")
    event = sales.claim_handoff(refund["id"])
    assert sales.finish_handoff(event["id"], event["claimed_at"], "审核已完成，演示不执行真实退款。")
    messages = []
    cursor = None
    while True:
        page = client.get(f"/api/history/{session}/messages", params={
            "limit": 1, **({"before": cursor} if cursor else {})
        }).json()
        messages = page["messages"] + messages
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(messages) == 3
    assert len({m["history_id"] for m in messages}) == 3
    assert {m["content"] for m in messages} == {
        "申请退款", "客服需要您补充信息：请补充照片。请在订单售后页面提交。",
        "审核已完成，演示不执行真实退款。",
    }


def test_new_arrivals_do_not_shift_existing_pages(archive, monkeypatch):
    store, session, client = archive
    monkeypatch.setattr(store, "_now", lambda: "2026-12-01 00:00:00")
    for index in range(5):
        store.add_message(session, "owner", {"role": "user", "content": str(index)})
    first = client.get(f"/api/history/{session}/messages", params={"limit": 2}).json()
    assert [m["content"] for m in first["messages"]] == ["3", "4"]
    store.add_message(session, "owner", {"role": "user", "content": "new-arrival"})
    second = client.get(f"/api/history/{session}/messages", params={"limit": 3, "before": first["next_cursor"]}).json()
    assert [m["content"] for m in second["messages"]] == ["0", "1", "2"]
    assert second["has_more"] is False


def test_archive_preserves_failure_status_and_confirmed_answer_metadata(archive):
    store, session, client = archive
    store.accept_chat_turn(session, "owner", "failed-turn", "失败原文")
    store.fail_chat_turn(session, "owner", "failed-turn")
    store.accept_chat_turn(session, "owner", "completed-turn", "查订单")
    store.finish_chat_turn(session, "owner", "completed-turn", {
        "response": "查询完成", "current_agent": "ticket_handler", "compliance_passed": True,
        "order_cards": [{"order_id": "DEMO-1", "status": "delivered", "amount_cents": 29900}],
    })
    page = client.get(f"/api/history/{session}/messages").json()
    failed, _, answer = page["messages"]
    assert (failed["message_id"], failed["status"], failed["content"]) == ("failed-turn", "failed", "失败原文")
    assert answer["meta"]["compliance_passed"] is True
    assert answer["meta"]["order_cards"][0]["order_id"] == "DEMO-1"


def test_session_owner_and_message_owner_are_both_checked(archive):
    store, session, client = archive
    store.add_message(session, "someone-else", {"role": "user", "content": "其他用户原文"})
    store.add_message(session, "", {"role": "user", "content": "历史版本未存用户编号"})
    page = client.get(f"/api/history/{session}/messages").json()
    assert [m["content"] for m in page["messages"]] == ["历史版本未存用户编号"]
    assert client.get("/api/history/not-owned/messages").status_code == 403


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 101}, {"before": ""}])
def test_pagination_parameters_are_bounded(archive, params):
    _, session, client = archive
    assert client.get(f"/api/history/{session}/messages", params=params).status_code == 422


@pytest.mark.parametrize("cursor", ["!bad!", "e30", "bnVsbA", "W10"])
def test_invalid_cursors_fail_explicitly(archive, cursor):
    _, session, client = archive
    assert client.get(f"/api/history/{session}/messages", params={"before": cursor}).status_code == 400


def test_cursor_cannot_be_reused_for_another_session_or_user(archive, monkeypatch):
    store, session, client = archive
    for text in ("one", "two"):
        store.add_message(session, "owner", {"role": "user", "content": text})
    cursor = client.get(f"/api/history/{session}/messages", params={"limit": 1}).json()["next_cursor"]
    monkeypatch.setattr(api_main, "user_owns_session", lambda *a: True)
    assert client.get("/api/history/another-session/messages", params={"before": cursor}).status_code == 400
    api_main.app.dependency_overrides[get_current_user] = lambda: {"id": "another-user"}
    assert client.get(f"/api/history/{session}/messages", params={"before": cursor}).status_code == 400


@pytest.mark.parametrize("failed_source", ["mysql", "notifications"])
def test_unavailable_archive_is_not_disguised_as_empty_or_complete(archive, monkeypatch, failed_source):
    import sqlite3
    import memory.conversation_history as history
    from storage.mysql_store import MySQLUnavailableError

    store, session, client = archive
    store.add_message(session, "owner", {"role": "user", "content": "已保存的记录"})

    def unavailable(*args):
        raise MySQLUnavailableError("test unavailable") if failed_source == "mysql" else sqlite3.OperationalError("test unavailable")

    if failed_source == "mysql":
        monkeypatch.setattr(store, "get_message_archive", unavailable)
    else:
        monkeypatch.setattr(history, "get_handoff_history", unavailable)
    response = client.get(f"/api/history/{session}/messages")
    assert response.status_code == 503
    assert "messages" not in response.json()


def test_empty_archive_has_no_next_page(archive):
    _, session, client = archive
    response = client.get(f"/api/history/{session}/messages")
    assert response.status_code == 200
    assert response.json() == {"session_id": session, "messages": [], "has_more": False, "next_cursor": None}
