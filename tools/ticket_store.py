"""MCP Server 与本地备用工具共享的工单幂等存储。"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path


STORE_PATH = Path(__file__).resolve().parents[1] / "data" / "ticket_idempotency.sqlite3"


class TicketConflict(ValueError):
    """工单已被他人认领或当前状态不允许操作。"""


def _normalize_ticket(ticket: dict) -> dict:
    # 兼容旧版处理中工单：已有处理人继续负责，不能被新版直接抢走。
    if "assigned_to_id" not in ticket:
        owned = ticket.get("status") in {"processing", "resolved"}
        ticket["assigned_to_id"] = ticket.get("handled_by_id", "") if owned else ""
        ticket["assigned_to"] = ticket.get("handled_by", "") if owned else ""
    ticket.setdefault("assigned_to", "")
    ticket.setdefault("claimed_at", "")
    return ticket


def _find_ticket(connection, ticket_id: str):
    for key, raw in connection.execute("SELECT idempotency_key, result_json FROM ticket_idempotency"):
        ticket = json.loads(raw)
        if ticket.get("ticket_id") == ticket_id:
            return key, _normalize_ticket(ticket)
    return None, None


def _require_owner(ticket: dict, operator_id: str) -> None:
    if ticket.get("status") != "processing":
        raise TicketConflict("请先认领待处理工单；已解决工单不能继续操作")
    if not operator_id or ticket.get("assigned_to_id") != operator_id:
        raise TicketConflict("工单由其他客服负责，请刷新队列查看最新负责人")


def _connect() -> sqlite3.Connection:
    STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(STORE_PATH)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS ticket_idempotency (
            idempotency_key TEXT PRIMARY KEY,
            result_json TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS ticket_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id TEXT NOT NULL,
            sender_role TEXT NOT NULL CHECK(sender_role IN ('user', 'agent')),
            sender_name TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_ticket_messages_ticket ON ticket_messages(ticket_id, id)"
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS ticket_actions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id TEXT NOT NULL,
            action TEXT NOT NULL, operator_id TEXT NOT NULL, operator TEXT NOT NULL,
            previous_owner_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
        )"""
    )
    connection.execute("CREATE INDEX IF NOT EXISTS idx_ticket_actions_ticket ON ticket_actions(ticket_id, id)")
    return connection


def create_or_get_ticket(
    *,
    title: str,
    description: str,
    priority: str = "medium",
    category: str = "general",
    idempotency_key: str = "",
    user_id: str = "",
    session_id: str = "",
    username: str = "",
) -> dict:
    """使用唯一幂等键创建工单，重复请求返回第一次结果。"""
    key = idempotency_key or str(uuid.uuid4())
    result = {
        "ticket_id": f"TK-{uuid.uuid4().hex[:8].upper()}",
        "title": title,
        "description": description,
        "status": "pending",
        "priority": priority,
        "category": category,
        "idempotency_key": key,
        "user_id": user_id,
        "username": username,
        "session_id": session_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "assigned_to_id": "",
        "assigned_to": "",
        "claimed_at": "",
    }

    connection = _connect()
    try:
        row = connection.execute(
            "SELECT result_json FROM ticket_idempotency WHERE idempotency_key = ?",
            (key,),
        ).fetchone()
        if row:
            return {**_normalize_ticket(json.loads(row[0])), "reused": True}

        connection.execute(
            "INSERT INTO ticket_idempotency (idempotency_key, result_json) VALUES (?, ?)",
            (key, json.dumps(result, ensure_ascii=False)),
        )
        connection.commit()
        return result
    except sqlite3.IntegrityError:
        connection.rollback()
        row = connection.execute(
            "SELECT result_json FROM ticket_idempotency WHERE idempotency_key = ?",
            (key,),
        ).fetchone()
        if not row:
            raise
        return {**_normalize_ticket(json.loads(row[0])), "reused": True}
    finally:
        connection.close()


def list_tickets(limit: int = 100, offset: int = 0, status: str = "") -> list[dict]:
    """返回已存的全部工单，兼容缺少元数据的历史记录。"""
    connection = _connect()
    try:
        rows = connection.execute(
            "SELECT result_json FROM ticket_idempotency"
        ).fetchall()
        tickets = [_normalize_ticket(json.loads(row[0])) for row in rows]
        if status:
            tickets = [
                ticket
                for ticket in tickets
                if ticket.get("status", "created") == status
            ]
        tickets.sort(key=lambda ticket: ticket.get("created_at", ""), reverse=True)
        return tickets[offset : offset + limit]
    finally:
        connection.close()


def list_user_tickets(user_id: str, limit: int = 20, offset: int = 0) -> dict:
    """返回指定用户自己的工单，新的在前（跨用户隔离）。"""
    connection = _connect()
    try:
        rows = connection.execute(
            "SELECT result_json FROM ticket_idempotency"
        ).fetchall()
        tickets = []
        for row in rows:
            ticket = _normalize_ticket(json.loads(row[0]))
            if ticket.get("user_id") == user_id:
                tickets.append(ticket)
        tickets.sort(key=lambda ticket: ticket.get("created_at", ""), reverse=True)
        return {
            "tickets": tickets[offset : offset + limit],
            "total": len(tickets),
        }
    finally:
        connection.close()


