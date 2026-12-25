"""Live evaluation must not spend requests on a known unavailable knowledge base."""

import asyncio
import json

import httpx
import pytest

from evaluation.run_rag_eval import evaluate, summarize


CASE = {"id": "policy", "question": "退货政策？", "expected_source": "POL-X",
        "expected_action": "answer", "expected_keywords": ["7"]}
STATUS = {"status": "ready", "documents": 22, "corpus_fingerprint": "corpus",
          "configuration_fingerprint": "config"}
ANSWER = {"response": "7 天内申请。POL-X v1 §A", "knowledge_sources": ["POL-X v1 §A"],
          "knowledge_decision": "answer", "compliance_passed": True}


def test_known_degraded_knowledge_skips_all_planned_chat_requests():
    requests = []

    def serve(request):
        requests.append(request.url.path)
        if request.url.path == "/api/knowledge/status":
            return httpx.Response(200, json={**STATUS, "status": "degraded"})
        return httpx.Response(200, json={**ANSWER, "knowledge_decision": "degraded"})

    async def exercise():
        async with httpx.AsyncClient(base_url="http://fixture", transport=httpx.MockTransport(serve)) as client:
            return await evaluate(client, [CASE], repeat=3)

    rows, _, _, _ = asyncio.run(exercise())
    assert "/api/chat" not in requests
    assert len(rows) == 3
    assert all(row["skipped"] and not row["attempted"] for row in rows)
    summary = summarize(rows)
    assert summary["attempted_samples"] == 0 and summary["skipped_samples"] == 3
    assert summary["failed"] == 0 and summary["unavailable_or_invalid"] == 0
    assert summary["p95_ms"] is None and summary["source_match_percent"] is None


def test_unknown_readiness_stops_after_first_actual_degraded_reply():
    chats = []

    def serve(request):
        if request.url.path == "/api/knowledge/status":
            return httpx.Response(200, json={**STATUS, "status": "unknown"})
        chats.append(json.loads(request.content))
        return httpx.Response(200, json={**ANSWER, "knowledge_decision": "degraded"})

    async def exercise():
        async with httpx.AsyncClient(base_url="http://fixture", transport=httpx.MockTransport(serve)) as client:
            return await evaluate(client, [CASE], repeat=3)

    rows, _, _, _ = asyncio.run(exercise())
    assert len(chats) == 1
    assert rows[0]["attempted"] and not rows[0]["valid"]
    assert all(row["skipped"] for row in rows[1:])
    summary = summarize(rows)
    assert summary["failed"] == 1 and summary["skipped_samples"] == 2
    assert summary["latency_samples"] == 0


@pytest.mark.parametrize("changes", [
    {"status": "empty", "documents": 0}, {"status": "unknown", "documents": 0},
    {"status": "unexpected"}, {"status": None}, {"status": []}, {"documents": None},
    {"corpus_fingerprint": ""}, {"configuration_fingerprint": ""},
])
def test_unusable_or_incomplete_preflight_does_not_start_chat(changes):
    chats = []

    def serve(request):
        if request.url.path == "/api/knowledge/status":
            return httpx.Response(200, json={**STATUS, **changes})
        chats.append(request)
        return httpx.Response(200, json=ANSWER)

    async def exercise():
        async with httpx.AsyncClient(base_url="http://fixture", transport=httpx.MockTransport(serve)) as client:
            return await evaluate(client, [CASE])

    rows, _, _, _ = asyncio.run(exercise())
    assert not chats
    assert rows[0]["skipped"] and not rows[0]["attempted"]


