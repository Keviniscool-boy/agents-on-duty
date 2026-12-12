"""Cancellation must not strand a refund lease or let its writes outlive its guards."""
import asyncio
from contextlib import closing
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anyio
import pytest

import api.main as api
import auth.database as auth
from storage import after_sales as sales


class DelayedOperation:
    def __init__(self, function):
        self.function = function
        self.entered = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()

    def __call__(self, *args, **kwargs):
        self.entered.set()
        try:
            assert self.release.wait(3), "test did not release storage worker"
            return self.function(*args, **kwargs)
        finally:
            self.finished.set()


@pytest.fixture
def refund(tmp_path, monkeypatch):
    monkeypatch.setenv("AFTER_SALES_DB_PATH", str(tmp_path / "after_sales.sqlite3"))
    monkeypatch.setattr(auth, "DATABASE_PATH", tmp_path / "auth.sqlite3")
    auth.init_database()
    auth.save_session_owner("handoff-session", "fixture-user")
    order = next(item for item in sales.list_orders("fixture-user") if item["status"] == "delivered")
    item = sales.apply_refund("fixture-user", order["order_id"], "商品有划痕", "fixture-request", "handoff-session")
    assert item["status"] == "pending_review", item
    values = {
        "user_id": "fixture-user", "pending_handoff": {"refund_id": item["id"]},
        "handoff_decision": {"action": "approve"}, "final_response": "模拟退款审批已完成。",
    }
    graph = SimpleNamespace(
        aget_state=AsyncMock(return_value=SimpleNamespace(values=values, tasks=[], next=())),
        ainvoke=AsyncMock(return_value=values),
    )
    monkeypatch.setattr(api, "graph", graph)
    return item


def assert_session_unlocked():
    with closing(sales._connect()) as connection:
        assert connection.execute("SELECT COUNT(*) FROM session_turn_locks").fetchone()[0] == 0


async def cancel_at_worker(operation, delayed, mode, *, allow_shielded=False):
    scopes = []
    async def run():
        if mode == "anyio":
            with anyio.CancelScope() as scope:
                scopes.append(scope)
                await operation()
            assert scope.cancel_called if allow_shielded else scope.cancelled_caught
        else:
            await operation()
    task = asyncio.create_task(run())
    try:
        assert await asyncio.to_thread(delayed.entered.wait, 1)
        if mode == "anyio":
            scopes[0].cancel()
        else:
            task.cancel()
        await asyncio.sleep(0)
        if mode == "repeated":
            task.cancel()
            await asyncio.sleep(0)
        assert not task.done(), "caller exited while its storage operation could still commit"
    finally:
        delayed.release.set()
        if mode == "anyio":
            await task
        else:
            with pytest.raises(asyncio.CancelledError):
                await task
        assert await asyncio.to_thread(delayed.finished.wait, 1)


@pytest.mark.parametrize("mode", ["native", "repeated", "anyio"])
@pytest.mark.parametrize("stage", ["claim-event", "claim-session", "finish"])
def test_cancelled_resume_drains_worker_and_releases_its_guards(refund, monkeypatch, stage, mode):
    decision = sales.record_refund_decision(refund["id"], "approve", "ok", "staff")
    assert decision["status"] == "approved"
    function = {"claim-event": "claim_handoff", "claim-session": "claim_session_turn", "finish": "finish_handoff"}[stage]
    delayed = DelayedOperation(getattr(api, function))
    monkeypatch.setattr(api, function, delayed)
    asyncio.run(cancel_at_worker(lambda: api._resume_handoff(refund["id"]), delayed, mode))
    assert_session_unlocked()
    assert sales.get_handoff(refund["id"])["status"] == ("done" if stage == "finish" else "pending")
    with closing(sales._connect()) as connection:
        assert connection.execute("SELECT failure_count FROM handoff_outbox").fetchone()[0] == (0 if stage == "finish" else 1)
    # Cancellation does not erase the approval; retry and replay publish one notice.
    assert sales.get_refund_review(refund["id"])["status"] == "approved"
    assert asyncio.run(api._resume_handoff(refund["id"]))["resumed"] is True
    assert asyncio.run(api._resume_handoff(refund["id"]))["resumed"] is True
    assert len(sales.list_refund_actions(refund["id"])) == 1
    assert len(sales.list_handoff_messages("handoff-session", "fixture-user")) == 1


@pytest.mark.parametrize("mode", ["native", "repeated", "anyio"])
@pytest.mark.parametrize("stage", ["release-session", "release-event"])
def test_cancellation_during_cleanup_finishes_both_guard_releases(refund, monkeypatch, stage, mode):
    sales.record_refund_decision(refund["id"], "approve", "ok", "staff")
    # Force a validation error after both leases have been acquired.
    api.graph.aget_state.return_value.values["user_id"] = "different-owner"
    function = "release_session_turn" if stage == "release-session" else "release_handoff"
    delayed = DelayedOperation(getattr(api, function))
    monkeypatch.setattr(api, function, delayed)
    asyncio.run(cancel_at_worker(lambda: api._resume_handoff(refund["id"]), delayed, mode, allow_shielded=True))
    assert_session_unlocked()
    assert sales.get_handoff(refund["id"])["status"] == "pending"
    with closing(sales._connect()) as connection:
        assert connection.execute("SELECT failure_count FROM handoff_outbox").fetchone()[0] == 1


