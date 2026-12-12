"""A dead owner's lease must remain safe and expose an actionable retry delay."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

import api.main as api
from storage import after_sales as sales
from test_chat_delivery import delivery
from test_handoff_cancellation import refund


def test_session_retry_delay_tracks_existing_lease_without_releasing_it(tmp_path, monkeypatch):
    monkeypatch.setenv("AFTER_SALES_DB_PATH", str(tmp_path / "sales.sqlite3"))
    now = datetime(2026, 12, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(sales, "_now", lambda: now)
    assert sales.claim_session_turn("session", "dead-owner")
    now += timedelta(seconds=47.2)
    assert sales.session_turn_retry_after("session") == 253
    assert not sales.claim_session_turn("session", "new-owner")
    now += timedelta(seconds=253)
    assert sales.session_turn_retry_after("session") == 0
    assert sales.claim_session_turn("session", "new-owner")
    sales.release_session_turn("session", "dead-owner")
    assert not sales.claim_session_turn("session", "third-owner")


@pytest.mark.parametrize("endpoint", ["/api/chat", "/api/chat/stream"])
def test_busy_chat_exposes_retry_after_and_keeps_original_ids_and_owner(delivery, tmp_path, monkeypatch, endpoint):
    turns, graph, client = delivery
    monkeypatch.setenv("AFTER_SALES_DB_PATH", str(tmp_path / "sales.sqlite3"))
    monkeypatch.setattr(api, "claim_session_turn", sales.claim_session_turn)
    monkeypatch.setattr(api, "release_session_turn", sales.release_session_turn)
    graph.ainvoke = AsyncMock()
    assert sales.claim_session_turn("crashed-session", "dead-owner")
    response = client.post(endpoint, json={"message": "original", "session_id": "crashed-session", "message_id": "original-id"},
                           headers={"Origin": "http://localhost:8080"})
    assert response.status_code == 409
    assert 1 <= int(response.headers["Retry-After"]) <= 300
    assert response.headers["X-Message-Id"] == "original-id"
    assert response.headers["X-Session-Id"] == "crashed-session"
    assert "retry-after" in response.headers["access-control-expose-headers"].lower()
    assert not sales.claim_session_turn("crashed-session", "someone-else")
    graph.ainvoke.assert_not_called()
    assert not turns.messages


def test_running_refund_event_reports_remaining_lease_without_stealing_it(refund):
    sales.record_refund_decision(refund["id"], "approve", "ok", "staff")
    original = sales.claim_handoff(refund["id"])
    response = asyncio.run(api._resume_handoff(refund["id"]))
    assert response["pending"] and not response["resumed"]
    assert 1 <= response["retry_after"] <= 300
    detail = sales.get_handoff(refund["id"])
    assert detail["status"] == "running"
    assert 1 <= detail["retry_after"] <= 300
    assert sales.claim_handoff(refund["id"])["claimed_at"] == original["claimed_at"]
    api.graph.aget_state.assert_not_called()


def test_session_busy_resume_releases_own_event_but_keeps_other_session_owner(refund):
    sales.record_refund_decision(refund["id"], "approve", "ok", "staff")
    assert sales.claim_session_turn("handoff-session", "other-owner")
    response = asyncio.run(api._resume_handoff(refund["id"]))
    assert response["pending"] and 1 <= response["retry_after"] <= 300
    detail = sales.get_handoff(refund["id"])
    assert detail["status"] == "pending" and 1 <= detail["retry_after"] <= 300
    assert not sales.claim_session_turn("handoff-session", "new-owner")
    api.graph.aget_state.assert_not_called()


def test_expired_refund_retry_delay_is_zero_and_saved_decision_can_finish(refund, monkeypatch):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(sales, "_now", lambda: now)
    sales.record_refund_decision(refund["id"], "approve", "ok", "staff")
    sales.claim_handoff(refund["id"])
    sales.claim_session_turn("handoff-session", "dead-owner")
    now += timedelta(seconds=301)
    assert sales.get_handoff(refund["id"])["retry_after"] == 0
    response = asyncio.run(api._resume_handoff(refund["id"]))
    assert response["resumed"] and not response["pending"]
    assert sales.get_handoff(refund["id"])["status"] == "done"
    assert sales.get_handoff(refund["id"])["retry_after"] == 0
    assert len(sales.list_refund_actions(refund["id"])) == 1
