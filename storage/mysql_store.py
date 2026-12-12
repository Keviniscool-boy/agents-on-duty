"""MySQL 兜底存储层。

保存所有会话上下文（含 user_id、session_id），是 Redis 与进程内
存储全部不可用时的最终保底。应用启动时必须通过 self_check()，
MySQL 连不上则拒绝启动。

设计约定（对应代码审查 A2/A5/A6/A7/A9/A10）：
- 本层所有公开方法的**任何**异常（连接失败、ping 失败、SQL 执行错误）
  都统一转换为 MySQLUnavailableError，调用方据此进入下一级兜底，
  运行时 SQL 错误不会穿透成 500（A2）。
- 每个操作独占一个连接租约；池上限 4，无溢出，取连接最多等 0.5 秒。
  熔断状态更新有锁，连接建立/SQL 执行不持有全局锁；连接失败有限重试。
- save_working_context 为**整体覆盖**语义，调用方负责先读后合并；
  不用 JSON_MERGE_PATCH，避免 null 值静默删键（A5）。
- 跨进程的读-改-写通过 merge_working_context 原子完成
  （事务 + SELECT ... FOR UPDATE，A6/A7）：并发写同一会话的不同
  字段不会相互覆盖，无单写者约束。
"""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from typing import Any, Iterator

import pymysql
from sqlalchemy.pool import QueuePool

from storage.history_order import history_timestamp
from storage.network_policy import MYSQL_IO_SECONDS


class MySQLUnavailableError(RuntimeError):
    """MySQL 自检或访问失败时抛出。调用方捕获后进入下一级兜底。"""


# 连接重试（A10）：瞬时故障退避后重试，减少请求级 MySQL 副本丢失。
_CONNECT_ATTEMPTS = 2
_CONNECT_BACKOFF_SECONDS = (0.1,)
# 合并写死锁重试（A6/A7）：行不存在时的 gap-lock 死锁是预期内的
# 瞬时冲突，MySQL 官方建议重试。
_LOCK_RETRYABLE_ERRORS = {1213, 1205}
_MERGE_RETRY_ATTEMPTS = 3
_MERGE_RETRY_BACKOFF = (0.1, 0.2)
# 熔断冷却（A10 的代价控制）：连接失败后 2 秒内的调用快速失败，
# 避免持续宕机时每个操作都重复支付重试成本。
_CONNECT_COOLDOWN_SECONDS = 2.0
_POOL_SIZE = 4
_POOL_WAIT_SECONDS = 0.5


