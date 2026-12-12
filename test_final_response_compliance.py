"""最终发送文本必须是最后一次合规检查的文本。模型均为受控替身。"""

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage

from agents.knowledge_rag import KnowledgeRAGAgent
from agents.supervisor import create_supervisor_graph


class WorkingMemory:
    def get_context(self, *args):
        return {}

    def update(self, *args, **kwargs):
        pass


class ScriptedLLM:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.inputs = []

    def bind_tools(self, *args, **kwargs):
        return self

    async def ainvoke(self, messages, **kwargs):
        self.inputs.append(messages)
        return SimpleNamespace(content=next(self.replies))


PASS = json.dumps({"passed": True, "risk_level": "low"})


def initial_state(**overrides):
    return {
        "messages": [HumanMessage(content="退款政策")],
        "session_id": "final-review-test", "user_id": "test-user",
        "intent": "", "current_agent": "", "final_response": "",
        "compliance_passed": False, "compliance_reason": "",
        "compliance_retries": 0, "sub_results": {},
        "pending_handoff": {}, "handoff_decision": {}, **overrides,
    }


def knowledge_graph(monkeypatch, llm, evidence):
    async def answer(self, state):
        return {"final_response": "请在签收后七天内申请。", "sub_results": {
            "knowledge_rag": "请在签收后七天内申请。",
            "knowledge_rag_context": evidence,
        }}

    monkeypatch.setattr(KnowledgeRAGAgent, "process", answer)
    return create_supervisor_graph(llm, None, WorkingMemory(), None)


def test_composition_precedes_review_and_no_model_runs_after_review(monkeypatch):
    llm = ScriptedLLM([PASS, "联系 13800138000"])
    graph = knowledge_graph(monkeypatch, llm, [{"source": "退货政策", "content": "七天内申请"}])

    async def run():
        events = [event async for event in graph.astream(initial_state(),
            {"configurable": {"thread_id": uuid.uuid4().hex}}, stream_mode="updates")]
        return events

    events = asyncio.run(run())
    nodes = [next(iter(event)) for event in events]
    assert nodes[-1] == "compliance_checker"
    assert nodes.index("synthesize") < nodes.index("compliance_checker")
    assert len(llm.inputs) == 1
    reviewed = llm.inputs[0][-1].content.split("Assistant answer:\n", 1)[1].split("\n\nTrusted", 1)[0]
    composed = next(event["synthesize"]["final_response"] for event in events if "synthesize" in event)
    assert reviewed == composed
    assert "退货政策：七天内申请" in reviewed


def test_unsafe_citation_is_checked_and_successful_rewrite_survives(monkeypatch):
    llm = ScriptedLLM(["请通过官方渠道办理退货。", PASS])
    graph = knowledge_graph(monkeypatch, llm, [{"source": "退货政策", "content": "联系 13800138000"}])
    result = asyncio.run(graph.ainvoke(initial_state(), {"configurable": {"thread_id": uuid.uuid4().hex}}))
    assert result["compliance_retries"] == 1
    assert result["compliance_passed"] is True
    assert result["final_response"] == "请通过官方渠道办理退货。"
    assert "13800138000" not in result["final_response"]


def test_api_never_appends_unreviewed_evidence(monkeypatch):
    import api.main as api_main

    saved = []

    class History:
        async def add_message(self, session_id, role, content, **kwargs):
            saved.append((role, content))

    monkeypatch.setattr(api_main, "working_memory", WorkingMemory())
    monkeypatch.setattr(api_main, "short_term_memory", History())
    result = initial_state(intent="knowledge_rag", current_agent="knowledge_rag",
        final_response="请通过官方渠道办理退货。", compliance_passed=True,
        sub_results={"knowledge_rag_context": [{"source": "旧证据", "content": "13800138000"}],
                     "handoff_required": True})
    response = asyncio.run(api_main._finalize_chat("session", "user", "问题", result))
    assert response.response == result["final_response"]
    assert saved[-1] == ("assistant", response.response)


def test_human_review_note_cannot_bypass_final_rules():
    llm = ScriptedLLM([])
    graph = create_supervisor_graph(llm, None, WorkingMemory(), None)
    config = {"configurable": {"thread_id": uuid.uuid4().hex}}

    async def run():
        await graph.aupdate_state(config, initial_state(current_agent="ticket_handler",
            handoff_decision={"action": "need_info", "note": "联系 13800138000"}), as_node="human_review")
        return await graph.ainvoke(None, config)

    result = asyncio.run(run())
    assert result["compliance_passed"] is False
    assert "13800138000" not in result["final_response"]
    assert len(llm.inputs) == 0, "人工决定不能交给自由生成的改写替换"


def test_old_pending_synthesizer_checkpoint_is_reviewed_after_restart(tmp_path):
    """旧拓扑中已通过检查、尚未合成的断点，在新图上恢复后必须检查引用。"""
    import aiosqlite
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
    from langgraph.graph import END, StateGraph
    from agents.supervisor import AgentState

    config = {"configurable": {"thread_id": uuid.uuid4().hex}}
    path = str(tmp_path / "old-checkpoint.sqlite3")

    async def unavailable(state):
        raise RuntimeError("old synthesizer unavailable")

    async def run():
        async with aiosqlite.connect(path) as connection:
            old = StateGraph(AgentState)
            old.add_node("synthesize", unavailable)
            old.set_entry_point("synthesize")
            old.add_edge("synthesize", END)
            graph = old.compile(checkpointer=AsyncSqliteSaver(connection))
            with pytest.raises(RuntimeError, match="old synthesizer unavailable"):
                await graph.ainvoke(initial_state(current_agent="knowledge_rag",
                    final_response="旧的安全回答", compliance_passed=True,
                    sub_results={"knowledge_rag_context": [{"source": "旧引用", "content": "13800138000"}]}), config)
            assert (await graph.aget_state(config)).next == ("synthesize",)
        async with aiosqlite.connect(path) as connection:
            llm = ScriptedLLM(["请通过官方渠道办理退货。", PASS])
            graph = create_supervisor_graph(llm, None, WorkingMemory(), None,
                checkpointer=AsyncSqliteSaver(connection))
            result = await graph.ainvoke(None, config)
            assert result["compliance_retries"] == 1
            assert result["compliance_passed"] is True
            assert result["final_response"] == "请通过官方渠道办理退货。"

    asyncio.run(run())
