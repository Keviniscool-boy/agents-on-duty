"""Embedding 提供商选择与索引身份校验的测试（不发起任何真实 API 调用）。"""

import asyncio
import json
import sys
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import faiss
import tiktoken

import memory.long_term as long_term_module
from memory.long_term import LongTermMemory


def _no_separate_embedding_service(monkeypatch):
    monkeypatch.delenv("EMBEDDING_BASE_URL", raising=False)
    monkeypatch.delenv("EMBEDDING_API_KEY", raising=False)


def test_provider_selection_prefers_dashscope_when_key_set(monkeypatch):
    """未单独配置 embedding 服务时，配置了 DASHSCOPE_API_KEY 就走 DashScope 原生实现。"""
    # 开发者 .env 可能设置 EMBEDDING_MODEL；本测试只断言默认选择。
    monkeypatch.delenv("EMBEDDING_MODEL", raising=False)
    _no_separate_embedding_service(monkeypatch)
    monkeypatch.setenv("DASHSCOPE_API_KEY", "ds-key")
    embeddings, identity = long_term_module._build_embeddings()
    assert identity == {"provider": "dashscope", "model": "text-embedding-v3"}
    assert type(embeddings).__name__ == "DashScopeEmbeddings"


def test_provider_selection_falls_back_to_openai_compatible(monkeypatch):
    """未配置 DashScope 时走 OpenAI 兼容接口，复用 OPENAI_BASE_URL。"""
    _no_separate_embedding_service(monkeypatch)
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.com/v1")
    embeddings, identity = long_term_module._build_embeddings()
    assert identity["provider"] == "openai-compatible"
    # 惰性包装：真实客户端在首次调用时才构造。
    inner = embeddings._factory()
    assert type(inner).__name__ == "OpenAIEmbeddings"


def test_separate_embedding_service_wins_over_dashscope(monkeypatch):
    """单独配置了 embedding 服务时优先于 DashScope：向量可以和聊天模型用不同的服务。"""
    monkeypatch.setenv("DASHSCOPE_API_KEY", "ds-key")
    monkeypatch.setenv("OPENAI_API_KEY", "chat-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://chat.example.com/v1")
    monkeypatch.setenv("EMBEDDING_BASE_URL", "https://embed.example.com/v1")
    monkeypatch.setenv("EMBEDDING_API_KEY", "embed-key")
    monkeypatch.setenv("EMBEDDING_MODEL", "embed-model")
    embeddings, identity = long_term_module._build_embeddings()
    assert identity == {"provider": "openai-compatible", "model": "embed-model"}
    inner = embeddings._factory()
    assert inner.openai_api_base == "https://embed.example.com/v1"
    assert inner.openai_api_key.get_secret_value() == "embed-key"


def test_embedding_key_alone_keeps_chat_address(monkeypatch):
    """只配置 EMBEDDING_API_KEY 时沿用聊天的地址，但使用 embedding 自己的密钥。"""
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "chat-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://chat.example.com/v1")
    monkeypatch.setenv("EMBEDDING_API_KEY", "embed-key")
    inner = long_term_module._build_embeddings()[0]._factory()
    assert inner.openai_api_base == "https://chat.example.com/v1"
    assert inner.openai_api_key.get_secret_value() == "embed-key"


def test_blank_embedding_settings_keep_dashscope(monkeypatch):
    """EMBEDDING_BASE_URL / EMBEDDING_API_KEY 只有空白时视为未配置。"""
    monkeypatch.delenv("EMBEDDING_MODEL", raising=False)
    monkeypatch.setenv("DASHSCOPE_API_KEY", "ds-key")
    monkeypatch.setenv("EMBEDDING_BASE_URL", "  ")
    monkeypatch.setenv("EMBEDDING_API_KEY", "")
    embeddings, identity = long_term_module._build_embeddings()
    assert identity["provider"] == "dashscope"
    assert type(embeddings).__name__ == "DashScopeEmbeddings"


class _RecordingEmbeddingsClient:
    """记录请求正文的替身客户端：每个输入返回同一个固定向量。"""

    def __init__(self):
        self.requests: list[dict] = []

    def create(self, **kwargs):
        self.requests.append(kwargs)
        return {"data": [{"embedding": [0.25, 0.5]} for _ in kwargs["input"]]}


