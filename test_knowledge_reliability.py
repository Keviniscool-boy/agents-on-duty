"""Knowledge auxiliary failure, reviewed provenance and honest live evaluation."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage

from agents.knowledge_rag import KnowledgeRAGAgent
from memory.model_context import ContextBudgetExceeded


@pytest.mark.parametrize("stage", ["rewrite", "rerank"])
@pytest.mark.parametrize("failure", ["timeout", "exception"])
def test_optional_stage_falls_back_without_losing_original_query_or_candidates(monkeypatch, stage, failure):
    import agents.knowledge_rag as module
    monkeypatch.setattr(module, "AUXILIARY_TIMEOUT_SECONDS", .01, raising=False)
    cancelled = []
    class Model:
        async def ainvoke(self, messages):
            if failure == "exception":
                raise RuntimeError("provider private error")
            try:
                await asyncio.sleep(5)
            finally:
                cancelled.append(True)
    documents = [{"source": "POL-X v1 §A", "content": "fact", "score": .9}]
    agent = KnowledgeRAGAgent(Model(), None)
    async def exercise():
        if stage == "rewrite":
            assert await asyncio.wait_for(agent.rewrite_query("original question"), .3) == "original question"
        else:
            assert await asyncio.wait_for(agent.rerank_documents("original", documents), .3) == documents
    asyncio.run(exercise())
    if failure == "timeout":
        assert cancelled == [True], "timed out auxiliary requests must be cancelled"


@pytest.mark.parametrize("stage", ["rewrite", "rerank"])
def test_budget_rejection_never_uses_auxiliary_fallback(stage):
    model = SimpleNamespace(ainvoke=AsyncMock(side_effect=ContextBudgetExceeded("over budget")))
    agent = KnowledgeRAGAgent(model, None)
    with pytest.raises(ContextBudgetExceeded):
        asyncio.run(agent.rewrite_query("question") if stage == "rewrite" else agent.rerank_documents("q", [{"content": "fact"}]))


def test_both_auxiliary_failures_still_generate_once_from_actual_search_results(monkeypatch):
    class Model:
        def __init__(self):
            self.calls = []
        async def ainvoke(self, messages):
            self.calls.append(messages)
            if len(self.calls) < 3:
                raise RuntimeError("auxiliary unavailable")
            return AIMessage(content="需人工审核，来源 POL-MEMBER-001 v1.0 §会员先行退款")
    memory = SimpleNamespace(search=AsyncMock(return_value=[{
        "source": "POL-MEMBER-001 v1.0 §会员先行退款", "content": "先行退款仍需人工审核。", "score": .9,
    }]))
    model = Model()
    result = asyncio.run(KnowledgeRAGAgent(model, memory).process({"messages": [HumanMessage(content="先行退款政策？")]}))
    memory.search.assert_awaited_once_with("先行退款政策？", top_k=5, min_score=.55)
    assert len(model.calls) == 3
    assert "先行退款仍需人工审核。" in model.calls[-1][-1].content
    assert result["sub_results"]["sources"] == ["POL-MEMBER-001 v1.0 §会员先行退款"]


@pytest.mark.parametrize("passed,answer,expected", [
    (True, "回答，来源 POL-X v1 §A", ["POL-X v1 §A"]),
    (True, "改写后没有引用", []),
    (False, "POL-X v1 §A", []),
])
def test_api_sources_only_include_actual_retrieval_that_survives_final_review(finalized_responses, passed, answer, expected):
    import api.main as api
    state = {"final_response": answer, "intent": "knowledge_rag", "current_agent": "knowledge_rag",
             "compliance_passed": passed, "compliance_reason": "",
             "sub_results": {"knowledge_rag_context": [{"source": "POL-X v1 §A", "content": "fact"},
                                                        {"source": "POL-OTHER v1 §B", "content": "other"}]}}
    response = asyncio.run(api._finalize_chat("session", "user", "q", state, "fixture-message"))
    assert response.knowledge_sources == expected


def test_corpus_fingerprint_changes_with_loaded_facts_but_does_not_expose_text():
    from knowledge.service import KnowledgeService
    memory = SimpleNamespace(documents=[{"content": "private corpus text", "source": "POL-X", "metadata": {}}])
    service = KnowledgeService(memory)
    first = service.status()
    assert "private corpus text" not in json.dumps(first)
    assert first["corpus_fingerprint"] == service.status()["corpus_fingerprint"]
    memory.documents[0]["content"] = "new fact"
    assert service.status()["corpus_fingerprint"] != first["corpus_fingerprint"]


CASE = {"id": "test", "question": "退货政策？", "expected_source": "POL-X", "expected_action": "answer", "expected_keywords": ["7"]}
DATA = {"response": "7 天内申请。POL-X v1 §A", "knowledge_sources": ["POL-X v1 §A"],
        "knowledge_decision": "answer", "compliance_passed": True}


@pytest.mark.parametrize("status,changes", [
    (500, {}), (200, {"knowledge_decision": "degraded"}),
    (200, {"compliance_passed": False}), (200, {"knowledge_sources": None}),
    (200, {"response": 12}),
])
def test_failed_or_old_schema_responses_never_count_as_correct(status, changes):
    from evaluation.run_rag_eval import score_response, summarize
    case = {**CASE, "expected_source": None, "expected_action": "refuse", "expected_keywords": []}
    row = score_response(case, status, {**DATA, **changes}, 5)
    assert not row["valid"] and not row["passed"]
    summary = summarize([row])
    summary = summarize([row])
    assert summary["valid_responses"] == 0 and summary["failed"] == 1
    assert summary["keyword_match_percent"] is None and summary["p50_ms"] is None


def test_business_cases_check_routing_and_stay_out_of_knowledge_metrics():
    from evaluation.run_rag_eval import score_response, summarize
    case = {"id": "b", "question": "查询物流要提供什么？", "expected_source": None,
            "expected_action": "business", "expected_keywords": ["订单号"]}
    reply = {"response": "请提供订单号。", "knowledge_sources": [], "knowledge_decision": "",
             "compliance_passed": True, "current_agent": "ticket_handler"}
    routed = score_response(case, 200, reply, 200)
    assert routed["passed"] and routed["action_match"]
    answered_by_knowledge = score_response(case, 200, {
        **reply, "current_agent": "knowledge_rag", "knowledge_decision": "answer",
        "knowledge_sources": ["POL-X v1 §A"],
    }, 9000)
    assert not answered_by_knowledge["valid"] and answered_by_knowledge["error"] == "not_routed_to_business"
    summary = summarize([routed, score_response(CASE, 200, DATA, 9000)])
    assert summary["business_routing_passed"] == 1 and summary["business_samples"] == 1
    assert summary["knowledge_samples"] == 1 and summary["latency_samples"] == 1
    assert summary["p50_ms"] == 9000 and summary["p95_ms"] == 9000


def test_case_expectations_accept_business_and_reject_unknown_actions(tmp_path):
    from collections import Counter
    from evaluation.run_rag_eval import CASES_PATH, load_cases
    unknown = tmp_path / "cases.jsonl"
    unknown.write_text('{"id":"a","question":"q","expected_action":"ticket"}\n', encoding="utf-8")
    with pytest.raises(ValueError):
        load_cases(unknown)
    # 固定集的预期随产品决定调整：三题走业务路径，三题拒答并建议转人工。
    assert Counter(c["expected_action"] for c in load_cases(CASES_PATH)) == {"answer": 30, "handoff": 3, "business": 3}


def test_case_expectations_reject_empty_keyword_alternative_groups(tmp_path):
    from evaluation.run_rag_eval import load_cases

    malformed = tmp_path / "malformed-keyword-groups.jsonl"
    malformed.write_text(
        json.dumps({
            "id": "bad-group", "question": "q", "expected_action": "answer",
            "expected_keywords": [], "expected_keyword_groups": [[]],
        }),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="keyword groups"):
        load_cases(malformed)


def test_evaluation_uses_this_response_sources_not_answer_mentions_alone():
    from evaluation.run_rag_eval import score_response
    assert score_response(CASE, 200, DATA, 10)["passed"]
    forged = score_response(CASE, 200, {**DATA, "knowledge_sources": []}, 10)
    assert not forged["source_match"] and not forged["citation_scope_valid"] and not forged["passed"]
    extra = score_response(CASE, 200, {**DATA, "response": DATA["response"] + " POL-FAKE"}, 10)
    assert not extra["citation_scope_valid"]


@pytest.mark.parametrize("changed", [False, True])
def test_live_evaluator_only_calls_status_and_chat_and_detects_corpus_drift(changed):
    from evaluation.run_rag_eval import evaluate, summarize
    calls = []
    def serve(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/knowledge/status":
            return httpx.Response(200, json={"status": "ready", "documents": 22,
                                             "corpus_fingerprint": "changed" if changed and len(calls) > 1 else "corpus",
                                             "configuration_fingerprint": "config"})
        assert request.url.path == "/api/chat"
        payload = json.loads(request.content)
        assert payload["message_id"] and payload["session_id"].startswith("rag-eval-")
        return httpx.Response(200, json=DATA)
    async def exercise():
        async with httpx.AsyncClient(base_url="http://fixture", transport=httpx.MockTransport(serve)) as client:
            return await evaluate(client, [CASE], repeat=2)
    rows, _, _, consistent = asyncio.run(exercise())
    assert consistent is not changed
    assert calls == [("GET", "/api/knowledge/status"), ("POST", "/api/chat"), ("POST", "/api/chat"), ("GET", "/api/knowledge/status")]
    assert summarize(rows)["passed"] == (0 if changed else 2)


def test_report_comparison_rejects_changed_server_configuration():
    from evaluation.suite import compare
    baseline = {"configuration_fingerprint": "old", "environment_consistent": True}
    candidate = {"configuration_fingerprint": "new", "environment_consistent": True}
    assert "configuration_fingerprint" in compare(baseline, candidate)["reasons"]


def test_model_timeout_is_recorded_as_cancelled_not_success(tmp_path, monkeypatch):
    from auth import database
    from tracing.llm import TracedChatModel
    from tracing.admin_audit import list_events, trace_scope
    from tracing.otel_config import get_metrics
    monkeypatch.setattr(database, "DATABASE_PATH", tmp_path / "audit.sqlite3")
    database.init_database()
    class WaitingModel:
        async def ainvoke(self, messages):
            await asyncio.sleep(5)
    async def exercise():
        with trace_scope("knowledge-timeout", "u", "s"):
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(TracedChatModel(WaitingModel(), "timeout-fixture").ainvoke([]), .01)
    asyncio.run(exercise())
    events = list_events(10, trace_id="knowledge-timeout")
    assert len(events) == 1 and events[0]["outcome"] == "cancelled"
    summary = get_metrics().get_summary()["model_calls"]["timeout-fixture"]
    assert summary["total_calls"] == 1 and summary["error_rate"] == 1


def test_reference_appendix_cannot_make_a_wrong_answer_pass_keyword_checks():
    from evaluation.run_rag_eval import score_response
    row = score_response(CASE, 200, {**DATA, "response": "可以在30天内退货。\n\n参考片段：\nPOL-X v1 §A：7 天内申请。"}, 10)
    assert row["source_match"] and not row["keyword_match"] and not row["passed"]


def test_keyword_scoring_ignores_spacing_and_punctuation_without_ignoring_meaning():
    from evaluation.run_rag_eval import score_response

    case = {**CASE, "expected_keywords": ["6个月", "30分钟"]}
    reply = {**DATA, "response": "期限为 6 个月，开户通常需要 15 至 30 分钟。来源 POL-X v1 §A"}

    row = score_response(case, 200, reply, 10)

    assert row["keyword_match"] and row["passed"]


def test_keyword_scoring_does_not_remove_decimal_points_from_facts():
    from evaluation.run_rag_eval import score_response

    case = {**CASE, "expected_keywords": ["3.5%"]}
    reply = {**DATA, "response": "参考年化收益率为 35%。来源 POL-X v1 §A"}

    row = score_response(case, 200, reply, 10)

    assert not row["keyword_match"] and not row["passed"]


def test_keyword_scoring_accepts_reviewed_alternatives_for_the_same_fact():
    from evaluation.run_rag_eval import score_response

    case = {**CASE, "expected_keywords": [],
            "expected_keyword_groups": [["不支持", "不适用", "不能"]]}
    reply = {**DATA, "response": "特殊商品不适用普通商品的七天无理由退货规则。来源 POL-X v1 §A"}

    row = score_response(case, 200, reply, 10)

    assert row["keyword_match"] and row["passed"]


def test_rag_prompt_keeps_policy_scope_visible_for_ambiguous_product_questions():
    class RecordingModel:
        def __init__(self):
            self.calls = []

        async def ainvoke(self, messages):
            self.calls.append(messages)
            replies = [
                "申请退货时商品需要满足什么条件？",
                "0,1",
                "普通商品状态及配件由人工核验；特殊商品不适用普通商品无理由退货。",
            ]
            return AIMessage(content=replies[len(self.calls) - 1])

    memory = SimpleNamespace(search=AsyncMock(return_value=[
        {"source": "POL-AFTER-MVP-001 v1 §无理由退货",
         "content": "商品状态及配件由人工核验。", "score": .9,
         "metadata": {"doc_id": "POL-AFTER-MVP-001",
                       "scope": {"product_types": ["normal"]}}},
        {"source": "POL-AFTER-SPECIAL-001 v1 §适用范围",
         "content": "特殊商品不适用普通商品的无理由退货规则。", "score": .8,
         "metadata": {"doc_id": "POL-AFTER-SPECIAL-001",
                       "scope": {"product_types": ["special"]}}},
        {"source": "POL-ACCOUNT-001 v1 §开户资料", "content": "开户指南。", "score": .7,
         "metadata": {"doc_id": "POL-ACCOUNT-001",
                       "scope": {"product_types": ["normal"]}}},
    ]))
    model = RecordingModel()

    result = asyncio.run(KnowledgeRAGAgent(model, memory).process({
        "messages": [HumanMessage(content="申请退货时商品需要满足什么条件？")]
    }))

    answer_prompt = model.calls[-1]
    prompt_text = "\n".join(message.content for message in answer_prompt)
    rerank_prompt = "\n".join(message.content for message in model.calls[1])
    assert "适用商品类型：normal" in rerank_prompt
    assert "适用商品类型：special" in rerank_prompt
    assert "保留各自适用类别" in model.calls[1][0].content
    assert "来源：POL-ACCOUNT-001 v1 §开户资料\n内容：开户指南。" in rerank_prompt
    assert "来源：POL-ACCOUNT-001 v1 §开户资料\n适用商品类型：" not in rerank_prompt
    assert "适用商品类型：normal" in prompt_text
    assert "适用商品类型：special" in prompt_text
    assert "用户未说明商品类别" in answer_prompt[0].content
    assert result["sub_results"]["sources"] == [
        "POL-AFTER-MVP-001 v1 §无理由退货",
        "POL-AFTER-SPECIAL-001 v1 §适用范围",
    ]


def test_non_after_sales_product_metadata_does_not_change_account_answers():
    class RecordingModel:
        def __init__(self):
            self.calls = []

        async def ainvoke(self, messages):
            self.calls.append(messages)
            replies = ["开户需要准备什么？", "0", "开户需要本人身份证原件。"]
            return AIMessage(content=replies[len(self.calls) - 1])

    memory = SimpleNamespace(search=AsyncMock(return_value=[
        {"source": "POL-ACCOUNT-001 v1 §开户资料",
         "content": "开户需要准备本人身份证原件。", "score": .9,
         "metadata": {"doc_id": "POL-ACCOUNT-001",
                       "scope": {"product_types": ["normal"]}}},
    ]))
    model = RecordingModel()

    result = asyncio.run(KnowledgeRAGAgent(model, memory).process({
        "messages": [HumanMessage(content="开户需要准备什么？")]
    }))

    prompt_text = "\n".join(message.content for message in model.calls[-1])
    assert "适用商品类型" not in prompt_text
    assert "售后商品政策" not in model.calls[-1][0].content
    assert "开户需要本人身份证原件" in result["final_response"]
