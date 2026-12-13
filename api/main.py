import asyncio
import anyio
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from collections import defaultdict, deque
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi import Depends, Query, status
import jwt
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field, field_validator

from memory.conversation_history import InvalidHistoryCursor, read_history_page
from memory.model_context import (
    CONTEXT_LIMIT_MESSAGE, ContextBudgetExceeded, ContextPolicy,
    reference_message, update_reference_memory,
)
from agents.compliance_checker import COMPLIANCE_BLOCKED_REPLY
from agents.supervisor import (
    close_checkpoint,
    create_sqlite_checkpointer,
    create_supervisor_graph,
)
from auth.database import (
    create_user,
    get_user_by_username,
    init_database,
    revoke_token,
    list_user_sessions,
    save_session_owner,
    session_exists,
    user_owns_session,
    verify_password,
)
from auth.security import (
    assert_jwt_configured,
    clear_auth_cookie,
    create_access_token,
    get_current_user,
    require_jwt_secret,
    require_role,
    set_auth_cookie,
)
from auth.database import set_user_role, list_users, count_users_by_role
from mcp_client.client import MCPClient
from mcp_tools.order_server import server as mcp_server
from memory.long_term import EmbeddingUnavailable, LongTermMemory
from memory.short_term import ShortTermMemory
from memory.working_memory import WorkingMemory
from knowledge.service import KnowledgeService
from langgraph.types import Command
from storage.mysql_store import MySQLUnavailableError, mysql_store
from storage.network_policy import redis_options, redis_url
from storage.async_io import call_storage
from storage.after_sales import (
    admin_refunds,
    admin_refund_counts,
    admin_business_events,
    apply_refund,
    cancel_refund,
    claim_handoff,
    claim_session_turn,
    finish_handoff,
    get_handoff,
    get_order,
    get_refund_review,
    has_pending_handoff,
    has_pending_refund,
    list_orders,
    list_refund_actions,
    read_refund_queue,
    read_refund_page,
    refund_queue_revision,
    list_refunds,
    read_refund_updates,
    list_customer_updates,
    list_handoff_messages,
    provide_refund_information,
    release_handoff,
    release_session_turn,
    session_turn_retry_after,
    record_refund_decision,
)
from tools.ticket_store import (
    TicketConflict,
    add_ticket_message,
    get_ticket,
    get_session_handoff,
    list_ticket_messages,
    list_ticket_actions,
    list_tickets,
    list_user_tickets,
    update_ticket_status,
    release_ticket,
    read_ticket_page,
    read_ticket_updates,
    read_ticket_messages_page,
    read_ticket_actions_page,
)
from tracing.otel_config import get_metrics, init_tracer, trace_agent_call
from tracing.admin_audit import trace_scope, list_events, list_runs
from tracing.llm import TracedChatModel
from tracing.request_context import TraceIdMiddleware, get_request_id


PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(PROJECT_ROOT / ".env")

working_memory = WorkingMemory()
short_term_memory = ShortTermMemory()
long_term_memory = LongTermMemory()
mcp_client = MCPClient(str(PROJECT_ROOT / "mcp_tools" / "order_server.py"))
graph: Any = None
logger = logging.getLogger(__name__)