class _RecordingAsyncEmbeddingsClient(_RecordingEmbeddingsClient):
    async def create(self, **kwargs):
        return super().create(**kwargs)


def _block_tokenizer(monkeypatch):
    """让分词编码的获取一律失败，模拟分词文件下载不到。"""

    def blocked(*args, **kwargs):
        raise ConnectionError("tokenizer unavailable")

    monkeypatch.setattr(tiktoken, "encoding_for_model", blocked)
    monkeypatch.setattr(tiktoken, "get_encoding", blocked)


def _openai_compatible(monkeypatch):
    _no_separate_embedding_service(monkeypatch)
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9/v1")
    return long_term_module._build_embeddings()[0]


def test_openai_compatible_client_sends_text_without_tokenizer(monkeypatch):
    """OpenAI 兼容路径发送原文：分词文件下载不到也能请求，且不发许多服务不支持的 token 数组。"""
    inner = _openai_compatible(monkeypatch)._factory()
    _block_tokenizer(monkeypatch)
    inner.client = _RecordingEmbeddingsClient()
    assert inner.embed_documents(["退货政策", "退款期限"]) == [[0.25, 0.5], [0.25, 0.5]]
    assert inner.client.requests[0]["input"] == ["退货政策", "退款期限"]


def test_openai_compatible_query_path_needs_no_tokenizer(monkeypatch):
    """应用实际使用的路径（惰性包装 + 异步单条查询）同样不依赖分词。"""
    embeddings = _openai_compatible(monkeypatch)
    _block_tokenizer(monkeypatch)
    fake = _RecordingAsyncEmbeddingsClient()
    embeddings._inner = embeddings._factory()
    embeddings._inner.async_client = fake
    assert asyncio.run(embeddings.aembed_query("怎么退货")) == [0.25, 0.5]
    assert fake.requests[0]["input"] == ["怎么退货"]


def _make_index_dir(tmp: Path, identity: dict | None, legacy: bool = False):
    """构造一个含索引和元数据的假知识库目录。"""
    index_path = tmp / f"faiss_index-{uuid.uuid4().hex[:8]}"
    index = faiss.IndexFlatIP(4)
    faiss.write_index(index, str(index_path))

    documents = [{"id": "d1", "content": "内容", "source": "a.txt", "metadata": {}}]
    if legacy:
        payload = documents  # 旧格式：纯列表
    else:
        payload = {"embedding": identity, "documents": documents}

    index_path.with_suffix(".meta.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    return index_path


def test_identity_mismatch_discards_index(tmp_path, monkeypatch):
    """embedding 身份与索引记录不一致时丢弃索引（防止向量空间混用）。"""
    index_path = _make_index_dir(tmp_path, {"provider": "dashscope", "model": "old"})
    with mock.patch.object(
        long_term_module,
        "_build_embeddings",
        return_value=(mock.Mock(), {"provider": "openai-compatible", "model": "new"}),
    ):
        memory = LongTermMemory(index_path=str(index_path))
    assert memory.index is None
    assert memory.documents == []


def test_matching_identity_loads_index(tmp_path):
    """身份一致时正常加载。"""
    identity = {"provider": "openai-compatible", "model": "new"}
    index_path = _make_index_dir(tmp_path, identity)
    with mock.patch.object(
        long_term_module, "_build_embeddings", return_value=(mock.Mock(), identity)
    ):
        memory = LongTermMemory(index_path=str(index_path))
    assert memory.index is not None
    assert memory.documents[0]["id"] == "d1"


def test_legacy_metadata_format_still_loads(tmp_path):
    """旧格式（纯文档列表，无身份信息）向后兼容。"""
    index_path = _make_index_dir(tmp_path, None, legacy=True)
    with mock.patch.object(
        long_term_module,
        "_build_embeddings",
        return_value=(mock.Mock(), {"provider": "dashscope", "model": "m"}),
    ):
        memory = LongTermMemory(index_path=str(index_path))
    assert memory.index is not None
    assert memory.documents[0]["content"] == "内容"
