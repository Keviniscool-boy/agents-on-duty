"""MCP Server 与本地备用工具共享的工单幂等存储。"""

from __future__ import annotations

import json
import base64
import binascii
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path


STORE_PATH = Path(__file__).resolve().parents[1] / "data" / "ticket_idempotency.sqlite3"
_CREATED = "COALESCE(json_extract(result_json, '$.created_at'), '')"
_USER = "COALESCE(json_extract(result_json, '$.user_id'), '')"
_STATUS = "CASE WHEN COALESCE(json_extract(result_json, '$.status'), 'created') IN ('pending', 'created') THEN 'pending' ELSE json_extract(result_json, '$.status') END"
_OWNER = "CASE WHEN json_type(result_json, '$.assigned_to_id') IS NULL THEN CASE WHEN json_extract(result_json, '$.status') IN ('processing', 'resolved') THEN COALESCE(json_extract(result_json, '$.handled_by_id'), '') ELSE '' END ELSE COALESCE(json_extract(result_json, '$.assigned_to_id'), '') END"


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
    row = connection.execute(
        "SELECT idempotency_key, result_json FROM ticket_idempotency WHERE json_extract(result_json, '$.ticket_id') = ?",
        (ticket_id,),
    ).fetchone()
    if row:
        return row[0], _normalize_ticket(json.loads(row[1]))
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
        "CREATE INDEX IF NOT EXISTS idx_ticket_messages_role ON ticket_messages(ticket_id, sender_role, id)"
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS ticket_actions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id TEXT NOT NULL,
            action TEXT NOT NULL, operator_id TEXT NOT NULL, operator TEXT NOT NULL,
            previous_owner_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
        )"""
    )
    connection.execute("CREATE INDEX IF NOT EXISTS idx_ticket_actions_ticket ON ticket_actions(ticket_id, id)")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS ticket_message_requests (
            ticket_id TEXT NOT NULL, sender_role TEXT NOT NULL, sender_id TEXT NOT NULL,
            message_id TEXT NOT NULL, message_row_id INTEGER NOT NULL UNIQUE,
            PRIMARY KEY (ticket_id, sender_role, sender_id, message_id)
        )"""
    )
    # 表达式索引直接覆盖旧 JSON 数据，无需改写既有工单或复制一份状态。
    for name, expression in (
        ("identity", "json_extract(result_json, '$.ticket_id')"),
        ("created", f"{_CREATED} DESC, idempotency_key DESC"),
        ("user", f"{_USER}, {_CREATED} DESC, idempotency_key DESC"),
        ("session", f"{_USER}, json_extract(result_json, '$.session_id'), json_extract(result_json, '$.category'), {_CREATED} DESC, idempotency_key DESC"),
        ("status", f"{_STATUS}, {_CREATED} DESC, idempotency_key DESC"),
        ("owner", f"{_OWNER}, {_CREATED} DESC, idempotency_key DESC"),
    ):
        connection.execute(f"CREATE INDEX IF NOT EXISTS idx_ticket_page_{name} ON ticket_idempotency({expression})")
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
        where = " WHERE COALESCE(json_extract(result_json, '$.status'), 'created') = ?" if status else ""
        rows = connection.execute(
            "SELECT result_json FROM ticket_idempotency" + where + f" ORDER BY {_CREATED} DESC, idempotency_key DESC LIMIT ? OFFSET ?",
            (*((status,) if status else ()), limit, offset),
        ).fetchall()
        tickets = [_normalize_ticket(json.loads(row[0])) for row in rows]
        return tickets
    finally:
        connection.close()


