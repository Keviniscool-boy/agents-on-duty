"""Evaluate actual reviewed chat replies; no second retriever or local auth writes."""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
from pathlib import Path
import re
import sys
import time
import uuid

import httpx

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
from evaluation.suite import build_report, dataset_info, write_report

CASES_PATH = Path(__file__).with_name("rag_cases.jsonl")
# business：产品决定这类问题交给订单 / 人工路径，回答不经过知识库，也不带来源。
EXPECTED_ACTIONS = {"answer", "refuse", "handoff", "business"}


def load_cases(path=CASES_PATH):
    cases = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
    if not cases or len({c["id"] for c in cases}) != len(cases):
        raise ValueError("evaluation cases must be nonempty with unique IDs")
    for case in cases:
        if not case.get("question") or case.get("expected_action") not in EXPECTED_ACTIONS:
            raise ValueError("invalid evaluation case")
        keyword_groups = case.get("expected_keyword_groups", [])
        if not isinstance(keyword_groups, list) or any(
            not isinstance(group, list) or not group
            or any(not isinstance(keyword, str) or not keyword.strip() for keyword in group)
            for group in keyword_groups
        ):
            raise ValueError("invalid expected keyword groups")
    return cases


def score_response(case, status, data, elapsed_ms, *, error=""):
    data = data if isinstance(data, dict) else {}
    answer = data.get("response", "")
    sources = data.get("knowledge_sources")
    decision = data.get("knowledge_decision", "")
    business = case["expected_action"] == "business"
    valid = (not error and status == 200 and isinstance(answer, str) and bool(answer.strip())
             and data.get("compliance_passed") is True
             and (data.get("current_agent") == "ticket_handler" if business else
                  isinstance(sources, list) and all(isinstance(s, str) and s for s in sources)
                  and decision in {"answer", "refuse"}))
    if not valid:
        error = error or (f"http_{status}" if status != 200 else
                          "not_routed_to_business" if business else "invalid_or_degraded_reply")
    sources = sources if isinstance(sources, list) and all(isinstance(s, str) for s in sources) else []
    actual_action = "business" if business else ("handoff" if data.get("handoff_required") is True else decision)
    expected_source = case.get("expected_source")
    # These are lexical regression checks, not factual entailment scores.
    source_match = (any(s.startswith(expected_source + " ") for s in sources) if expected_source else not sources)
    mentioned_ids = set(re.findall(r"\bPOL-[A-Z0-9-]+\b", answer if isinstance(answer, str) else ""))
    allowed_ids = {s.split(" ", 1)[0] for s in sources}
    citation_scope = isinstance(answer, str) and mentioned_ids <= allowed_ids and all(s in answer for s in sources)
    keywords = case.get("expected_keywords", [])
    # Synthesizer appends verbatim reference excerpts. Their correct facts must
    # never hide a wrong generated answer during lexical regression checks.
    answer_body = answer.split("\n\n参考片段：\n", 1)[0] if isinstance(answer, str) else ""
    def normalize_keyword_text(value):
        return re.sub(
            r"[\s，。！？、；：,!?;:（）()【】\[\]“”\"'‘’]+",
            "",
            str(value),
        ).casefold()

    normalized_answer = normalize_keyword_text(answer_body)
    normalized_keywords = [normalize_keyword_text(keyword) for keyword in keywords]
    normalized_keyword_groups = [
        [normalize_keyword_text(keyword) for keyword in group]
        for group in case.get("expected_keyword_groups", [])
    ]
    keyword_expectations_present = bool(normalized_keywords or normalized_keyword_groups)
    required_keywords_match = all(
        keyword and keyword in normalized_answer for keyword in normalized_keywords
    )
    alternative_groups_match = all(
        any(keyword and keyword in normalized_answer for keyword in group)
        for group in normalized_keyword_groups
    )
    keyword_match = (
        keyword_expectations_present and required_keywords_match and alternative_groups_match
    )
    action_match = actual_action == case["expected_action"]
    return {
        "id": case["id"], "question": case["question"], "status_code": status,
        "attempted": True, "skipped": False, "expected_action": case["expected_action"],
        "session_id": data.get("session_id", ""), "trace_id": data.get("trace_id", ""),
        "valid": bool(valid), "error": error, "answer": answer if isinstance(answer, str) else "",
        "answer_body": answer_body,
        "reviewed_sources": sources, "knowledge_decision": decision,
        "current_agent": data.get("current_agent", ""), "elapsed_ms": elapsed_ms,
        "source_match": bool(valid and source_match), "citation_scope_valid": bool(valid and citation_scope),
        "action_match": bool(valid and action_match), "keyword_match": bool(valid and keyword_match),
        "passed": bool(valid and source_match and citation_scope and action_match and keyword_match),
    }


def percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    low, high = math.floor(position), math.ceil(position)
    return round(ordered[low] + (ordered[high] - ordered[low]) * (position - low), 2)


def summarize(rows):
    attempted = [r for r in rows if r.get("attempted", True)]
    valid = [r for r in attempted if r["valid"]]
    # 走业务路径的用例只检查是否被正确分流，不计入知识回答的比例和耗时。
    business = [r for r in attempted if r.get("expected_action") == "business"]
    knowledge = [r for r in valid if r.get("expected_action") != "business"]
    latencies = [r["elapsed_ms"] for r in knowledge]
    def rate(key):
        return round(100 * sum(r[key] for r in knowledge) / len(knowledge), 2) if knowledge else None
    return {
        "planned_samples": len(rows), "attempted_samples": len(attempted),
        "skipped_samples": len(rows) - len(attempted),
        "passed": sum(r["passed"] for r in attempted), "failed": sum(not r["passed"] for r in attempted),
        "valid_responses": len(valid), "unavailable_or_invalid": len(attempted) - len(valid),
        "knowledge_samples": len(knowledge),
        "business_routing_passed": sum(r["passed"] for r in business), "business_samples": len(business),
        "source_match_percent": rate("source_match"), "action_match_percent": rate("action_match"),
        "keyword_match_percent": rate("keyword_match"), "citation_scope_percent": rate("citation_scope_valid"),
        "latency_samples": len(latencies), "p50_ms": percentile(latencies, .5), "p95_ms": percentile(latencies, .95),
    }


def preflight_block_reason(snapshot):
    if not all(isinstance(snapshot.get(key), str) and snapshot[key].strip()
               for key in ("corpus_fingerprint", "configuration_fingerprint")):
        return "provenance_unavailable"
    if snapshot.get("status") == "degraded":
        return "knowledge_degraded"
    if snapshot.get("status") == "empty":
        return "knowledge_empty"
    documents = snapshot.get("documents")
    if snapshot.get("status") not in ("ready", "unknown") or type(documents) is not int or documents < 0:
        return "preflight_invalid"
    return "knowledge_empty" if documents == 0 else ""