def test_cli_writes_a_blocked_report_and_returns_failure_without_leaking_token(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace
    from evaluation import run_rag_eval
    from evaluation.suite import compare

    case_file = tmp_path / "cases.jsonl"
    case_file.write_text(json.dumps(CASE), encoding="utf-8")
    report_file = tmp_path / "blocked.json"
    requests = []

    def serve(request):
        requests.append(request.url.path)
        return httpx.Response(200, json={**STATUS, "status": "degraded"})

    client = httpx.AsyncClient(base_url="http://fixture", transport=httpx.MockTransport(serve))
    monkeypatch.setattr(run_rag_eval.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setenv("EVALUATION_BEARER_TOKEN", "private-test-token-never-in-report")
    args = SimpleNamespace(api_url="http://fixture", cases=case_file, repeat=3, output=report_file)
    assert asyncio.run(run_rag_eval.run(args)) == 1
    report = json.loads(report_file.read_text(encoding="utf-8"))
    assert report["evaluation_complete"] is False
    assert report["blocked_reason"] == "knowledge_degraded"
    assert report["summary"]["skipped_samples"] == 3
    assert report["summary"]["attempted_samples"] == 0
    assert report["failures"] == []  # skipped samples are not failed attempts
    assert "evaluation_incomplete" in compare(report, report)["reasons"]
    assert "/api/chat" not in requests
    assert "private-test-token" not in report_file.read_text(encoding="utf-8") + capsys.readouterr().out


def test_blocked_run_reports_why_the_knowledge_base_is_degraded(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace
    from evaluation import run_rag_eval

    error = {"type": "ValueError", "http_status": 401, "code": "InvalidApiKey"}
    case_file = tmp_path / "cases.jsonl"
    case_file.write_text(json.dumps(CASE), encoding="utf-8")
    report_file = tmp_path / "blocked.json"

    def serve(request):
        return httpx.Response(200, json={**STATUS, "status": "degraded", "error": error})

    client = httpx.AsyncClient(base_url="http://fixture", transport=httpx.MockTransport(serve))
    monkeypatch.setattr(run_rag_eval.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setenv("EVALUATION_BEARER_TOKEN", "private-test-token")
    args = SimpleNamespace(api_url="http://fixture", cases=case_file, repeat=1, output=report_file)
    assert asyncio.run(run_rag_eval.run(args)) == 1
    report = json.loads(report_file.read_text(encoding="utf-8"))
    assert report["blocked_reason"] == "knowledge_degraded"
    assert report["knowledge_error"] == error
    summary = json.loads(capsys.readouterr().out.splitlines()[0])
    assert summary["blocked_reason"] == "knowledge_degraded" and summary["knowledge_error"] == error


@pytest.mark.parametrize("status_code", [401, 403, 429])
def test_chat_auth_or_rate_limit_stops_remaining_requests(status_code):
    chats = []

    def serve(request):
        if request.url.path == "/api/knowledge/status":
            return httpx.Response(200, json=STATUS)
        chats.append(request)
        return httpx.Response(status_code, json={"detail": "not saved in report"})

    async def exercise():
        async with httpx.AsyncClient(base_url="http://fixture", transport=httpx.MockTransport(serve)) as client:
            return await evaluate(client, [CASE], repeat=2)

    rows, _, _, _ = asyncio.run(exercise())
    assert len(chats) == 1
    assert rows[0]["attempted"] and rows[0]["error"] == f"http_{status_code}"
    assert rows[1]["skipped"] and rows[1]["error"] == f"chat_http_{status_code}"


@pytest.mark.parametrize("readiness", ["ready", "unknown"])
def test_complete_healthy_run_remains_comparable(tmp_path, monkeypatch, readiness):
    from types import SimpleNamespace
    from evaluation import run_rag_eval
    from evaluation.suite import compare

    cases = tmp_path / "cases.jsonl"
    cases.write_text(json.dumps(CASE), encoding="utf-8")
    target = tmp_path / "complete.json"
    chats = []

    def serve(request):
        if request.url.path == "/api/knowledge/status":
            return httpx.Response(200, json={**STATUS, "status": readiness})
        chats.append(request)
        return httpx.Response(200, json=ANSWER)

    client = httpx.AsyncClient(base_url="http://fixture", transport=httpx.MockTransport(serve))
    monkeypatch.setattr(run_rag_eval.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setenv("EVALUATION_BEARER_TOKEN", "dummy-evaluation-token")
    args = SimpleNamespace(api_url="http://fixture", cases=cases, repeat=2, output=target)
    assert asyncio.run(run_rag_eval.run(args)) == 0
    report = json.loads(target.read_text(encoding="utf-8"))
    assert len(chats) == 2
    assert report["evaluation_complete"] is True and not report["blocked_reason"]
    assert report["summary"]["passed"] == 2 and report["summary"]["skipped_samples"] == 0
    assert compare(report, report)["comparable"] is True


def test_normal_policy_refusal_does_not_stop_following_cases():
    refusal = {**CASE, "id": "missing-policy", "question": "缺失政策？",
               "expected_action": "refuse", "expected_source": None, "expected_keywords": ["人工"]}
    chats = []

    def serve(request):
        if request.url.path == "/api/knowledge/status":
            return httpx.Response(200, json=STATUS)
        chats.append(json.loads(request.content)["message"])
        answer = {**ANSWER, "response": "请联系人工客服确认。", "knowledge_decision": "refuse",
                  "knowledge_sources": []} if len(chats) == 1 else ANSWER
        return httpx.Response(200, json=answer)

    async def exercise():
        async with httpx.AsyncClient(base_url="http://fixture", transport=httpx.MockTransport(serve)) as client:
            return await evaluate(client, [refusal, CASE])

    rows, _, _, _ = asyncio.run(exercise())
    assert chats == [refusal["question"], CASE["question"]]
    assert all(row["passed"] and row["attempted"] for row in rows)


@pytest.mark.parametrize("ending", ["unavailable", "degraded", "changed"])
def test_cli_rejects_unusable_final_snapshot(tmp_path, monkeypatch, ending):
    from types import SimpleNamespace
    from evaluation import run_rag_eval

    cases = tmp_path / "cases.jsonl"
    cases.write_text(json.dumps(CASE), encoding="utf-8")
    output = tmp_path / "report.json"
    snapshots = []

    def serve(request):
        if request.url.path == "/api/chat":
            return httpx.Response(200, json=ANSWER)
        snapshots.append(True)
        if len(snapshots) == 1:
            return httpx.Response(200, json=STATUS)
        if ending == "unavailable":
            return httpx.Response(503, json={})
        return httpx.Response(200, json={**STATUS, **(
            {"status": "degraded"} if ending == "degraded" else {"corpus_fingerprint": "changed"}
        )})

    client = httpx.AsyncClient(base_url="http://fixture", transport=httpx.MockTransport(serve))
    monkeypatch.setattr(run_rag_eval.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setenv("EVALUATION_BEARER_TOKEN", "dummy-evaluation-token")
    args = SimpleNamespace(api_url="http://fixture", cases=cases, repeat=1, output=output)
    assert asyncio.run(run_rag_eval.run(args)) == 1
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["evaluation_complete"] is False
    assert report["blocked_reason"]
