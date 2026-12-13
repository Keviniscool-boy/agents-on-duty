"""Destructive acceptance of OUR isolated container; see reception-reliability.md."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

ROOT = "http://localhost:19000"
CONTAINER = "aod-reception-live"
OUTPUT = Path(__file__).resolve().parent / "results" / "reception"


def call(path, *, token=None, data=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(ROOT + path, data=json.dumps(data).encode() if data is not None else None, headers=headers)
    started = time.perf_counter()
    try:
        with urlopen(request, timeout=10) as response:
            return response.status, json.load(response), time.perf_counter() - started
    except HTTPError as exc:
        return exc.code, json.load(exc), time.perf_counter() - started


def login(username):
    status, result, _ = call("/api/auth/login", data={"username": username, "password": "Only-reception-test-123!"})
    assert status == 200, f"Test account login returned {status}"
    return result["access_token"]


def checked(path, **kwargs):
    status, result, _ = call(path, **kwargs)
    assert status == 200, f"{path.split('?')[0]} returned {status}"
    return result


def recreate_isolated():
    # Verify concrete targets, network and named data volume before removal.
    labels = json.loads(subprocess.check_output(["docker", "inspect", "--format", "{{json .Config.Labels}}", CONTAINER]))
    assert (labels or {}).get("aod.acceptance") == "reception", "Unexpected container ownership label"
    networks = json.loads(subprocess.check_output(["docker", "inspect", "--format", "{{json .NetworkSettings.Networks}}", CONTAINER]))
    mounts = json.loads(subprocess.check_output(["docker", "inspect", "--format", "{{json .Mounts}}", CONTAINER]))
    assert set(networks) == {"aod-reception-check"}, "Unexpected container network"
    assert any(m.get("Name") == "aod-reception-data" and m["Destination"] == "/app/data" for m in mounts), "Unexpected data mount"
    subprocess.run(["docker", "rm", "-f", CONTAINER], check=True, stdout=subprocess.DEVNULL)
    command = ["docker", "run", "-d", "--name", CONTAINER, "--network", "aod-reception-check", "-p", "127.0.0.1:19000:8000",
        "--label", "aod.acceptance=reception",
        "-v", "aod-reception-data:/app/data", "-v", "aod-reception-vectors:/app/vector_store"]
    for key, value in {
        "MYSQL_HOST": "aod-reception-mysql", "MYSQL_PORT": "3306", "MYSQL_USER": "root",
        "MYSQL_PASSWORD": "reception_test_password", "MYSQL_DATABASE": "smart_cs",
        "REDIS_URL": "redis://aod-reception-redis:6379/0", "OPENAI_API_KEY": "dummy-reception-key",
        "OPENAI_BASE_URL": "http://127.0.0.1:9/v1", "MODEL_NAME": "controlled-unavailable",
        "JWT_SECRET_KEY": "reception-test-secret-at-least-32-bytes", "COOKIE_SECURE": "false",
        "CORS_ALLOW_ORIGINS": "http://localhost:19080",
    }.items():
        command.extend(["-e", f"{key}={value}"])
    subprocess.run([*command, "aod-reception-app:check"], check=True, stdout=subprocess.DEVNULL)
    for attempt in range(30):
        try:
            checked("/health")
            return
        except (URLError, OSError, AssertionError):
            if attempt == 29:
                raise
            time.sleep(1)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--allow-recreate-isolated", action="store_true", required=True)
    parser.parse_args()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    (OUTPUT / "service.json").unlink(missing_ok=True)
    (OUTPUT / "service-failure.json").unlink(missing_ok=True)
    fixture = json.loads((OUTPUT / "fixture.json").read_text(encoding="utf-8"))
    browser = json.loads((OUTPUT / "browser.json").read_text(encoding="utf-8"))
    checks, capacity = [], []
    def check(name, condition=True):
        assert condition, name
        checks.append(name)
        print("PASS", name, flush=True)

    customer, staff, other_staff = (login(n) for n in ["reception_customer", "reception_staff", "reception_staff_b"])
    ticket = browser["ticketId"]
    session = browser["sessionId"]
    handoff_url = f"/api/sessions/{session}/handoff"
    messages_url = f"/api/tickets/{ticket}/messages/page?after=0&limit=100"
    review_url = f"/api/workbench/refunds/{fixture['review_id']}"
    original_ticket = checked(handoff_url, token=customer)["ticket"]
    original_messages = checked(messages_url, token=customer)["messages"]
    original_history = checked(f"/api/history/{session}/messages", token=customer)["messages"]
    review = checked(review_url, token=staff)
    check("real persisted refund interrupt is visible before forced recreation", review["thread_paused"])
    recreate_isolated()
    check("existing authentication and assigned ticket survive container recreation", checked(handoff_url, token=customer)["ticket"] == original_ticket)
    check("all loaded human messages survive recreation unchanged", checked(messages_url, token=customer)["messages"] == original_messages)
    check("original MySQL chat history survives recreation unchanged", checked(f"/api/history/{session}/messages", token=customer)["messages"] == original_history)
    restored = checked(review_url, token=staff)
    check("pending refund, review revision and real interrupt survive recreation", restored["thread_paused"] and restored["refund"]["review_revision"] == review["refund"]["review_revision"])
    decision = checked(review_url + "/decision", token=staff, data={"action": "approve", "note": "", "expected_revision": restored["refund"]["review_revision"]})
    check("approval after restart resumes the real persisted graph", decision["resumed"] and not decision["resume_pending"])
    approved = checked(review_url, token=staff)
    check("one decision and one completed recovery are saved", approved["refund"]["status"] == "approved" and len(approved["actions"]) == 1 and approved["handoff_event"]["status"] == "done")
    notice_before = checked(f"/api/history/{fixture['review_session']}/messages", token=customer)["messages"]
    recreated_again = time.perf_counter()
    recreate_isolated()
    recovery = checked(review_url + "/resume", token=staff, data={})
    check("completed recovery replays after another recreation without duplicate decision or notice", recovery["resumed"] and len(checked(review_url, token=staff)["actions"]) == 1 and checked(f"/api/history/{fixture['review_session']}/messages", token=customer)["messages"] == notice_before)
    # Elapsed startup is diagnostic, not a production recovery SLA.
    restart_seconds = round(time.perf_counter() - recreated_again, 3)

    for endpoint, field, expected in [
        ("/api/workbench/tickets/page", "tickets", set(fixture["tickets"])),
        ("/api/workbench/refunds/page", "refunds", set(fixture["refunds"])),
    ]:
        seen, before = set(), None
        while True:
            query = {"limit": 100}
            if before:
                query["before"] = before
            page = checked(endpoint + "?" + urlencode(query), token=staff)
            rows = page[field]
            ids = [r["ticket_id" if field == "tickets" else "id"] for r in rows]
            assert len(rows) <= 100 and not seen.intersection(ids), "Unbounded or overlapping pages"
            seen.update(ids)
            if not page.get("has_more"):
                break
            assert page["next_cursor"] and page["next_cursor"] != before, "Cursor failed to advance"
            before = page["next_cursor"]
        check(f"all {len(expected)} synthetic {field} are reachable with bounded duplicate-free pages", expected <= seen)

    endpoints = {
        "health": "/health", "tickets": "/api/workbench/tickets/page?limit=30",
        "refunds": "/api/workbench/refunds/page?limit=30&status=reviewable",
        "messages": f"/api/workbench/tickets/{fixture['message_ticket']}/messages/page?limit=30&include_actions=false",
        "updates": "/api/workbench/refunds/updates",
    }
    for concurrency in (10, 25):
        labels = list(endpoints) * (concurrency * 4)
        def measure(label):
            try:
                status, result, seconds = call(endpoints[label], token=staff)
                if label == "tickets":
                    assert len(result.get("tickets", [])) <= 30
                if label == "refunds":
                    assert len(result.get("refunds", [])) <= 30
                if label == "messages":
                    assert len(result.get("messages", [])) <= 30
                return label, status, seconds
            except (OSError, ValueError, AssertionError):
                return label, "client_error", 10.0
        with ThreadPoolExecutor(concurrency) as pool:
            results = list(pool.map(measure, labels))
        groups = defaultdict(list)
        for label, status, elapsed in results:
            groups[label].append((status, elapsed))
        for label, items in groups.items():
            elapsed = sorted(seconds for _, seconds in items)
            capacity.append({"concurrency": concurrency, "endpoint": label, "requests": len(items),
                "statuses": dict(Counter(str(status) for status, _ in items)),
                "p50_ms": round(elapsed[math.ceil(len(elapsed) * .5) - 1] * 1000, 2),
                "p95_ms": round(elapsed[math.ceil(len(elapsed) * .95) - 1] * 1000, 2),
                "max_ms": round(max(elapsed) * 1000, 2)})
        check(f"{concurrency} concurrent bounded reads have no errors and finish within the local 5s acceptance budget", all(status == 200 and elapsed < 5 for _, status, elapsed in results))

    # Mixed writes use different tickets; each ticket is raced by two operators.
    def compete(ticket_id):
        claim = f"/api/workbench/tickets/{ticket_id}/claim"
        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(lambda token: (token, call(claim, token=token, data={})), [staff, other_staff]))
        assert sorted(result[0] for _, result in outcomes) == [200, 409]
        winner = next(token for token, result in outcomes if result[0] == 200)
        message_id = uuid4().hex
        write = f"/api/workbench/tickets/{ticket_id}/messages"
        payload = {"content": "Concurrent reception check", "message_id": message_id}
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda _: call(write, token=winner, data=payload), range(2)))
        assert all(result[0] == 200 for result in replies)
        assert replies[0][1]["message"]["id"] == replies[1][1]["message"]["id"]
        return True
    with ThreadPoolExecutor(5) as pool:
        check("ten ticket claim races and repeated concurrent replies retain one owner and one message each", all(pool.map(compete, fixture["tickets"][1:11])))

    report = {"checks": checks, "capacity": capacity, "second_recreation_seconds": restart_seconds,
        "fixture": {"tickets": len(fixture["tickets"]), "refunds": len(fixture["refunds"]), "long_thread_messages": 1000},
        "limits": "Single local host, synthetic data, bounded HTTP reads; no model/provider/production capacity claim."}
    (OUTPUT / "service.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"checks": len(checks), "capacity": capacity}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        OUTPUT.mkdir(parents=True, exist_ok=True)
        (OUTPUT / "service-failure.json").write_text(json.dumps({"error_type": type(exc).__name__, "error": str(exc)}), encoding="utf-8")
        raise