def list_user_tickets(user_id: str, limit: int = 20, offset: int = 0) -> dict:
    """返回指定用户自己的工单，新的在前（跨用户隔离）。"""
    connection = _connect()
    try:
        rows = connection.execute(
            f"SELECT result_json FROM ticket_idempotency WHERE {_USER} = ? ORDER BY {_CREATED} DESC, idempotency_key DESC LIMIT ? OFFSET ?",
            (user_id, limit, offset),
        ).fetchall()
        return {
            "tickets": [_normalize_ticket(json.loads(row[0])) for row in rows],
            "total": connection.execute(f"SELECT COUNT(*) FROM ticket_idempotency WHERE {_USER} = ?", (user_id,)).fetchone()[0],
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
    message_id: str = "",
) -> dict | None:
    """向工单追加一条对话消息；工单不存在时返回 None。"""
    content = (content or "").strip()
    if not content or len(content) > 2000:
        raise ValueError("消息内容须为 1-2000 字")
    if sender_role not in {"user", "agent"}:
        raise ValueError("sender_role 只能是 user 或 agent")
    if message_id and not operator_id:
        raise ValueError("带编号的消息必须有认证发送者")
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        _, ticket = _find_ticket(connection, ticket_id)
        if ticket is None:
            connection.rollback()
            return None
        if message_id:
            saved = connection.execute(
                "SELECT m.id, m.sender_role, m.sender_name, m.content, m.created_at, r.message_id FROM ticket_message_requests r JOIN ticket_messages m ON m.id=r.message_row_id WHERE r.ticket_id=? AND r.sender_role=? AND r.sender_id=? AND r.message_id=?",
                (ticket_id, sender_role, operator_id, message_id),
            ).fetchone()
            if saved:
                if saved[3] != content:
                    raise TicketConflict("同一消息编号不能修改原文")
                connection.rollback()
                return _message_dict(ticket_id, saved)
        if ticket.get("status") == "resolved":
            raise TicketConflict("工单已解决，仅供查看；如需协助，请在新会话中转人工")
        if sender_role == "agent":
            _require_owner(ticket, operator_id)
        created_at = datetime.now(timezone.utc).isoformat()
        cursor = connection.execute(
            "INSERT INTO ticket_messages (ticket_id, sender_role, sender_name, content, created_at) VALUES (?, ?, ?, ?, ?)",
            (ticket_id, sender_role, sender_name, content, created_at),
        )
        if message_id:
            connection.execute(
                "INSERT INTO ticket_message_requests VALUES (?, ?, ?, ?, ?)",
                (ticket_id, sender_role, operator_id, message_id, cursor.lastrowid),
            )
        connection.commit()
        return _message_dict(ticket_id, (cursor.lastrowid, sender_role, sender_name, content, created_at, message_id))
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
            "SELECT m.id, m.sender_role, m.sender_name, m.content, m.created_at, r.message_id FROM ticket_messages m LEFT JOIN ticket_message_requests r ON r.message_row_id=m.id WHERE m.ticket_id = ? ORDER BY m.id DESC LIMIT ?",
            (ticket_id, limit),
        ).fetchall()
        return [_message_dict(ticket_id, row) for row in reversed(rows)]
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


def read_ticket_actions_page(ticket_id: str, limit: int = 30, *, before: int | None = None, after: int | None = None) -> dict:
    """按追加记录的行号翻页，不因同时间戳或期间新增操作而漏掉旧记录。"""
    if before is not None and after is not None:
        raise ValueError("before 和 after 不能同时使用")
    if not 1 <= limit <= 100 or (before is not None and not 0 < before < 2**63) or (after is not None and not 0 <= after < 2**63):
        raise ValueError("处理记录分页参数无效")
    ascending = after is not None
    boundary = " AND id > ?" if ascending else " AND id < ?" if before is not None else ""
    params = (ticket_id, *((after if ascending else before,) if boundary else ()), limit + 1)
    connection = _connect()
    try:
        rows = connection.execute(
            "SELECT id, action, operator_id, operator, previous_owner_id, created_at FROM ticket_actions WHERE ticket_id=?"
            + boundary + (" ORDER BY id ASC" if ascending else " ORDER BY id DESC") + " LIMIT ?",
            params,
        ).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        cursor = rows[-1][0] if has_more else None
        if not ascending:
            rows.reverse()
        actions = [dict(zip(("id", "action", "operator_id", "operator", "previous_owner_id", "created_at"), row)) for row in rows]
        return {"actions": actions, "has_more": has_more, "next_cursor": cursor}
    finally:
        connection.close()


def _message_dict(ticket_id, row):
    message = dict(zip(("id", "sender_role", "sender_name", "content", "created_at"), row[:5]))
    message["ticket_id"] = ticket_id
    if row[5]:
        message["message_id"] = row[5]
    return message


def read_ticket_messages_page(ticket_id: str, limit: int = 30, *, before: int | None = None, after: int | None = None) -> dict:
    if before is not None and after is not None:
        raise ValueError("before 和 after 不能同时使用")
    if not 1 <= limit <= 100 or (before is not None and not 0 < before < 2**63) or (after is not None and not 0 <= after < 2**63):
        raise ValueError("消息分页参数无效")
    ascending = after is not None
    boundary = " AND m.id > ?" if ascending else " AND m.id < ?" if before is not None else ""
    params = (ticket_id, *((after if ascending else before,) if boundary else ()), limit + 1)
    connection = _connect()
    try:
        rows = connection.execute(
            "SELECT m.id, m.sender_role, m.sender_name, m.content, m.created_at, r.message_id FROM ticket_messages m LEFT JOIN ticket_message_requests r ON r.message_row_id=m.id WHERE m.ticket_id=?"
            + boundary + (" ORDER BY m.id ASC" if ascending else " ORDER BY m.id DESC") + " LIMIT ?", params,
        ).fetchall()
        has_more = len(rows) > limit
        selected = rows[:limit]
        return {
            "messages": [_message_dict(ticket_id, row) for row in (selected if ascending else reversed(selected))],
            "has_more": has_more,
            "next_cursor": selected[-1][0] if has_more else None,
        }
    finally:
        connection.close()


