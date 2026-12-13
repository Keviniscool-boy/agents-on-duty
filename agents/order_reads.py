"""Recognize explicit read-only order commands shared by routing and execution."""

import re


def order_read_command(message: str) -> tuple[str, str] | None:
    # Match the whole command: mixed intents, negation and policy questions stay
    # on the existing agent path rather than being silently reduced to a read.
    text = (message or "").strip().strip("。！？!?，, ")
    if re.fullmatch(r"(?:请|请帮我|帮我|麻烦)?(?:查询|查看|查一下|查)?我的订单(?:列表)?", text):
        return "order_list", ""
    match = re.fullmatch(
        r"(?:请|请帮我|帮我|麻烦)?(?:查询|查看|查一下|查)?\s*"
        r"(?:订单号?|物流|订单状态)?\s*[:：]?\s*"
        r"((?:DEMO-[A-Za-z0-9]+-\d+|ORD[-_][A-Za-z0-9_-]+))"
        r"\s*(?:的)?(?:状态(?:和物流|及物流)?|物流)?",
        text, re.IGNORECASE,
    )
    if match:
        return "order_query", match[1]
    return None
