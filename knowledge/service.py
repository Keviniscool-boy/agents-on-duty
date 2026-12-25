"""接口层与工具适配层共用的稳定知识服务。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
import hashlib
import json
from pathlib import Path
from typing import Any


DEFAULT_KB_DIR = Path(__file__).resolve().parents[1] / "knowledge_base"


class KnowledgeUnavailableError(RuntimeError):
    """知识索引构建失败或没有任何文档时抛出。"""


async def initialize_knowledge_memory(
    memory,
    kb_dir: str | Path | None = None,
    require_documents: bool = False,
) -> int:
    """对外服务或对比评测前，重建或刷新落盘索引。

    接口层启动时已显式加载知识库；工具适配层与评测基线同样必须
    走这一步，否则可能悄悄用上空的或过期的索引。
    """
    count = await memory.load_knowledge_base(str(kb_dir or DEFAULT_KB_DIR))
    if getattr(memory, "index_build_failed", False):
        raise KnowledgeUnavailableError("knowledge index build failed")
    if require_documents and not getattr(memory, "documents", None):
        raise KnowledgeUnavailableError("knowledge base is empty")
    return count


@dataclass(frozen=True)
class KnowledgeHit:
    doc_id: str
    source: str
    content: str
    score: float
    retrieval: str = ""
    version: str = ""
    section: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


class KnowledgeService:
    """包一层薄的纯内容门面，屏蔽向量/关键词检索的实现细节。

    检索接口与工具适配层的知识检索工具共用同一个对象，
    保证实验智能体与现有检索智能体读到同一份事实来源。
    """

    def __init__(self, memory):
        self.memory = memory

    async def search(
        self,
        query: str,
        top_k: int = 5,
        min_score: float = 0.5,
    ) -> list[KnowledgeHit]:
        if not query or not query.strip():
            return []
        safe_top_k = max(1, min(int(top_k), 20))
        safe_min_score = max(0.0, min(float(min_score), 1.0))
        documents = await self.memory.search(
            query,
            top_k=safe_top_k,
            min_score=safe_min_score,
        )
        return [self._to_hit(document) for document in documents]

    def status(self) -> dict:
        # Fingerprint the loaded corpus, not the evaluator machine's local files.
        documents = getattr(self.memory, "documents", []) or []
        payload = {"as_of": date.today().isoformat(), "documents": [
            {key: document.get(key) for key in ("content", "source", "metadata")}
            for document in documents
        ]}
        fingerprint = hashlib.sha256(json.dumps(
            payload, ensure_ascii=False, sort_keys=True, default=str,
        ).encode("utf-8")).hexdigest()
        if hasattr(self.memory, "knowledge_status"):
            # When degraded, say why: exception type, HTTP status and provider code only.
            error = getattr(self.memory, "embedding_error", None)
            return {
                "status": self.memory.knowledge_status(),
                "documents": len(documents),
                "corpus_fingerprint": fingerprint,
                **({"error": dict(error)} if error else {}),
            }
        return {"status": "unknown", "documents": len(documents), "corpus_fingerprint": fingerprint}

    @staticmethod
    def _to_hit(document: dict[str, Any]) -> KnowledgeHit:
        metadata = document.get("metadata") or {}
        return KnowledgeHit(
            doc_id=str(metadata.get("doc_id") or ""),
            source=str(document.get("source") or ""),
            content=str(document.get("content") or ""),
            score=round(float(document.get("score") or 0.0), 4),
            retrieval=str(document.get("retrieval") or ""),
            version=str(metadata.get("version") or ""),
            section=str(metadata.get("section") or ""),
        )
