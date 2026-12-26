"""The embedding credential check reports status only and never leaks secrets."""

import asyncio
import json

import pytest

import evaluation.check_knowledge_env as check

PRIVATE_KEY = "sk-private-test-key-never-in-output"
PRIVATE_ENDPOINT = "https://provider.invalid/v1"
IDENTITY = {"provider": "dashscope", "model": "test-embedding"}


class FakeEmbeddings:
    def __init__(self, vector=None, error=None, delay=0.0):
        self.vector, self.error, self.delay, self.calls = vector, error, delay, 0

    async def aembed_query(self, text):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.vector


class ProviderError(Exception):
    def __init__(self, status_code=None):
        # Provider messages may echo the request; none of it may reach the output.
        super().__init__(f"rejected {PRIVATE_KEY} at {PRIVATE_ENDPOINT}")
        self.status_code = status_code


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", PRIVATE_KEY)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


def use(monkeypatch, embeddings):
    monkeypatch.setattr(check, "_build_embeddings", lambda: (embeddings, IDENTITY))
    return embeddings


def test_valid_credential_reports_dimensions_and_exits_zero(configured, monkeypatch, capsys):
    use(monkeypatch, FakeEmbeddings(vector=[0.1, 0.2, 0]))
    monkeypatch.setattr(check, "PROJECT_ROOT", check.PROJECT_ROOT / "missing")
    assert check.main([]) == 0
    assert json.loads(capsys.readouterr().out) == {**IDENTITY, "ok": True, "dimensions": 3}


@pytest.mark.parametrize("error, expected", [
    (ProviderError(401), {"error": "ProviderError", "http_status": 401, "provider_code": None}),
    (ProviderError(403), {"error": "ProviderError", "http_status": 403, "provider_code": None}),
    (ConnectionError("connection refused"), {"error": "ConnectionError", "http_status": None, "provider_code": None}),
])
def test_rejected_credential_reports_status_without_request_details(configured, monkeypatch, error, expected):
    use(monkeypatch, FakeEmbeddings(error=error))
    result = asyncio.run(check.probe_embedding())
    assert result == {"ok": False, **IDENTITY, **expected}
    assert PRIVATE_KEY not in json.dumps(result) and PRIVATE_ENDPOINT not in json.dumps(result)


# langchain-community rethrows DashScope 400/401 replies as a ValueError that
# keeps the provider status and code only inside its message.
class HTTPError(Exception):
    pass


@pytest.mark.parametrize("error_type, message, expected", [
    (ValueError, "status_code: 401 \n code: InvalidApiKey \n message: Invalid API-key provided.",
     {"error": "ValueError", "http_status": 401, "provider_code": "InvalidApiKey"}),
    (HTTPError, "HTTP error occurred: status_code: 429 \n code: Throttling \n message: rate limit",
     {"error": "HTTPError", "http_status": 429, "provider_code": "Throttling"}),
    (ValueError, "status_code: 400 \n code: InvalidParameter \n message: Model not exist",
     {"error": "ValueError", "http_status": 400, "provider_code": "InvalidParameter"}),
])
def test_dashscope_wrapper_error_keeps_provider_status_and_code(configured, monkeypatch, error_type, message, expected):
    use(monkeypatch, FakeEmbeddings(error=error_type(message)))
    assert asyncio.run(check.probe_embedding()) == {"ok": False, **IDENTITY, **expected}


def test_message_without_wrapper_format_is_not_parsed_into_the_output(configured, monkeypatch):
    use(monkeypatch, FakeEmbeddings(error=ValueError(f"rejected {PRIVATE_KEY} at {PRIVATE_ENDPOINT}")))
    result = asyncio.run(check.probe_embedding())
    assert result == {"ok": False, **IDENTITY, "error": "ValueError", "http_status": None, "provider_code": None}


def test_missing_credential_is_reported_without_sending_a_request(monkeypatch):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("EMBEDDING_API_KEY", raising=False)
    embeddings = use(monkeypatch, FakeEmbeddings(vector=[0.1]))
    assert asyncio.run(check.probe_embedding()) == {
        "ok": False, "provider": None, "model": None, "reason": "credential_missing"}
    assert embeddings.calls == 0


def test_separate_embedding_key_alone_is_a_credential(monkeypatch):
    """只配置 EMBEDDING_API_KEY（向量与聊天不是同一家服务）时照常预检。"""
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("EMBEDDING_API_KEY", PRIVATE_KEY)
    embeddings = use(monkeypatch, FakeEmbeddings(vector=[0.1, 0.2]))
    result = asyncio.run(check.probe_embedding())
    assert result == {"ok": True, **IDENTITY, "dimensions": 2} and embeddings.calls == 1
    assert PRIVATE_KEY not in json.dumps(result)


def test_timeout_is_a_failure_not_a_success(configured, monkeypatch):
    use(monkeypatch, FakeEmbeddings(vector=[0.1], delay=0.2))
    monkeypatch.setattr(check, "PROBE_TIMEOUT_SECONDS", 0.01)
    assert asyncio.run(check.probe_embedding()) == {
        "ok": False, **IDENTITY, "error": "TimeoutError", "http_status": None, "provider_code": None}


@pytest.mark.parametrize("vector", [[], "0.1 0.2", [0.1, None], [0.1, True]])
def test_unexpected_vector_is_not_reported_as_working(configured, monkeypatch, vector):
    use(monkeypatch, FakeEmbeddings(vector=vector))
    assert asyncio.run(check.probe_embedding()) == {"ok": False, **IDENTITY, "error": "unexpected_response"}


def test_cli_failure_exits_one_and_output_hides_key_and_endpoint(configured, monkeypatch, capsys):
    monkeypatch.setenv("OPENAI_BASE_URL", PRIVATE_ENDPOINT)
    message = "status_code: 401 \n code: InvalidApiKey \n message: Invalid API-key provided."
    use(monkeypatch, FakeEmbeddings(error=ValueError(message)))
    monkeypatch.setattr(check, "PROJECT_ROOT", check.PROJECT_ROOT / "missing")
    assert check.main([]) == 1
    output = capsys.readouterr().out
    assert json.loads(output) == {
        "ok": False, **IDENTITY, "error": "ValueError", "http_status": 401, "provider_code": "InvalidApiKey"}
    assert PRIVATE_KEY not in output and PRIVATE_ENDPOINT not in output