class MySQLStore:
    def __init__(self):
        self._connect_lock = threading.Lock()
        self._connect_cooldown_until = 0.0
        self._pool = QueuePool(
            self._create_connection,
            pool_size=_POOL_SIZE,
            max_overflow=0,
            timeout=_POOL_WAIT_SECONDS,
        )

    @staticmethod
    def _config() -> dict[str, Any]:
        return {
            "host": os.getenv("MYSQL_HOST", "127.0.0.1"),
            "port": int(os.getenv("MYSQL_PORT", "3306")),
            "user": os.getenv("MYSQL_USER", "smart_cs_app"),
            "password": os.getenv("MYSQL_PASSWORD", ""),
            "database": os.getenv("MYSQL_DATABASE", "smart_cs"),
            "charset": "utf8mb4",
            "autocommit": True,
            "connect_timeout": 5,
            "read_timeout": MYSQL_IO_SECONDS,
            "write_timeout": MYSQL_IO_SECONDS,
        }

    def _create_connection(self) -> pymysql.Connection:
        """Pool creator: bound retries and protect cooldown state without serializing I/O."""
        with self._connect_lock:
            if time.monotonic() < self._connect_cooldown_until:
                raise MySQLUnavailableError("MySQL connect cooldown (recent failure)")
        last_exc: Exception | None = None
        for attempt in range(_CONNECT_ATTEMPTS):
            try:
                connection = pymysql.connect(**self._config())
                with self._connect_lock:
                    self._connect_cooldown_until = 0.0
                return connection
            except Exception as exc:
                last_exc = exc
                if attempt < _CONNECT_ATTEMPTS - 1:
                    time.sleep(_CONNECT_BACKOFF_SECONDS[min(
                        attempt, len(_CONNECT_BACKOFF_SECONDS) - 1
                    )])
        with self._connect_lock:
            self._connect_cooldown_until = time.monotonic() + _CONNECT_COOLDOWN_SECONDS
        raise MySQLUnavailableError(
            f"Cannot connect to MySQL after {_CONNECT_ATTEMPTS} attempts: {last_exc}"
        ) from last_exc

    def _get_conn(self):
        """Checkout a lease; discard stale connections before any business SQL executes."""
        for attempt in range(2):
            connection = None
            try:
                connection = self._pool.connect()
                # Never reconnect inside a transaction or silently replay a statement.
                connection.ping(reconnect=False)
                return connection
            except Exception as exc:
                if connection is not None:
                    connection.invalidate(exc)
                    connection.close()
                    if attempt == 0:
                        continue
                raise MySQLUnavailableError(f"MySQL checkout failed: {exc}") from exc

    @contextmanager
    def _connection(self):
        connection = self._get_conn()
        try:
            yield connection
        except BaseException as exc:
            # Discard uncertain transaction state; never affect another request's lease.
            connection.invalidate(exc)
            raise
        finally:
            connection.close()

    def close(self) -> None:
        """Dispose idle connections after request draining; subsequent startup may reopen."""
        self._pool.dispose()

    @contextmanager
    def _cursor(self) -> Iterator[pymysql.cursors.Cursor]:
        """统一的游标生命周期 + 异常转换（A2 的核心）。

        连接阶段与语句执行阶段的任何异常都转为 MySQLUnavailableError，
        执行期异常丢弃本次连接，下次租约重新取得可用连接。
        """
        try:
            with self._connection() as connection:
                with connection.cursor() as cursor:
                    yield cursor
        except MySQLUnavailableError:
            raise
        except Exception as exc:
            raise MySQLUnavailableError(f"MySQL operation failed: {exc}") from exc

    def self_check(self) -> None:
        """启动自检：连不上 MySQL 直接抛错，由调用方终止启动。

        显式健康探测不适用普通路径的两条限制：
        - 不受连接冷却（熔断）约束——否则先执行的降级用例/操作触发
          冷却后，紧跟的自检会被快速失败误判为不可用（CI 上
          roundtrip 曾因此被误 skip）；
        - 自带 3 次探测重试（0.5s 间隔）——端口转发/服务就绪的瞬时
          抖动不应让门禁误报。
        """
        last_exc: Exception | None = None
        for attempt in range(3):
            with self._connect_lock:
                self._connect_cooldown_until = 0.0
            try:
                with self._cursor() as cursor:
                    cursor.execute("SELECT 1")
                self._init_schema()
                return
            except Exception as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(0.5)
        raise MySQLUnavailableError(
            "MySQL is required but unreachable: "
            f"{self._config()['host']}:{self._config()['port']} - {last_exc}"
        ) from last_exc

    def _init_schema(self) -> None:
        with self._cursor() as cursor:
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS working_memory_context (
                    session_id VARCHAR(64) PRIMARY KEY,
                    user_id VARCHAR(64) NOT NULL DEFAULT '',
                    context_json JSON NOT NULL,
                    updated_at DATETIME NOT NULL
                )
                """
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS working_memory_history (
                    id BIGINT AUTO_INCREMENT PRIMARY KEY,
                    session_id VARCHAR(64) NOT NULL,
                    user_id VARCHAR(64) NOT NULL DEFAULT '',
                    entry_json JSON NOT NULL,
                    created_at DATETIME NOT NULL,
                    INDEX idx_wm_session (session_id, id)
                )
                """
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS short_term_messages (
                    id BIGINT AUTO_INCREMENT PRIMARY KEY,
                    session_id VARCHAR(64) NOT NULL,
                    user_id VARCHAR(64) NOT NULL DEFAULT '',
                    role VARCHAR(16) NOT NULL,
                    content MEDIUMTEXT NOT NULL,
                    created_at DATETIME NOT NULL,
                    INDEX idx_stm_session (session_id, id)
                )
                """
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_turns (
                    session_id VARCHAR(64) NOT NULL,
                    message_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
                    user_id VARCHAR(64) NOT NULL,
                    content MEDIUMTEXT NOT NULL,
                    status VARCHAR(16) NOT NULL DEFAULT 'pending',
                    user_row_id BIGINT NULL,
                    assistant_row_id BIGINT NULL,
                    response_json JSON NULL,
                    PRIMARY KEY (session_id, message_id),
                    UNIQUE KEY idx_turn_user_row (user_row_id),
                    UNIQUE KEY idx_turn_assistant_row (assistant_row_id)
                )
                """
            )

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    # ---------- 工作记忆 ----------

    def save_working_context(
        self,
        session_id: str,
        user_id: str,
        context: dict[str, Any],
    ) -> None:
        """整体覆盖写入（A5）：调用方先 load 合并后再调本方法。

        不使用 JSON_MERGE_PATCH——null 值会被静默删键；覆盖语义下
        null 作为普通值存储，空值语义由调用方决定。
        并发约束：同一会话单写者（A6/A7，见模块 docstring）。
        """
        with self._cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO working_memory_context
                    (session_id, user_id, context_json, updated_at)
                VALUES (%s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    user_id = VALUES(user_id),
                    context_json = VALUES(context_json),
                    updated_at = VALUES(updated_at)
                """,
                (
                    session_id,
                    user_id,
                    json.dumps(context, ensure_ascii=False),
                    self._now(),
                ),
            )

    def merge_working_context(
        self,
        session_id: str,
        user_id: str,
        data: dict[str, Any],
    ) -> dict[str, Any]:
        """原子读-改-写（A6/A7）：事务 + SELECT ... FOR UPDATE。

        在行锁保护下读取基线、合并写入并提交——并发写同一会话的
        不同字段不会相互覆盖（丢失更新），移除"同会话单写者"约束。
        合并语义与调用方（working_memory.update）一致：dict 级
        键覆盖，键与键之间互不影响。

        并发首次写入同一会话时，行不存在会触发 InnoDB gap-lock
        死锁（错误码 1213/1205）——按 MySQL 官方建议做退避重试，
        重试耗尽才转为 MySQLUnavailableError 交由调用方降级。
        """
        last_exc: Exception | None = None
        for attempt in range(_MERGE_RETRY_ATTEMPTS):
            try:
                return self._merge_working_context_once(session_id, user_id, data)
            except pymysql.err.OperationalError as exc:
                if exc.args and exc.args[0] in _LOCK_RETRYABLE_ERRORS:
                    last_exc = exc
                    time.sleep(
                        _MERGE_RETRY_BACKOFF[
                            min(attempt, len(_MERGE_RETRY_BACKOFF) - 1)
                        ]
                    )
                else:
                    raise MySQLUnavailableError(f"MySQL merge failed: {exc}") from exc
            except Exception as exc:
                raise MySQLUnavailableError(f"MySQL merge failed: {exc}") from exc
        raise MySQLUnavailableError(
            f"MySQL merge failed after {_MERGE_RETRY_ATTEMPTS} attempts: {last_exc}"
        ) from last_exc

    def _merge_working_context_once(
        self,
        session_id: str,
        user_id: str,
        data: dict[str, Any],
    ) -> dict[str, Any]:
        with self._connection() as conn:
            try:
                conn.begin()
                with conn.cursor() as cursor:
                    cursor.execute(
                        "SELECT context_json FROM working_memory_context "
                        "WHERE session_id = %s FOR UPDATE",
                        (session_id,),
                    )
                    row = cursor.fetchone()
                    base = json.loads(row[0]) if row else {}
                    merged = {**base, **data}
                    cursor.execute(
                        """
                        INSERT INTO working_memory_context
                            (session_id, user_id, context_json, updated_at)
                        VALUES (%s, %s, %s, %s)
                        ON DUPLICATE KEY UPDATE
                            user_id = VALUES(user_id),
                            context_json = VALUES(context_json),
                            updated_at = VALUES(updated_at)
                        """,
                        (
                            session_id,
                            user_id,
                            json.dumps(merged, ensure_ascii=False),
                            self._now(),
                        ),
                    )
                conn.commit()
                return merged
            except pymysql.err.OperationalError as exc:
                if exc.args and exc.args[0] in _LOCK_RETRYABLE_ERRORS:
                    # 回滚后交给上层重试；租约退出仍丢弃连接，避免复用不确定状态。
                    try:
                        conn.rollback()
                    except Exception:  # noqa: BLE001
                        pass
                    raise
                try:
                    conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
                raise MySQLUnavailableError(f"MySQL merge failed: {exc}") from exc
            except Exception as exc:
                try:
                    conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
                raise MySQLUnavailableError(f"MySQL merge failed: {exc}") from exc

    def load_working_context(self, session_id: str) -> dict[str, Any]:
        with self._cursor() as cursor:
            cursor.execute(
                "SELECT context_json FROM working_memory_context WHERE session_id = %s",
                (session_id,),
            )
            row = cursor.fetchone()
        return json.loads(row[0]) if row else {}

    def append_working_history(
        self,
        session_id: str,
        user_id: str,
        entry: dict[str, Any],
        max_entries: int,
    ) -> None:
        with self._cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO working_memory_history
                    (session_id, user_id, entry_json, created_at)
                VALUES (%s, %s, %s, %s)
                """,
                (
                    session_id,
                    user_id,
                    json.dumps(entry, ensure_ascii=False),
                    self._now(),
                ),
            )
            # 只保留最近 max_entries 条。
            cursor.execute(
                """
                DELETE FROM working_memory_history
                WHERE session_id = %s
                  AND id NOT IN (
                    SELECT id FROM (
                        SELECT id FROM working_memory_history
                        WHERE session_id = %s
                        ORDER BY id DESC LIMIT %s
                    ) AS keep
                  )
                """,
                (session_id, session_id, max_entries),
            )

    def load_working_history(self, session_id: str) -> list[dict[str, Any]]:
        with self._cursor() as cursor:
            cursor.execute(
                """
                SELECT entry_json FROM working_memory_history
                WHERE session_id = %s ORDER BY id ASC
                """,
                (session_id,),
            )
            rows = cursor.fetchall()
        return [json.loads(row[0]) for row in rows]

    def clear_working(self, session_id: str) -> None:
        with self._cursor() as cursor:
            cursor.execute(
                "DELETE FROM working_memory_context WHERE session_id = %s",
                (session_id,),
            )
            cursor.execute(
                "DELETE FROM working_memory_history WHERE session_id = %s",
                (session_id,),
            )

    # ---------- 短期记忆 ----------

    @contextmanager
    def _transaction_cursor(self):
        with self._cursor() as cursor:
            connection = cursor.connection
            connection.begin()
            try:
                yield cursor
                connection.commit()
            except BaseException:
                with suppress(Exception):
                    connection.rollback()
                raise

    def get_chat_turn(self, session_id: str, user_id: str, message_id: str):
        with self._cursor() as cursor:
            cursor.execute(
                "SELECT content, status, response_json FROM chat_turns "
                "WHERE session_id = %s AND user_id = %s AND message_id = %s",
                (session_id, user_id, message_id),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        return {"content": row[0], "status": row[1],
                "response": json.loads(row[2]) if row[2] else None}

    def accept_chat_turn(self, session_id: str, user_id: str, message_id: str, content: str):
        """Commit the turn and original user message atomically before any tools run."""
        with self._transaction_cursor() as cursor:
            cursor.execute(
                "INSERT IGNORE INTO chat_turns (session_id, message_id, user_id, content) "
                "VALUES (%s, %s, %s, %s)",
                (session_id, message_id, user_id, content),
            )
            created = cursor.rowcount == 1
            cursor.execute(
                "SELECT user_id, content, status FROM chat_turns "
                "WHERE session_id = %s AND message_id = %s FOR UPDATE",
                (session_id, message_id),
            )
            owner, original, status = cursor.fetchone()
            if owner != user_id or original != content:
                return {"conflict": True}
            if created:
                cursor.execute(
                    "INSERT INTO short_term_messages (session_id, user_id, role, content, created_at) "
                    "VALUES (%s, %s, 'user', %s, %s)",
                    (session_id, user_id, content, self._now()),
                )
                row_id = cursor.lastrowid
                cursor.execute(
                    "UPDATE chat_turns SET user_row_id = %s WHERE session_id = %s AND message_id = %s",
                    (row_id, session_id, message_id),
                )
            elif status != "completed":
                cursor.execute(
                    "UPDATE chat_turns SET status = 'pending' "
                    "WHERE session_id = %s AND message_id = %s", (session_id, message_id),
                )
        return self.get_chat_turn(session_id, user_id, message_id)

    def finish_chat_turn(self, session_id: str, user_id: str, message_id: str, response: dict):
        """Save the answer and replayable response in the same transaction."""
        with self._transaction_cursor() as cursor:
            cursor.execute(
                "SELECT status FROM chat_turns "
                "WHERE session_id = %s AND user_id = %s AND message_id = %s FOR UPDATE",
                (session_id, user_id, message_id),
            )
            row = cursor.fetchone()
            if row is None:
                raise ValueError("Chat turn was not accepted")
            if row[0] == "completed":
                return
            cursor.execute(
                "INSERT INTO short_term_messages (session_id, user_id, role, content, created_at) "
                "VALUES (%s, %s, 'assistant', %s, %s)",
                (session_id, user_id, response["response"], self._now()),
            )
            cursor.execute(
                "UPDATE chat_turns SET status = 'completed', assistant_row_id = %s, response_json = %s "
                "WHERE session_id = %s AND user_id = %s AND message_id = %s",
                (cursor.lastrowid, json.dumps(response, ensure_ascii=False), session_id, user_id, message_id),
            )

    def fail_chat_turn(self, session_id: str, user_id: str, message_id: str):
        with self._cursor() as cursor:
            cursor.execute(
                "UPDATE chat_turns SET status = 'failed' "
                "WHERE session_id = %s AND user_id = %s AND message_id = %s AND status != 'completed'",
                (session_id, user_id, message_id),
            )

    def add_message(
        self,
        session_id: str,
        user_id: str,
        message: dict[str, Any],
    ) -> None:
        with self._cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO short_term_messages
                    (session_id, user_id, role, content, created_at)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (
                    session_id,
                    user_id,
                    message.get("role", ""),
                    message.get("content", ""),
                    self._now(),
                ),
            )

    def get_messages(self, session_id: str, last_n: int) -> list[dict[str, Any]]:
        with self._cursor() as cursor:
            cursor.execute(
                """
                SELECT m.role, m.content, m.created_at, t.message_id, t.status
                FROM short_term_messages m
                LEFT JOIN chat_turns t ON t.user_row_id = m.id
                WHERE m.session_id = %s ORDER BY m.id DESC LIMIT %s
                """,
                (session_id, last_n),
            )
            rows = cursor.fetchall()
        return [
            {"role": role, "content": content, "timestamp": str(created_at),
             **({"message_id": message_id, "status": turn_status} if message_id else {})}
            for role, content, created_at, message_id, turn_status in reversed(rows)
        ]

    def clear_messages(self, session_id: str) -> None:
        with self._transaction_cursor() as cursor:
            cursor.execute("DELETE FROM chat_turns WHERE session_id = %s", (session_id,))
            cursor.execute(
                "DELETE FROM short_term_messages WHERE session_id = %s",
                (session_id,),
            )

    def get_message_archive(
        self, session_id: str, user_id: str, limit: int, before: tuple | None = None
    ) -> list[dict[str, Any]]:
        """从持久化原文按游标取一页，不经过最近消息缓存。返回内部排序键。"""
        boundary = " AND (m.created_at, 'chat', m.id) < (CAST(%s AS DATETIME(6)), %s, %s)" if before else ""
        params = [session_id, user_id, *(before or ()), limit]
        with self._cursor() as cursor:
            cursor.execute(
                "SELECT m.id, m.role, m.content, m.created_at, u.message_id, u.status, a.response_json "
                "FROM short_term_messages m "
                "LEFT JOIN chat_turns u ON u.user_row_id = m.id "
                "LEFT JOIN chat_turns a ON a.assistant_row_id = m.id "
                "WHERE m.session_id = %s AND (m.user_id = %s OR m.user_id = '')"
                + boundary + " ORDER BY m.created_at DESC, m.id DESC LIMIT %s",
                tuple(params),
            )
            rows = cursor.fetchall()
        messages = []
        for row_id, role, content, created_at, message_id, status, response_json in rows:
            message = {
                "history_id": f"chat:{row_id}", "role": role, "content": content,
                "timestamp": str(created_at),
                "_sort_key": (history_timestamp(created_at), "chat", row_id),
            }
            if message_id:
                message.update(message_id=message_id, status=status)
            if response_json:
                response = json.loads(response_json)
                message["meta"] = {
                    name: response[name] for name in (
                        "current_agent", "intent", "compliance_passed", "compliance_reason",
                        "awaiting_human", "order_cards", "knowledge_decision", "handoff_required", "trace_id",
                    ) if name in response
                }
            messages.append(message)
        return messages


mysql_store = MySQLStore()