def _attach_latest_replies(connection, tickets):
    """One indexed latest-agent-message lookup per returned ticket, in one query."""
    if not tickets:
        return tickets
    values = ",".join("(?)" for _ in tickets)
    rows = connection.execute(
        f"WITH requested(ticket_id) AS (VALUES {values}) "
        "SELECT m.ticket_id, m.id, m.content, m.sender_name, m.created_at FROM requested r "
        "JOIN ticket_messages m ON m.id = (SELECT id FROM ticket_messages "
        "WHERE ticket_id=r.ticket_id AND sender_role='agent' ORDER BY id DESC LIMIT 1)",
        [ticket["ticket_id"] for ticket in tickets],
    ).fetchall()
    replies = {row[0]: dict(zip(("id", "content", "sender_name", "created_at"), row[1:])) for row in rows}
    return [{**ticket, "latest_reply": replies.get(ticket["ticket_id"])} for ticket in tickets]


def read_ticket_updates(*, user_id: str, ticket_ids: list[str]) -> dict:
    """Only the authenticated customer's requested tickets; no foreign metadata."""
    if not 1 <= len(ticket_ids) <= 100 or any(not isinstance(t, str) or not 1 <= len(t) <= 128 for t in ticket_ids):
        raise ValueError("每次只能查询 1-100 个有效工单编号")
    connection = _connect()
    try:
        connection.execute("BEGIN")
        rows = connection.execute(
            f"SELECT result_json FROM ticket_idempotency WHERE {_USER}=? "
            f"AND json_extract(result_json, '$.ticket_id') IN ({','.join('?' for _ in ticket_ids)})",
            (user_id, *ticket_ids),
        ).fetchall()
        return {"tickets": _attach_latest_replies(connection, [_normalize_ticket(json.loads(row[0])) for row in rows])}
    finally:
        connection.close()


def get_session_handoff(user_id: str, session_id: str) -> dict | None:
    """The latest human-service ticket for this exact owner and conversation."""
    connection = _connect()
    try:
        row = connection.execute(
            "SELECT result_json FROM ticket_idempotency WHERE "
            "json_extract(result_json, '$.user_id') = ? AND "
            "json_extract(result_json, '$.session_id') = ? AND "
            "json_extract(result_json, '$.category') = 'handoff' "
            "ORDER BY " + _CREATED + " DESC, idempotency_key DESC LIMIT 1",
            (user_id, session_id),
        ).fetchone()
        return _normalize_ticket(json.loads(row[0])) if row else None
    finally:
        connection.close()


def read_ticket_page(*, user_id: str | None = None, operator_id: str = "", assignment: str = "all", status: str = "", limit: int = 30, before: str | None = None) -> dict:
    if not 1 <= limit <= 100 or assignment not in {"all", "mine", "unassigned"}:
        raise ValueError("工单分页参数无效")
    if assignment != "all" and not operator_id:
        raise ValueError("负责人筛选需要客服身份")
    scope = [user_id, operator_id, assignment, status]
    where, params = [], []
    if user_id is not None:
        where.append(f"{_USER} = ?")
        params.append(user_id)
    if status:
        where.append(f"({_STATUS}) = ?")
        params.append(status)
    if assignment != "all":
        where.append(f"({_OWNER}) = ?")
        params.append(operator_id if assignment == "mine" else "")
    if before:
        try:
            if len(before) > 4096:
                raise ValueError
            data = json.loads(base64.b64decode(before + "=" * (-len(before) % 4), altchars=b"-_", validate=True))
            created, key = data["k"]
            if data["v"] != 1 or data["scope"] != scope or not isinstance(created, str) or not isinstance(key, str):
                raise ValueError
        except (ValueError, TypeError, KeyError, UnicodeError, binascii.Error) as exc:
            raise ValueError("工单游标无效，请刷新列表") from exc
        where.append(f"({_CREATED}, idempotency_key) < (?, ?)")
        params.extend((created, key))
    connection = _connect()
    try:
        connection.execute("BEGIN")
        rows = connection.execute(
            "SELECT result_json, idempotency_key FROM ticket_idempotency"
            + (" WHERE " + " AND ".join(where) if where else "")
            + f" ORDER BY {_CREATED} DESC, idempotency_key DESC LIMIT ?", (*params, limit + 1),
        ).fetchall()
        has_more = len(rows) > limit
        tickets = [_normalize_ticket(json.loads(row[0])) for row in rows[:limit]]
        if user_id is not None:
            tickets = _attach_latest_replies(connection, tickets)
        cursor = None
        if has_more:
            payload = {"v": 1, "scope": scope, "k": [tickets[-1].get("created_at") or "", rows[limit-1][1]]}
            cursor = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        return {"tickets": tickets, "has_more": has_more, "next_cursor": cursor}
    finally:
        connection.close()