async def evaluate(client, cases, *, repeat=1):
    async def status_snapshot():
        try:
            response = await client.get("/api/knowledge/status")
            value = response.json()
            return value if response.status_code == 200 and isinstance(value, dict) else {}
        except (httpx.HTTPError, ValueError):
            return {}
    initial = await status_snapshot()
    blocked = preflight_block_reason(initial)
    rows = []
    for iteration in range(repeat):
        for case in cases:
            started = time.perf_counter()
            data, status, error, attempted = {}, 0, "", False
            if blocked:
                error = blocked
            else:
                attempted = True
                try:
                    response = await client.post("/api/chat", json={
                        "message": case["question"], "session_id": "rag-eval-" + uuid.uuid4().hex,
                        "message_id": uuid.uuid4().hex,
                    })
                    status = response.status_code
                    data = response.json()
                except httpx.HTTPError as exc:
                    error = type(exc).__name__
                except ValueError:
                    error = "invalid_json"
            row = score_response(case, status, data, round((time.perf_counter() - started) * 1000, 2), error=error)
            row.update(attempted=attempted, skipped=not attempted)
            if not attempted:
                row["elapsed_ms"] = None
            row["iteration"] = iteration + 1
            rows.append(row)
            if attempted and isinstance(data, dict) and data.get("knowledge_decision") == "degraded":
                blocked = "knowledge_degraded"
                row["stop_reason"] = blocked
            elif attempted and status in (401, 403, 429):
                blocked = f"chat_http_{status}"
                row["stop_reason"] = blocked
    final = await status_snapshot()
    consistent = bool(initial.get("corpus_fingerprint") and initial.get("configuration_fingerprint")) and all(
        initial.get(key) == final.get(key) for key in ("corpus_fingerprint", "configuration_fingerprint")
    )
    if not consistent:
        for row in rows:
            row.update(valid=False, passed=False, error=row["error"] or "evaluation_environment_changed")
    return rows, initial, final, consistent


async def run(args):
    token = os.getenv("EVALUATION_BEARER_TOKEN")
    if not token:
        raise ValueError("set EVALUATION_BEARER_TOKEN for an existing test account")
    cases = load_cases(args.cases)
    async with httpx.AsyncClient(
        base_url=args.api_url, headers={"Authorization": "Bearer " + token},
        timeout=httpx.Timeout(130, connect=10), trust_env=False,
    ) as client:
        rows, initial, final, consistent = await evaluate(client, cases, repeat=args.repeat)
    expanded = [{**case, "iteration": iteration + 1} for iteration in range(args.repeat) for case in cases]
    blocked_reason = next((row.get("stop_reason") or row["error"] for row in rows
                           if row.get("stop_reason") or row["skipped"]), "")
    blocked_reason = blocked_reason or preflight_block_reason(final)
    if not blocked_reason and not consistent:
        blocked_reason = "evaluation_environment_changed"
    complete = bool(rows) and consistent and not blocked_reason
    report = build_report("rag", rows, dataset=dataset_info(args.cases, expanded), corpus={
        "path": "server_loaded_corpus", "sha256": initial.get("corpus_fingerprint", ""),
        "documents": initial.get("documents", 0),
    }, extra={
        "suite_version": "2026.12-rag-reviewed-v6", "model": initial.get("model", ""),
        "embedding_model": initial.get("embedding_model", ""), "embedding_provider": initial.get("embedding_provider", ""),
        "configuration_fingerprint": initial.get("configuration_fingerprint", ""),
        "server_before": initial, "server_after": final, "environment_consistent": consistent,
        "evaluation_complete": complete, "blocked_reason": blocked_reason,
        "knowledge_error": initial.get("error") or final.get("error") or None,
        "failures": [row for row in rows if row["attempted"] and not row["passed"]],
        "summary": summarize(rows),
        "metric_limits": "Lexical/action/source regression only; selected reviewed references, not raw retrieval recall or factual entailment. Business-expected cases check routing only and stay out of knowledge ratios and latency. Latency excludes preflight; no warmup exclusion.",
    })
    path = write_report(report, args.output)
    print(json.dumps({**report["summary"], "evaluation_complete": complete,
                      "blocked_reason": blocked_reason,
                      "knowledge_error": report["knowledge_error"]}, ensure_ascii=False))
    print(f"report: {path}")
    return 0 if complete and all(r["passed"] for r in rows) else 1


def main():
    from dotenv import load_dotenv
    load_dotenv(PROJECT_ROOT / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-url", default=os.getenv("EVALUATION_API_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--cases", type=Path, default=CASES_PATH)
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("results") / "rag-results.json")
    parser.add_argument("--repeat", type=int, default=1)
    args = parser.parse_args()
    if not 1 <= args.repeat <= 100:
        parser.error("repeat must be 1..100")
    try:
        return asyncio.run(run(args))
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