def _create_chat_model(policy: ContextPolicy, **client_options):
    # Preserve the Chat Completions contract for OpenAI-compatible providers,
    # regardless of SDK endpoint heuristics based on model names.
    return ChatOpenAI(
        model=os.getenv("MODEL_NAME"),
        openai_api_key=os.getenv("OPENAI_API_KEY"),
        base_url=os.getenv("OPENAI_BASE_URL"),
        temperature=0,
        use_responses_api=False,
        **policy.output_options,
        **client_options,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用启动时初始化共享服务，停机时释放资源。"""
    global graph

    # 安全自检（B1）：JWT 密钥缺失直接拒绝启动，禁止使用默认密钥。
    assert_jwt_configured()
    context_policy = ContextPolicy.from_env()

    try:
        async with AsyncExitStack() as resources:
            # Register before self-check: partial startup can already open pool connections.
            resources.push_async_callback(call_storage, mysql_store.close)
            await call_storage(mysql_store.self_check)
            await call_storage(init_database)
            init_tracer(otlp_endpoint=os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"))
            llm = TracedChatModel(
                _create_chat_model(context_policy),
                os.getenv("MODEL_NAME", "") or "chat",
            )
            checkpoint = await create_sqlite_checkpointer()
            resources.push_async_callback(close_checkpoint)
            graph = create_supervisor_graph(
                llm,
                long_term_memory,
                working_memory,
                mcp_client,
                checkpointer=checkpoint,
            )

            # Register before connecting so partially entered MCP transports also close.
            resources.push_async_callback(mcp_client.close)
            await mcp_client.connect()

            count = await long_term_memory.load_knowledge_base(
                str(PROJECT_ROOT / "knowledge_base")
            )
            if count:
                # load_knowledge_base 已在内部落盘，这里不再重复 save。
                print(f"Loaded and saved {count} knowledge chunks")
            elif long_term_memory.index_build_failed:
                print("Knowledge index update failed; previous index retained")
            else:
                print(f"Loaded {len(long_term_memory.documents)} persisted knowledge chunks")

            yield
    finally:
        graph = None


app = FastAPI(
    title="Smart Customer Service Agent",
    version="1.0.0",
    lifespan=lifespan,
)

# 阶段五：为每个 HTTP 请求生成/透传 X-Trace-Id，写入审计与响应头。
app.add_middleware(TraceIdMiddleware)

# B5：CORS 白名单化。默认只放行本地前端；部署时用
# CORS_ALLOW_ORIGINS="https://app.example.com,https://admin.example.com" 覆盖。
_CORS_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "CORS_ALLOW_ORIGINS",
        "http://localhost:8080,http://localhost:5173",
    ).split(",")
    if origin.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Trace-Id", "X-Message-Id", "X-Session-Id", "Retry-After"],
)

_CORS_ORIGINS_SET = {origin.rstrip("/") for origin in _CORS_ORIGINS}


@app.middleware("http")
async def csrf_origin_check(request, call_next):
    """B10 CSRF 纵深防御：SameSite=Strict 之外校验 Origin。

    浏览器跨站请求会带 Origin；非浏览器客户端（curl/评测脚本）
    不带 Origin，直接放行，由 JWT 鉴权兜底。
    """
    if request.method in {"POST", "PUT", "DELETE", "PATCH"}:
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") not in _CORS_ORIGINS_SET:
            return JSONResponse(
                status_code=403,
                content={"detail": "请求来源不在允许列表内"},
            )
    return await call_next(request)


class ToolCallRequest(BaseModel):
    name: str
    arguments: dict = {}


class RefundRequest(BaseModel):
    order_id: str
    reason: str
    application_type: str | None = None


class KnowledgeSearchRequest(BaseModel):
    query: str
    top_k: int = 5
    min_score: float = 0.5


class AuthRequest(BaseModel):
    username: str
    password: str


class AuthResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: dict


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=16000)
    user_id: str = "anonymous"
    session_id: str | None = None
    message_id: str | None = Field(default_factory=lambda: uuid.uuid4().hex, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")

    @field_validator("message_id")
    @classmethod
    def assign_missing_message_id(cls, value: str | None) -> str:
        return value if value is not None else uuid.uuid4().hex


class DecisionRequest(BaseModel):
    action: str
    note: str = ""
    expected_revision: str | None = Field(default=None, min_length=64, max_length=64, pattern=r"^[0-9a-f]+$")


class TicketStatusRequest(BaseModel):
    status: str


class TicketMessageRequest(BaseModel):
    content: str
    message_id: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


class RefundInformationRequest(BaseModel):
    content: str


class RoleGrantRequest(BaseModel):
    username: str
    role: str


class ChatResponse(BaseModel):
    response: str
    session_id: str
    message_id: str = ""
    intent: str
    current_agent: str
    compliance_passed: bool
    compliance_reason: str
    # 阶段二：本轮触发了人工审核暂停（interrupt），等待客服决定。
    awaiting_human: bool = False
    # 阶段四：知识库回答的决策（answer / refuse / degraded）与转人工建议。
    knowledge_decision: str = ""
    # Selected retrieval sources that survive in the reviewed final response.
    knowledge_sources: list[str] = Field(default_factory=list)
    handoff_required: bool = False
    # 结构化订单卡片：order_query 工具的可信结果原样下发，前端据此渲染卡片；
    # 没有结构化数据时前端保持纯文本显示，不从自然语言猜金额或状态。
    order_cards: list[dict] = []
    # 阶段五：本次请求的 trace ID（同时通过 X-Trace-Id 响应头返回）。
    trace_id: str = ""


# 登录限流：同一 IP + 用户名在窗口期内最多尝试 LOGIN_MAX_ATTEMPTS 次。
# 计数优先存 Redis（跨 worker 共享，B6）；Redis 不可用时降级为
# 进程内滑动窗口（单 worker 有效，多 worker 防护减弱，见 README）。
LOGIN_WINDOW_SECONDS = 60
LOGIN_MAX_ATTEMPTS = 5
_login_attempts: dict[str, deque[float]] = defaultdict(deque)
_login_attempts_lock = threading.Lock()
_rate_limit_redis = None
_rate_limit_redis_failed = False
_rate_limit_redis_lock = threading.Lock()


def _get_rate_limit_redis():
    """懒连接限流用的 Redis；失败后本进程不再重试（与主链路独立）。"""
    global _rate_limit_redis, _rate_limit_redis_failed
    if _rate_limit_redis is not None or _rate_limit_redis_failed:
        return _rate_limit_redis
    with _rate_limit_redis_lock:
        if _rate_limit_redis is not None or _rate_limit_redis_failed:
            return _rate_limit_redis
        url = os.getenv("REDIS_URL")
        if not url:
            _rate_limit_redis_failed = True
            return None
        client = None
        try:
            import redis as redis_sync

            client = redis_sync.Redis.from_url(
                redis_url(url),
                **redis_options(),
            )
            client.ping()
            _rate_limit_redis = client
        except Exception:
            _rate_limit_redis_failed = True
            if client is not None:
                with suppress(Exception):
                    client.close()
    return _rate_limit_redis


def _check_login_rate_limit(client_ip: str, username: str) -> None:
    """超过限流阈值时抛 429，防止暴力试密码。"""
    redis_client = _get_rate_limit_redis()
    if redis_client is not None:
        redis_key = f"smartcs:login_rl:{client_ip}:{username}"
        try:
            count = redis_client.incr(redis_key)
            if count == 1:
                redis_client.expire(redis_key, LOGIN_WINDOW_SECONDS)
            if count > LOGIN_MAX_ATTEMPTS:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="登录尝试过于频繁，请稍后再试",
                )
            return
        except HTTPException:
            raise
        except Exception:
            pass  # Redis 故障 → 落到进程内兜底

    key = f"{client_ip}:{username}"
    with _login_attempts_lock:
        now = time.monotonic()
        attempts = _login_attempts[key]
        while attempts and now - attempts[0] > LOGIN_WINDOW_SECONDS:
            attempts.popleft()
        if len(attempts) >= LOGIN_MAX_ATTEMPTS:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="登录尝试过于频繁，请稍后再试",
            )
        attempts.append(now)


@app.get("/api/tools")
async def list_tools(operator: dict = Depends(require_role("agent", "admin"))):
    """返回 MCP 工具列表；运维信息仅限客服/管理员（权限矩阵见测试）。"""
    tools = await mcp_server.list_tools()
    tool_list = tools.tools if hasattr(tools, "tools") else tools
    return {"tools": [tool.model_dump() for tool in tool_list]}


@app.post("/api/tools/call")
async def call_tool(
    request: ToolCallRequest,
    operator: dict = Depends(require_role("agent", "admin")),
):
    """调用 MCP 工具；直接执行工具是运维能力，不对普通用户开放。

    普通用户走业务端点：/api/orders、/api/refunds、/api/chat。"""
    if request.name not in {
        "order_query",
        "order_list",
        "refund_apply",
        "ticket_create",
        "knowledge_search",
        "risk_check",
    }:
        raise HTTPException(status_code=400, detail="不支持的工具调用")
    arguments = dict(request.arguments)
    if request.name == "refund_apply" and arguments.get("session_id"):
        raise HTTPException(
            status_code=400, detail="会话身份由服务端分配，不能自行指定"
        )
    if request.name == "refund_apply":
        arguments.pop("session_id", None)
    if request.name == "ticket_create":
        arguments.pop("session_id", None)
    if request.name in {
        "order_query",
        "order_list",
        "refund_apply",
        "risk_check",
        "ticket_create",
    }:
        arguments["user_id"] = operator["id"]
    if request.name == "ticket_create":
        arguments["username"] = operator.get("username", "")
    if request.name == "ticket_create":
        from agents.ticket_handler import TicketHandlerAgent

        arguments["idempotency_key"] = TicketHandlerAgent.build_idempotency_key(
            operator["id"], arguments
        )
    result = await mcp_server.call_tool(
        name=request.name,
        arguments=arguments,
    )
    return result.model_dump()


@app.get("/api/sessions/{session_id}/handoff")
async def session_handoff(session_id: str, current_user: dict = Depends(get_current_user)):
    if not await call_storage(user_owns_session, session_id, current_user["id"]):
        raise HTTPException(status_code=403, detail="会话不属于当前用户")
    try:
        ticket = await call_storage(get_session_handoff, current_user["id"], session_id)
        return JSONResponse({"ticket": ticket}, headers={"Cache-Control": "no-store"})
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="人工服务状态暂不可用，请重试") from exc


async def _staff_history_page(session_id, user_id, limit, before):
    if not session_id:
        return {"messages": [], "next_cursor": None, "has_more": False}
    if not await call_storage(user_owns_session, session_id, user_id):
        raise HTTPException(status_code=409, detail="关联会话无效")
    try:
        result = await asyncio.to_thread(read_history_page, mysql_store, session_id, user_id, limit, before)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except InvalidHistoryCursor as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (MySQLUnavailableError, sqlite3.Error) as exc:
        raise HTTPException(status_code=503, detail="关联会话暂不可用，请重试") from exc


@app.get("/api/workbench/tickets/{ticket_id}/context/page")
async def ticket_context_page(
    ticket_id: str, limit: int = Query(20, ge=1, le=100),
    before: str | None = Query(None, min_length=1, max_length=1024),
    operator: dict = Depends(require_role("agent", "admin")),
):
    ticket = await call_storage(_load_ticket_or_404, ticket_id)
    return await _staff_history_page(ticket.get("session_id"), ticket.get("user_id"), limit, before)


@app.get("/api/tickets")
def user_tickets(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    current_user: dict = Depends(get_current_user),
):
    """当前认证用户自己的工单列表（编号/状态/创建时间）。

    只返回 user_id 与当前用户匹配的工单；客服/管理员查询自己的工单
    同样只看到自己的（工作台队列走 /api/workbench/tickets）。
    """
    return list_user_tickets(current_user["id"], limit=limit, offset=offset)


@app.get("/api/tickets/page")
def user_ticket_page(
    limit: int = Query(30, ge=1, le=100),
    before: str | None = Query(None, min_length=1, max_length=4096),
    current_user: dict = Depends(get_current_user),
):
    try:
        return read_ticket_page(user_id=current_user["id"], limit=limit, before=before)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="工单列表暂不可用，请稍后重试") from exc


@app.get("/api/tickets/updates")
def user_ticket_updates(
    ticket_id: list[str] = Query(..., min_length=1, max_length=100),
    current_user: dict = Depends(get_current_user),
):
    """批量同步当前用户已加载的工单进度与最新客服回复。"""
    try:
        return read_ticket_updates(user_id=current_user["id"], ticket_ids=ticket_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="工单进度暂不可用，请稍后重试") from exc


@app.get("/api/workbench/tickets/page")
def workbench_ticket_page(
    limit: int = Query(30, ge=1, le=100),
    before: str | None = Query(None, min_length=1, max_length=4096),
    assignment: str = Query("all", pattern="^(all|mine|unassigned)$"),
    status: str = Query("", pattern="^(|pending|processing|resolved)$"),
    operator: dict = Depends(require_role("agent", "admin")),
):
    try:
        return read_ticket_page(operator_id=operator["id"], assignment=assignment, status=status, limit=limit, before=before)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="工单队列暂不可用，请稍后重试") from exc


def _load_ticket_or_404(ticket_id: str) -> dict:
    ticket = get_ticket(ticket_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="工单不存在")
    return ticket


def _ticket_message_page(ticket_id, limit, before, after, *, user_id=None, staff=False, include_actions=True):
    try:
        ticket = _load_ticket_or_404(ticket_id)
        if not staff and ticket.get("user_id") != user_id:
            raise HTTPException(status_code=403, detail="只能查看自己的工单")
        page = read_ticket_messages_page(ticket_id, limit, before=before, after=after)
        return {**page, "ticket": ticket, **({"actions": list_ticket_actions(ticket_id)} if staff and include_actions else {})}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="工单对话暂不可用，请稍后重试") from exc


@app.get("/api/tickets/{ticket_id}/messages/page")
def user_ticket_message_page(
    ticket_id: str,
    limit: int = Query(30, ge=1, le=100),
    before: int | None = Query(None, ge=1, lt=2**63),
    after: int | None = Query(None, ge=0, lt=2**63),
    current_user: dict = Depends(get_current_user),
):
    return _ticket_message_page(ticket_id, limit, before, after, user_id=current_user["id"])


@app.get("/api/workbench/tickets/{ticket_id}/messages/page")
def workbench_ticket_message_page(
    ticket_id: str,
    limit: int = Query(30, ge=1, le=100),
    before: int | None = Query(None, ge=1, lt=2**63),
    after: int | None = Query(None, ge=0, lt=2**63),
    include_actions: bool = True,
    operator: dict = Depends(require_role("agent", "admin")),
):
    return _ticket_message_page(ticket_id, limit, before, after, staff=True, include_actions=include_actions)


@app.get("/api/workbench/tickets/{ticket_id}/actions/page")
def workbench_ticket_action_page(
    ticket_id: str,
    limit: int = Query(30, ge=1, le=100),
    before: int | None = Query(None, ge=1, lt=2**63),
    after: int | None = Query(None, ge=0, lt=2**63),
    operator: dict = Depends(require_role("agent", "admin")),
):
    try:
        _load_ticket_or_404(ticket_id)
        return read_ticket_actions_page(ticket_id, limit, before=before, after=after)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="工单处理记录暂不可用，请稍后重试") from exc


@app.get("/api/tickets/{ticket_id}")
def user_ticket_detail(
    ticket_id: str,
    current_user: dict = Depends(get_current_user),
):
    """工单详情 + 对话记录；仅工单归属人可读。"""
    ticket = _load_ticket_or_404(ticket_id)
    if ticket.get("user_id") != current_user["id"]:
        raise HTTPException(status_code=403, detail="只能查看自己的工单")
    return {
        "ticket": ticket,
        "messages": list_ticket_messages(ticket_id),
    }


@app.post("/api/tickets/{ticket_id}/messages")
def user_ticket_reply(
    ticket_id: str,
    request: TicketMessageRequest,
    current_user: dict = Depends(get_current_user),
):
    """用户在自己的工单上追问/补充。"""
    ticket = _load_ticket_or_404(ticket_id)
    if ticket.get("user_id") != current_user["id"]:
        raise HTTPException(status_code=403, detail="只能回复自己的工单")
    try:
        message = add_ticket_message(
            ticket_id,
            "user",
            request.content,
            current_user.get("username", ""),
            operator_id=current_user["id"],
            message_id=request.message_id or "",
        )
    except TicketConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="回复尚未确认保存，请使用原消息编号重试") from exc
    return {"message": message}


@app.get("/api/workbench/tickets/{ticket_id}/messages")
def workbench_ticket_messages(
    ticket_id: str,
    operator: dict = Depends(require_role("agent", "admin")),
):
    """客服读取任意工单对话。"""
    ticket = _load_ticket_or_404(ticket_id)
    return {"ticket": ticket, "messages": list_ticket_messages(ticket_id), "actions": list_ticket_actions(ticket_id)}


@app.post("/api/workbench/tickets/{ticket_id}/messages")
def workbench_ticket_reply(
    ticket_id: str,
    request: TicketMessageRequest,
    operator: dict = Depends(require_role("agent", "admin")),
):
    """客服在工单上回复用户；用户在"我的工单"里可见。"""
    _load_ticket_or_404(ticket_id)
    try:
        message = add_ticket_message(
            ticket_id,
            "agent",
            request.content,
            operator.get("username", ""),
            operator_id=operator["id"],
            message_id=request.message_id or "",
        )
    except TicketConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="回复尚未确认保存，请使用原消息编号重试") from exc
    return {"message": message}


@app.get("/api/orders")
def orders(current_user: dict = Depends(get_current_user)):
    return {"orders": list_orders(current_user["id"])}


@app.get("/api/orders/{order_id}")
def order_detail(order_id: str, current_user: dict = Depends(get_current_user)):
    result = get_order(current_user["id"], order_id)
    if "error" in result:
        raise HTTPException(status_code=404, detail=result)
    return result


@app.post("/api/knowledge/search")
async def knowledge_search(
    request: KnowledgeSearchRequest,
    current_user: dict = Depends(get_current_user),
):
    """面向实验子项目与其他客户端的稳定知识检索接口。"""
    service = KnowledgeService(long_term_memory)
    try:
        hits = await service.search(request.query, request.top_k, request.min_score)
    except EmbeddingUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "knowledge_unavailable",
                "message": "知识库暂时不可用，请稍后重试或转人工",
            },
        ) from exc
    return {"query": request.query, "hits": [hit.to_dict() for hit in hits]}


@app.get("/api/knowledge/status")
def knowledge_status(current_user: dict = Depends(get_current_user)):
    result = KnowledgeService(long_term_memory).status()
    embedding = getattr(long_term_memory, "embedding_identity", {})
    configuration = {
        "model": os.getenv("MODEL_NAME", ""),
        "base_url": os.getenv("OPENAI_BASE_URL", ""),
        "embedding": embedding,
        "context": vars(ContextPolicy.from_env()),
    }
    result.update(
        model=configuration["model"],
        embedding_model=embedding.get("model", ""),
        embedding_provider=embedding.get("provider", ""),
        configuration_fingerprint=hashlib.sha256(json.dumps(configuration, sort_keys=True).encode()).hexdigest(),
    )
    return result


@app.get("/api/refunds")
def refunds(current_user: dict = Depends(get_current_user)):
    return {"refunds": list_refunds(current_user["id"])}


@app.get("/api/refunds/updates")
def refund_updates(
    refund_id: list[str] = Query(min_length=1, max_length=100),
    current_user: dict = Depends(get_current_user),
):
    try:
        return {"refunds": read_refund_updates(current_user["id"], refund_id)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="退款进度暂时无法读取，请稍后重试") from exc


@app.post("/api/refunds")
def create_refund(
    request: RefundRequest,
    idempotency_key: str = Header(default="", alias="Idempotency-Key"),
    current_user: dict = Depends(get_current_user),
):
    result = apply_refund(
        current_user["id"],
        request.order_id,
        request.reason,
        idempotency_key,
        application_type=request.application_type,
    )
    if "error" in result:
        code = (
            404
            if result["error"] == "order_not_found"
            else 409
            if result["error"]
            in {
                "refund_exists",
                "idempotency_conflict",
                "already_approved",
                "session_busy",
            }
            else 400
        )
        raise HTTPException(status_code=code, detail=result)
    return result


@app.post("/api/refunds/{refund_id}/cancel")
async def cancel_refund_request(
    refund_id: str, current_user: dict = Depends(get_current_user)
):
    result = await asyncio.to_thread(cancel_refund, current_user["id"], refund_id)
    if "error" in result:
        code = 404 if result["error"] == "refund_not_found" else 409
        raise HTTPException(status_code=code, detail=result)
    if result.get("session_id"):
        resume = await _resume_handoff(refund_id, current_user["id"])
        result["resume_pending"] = resume["pending"]
    return result


@app.post("/api/refunds/{refund_id}/information")
def add_refund_information(
    refund_id: str,
    request: RefundInformationRequest,
    current_user: dict = Depends(get_current_user),
):
    result = provide_refund_information(current_user["id"], refund_id, request.content)
    if "error" in result:
        code = (
            404
            if result["error"] == "refund_not_found"
            else 409
            if result["error"] == "invalid_state"
            else 400
        )
        raise HTTPException(status_code=code, detail=result)
    return result


async def _resume_handoff(refund_id: str, actor_id: str = "") -> dict:
    """通过 outbox 认领待恢复事件：三重校验通过后才 Command 恢复图执行。

    校验失败或图执行失败都释放租约回 pending（可重试），成功则写入答复
    并标记 done。只恢复与本退款单、本用户匹配的检查点。
    """
    event = None
    session_token = uuid.uuid4().hex

    def claim_event():
        nonlocal event
        # Retain a late claim even if cancellation prevents the await returning it.
        event = claim_handoff(refund_id)

    try:
        await call_storage(claim_event)
        if not event:
            return {"resumed": False, "response": "", "pending": False}
        if event["status"] == "done":
            return {"resumed": True, "response": event["response"], "pending": False}
        if event.get("error"):
            return {"resumed": False, "response": "", "pending": True, "retry_after": event.get("retry_after", 1)}
        token = event["claimed_at"]
        if graph is None or not await call_storage(
            user_owns_session, event["session_id"], event["user_id"]
        ):
            raise RuntimeError("Session unavailable or owner mismatch")
        session_locked = await call_storage(
            claim_session_turn, event["session_id"], session_token
        )
        if not session_locked:
            return {"resumed": False, "response": "", "pending": True,
                    "retry_after": max(1, await call_storage(session_turn_retry_after, event["session_id"]))}
        config = {"configurable": {"thread_id": event["session_id"]}}
        state = await graph.aget_state(config)
        values = state.values or {}
        handoff = values.get("pending_handoff") or {}
        # 恢复前三重校验：会话归属 / 检查点 user_id / 暂停信号与退款单一致。
        if (
            values.get("user_id") != event["user_id"]
            or handoff.get("refund_id") != refund_id
        ):
            raise RuntimeError("Checkpoint does not match refund")
        interrupts = [item for task in state.tasks for item in task.interrupts]
        if interrupts:
            if not any(
                isinstance(item.value, dict)
                and item.value.get("refund_id") == refund_id
                and item.value.get("user_id") == event["user_id"]
                for item in interrupts
            ):
                raise RuntimeError("Interrupt does not match refund")
            decision = {
                "action": event["action"],
                "note": event["note"],
                "operator": event["operator"],
            }
            with trace_scope(
                get_request_id() or uuid.uuid4().hex, actor_id, event["session_id"]
            ):
                result = await asyncio.wait_for(
                    graph.ainvoke(Command(resume=decision), config=config), timeout=120
                )
        else:
            if (values.get("handoff_decision") or {}).get("action") != event["action"]:
                raise RuntimeError("Checkpoint has no matching decision")
            with trace_scope(
                get_request_id() or uuid.uuid4().hex, actor_id, event["session_id"]
            ):
                result = (
                    await asyncio.wait_for(
                        graph.ainvoke(None, config=config), timeout=120
                    )
                    if state.next
                    else values
                )
        response = result.get("final_response") or "人工审核已完成。"
        if not await call_storage(finish_handoff, event["id"], token, response):
            raise RuntimeError("Resume lease expired")
        return {"resumed": True, "response": response, "pending": False}
    except Exception as exc:
        logger.warning("Handoff resume deferred (%s)", type(exc).__name__)
        return {"resumed": False, "response": "", "pending": True}
    finally:
        if event and event["status"] == "running" and not event.get("error"):
            with anyio.CancelScope(shield=True):
                try:
                    # Token-scoped even if acquisition was cancelled before returning.
                    await call_storage(release_session_turn, event["session_id"], session_token)
                finally:
                    # No-op after finish: done stays done and is never counted as a failure.
                    await call_storage(release_handoff, event["id"], event["claimed_at"])


async def _session_history(session_id: str, user_id: str, last_n: int | None = None):
    """合并会话消息与售后通知（客服追问、恢复答复），按时间排序。"""
    history = await short_term_memory.get_history(session_id)
    notices = await asyncio.to_thread(list_handoff_messages, session_id, user_id)
    combined = [*history, *notices]

    def timestamp(item):
        try:
            return datetime.fromisoformat(item.get("timestamp", "")).timestamp()
        except (ValueError, TypeError, OSError):
            return 0

    combined.sort(key=timestamp)
    return combined[-last_n:] if last_n else combined


@app.get("/api/workbench/refunds")
def workbench_refunds(operator: dict = Depends(require_role("agent", "admin"))):
    """客服工作台：退款申请列表（仅 agent/admin 可见）。"""
    try:
        return JSONResponse(read_refund_queue(), headers={"Cache-Control": "no-store"})
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="退款队列暂时无法读取，请稍后重试") from exc


@app.get("/api/workbench/refunds/page")
def workbench_refund_page(
    limit: int = Query(30, ge=1, le=100),
    status: str = Query("", pattern="^(|pending_review|waiting_customer|reviewable|cancelled|approved|rejected|completed)$"),
    query: str = Query("", max_length=128),
    before: str | None = Query(None, min_length=1, max_length=4096),
    operator: dict = Depends(require_role("agent", "admin")),
):
    try:
        return JSONResponse(read_refund_page(limit=limit, status=status, query=query, before=before), headers={"Cache-Control": "no-store"})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="退款队列暂时无法读取，请重试") from exc


@app.get("/api/workbench/refunds/{refund_id}/context/page")
async def refund_context_page(
    refund_id: str, limit: int = Query(20, ge=1, le=100),
    before: str | None = Query(None, min_length=1, max_length=1024),
    operator: dict = Depends(require_role("agent", "admin")),
):
    review = await call_storage(get_refund_review, refund_id)
    if review is None:
        raise HTTPException(status_code=404, detail="退款申请不存在")
    return await _staff_history_page(review.get("session_id"), review["user_id"], limit, before)


@app.get("/api/workbench/refunds/updates")
def workbench_refund_updates(operator: dict = Depends(require_role("agent", "admin"))):
    """A small change marker; no queue rows, customer content or graph reads."""
    try:
        return JSONResponse({"revision": refund_queue_revision()}, headers={"Cache-Control": "no-store"})
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="退款队列更新暂时无法检查，请稍后重试") from exc


@app.get("/api/workbench/tickets")
def workbench_tickets(
    status: str = "",
    operator: dict = Depends(require_role("agent", "admin")),
):
    """通用人工工单队列，与需审批的退款申请分开。"""
    return {"tickets": list_tickets(limit=200, status=status)}


@app.post("/api/workbench/tickets/{ticket_id}/status")
def workbench_ticket_status(
    ticket_id: str,
    request: TicketStatusRequest,
    operator: dict = Depends(require_role("agent", "admin")),
):
    if request.status not in {"processing", "resolved"}:
        raise HTTPException(status_code=400, detail="工单状态只能改为处理中或已解决")
    try:
        ticket = update_ticket_status(ticket_id, request.status, operator["id"], operator["username"])
    except TicketConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if ticket is None:
        raise HTTPException(status_code=404, detail="工单不存在")
    return {"ticket": ticket}


@app.post("/api/workbench/tickets/{ticket_id}/claim")
def workbench_ticket_claim(
    ticket_id: str,
    operator: dict = Depends(require_role("agent", "admin")),
):
    return workbench_ticket_status(ticket_id, TicketStatusRequest(status="processing"), operator)


@app.post("/api/workbench/tickets/{ticket_id}/release")
def workbench_ticket_release(
    ticket_id: str,
    operator: dict = Depends(require_role("agent", "admin")),
):
    try:
        ticket = release_ticket(ticket_id, operator["id"], operator["username"], is_admin=operator["role"] == "admin")
    except TicketConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if ticket is None:
        raise HTTPException(status_code=404, detail="工单不存在")
    return {"ticket": ticket}


@app.get("/api/workbench/refunds/{refund_id}")
async def workbench_refund_detail(
    refund_id: str,
    include_history: bool = True,
    operator: dict = Depends(require_role("agent", "admin")),
):
    """工作台详情：申请 + 订单 + 审计 + 暂停线程的交接单 + 会话历史。

    客服可以查看处于售后流程中的会话内容，这是显式授权的越权；
    普通用户访问工作台一律 403，既有 user_owns_session 语义不受影响。
    """
    review = await asyncio.to_thread(get_refund_review, refund_id)
    if review is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "refund_not_found", "message": "退款申请不存在"},
        )
    session_id = review.get("session_id") or ""
    if session_id and not await call_storage(user_owns_session, session_id, review["user_id"]):
        raise HTTPException(
            status_code=409,
            detail={"error": "session_mismatch", "message": "申请关联的会话无效"},
        )
    thread_paused = False
    handoff_payload = None
    if session_id and graph is not None:
        config = {"configurable": {"thread_id": session_id}}
        state = await graph.aget_state(config)
        for task in state.tasks:
            for item in task.interrupts:
                payload = item.value
                if (
                    isinstance(payload, dict)
                    and payload.get("refund_id") == refund_id
                    and payload.get("user_id") == review["user_id"]
                ):
                    thread_paused = True
                    handoff_payload = payload
                    break
    history = (
        await _session_history(session_id, review["user_id"]) if session_id and include_history else []
    )
    return {
        "refund": review,
        "session_id": session_id,
        "thread_paused": thread_paused,
        "handoff": handoff_payload,
        "history": history,
        "actions": await asyncio.to_thread(list_refund_actions, refund_id),
        "customer_updates": await asyncio.to_thread(list_customer_updates, refund_id),
        "handoff_event": await asyncio.to_thread(get_handoff, refund_id),
    }


@app.post("/api/workbench/refunds/{refund_id}/decision")
async def decide_refund(
    refund_id: str,
    request: DecisionRequest,
    operator: dict = Depends(require_role("agent", "admin")),
):
    """人工决定：批准 / 拒绝 / 需补充信息；有暂停线程时恢复图执行。"""
    if request.action not in {"approve", "reject", "need_info"}:
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_action", "message": "不支持的操作类型"},
        )
    if request.action == "need_info" and not request.note.strip():
        raise HTTPException(
            status_code=400,
            detail={
                "error": "note_required",
                "message": "要求补充信息时必须填写追问内容",
            },
        )

    review = await asyncio.to_thread(get_refund_review, refund_id)
    if review is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "refund_not_found", "message": "退款申请不存在"},
        )

    if review.get("session_id") and not await call_storage(
        user_owns_session, review["session_id"], review["user_id"]
    ):
        raise HTTPException(
            status_code=409,
            detail={"error": "session_mismatch", "message": "申请关联的会话无效"},
        )
    if review.get("session_id") and review["status"] == "pending_review":
        if graph is None:
            raise HTTPException(status_code=503, detail="人工审核流程暂不可用")
        state = await graph.aget_state(
            {"configurable": {"thread_id": review["session_id"]}}
        )
        matches = [
            item.value
            for task in state.tasks
            for item in task.interrupts
            if isinstance(item.value, dict)
            and item.value.get("refund_id") == refund_id
            and item.value.get("user_id") == review["user_id"]
        ]
        if not matches or (state.values or {}).get("user_id") != review["user_id"]:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "handoff_not_ready",
                    "message": "申请尚未关联有效的暂停流程",
                },
            )
    result = await asyncio.to_thread(
        record_refund_decision,
        refund_id,
        request.action,
        request.note,
        operator["id"],
        operator["username"],
        **({"expected_revision": request.expected_revision} if request.expected_revision is not None else {}),
    )
    if "error" in result:
        code = (
            404
            if result["error"] == "refund_not_found"
            else 409
            if result["error"] in {"invalid_state", "review_conflict"}
            else 400
        )
        raise HTTPException(status_code=code, detail=result)

    resumed = {"resumed": False, "response": "", "pending": False}
    session_id = review.get("session_id") or ""
    if session_id and request.action != "need_info":
        resumed = await _resume_handoff(refund_id, operator["id"])

    return {
        "refund": result,
        "resumed": resumed["resumed"],
        "agent_response": resumed["response"],
        "resume_pending": resumed["pending"],
        "resume_retry_after": resumed.get("retry_after", 0),
        "actions": await asyncio.to_thread(list_refund_actions, refund_id),
    }


@app.post("/api/workbench/refunds/{refund_id}/resume")
async def retry_refund_resume(
    refund_id: str, operator: dict = Depends(require_role("agent", "admin"))
):
    """手动重试恢复：租约过期或此前失败的决定，重新推给图执行。"""
    if await asyncio.to_thread(get_refund_review, refund_id) is None:
        raise HTTPException(status_code=404, detail="退款申请不存在")
    return await _resume_handoff(refund_id, operator["id"])


@app.post("/api/workbench/refunds/{refund_id}/prepare")
async def retry_handoff_preparation(
    refund_id: str, operator: dict = Depends(require_role("agent", "admin"))
):
    """仅当已落库退款单停在 ticket_handler 检查点（建单后、暂停前中断）时，重建人工审核暂停。"""
    # 做法：把 pending_handoff 以 ticket_handler 名义写回检查点，再 ainvoke(None) 走到中断。
    review = await asyncio.to_thread(get_refund_review, refund_id)
    if review is None:
        raise HTTPException(status_code=404, detail="退款申请不存在")
    session_id = review.get("session_id") or ""
    if (
        review["status"] != "pending_review"
        or not session_id
        or not await call_storage(user_owns_session, session_id, review["user_id"])
    ):
        raise HTTPException(status_code=409, detail="申请没有可恢复的会话")
    if graph is None:
        raise HTTPException(status_code=503, detail="人工审核流程暂不可用")
    token = uuid.uuid4().hex
    try:
        if not await call_storage(claim_session_turn, session_id, token):
            await _raise_session_busy(session_id, "会话正在处理中，请稍后重试")
        config = {"configurable": {"thread_id": session_id}}
        state = await graph.aget_state(config)
        if (state.values or {}).get("user_id") != review["user_id"]:
            raise HTTPException(status_code=409, detail="检查点用户不匹配")
        interrupts = [item for task in state.tasks for item in task.interrupts]
        if interrupts:
            if any(
                isinstance(item.value, dict)
                and item.value.get("refund_id") == refund_id
                and item.value.get("user_id") == review["user_id"]
                for item in interrupts
            ):
                return {"prepared": True, "reused": True}
            raise HTTPException(status_code=409, detail="会话暂停点属于其他申请")
        if state.next != ("ticket_handler",):
            raise HTTPException(
                status_code=409, detail="当前检查点不能安全恢复人工审核"
            )
        handoff = {
            "refund_id": refund_id,
            "ticket_id": review["ticket_id"],
            "order_id": review["order_id"],
            "reason": review["reason"],
        }
        details = dict(state.values.get("sub_results") or {})
        details["ticket_handler_tool_results"] = [
            {"tool": "refund_apply", "result": {**handoff, "status": "pending_review"}}
        ]
        await graph.aupdate_state(
            config,
            {
                "pending_handoff": handoff,
                "final_response": "您的退款申请已提交人工审核，客服处理后将继续为您跟进。",
                "compliance_passed": False,
                "compliance_reason": "固定系统等待话术",
                "sub_results": details,
            },
            as_node="ticket_handler",
        )
        result = await asyncio.wait_for(graph.ainvoke(None, config=config), timeout=120)
        if not result.get("__interrupt__"):
            raise HTTPException(status_code=409, detail="未能建立人工审核暂停点")
        return {"prepared": True, "reused": False}
    finally:
        with anyio.CancelScope(shield=True):
            await call_storage(release_session_turn, session_id, token)


@app.post("/api/admin/users/role")
def grant_user_role(
    request: RoleGrantRequest,
    admin: dict = Depends(require_role("admin")),
):
    """管理员授予/变更角色。角色白名单：user / agent / admin。"""
    if request.role not in {"user", "agent", "admin"}:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_role",
                "message": "角色只能是 user、agent 或 admin",
            },
        )
    try:
        row = set_user_role(request.username, request.role, actor_id=admin["id"])
    except ValueError as exc:
        if str(exc) == "last_admin":
            raise HTTPException(
                status_code=409, detail="不能移除最后一名管理员"
            ) from exc
        raise HTTPException(
            status_code=400, detail="角色只能是 user、agent 或 admin"
        ) from exc
    if row is None:
        raise HTTPException(
            status_code=404, detail={"error": "user_not_found", "message": "用户不存在"}
        )
    return {"user": dict(row)}


ADMIN_AUDIT_KINDS = {"role", "compliance", "node", "tool", "model"}


@app.get("/api/admin/users")
def admin_users(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    role: str = "",
    admin: dict = Depends(require_role("admin")),
):
    """管理员账号列表：可按角色过滤，便于分开查看普通用户与客服。"""
    return {"users": list_users(limit, offset, role)}


@app.get("/api/admin/overview")
def admin_overview(admin: dict = Depends(require_role("admin"))):
    """管理员概览：退款状态、待处理/失败工单、等待恢复与账号分布。"""
    return {**admin_refund_counts(), "users": count_users_by_role()}


@app.get("/api/admin/refunds")
def admin_refund_list(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    status: str = "",
    admin: dict = Depends(require_role("admin")),
):
    return {"refunds": admin_refunds(limit, offset, status)}


@app.get("/api/admin/runs")
def admin_run_list(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    admin: dict = Depends(require_role("admin")),
):
    return {"runs": list_runs(limit, offset)}


@app.get("/api/admin/runs/{trace_id}")
def admin_run_detail(
    trace_id: str,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    admin: dict = Depends(require_role("admin")),
):
    return {"events": list_events(limit, offset, trace_id=trace_id)}


@app.get("/api/admin/audit")
def admin_audit(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0, le=10000),
    kind: str = "",
    admin: dict = Depends(require_role("admin")),
):
    """操作审计：角色变更、合规命中、节点/工具运行与售后业务事件。

    kind 为空时返回全部类型；kind=business 时只返回售后业务事件。
    """
    business: list[dict] = []
    if kind in {"", "business"}:
        business = admin_business_events(limit + offset)
    events: list[dict] = []
    if kind in ADMIN_AUDIT_KINDS:
        events = list_events(limit + offset, kind=kind)
    elif kind == "":
        events = list_events(limit + offset)
    merged = sorted(
        events + business, key=lambda event: event["created_at"], reverse=True
    )
    return {"events": merged[offset : offset + limit]}


async def _prepare_chat(
    request: ChatRequest,
    current_user: dict,
) -> tuple[str, dict[str, Any] | None, dict[str, Any]]:
    """校验会话归属、组装初始状态，chat 与 chat/stream 共用。"""
    if graph is None:
        raise HTTPException(status_code=503, detail="系统正在初始化，请稍候")

    session_id = request.session_id or str(uuid.uuid4())
    if (
        request.session_id
        and await call_storage(session_exists, session_id)
        and not await call_storage(user_owns_session, session_id, current_user["id"])
    ):
        raise HTTPException(status_code=403, detail="会话不属于当前用户")
    await call_storage(save_session_owner, session_id, current_user["id"])
    # INSERT OR IGNORE 不会覆盖他人归属；重复校验兜住检查与保存之间的并发窗口。
    if not await call_storage(user_owns_session, session_id, current_user["id"]):
        raise HTTPException(status_code=403, detail="会话不属于当前用户")
    config = {"configurable": {"thread_id": session_id}}
    try:
        saved = await call_storage(
            mysql_store.get_chat_turn, session_id, current_user["id"], request.message_id
        )
    except MySQLUnavailableError as exc:
        raise HTTPException(status_code=503, detail="消息存储暂不可用，请稍后重试") from exc
    if saved and saved["content"] != request.message:
        raise HTTPException(status_code=409, detail="消息编号已用于其他内容，请创建新消息")
    if saved and saved["status"] == "completed":
        return session_id, {"_cached_response": {**saved["response"], "message_id": request.message_id}}, config
    state = await graph.aget_state(config) if saved else None
    values = getattr(state, "values", {})
    same_turn = bool(saved and values.get("client_message_id") == request.message_id)
    interrupted = bool(state and any(task.interrupts for task in state.tasks))
    # A completed or paused turn may have lost only its delivery confirmation.
    # Recover that confirmation before the guards for a *new* business request.
    recover_confirmation = same_turn and (interrupted or not state.next)
    handoff = await call_storage(get_session_handoff, current_user["id"], session_id)
    if not same_turn and handoff and handoff.get("status") != "resolved":
        raise HTTPException(status_code=409, detail={
            "error": "human_service_active", "ticket_id": handoff["ticket_id"],
            "message": "当前会话已转人工，请在本会话的人工服务区域继续留言",
        })
    # 三层暂停防护：outbox 未完成 / 会话有待审申请 / 检查点仍有中断点。
    if not recover_confirmation and await asyncio.to_thread(has_pending_handoff, session_id, current_user["id"]):
        raise HTTPException(status_code=409, detail="人工审核结果正在恢复，请稍后重试")
    if not recover_confirmation and await asyncio.to_thread(
        has_pending_refund, session_id, current_user["id"]
    ):
        raise HTTPException(
            status_code=409,
            detail="会话正在等待人工审核，请在订单售后页面补充信息或撤回申请",
        )
    if state is None:
        state = await graph.aget_state(config)
    if not recover_confirmation and any(task.interrupts for task in state.tasks):
        raise HTTPException(
            status_code=409,
            detail="会话正在等待人工审核，请在订单售后页面补充信息或撤回申请",
        )
    try:
        accepted = await call_storage(
            mysql_store.accept_chat_turn, session_id, current_user["id"],
            request.message_id, request.message,
        )
        if accepted.get("conflict"):
            raise HTTPException(status_code=409, detail="消息编号已用于其他内容")
        await short_term_memory.refresh_history_cache(session_id)
    except MySQLUnavailableError as exc:
        raise HTTPException(status_code=503, detail="消息尚未确认保存，请使用原消息重试") from exc
    # 从失败节点继续，避免重新执行已经保存完成的业务工具节点。
    if same_turn:
        if recover_confirmation:
            return session_id, {"_completed_graph": {**values, "__interrupt__": interrupted}}, config
        if state.next:
            return session_id, None, config
    history = await _session_history(
        session_id, current_user["id"], last_n=getattr(short_term_memory, "max_turns", 20)
    )
    history_messages = []

    for message in history:
        if request.message_id and message.get("message_id") == request.message_id:
            continue
        if message["role"] == "user":
            history_messages.append(HumanMessage(content=message["content"], id=message.get("message_id"),
                                                 response_metadata={"source_timestamp": message.get("timestamp")}))
        elif message["role"] == "assistant":
            history_messages.append(AIMessage(content=message["content"]))

    previous = getattr(state, "values", {}) or {}
    current_message = HumanMessage(content=request.message, id=request.message_id)
    references = update_reference_memory(
        previous.get("reference_memory", {}), [*history_messages, current_message],
        (previous.get("sub_results") or {}).get("ticket_handler_tool_results", []),
        current_user["id"], session_id,
        tool_observed_at=previous.get("turn_started_at", 0),
    )
    hint = reference_message(references)

    initial_state = {
        # History is rebuilt for each new turn. Replace checkpoint messages so
        # add_messages does not append another copy of all prior turns.
        "messages": [
            RemoveMessage(id=REMOVE_ALL_MESSAGES),
            *history_messages,
            *([hint] if hint else []),
            current_message,
        ],
        "user_id": current_user["id"],
        "username": current_user.get("username", ""),
        "session_id": session_id,
        "client_message_id": request.message_id,
        "reference_memory": references,
        "turn_started_at": time.time(),
        "intent": "",
        "current_agent": "",
        "final_response": "",
        "compliance_passed": False,
        "compliance_reason": "",
        "compliance_retries": 0,
        "sub_results": {},
        # 阶段二：显式清空跨轮残留的暂停信号，防止上一轮的
        # pending_handoff 让本轮误入人工审核节点。
        "pending_handoff": {},
        "handoff_decision": {},
    }
    return session_id, initial_state, config


async def _finalize_chat(
    session_id: str,
    user_id: str,
    user_message: str,
    result: dict[str, Any],
    message_id: str,
) -> ChatResponse:
    """把图执行结果写入记忆并组装响应，chat 与 chat/stream 共用。"""
    if not message_id:
        raise ValueError("A durable chat turn requires a message ID")
    interrupted = bool(result.get("__interrupt__"))
    sub_results = result.get("sub_results", {}) or {}
    knowledge_decision = sub_results.get("knowledge_decision", "")
    handoff_required = bool(sub_results.get("handoff_required", False))
    # 只透传订单工具的可信结构化结果；失败结果与猜测文本一律不下发。
    order_cards: list[dict] = []
    for entry in sub_results.get("ticket_handler_tool_results", []):
        payload = entry.get("result")
        if not isinstance(payload, dict):
            continue
        if (
            entry.get("tool") == "order_query"
            and payload.get("order_id")
            and not payload.get("error")
        ):
            order_cards.append(payload)
        elif entry.get("tool") == "order_list":
            for order in payload.get("orders", []):
                if (
                    isinstance(order, dict)
                    and order.get("order_id")
                    and not order.get("error")
                ):
                    order_cards.append(order)
    response = result["final_response"]
    if interrupted:
        # 图暂停在 human_review：本轮给用户的是等待提示，
        # 最终答复由客服决定后的恢复流程写入会话历史。
        response = "您的退款申请已提交人工审核，客服处理后将继续为您跟进。"
    elif not result["compliance_passed"]:
        response = COMPLIANCE_BLOCKED_REPLY
        order_cards = []
    knowledge_sources = []
    if result["compliance_passed"] and not interrupted and result.get("current_agent") == "knowledge_rag":
        for evidence in sub_results.get("knowledge_rag_context", [])[:3]:
            source = evidence.get("source")
            if isinstance(source, str) and source and source in response and source not in knowledge_sources:
                knowledge_sources.append(source)
    # 回答与引用已在图内组装并检查；此处只持久化、传输，不再追加原始证据。

    await call_storage(
        working_memory.update,
        session_id,
        {
            "user_id": user_id,
            "last_intent": result.get("intent", ""),
            "current_agent": result.get("current_agent", ""),
            "compliance_passed": result.get("compliance_passed", False),
            "compliance_reason": result.get("compliance_reason", ""),
            "last_response": response,
        },
        user_id=user_id,
    )

    chat_response = ChatResponse(
        response=response,
        session_id=session_id,
        message_id=message_id,
        intent=result["intent"],
        current_agent=result["current_agent"],
        compliance_passed=result["compliance_passed"],
        compliance_reason=result["compliance_reason"],
        awaiting_human=interrupted,
        knowledge_decision=knowledge_decision,
        knowledge_sources=knowledge_sources,
        handoff_required=handoff_required,
        order_cards=order_cards,
        trace_id=get_request_id(),
    )
    await call_storage(
        mysql_store.finish_chat_turn, session_id, user_id, message_id, chat_response.model_dump()
    )
    await short_term_memory.refresh_history_cache(session_id)
    return chat_response


async def _mark_chat_failed(request: ChatRequest, user_id: str):
    try:
        await call_storage(mysql_store.fail_chat_turn, request.session_id, user_id, request.message_id)
        await short_term_memory.refresh_history_cache(request.session_id)
    except Exception as exc:
        logger.warning("Chat turn status update unavailable (%s)", type(exc).__name__)


async def _raise_session_busy(session_id: str, message: str):
    retry_after = max(1, await call_storage(session_turn_retry_after, session_id))
    raise HTTPException(status_code=409, detail=message, headers={"Retry-After": str(retry_after)})


@app.post("/api/chat", response_model=ChatResponse)
@trace_agent_call("api")
async def chat(
    request: ChatRequest,
    current_user: dict = Depends(get_current_user),
):
    request.session_id = request.session_id or str(uuid.uuid4())
    token = uuid.uuid4().hex
    # 同会话轮锁：并发消息会踩踏暂停线程，这里串行化处理。
    try:
        if not await call_storage(claim_session_turn, request.session_id, token):
            await _raise_session_busy(request.session_id, "会话正在处理其他请求，请稍后重试")
        with trace_scope(
            get_request_id() or uuid.uuid4().hex, current_user["id"], request.session_id
        ):
            return await _chat_locked(request, current_user)
    except HTTPException as error:
        error.headers = {**(error.headers or {}), "X-Message-Id": request.message_id, "X-Session-Id": request.session_id}
        raise
    finally:
        with anyio.CancelScope(shield=True):
            # Token-scoped release also covers cancellation during acquisition.
            await call_storage(release_session_turn, request.session_id, token)


async def _chat_locked(request: ChatRequest, current_user: dict):
    session_id, initial_state, config = await _prepare_chat(request, current_user)
    if initial_state and "_cached_response" in initial_state:
        return ChatResponse(**initial_state["_cached_response"])

    try:
        result = (
            initial_state["_completed_graph"]
            if initial_state and "_completed_graph" in initial_state
            else await asyncio.wait_for(
                graph.ainvoke(initial_state, config=config), timeout=120
            )
        )
        return await _finalize_chat(
            session_id, current_user["id"], request.message, result, request.message_id
        )
    except ContextBudgetExceeded as exc:
        await _mark_chat_failed(request, current_user["id"])
        raise HTTPException(status_code=413, detail=CONTEXT_LIMIT_MESSAGE) from exc
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            await _mark_chat_failed(request, current_user["id"])
        raise
    except Exception as exc:
        await _mark_chat_failed(request, current_user["id"])
        raise HTTPException(
            status_code=500,
            detail="Agent 处理失败，请稍后重试",
        ) from exc

# 节点名 → 用户可读的处理阶段描述，SSE status 事件使用。
NODE_STATUS = {
    "supervisor_route": "正在判断问题类型",
    "knowledge_rag": "正在查询知识库",
    "ticket_handler": "正在处理业务请求",
    "fallback": "正在生成兜底回答",
    "compliance_checker": "正在进行合规检查",
    "rewrite": "正在根据合规反馈重写回答",
    "human_review": "已转人工审核，等待客服处理",
    "synthesize": "正在整理最终回答",
    "compliance_blocked": "回答未通过检查，已使用安全提示",
}


def _sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@app.post("/api/chat/stream")
@trace_agent_call("api_stream")
async def chat_stream(
    request: ChatRequest,
    current_user: dict = Depends(get_current_user),
):
    """SSE 流式聊天：实时推送 Agent 处理阶段，最后给 final 事件。"""
    request.session_id = request.session_id or str(uuid.uuid4())
    token = uuid.uuid4().hex
    claimed = False
    try:
        claimed = await call_storage(claim_session_turn, request.session_id, token)
        if not claimed:
            await _raise_session_busy(request.session_id, "会话正在处理其他请求，请稍后重试")
        session_id, initial_state, config = await _prepare_chat(request, current_user)
    except BaseException as error:
        # 用 BaseException：客户端断开（CancelledError）也必须释放轮锁。
        with anyio.CancelScope(shield=True):
            try:
                if claimed:
                    await _mark_chat_failed(request, current_user["id"])
            finally:
                await call_storage(release_session_turn, request.session_id, token)
        if isinstance(error, HTTPException):
            error.headers = {**(error.headers or {}), "X-Message-Id": request.message_id, "X-Session-Id": request.session_id}
        raise

    async def event_stream():
        yield ({"event": "session", "session_id": session_id, "message_id": request.message_id})
        if initial_state and "_cached_response" in initial_state:
            yield ({"event": "final", **initial_state["_cached_response"]})
            return
        if initial_state and "_completed_graph" in initial_state:
            response = await _finalize_chat(
                session_id, current_user["id"], request.message,
                initial_state["_completed_graph"], request.message_id,
            )
            yield ({"event": "final", **response.model_dump()})
            return

        # A resumed stream emits only remaining nodes; retain earlier tool results
        # and compliance fields from the checkpoint when assembling its response.
        merged: dict[str, Any] = (
            dict((await graph.aget_state(config)).values) if initial_state is None else {}
        )
        interrupted = False
        try:
            async for update in graph.astream(
                initial_state,
                config=config,
                stream_mode="updates",
            ):
                for node_name, delta in update.items():
                    if node_name == "__interrupt__":
                        # 暂停信号：delta 是 Interrupt 元组，不能混进 merged。
                        interrupted = True
                        continue
                    if delta:
                        merged.update(delta)
                    yield (
                        {
                            "event": "status",
                            "node": node_name,
                            "message": NODE_STATUS.get(node_name, node_name),
                        }
                    )
        except ContextBudgetExceeded:
            yield ({"event": "error", "code": "context_budget_exceeded", "message": CONTEXT_LIMIT_MESSAGE})
            return
        except Exception:
            yield ({"event": "error", "message": "Agent 处理失败，请稍后重试"})
            return

        if (
            not merged.get("final_response")
            and "fallback" not in merged
            and not interrupted
        ):
            yield ({"event": "error", "message": "Agent 处理失败，请稍后重试"})
            return

        result = {
            "final_response": merged.get("final_response", ""),
            "intent": merged.get("intent", ""),
            "current_agent": merged.get("current_agent", ""),
            "compliance_passed": merged.get("compliance_passed", False),
            "compliance_reason": merged.get("compliance_reason", ""),
            "sub_results": merged.get("sub_results", {}),
            "__interrupt__": interrupted,
        }
        if result["__interrupt__"]:
            yield (
                {
                    "event": "status",
                    "node": "human_review",
                    "message": "已转人工审核，等待客服处理",
                }
            )
        chat_response = await _finalize_chat(
            session_id,
            current_user["id"],
            request.message,
            result,
            request.message_id,
        )
        yield ({"event": "final", **chat_response.model_dump()})

    async def locked_stream():
        stream = event_stream()
        cleaned = False

        async def cleanup():
            nonlocal cleaned
            if cleaned:
                return
            # Browsers cancel their SSE reader after final. Starlette also cancels
            # on disconnect, so awaited persistence/release must be shielded.
            with anyio.CancelScope(shield=True):
                try:
                    await stream.aclose()
                finally:
                    try:
                        await _mark_chat_failed(request, current_user["id"])
                    finally:
                        await call_storage(release_session_turn, session_id, token)
                        cleaned = True

        deadline = asyncio.get_running_loop().time() + 120
        try:
            while True:
                remaining = max(0, deadline - asyncio.get_running_loop().time())
                try:
                    with trace_scope(trace_id, current_user["id"], session_id):
                        event = await asyncio.wait_for(stream.__anext__(), timeout=remaining)
                except StopAsyncIteration:
                    break
                if event["event"] in {"final", "error"}:
                    # A terminal event promises the next turn can start now.
                    await cleanup()
                yield _sse(event)
        except asyncio.TimeoutError:
            await cleanup()
            yield _sse({"event": "error", "message": "Agent 处理超时，请稍后重试"})
        except Exception:
            await cleanup()
            yield _sse({"event": "error", "message": "回答尚未确认保存，请稍后重试"})
        finally:
            await cleanup()

    trace_id = get_request_id() or uuid.uuid4().hex
    return StreamingResponse(
        locked_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/history/{session_id}")
async def get_history(
    session_id: str,
    current_user: dict = Depends(get_current_user),
):
    if not await call_storage(user_owns_session, session_id, current_user["id"]):
        raise HTTPException(status_code=403, detail="会话不属于当前用户")
    history = await _session_history(session_id, current_user["id"])
    return {"session_id": session_id, "messages": history}


@app.get("/api/history/{session_id}/messages")
async def get_history_page(
    session_id: str,
    limit: int = Query(30, ge=1, le=100),
    before: str | None = Query(None, min_length=1, max_length=1024),
    current_user: dict = Depends(get_current_user),
):
    """完整会话原文分页：只读本人的持久化数据，不使用模型热窗口。"""
    if not await call_storage(user_owns_session, session_id, current_user["id"]):
        raise HTTPException(status_code=403, detail="会话不属于当前用户")
    try:
        return await asyncio.to_thread(
            read_history_page, mysql_store, session_id, current_user["id"], limit, before
        )
    except InvalidHistoryCursor as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (MySQLUnavailableError, sqlite3.Error) as exc:
        raise HTTPException(status_code=503, detail="历史记录暂时无法完整读取，请稍后重试") from exc


@app.get("/health")
async def health_check():
    knowledge_status = long_term_memory.knowledge_status()
    overall_status = {
        "degraded": "degraded",
        "empty": "degraded",
        "unknown": "unknown",
        "ready": "healthy",
    }[knowledge_status]
    return {
        "status": overall_status,
        "version": "1.0.0",
        "knowledge_base": {
            "status": knowledge_status,
            "documents": len(long_term_memory.documents),
        },
    }


@app.get("/api/sessions")
async def get_sessions(current_user: dict = Depends(get_current_user)):
    """返回当前用户自己的会话列表。"""
    sessions = await call_storage(list_user_sessions, current_user["id"])
    result = []
    for session in sessions:
        history = await short_term_memory.get_history(
            session["session_id"],
            last_n=1,
        )
        first_message = history[0]["content"] if history else "新会话"
        result.append({**session, "title": first_message[:28]})
    return {"sessions": result}


@app.get("/api/metrics")
async def get_agent_metrics(operator: dict = Depends(require_role("agent", "admin"))):
    """运行指标属于运维信息，仅限客服/管理员查看。"""
    return {"agent_metrics": get_metrics().get_summary()}


@app.post("/api/auth/register", response_model=AuthResponse, status_code=201)
def register(request: AuthRequest, response: Response):
    username = request.username.strip()
    if len(username) < 3 or len(request.password) < 6:
        raise HTTPException(
            status_code=400,
            detail="用户名至少 3 个字符，密码至少 6 位",
        )
    if get_user_by_username(username) is not None:
        raise HTTPException(status_code=409, detail="用户名已存在")

    try:
        user = create_user(username, request.password)
    except Exception as exc:
        raise HTTPException(status_code=409, detail="用户名已存在") from exc

    token = create_access_token(user["id"], user["username"])
    set_auth_cookie(response, token)
    return AuthResponse(access_token=token, user=user)


def _extract_bearer_token(request: Request) -> str:
    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return ""


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    """吊销当前令牌并清除 Cookie，避免登出后令牌继续可用。

    支持两种携带方式：Authorization: Bearer（评测脚本/CLI）与
    httpOnly Cookie（浏览器）。确定行为：与 get_current_user 的优先级
    一致，Bearer 优先；若两者同时存在，能解析的有效令牌都执行吊销，
    保证没有可用残余。无效/过期令牌静默忽略，仍清除 Cookie。
    """
    candidates: list[str] = []
    bearer_token = _extract_bearer_token(request)
    if bearer_token:
        candidates.append(bearer_token)
    cookie_token = request.cookies.get("agent_token")
    if cookie_token and cookie_token not in candidates:
        candidates.append(cookie_token)
    for token in candidates:
        try:
            payload = jwt.decode(
                token,
                require_jwt_secret(),
                algorithms=["HS256"],
            )
            if payload.get("jti") and payload.get("exp"):
                revoke_token(
                    payload["jti"],
                    datetime.fromtimestamp(payload["exp"], timezone.utc).isoformat(),
                )
        except (jwt.InvalidTokenError, RuntimeError, ValueError, TypeError):
            continue
    clear_auth_cookie(response)
    return {"detail": "logged out"}


@app.post("/api/auth/login", response_model=AuthResponse)
def login(request: AuthRequest, http_request: Request, response: Response):
    _check_login_rate_limit(http_request.client.host, request.username.strip())
    row = get_user_by_username(request.username.strip())
    if row is None or not verify_password(request.password, row["password_hash"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="用户名或密码错误",
        )

    user = {
        "id": row["id"],
        "username": row["username"],
        "role": row["role"],
        "created_at": row["created_at"],
    }
    token = create_access_token(user["id"], user["username"])
    set_auth_cookie(response, token)
    return AuthResponse(access_token=token, user=user)


@app.get("/api/auth/me")
async def me(current_user: dict = Depends(get_current_user)):
    return {"user": current_user}
