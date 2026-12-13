"""Isolated reception fixture. Never run against a daily/production database."""
import argparse
import asyncio
import json
import os
from pathlib import Path
from uuid import uuid4


def main():
    if os.getenv("MYSQL_HOST") != "aod-reception-mysql":
        raise SystemExit("Requires the isolated aod-reception-mysql host")
    parser = argparse.ArgumentParser()
    parser.add_argument("--tickets", type=int, default=5000)
    parser.add_argument("--refunds", type=int, default=1000)
    args = parser.parse_args()
    if not 1 <= args.tickets <= 10000 or not 1 <= args.refunds <= 5000:
        raise SystemExit("Fixture sizes outside the acceptance limits")

    from auth.database import get_user_by_username, save_session_owner
    from storage.after_sales import apply_refund, list_orders
    from storage.mysql_store import MySQLStore
    from tools.ticket_store import create_or_get_ticket, add_ticket_message
    from agents.supervisor import CHECKPOINT_PATH, create_supervisor_graph
    from langchain_core.messages import HumanMessage
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    user = dict(get_user_by_username("reception_customer"))
    run = uuid4().hex
    tickets, refunds = [], []
    for index in range(args.tickets):
        ticket = create_or_get_ticket(title="Capacity fixture", description="Isolated synthetic request",
            user_id=user["id"], username=user["username"], idempotency_key=f"bulk:{run}:{index}")
        tickets.append(ticket["ticket_id"])
        if (index + 1) % 1000 == 0:
            print(f"Seeded {index + 1} tickets", flush=True)
    for index in range(args.refunds):
        bulk_user = f"bulk-{run}-{index}"
        order = list_orders(bulk_user)[0]
        refund = apply_refund(bulk_user, order["order_id"], "Isolated quality issue", str(index), application_type="quality_issue")
        assert "error" not in refund, refund
        refunds.append(refund["id"])
        if (index + 1) % 250 == 0:
            print(f"Seeded {index + 1} refunds", flush=True)
    for index in range(1000):
        add_ticket_message(tickets[0], "user", f"Capacity message {index}", user["username"], operator_id=user["id"], message_id=f"bulk-{index}")

    # Prepare a real persisted interrupt at the business seam. No model is
    # involved in constructing the fixture or in the fixed approval response.
    session = "reception-review-" + run
    save_session_owner(session, user["id"])
    order = list_orders(user["id"])[0]
    refund = apply_refund(user["id"], order["order_id"], "Restart verification", run, session_id=session, application_type="quality_issue")
    assert "error" not in refund, refund
    store = MySQLStore()
    try:
        store.add_message(session, user["id"], {"role": "user", "content": "申请退款，验证重启后的人工审核。"})
    finally:
        store.close()

    class NoModel:
        async def ainvoke(self, *args, **kwargs):
            raise AssertionError("The fixture must not call a model")

    async def pause():
        async with AsyncSqliteSaver.from_conn_string(str(CHECKPOINT_PATH)) as saver:
            graph = create_supervisor_graph(NoModel(), None, None, None, checkpointer=saver)
            config = {"configurable": {"thread_id": session}}
            await graph.aupdate_state(config, {
                "messages": [HumanMessage(content="申请退款")], "user_id": user["id"],
                "session_id": session, "intent": "ticket_handler", "current_agent": "ticket_handler",
                "final_response": "申请等待人工审核。", "compliance_passed": False,
                "compliance_reason": "", "compliance_retries": 0, "sub_results": {},
                "pending_handoff": {"refund_id": refund["id"], "order_id": refund["order_id"], "ticket_id": refund["ticket_id"]},
                "handoff_decision": {},
            }, as_node="ticket_handler")
            assert (await graph.ainvoke(None, config=config)).get("__interrupt__")
    asyncio.run(pause())
    Path("/tmp/reception-fixture.json").write_text(json.dumps({
        "tickets": tickets, "refunds": refunds, "message_ticket": tickets[0],
        "review_id": refund["id"], "review_session": session,
    }), encoding="utf-8")
    print("Fixture ready: persisted human-review interrupt, tickets, refunds and messages", flush=True)


if __name__ == "__main__":
    main()