def test_busy_resume_does_not_release_someone_elses_outbox_lease(refund):
    sales.record_refund_decision(refund["id"], "approve", "ok", "staff")
    event = sales.claim_handoff(refund["id"])
    assert sales.claim_session_turn("handoff-session", "other-request")
    result = asyncio.run(api._resume_handoff(refund["id"]))
    assert 1 <= result.pop("retry_after") <= 300
    assert result == {"resumed": False, "response": "", "pending": True}
    with closing(sales._connect()) as connection:
        row = connection.execute("SELECT status,claimed_at,failure_count FROM handoff_outbox").fetchone()
        assert tuple(row) == ("running", event["claimed_at"], 0)
        assert connection.execute("SELECT token FROM session_turn_locks").fetchone()[0] == "other-request"


def test_busy_session_releases_only_the_current_outbox_claim(refund):
    sales.record_refund_decision(refund["id"], "approve", "ok", "staff")
    assert sales.claim_session_turn("handoff-session", "other-request")
    assert asyncio.run(api._resume_handoff(refund["id"]))["pending"] is True
    with closing(sales._connect()) as connection:
        assert connection.execute("SELECT token FROM session_turn_locks").fetchone()[0] == "other-request"
        assert tuple(connection.execute("SELECT status,claimed_at,failure_count FROM handoff_outbox").fetchone()) == ("pending", None, 1)


@pytest.mark.parametrize("mode", ["native", "repeated", "anyio"])
def test_cancel_during_graph_resume_releases_outbox_for_immediate_retry(refund, mode):
    sales.record_refund_decision(refund["id"], "approve", "ok", "staff")
    entered = asyncio.Event()
    state = api.graph.aget_state.return_value
    state.next = ("finish",)
    async def invoke(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()
    api.graph.ainvoke.side_effect = invoke
    async def exercise():
        scopes = []
        async def call():
            if mode == "anyio":
                with anyio.CancelScope() as scope:
                    scopes.append(scope)
                    await api._resume_handoff(refund["id"])
                assert scope.cancelled_caught
            else:
                await api._resume_handoff(refund["id"])
        task = asyncio.create_task(call())
        await asyncio.wait_for(entered.wait(), 1)
        if mode == "anyio":
            scopes[0].cancel()
            await task
        else:
            task.cancel()
            if mode == "repeated":
                await asyncio.sleep(0)
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    asyncio.run(exercise())
    assert_session_unlocked()
    assert sales.get_handoff(refund["id"])["status"] == "pending"
    state.next = ()
    assert asyncio.run(api._resume_handoff(refund["id"]))["resumed"] is True
    assert len(sales.list_handoff_messages("handoff-session", "fixture-user")) == 1


@pytest.mark.parametrize("mode", ["native", "repeated", "anyio"])
def test_cancelled_preparation_cleans_up_late_session_acquisition(refund, monkeypatch, mode):
    delayed = DelayedOperation(api.claim_session_turn)
    monkeypatch.setattr(api, "claim_session_turn", delayed)
    asyncio.run(cancel_at_worker(lambda: api.retry_handoff_preparation(refund["id"], {"id": "staff"}), delayed, mode))
    assert_session_unlocked()


def test_saved_graph_result_survives_cancellation_and_checkpoint_reopen(refund, monkeypatch, tmp_path):
    from langchain_core.messages import HumanMessage
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
    from agents.supervisor import create_supervisor_graph

    class NoModel:
        async def ainvoke(self, *args, **kwargs):
            raise AssertionError("fixed approval/recovery must not call a model")

    config = {"configurable": {"thread_id": "handoff-session"}}
    initial = {
        "messages": [HumanMessage(content="申请退款")], "user_id": "fixture-user",
        "session_id": "handoff-session", "intent": "ticket_handler", "current_agent": "ticket_handler",
        "final_response": "申请等待人工审核。", "compliance_passed": False,
        "compliance_reason": "", "compliance_retries": 0, "sub_results": {},
        "pending_handoff": {"refund_id": refund["id"], "order_id": refund["order_id"], "ticket_id": refund["ticket_id"]},
        "handoff_decision": {},
    }
    path = str(tmp_path / "resume-checkpoint.sqlite3")

    async def exercise():
        async with AsyncSqliteSaver.from_conn_string(path) as saver:
            graph = create_supervisor_graph(NoModel(), None, None, None, checkpointer=saver)
            await graph.aupdate_state(config, initial, as_node="ticket_handler")
            assert (await graph.ainvoke(None, config=config)).get("__interrupt__")
            assert sales.record_refund_decision(refund["id"], "approve", "", "staff")["status"] == "approved"
            saved = asyncio.Event()
            class HoldDelivery:
                aget_state = graph.aget_state
                async def ainvoke(self, *args, **kwargs):
                    result = await graph.ainvoke(*args, **kwargs)
                    saved.set()
                    await asyncio.Event().wait()
                    return result
            monkeypatch.setattr(api, "graph", HoldDelivery())
            task = asyncio.create_task(api._resume_handoff(refund["id"]))
            await asyncio.wait_for(saved.wait(), 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert_session_unlocked()
            assert sales.get_handoff(refund["id"])["status"] == "pending"
            assert (await graph.aget_state(config)).next == ()
        # A new connection/graph recovers the committed answer, without replaying nodes.
        async with AsyncSqliteSaver.from_conn_string(path) as saver:
            graph = create_supervisor_graph(NoModel(), None, None, None, checkpointer=saver)
            monkeypatch.setattr(api, "graph", graph)
            result = await api._resume_handoff(refund["id"])
            assert result["resumed"] is True and result["response"]
            assert (await api._resume_handoff(refund["id"])) == result
            assert_session_unlocked()
            assert sales.get_handoff(refund["id"])["status"] == "done"
            assert len(sales.list_refund_actions(refund["id"])) == 1
            assert len(sales.list_handoff_messages("handoff-session", "fixture-user")) == 1
    asyncio.run(exercise())