def update_ticket_status(
    ticket_id: str,
    status: str,
    operator_id: str,
    operator: str,
) -> dict | None:
    """processing 为原子认领；resolved 仅当前负责人可执行。"""
    if status not in {"processing", "resolved"} or not operator_id:
        raise ValueError("工单操作或客服身份无效")
    return _change_assignment(ticket_id, status, operator_id, operator)


def release_ticket(ticket_id: str, operator_id: str, operator: str, *, is_admin: bool = False) -> dict | None:
    """负责人可释放自己的工单，管理员可释放其他人的工单。"""
    if not operator_id:
        raise ValueError("客服身份无效")
    return _change_assignment(ticket_id, "release", operator_id, operator, is_admin=is_admin)


def _change_assignment(ticket_id, action, operator_id, operator, *, is_admin=False):
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        key, ticket = _find_ticket(connection, ticket_id)
        if ticket is None:
            connection.rollback()
            return None
        previous_owner = ticket.get("assigned_to_id", "")
        status = ticket.get("status", "created")
        now = datetime.now(timezone.utc).isoformat()
        if action == "processing":
            if status == "processing" and previous_owner == operator_id:
                connection.rollback()
                return ticket
            if status not in {"pending", "created", "processing"} or previous_owner:
                raise TicketConflict("工单已被认领或已解决，请刷新队列")
            ticket.update(status="processing", assigned_to_id=operator_id, assigned_to=operator, claimed_at=now)
            recorded_action = "claim"
        elif action == "release":
            if status in {"pending", "created"} and not previous_owner:
                connection.rollback()
                return ticket
            if status != "processing":
                raise TicketConflict("已解决工单不能释放")
            if not is_admin:
                _require_owner(ticket, operator_id)
            ticket.update(status="pending", assigned_to_id="", assigned_to="", claimed_at="")
            recorded_action = "release"
        else:
            if status == "resolved" and previous_owner == operator_id:
                connection.rollback()
                return ticket
            _require_owner(ticket, operator_id)
            ticket["status"] = "resolved"
            recorded_action = "resolve"
        ticket.update(updated_at=now, handled_by_id=operator_id, handled_by=operator)
        connection.execute(
            "UPDATE ticket_idempotency SET result_json = ? WHERE idempotency_key = ?",
            (json.dumps(ticket, ensure_ascii=False), key),
        )
        connection.execute(
            "INSERT INTO ticket_actions (ticket_id, action, operator_id, operator, previous_owner_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (ticket_id, recorded_action, operator_id, operator, previous_owner, now),
        )
        connection.commit()
        return ticket
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def get_ticket(ticket_id: str) -> dict | None:
    """按工单号取单条工单记录；不存在返回 None。"""
    connection = _connect()
    try:
        _, ticket = _find_ticket(connection, ticket_id)
        return ticket
    finally:
        connection.close()


def add_ticket_message(
    ticket_id: str,
    sender_role: str,
    content: str,
    sender_name: str = "",
    *,
    operator_id: str = "",
) -> dict | None:
    """向工单追加一条对话消息；工单不存在时返回 None。"""
    content = (content or "").strip()
    if not content or len(content) > 2000:
        raise ValueError("消息内容须为 1-2000 字")
    if sender_role not in {"user", "agent"}:
        raise ValueError("sender_role 只能是 user 或 agent")
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        _, ticket = _find_ticket(connection, ticket_id)
        if ticket is None:
            connection.rollback()
            return None
        if ticket.get("status") == "resolved":
            raise TicketConflict("工单已解决，仅供查看；如需协助，请在新会话中转人工")
        if sender_role == "agent":
            _require_owner(ticket, operator_id)
        created_at = datetime.now(timezone.utc).isoformat()
        cursor = connection.execute(
            "INSERT INTO ticket_messages (ticket_id, sender_role, sender_name, content, created_at) VALUES (?, ?, ?, ?, ?)",
            (ticket_id, sender_role, sender_name, content, created_at),
        )
        connection.commit()
        return {
            "id": cursor.lastrowid,
            "ticket_id": ticket_id,
            "sender_role": sender_role,
            "sender_name": sender_name,
            "content": content,
            "created_at": created_at,
        }
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def list_ticket_messages(ticket_id: str, limit: int = 100) -> list[dict]:
    """按时间正序返回工单对话（默认最近 100 条）。"""
    connection = _connect()
    try:
        rows = connection.execute(
            "SELECT id, sender_role, sender_name, content, created_at FROM ticket_messages WHERE ticket_id = ? ORDER BY id DESC LIMIT ?",
            (ticket_id, limit),
        ).fetchall()
        return [
            {
                "id": row[0],
                "ticket_id": ticket_id,
                "sender_role": row[1],
                "sender_name": row[2],
                "content": row[3],
                "created_at": row[4],
            }
            for row in reversed(rows)
        ]
    finally:
        connection.close()


def list_ticket_actions(ticket_id: str, limit: int = 100) -> list[dict]:
    """认领、释放、结单与状态修改在同一事务留痕，按发生顺序返回。"""
    connection = _connect()
    try:
        rows = connection.execute(
            "SELECT id, action, operator_id, operator, previous_owner_id, created_at FROM ticket_actions WHERE ticket_id=? ORDER BY id DESC LIMIT ?",
            (ticket_id, limit),
        ).fetchall()
        return [dict(zip(("id", "action", "operator_id", "operator", "previous_owner_id", "created_at"), row)) for row in reversed(rows)]
    finally:
        connection.close()
