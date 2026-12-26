"""Check the configured Embedding credential with one tiny real request.

Prints the provider, model and result as JSON. Keys, endpoint addresses and
exception messages are never printed. Exit code 0 means the credential works.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
from memory.long_term import _build_embeddings, provider_error_details

PROBE_TEXT = "credential check"
PROBE_TIMEOUT_SECONDS = 30.0


async def probe_embedding() -> dict:
    """Use the application's own client so the check follows its provider selection."""
    identity: dict = {}
    result = {"ok": False, "provider": None, "model": None}
    if not (os.getenv("DASHSCOPE_API_KEY") or os.getenv("OPENAI_API_KEY") or os.getenv("EMBEDDING_API_KEY")):
        return {**result, "reason": "credential_missing"}
    try:
        embeddings, identity = _build_embeddings()
        vector = await asyncio.wait_for(
            embeddings.aembed_query(PROBE_TEXT), timeout=PROBE_TIMEOUT_SECONDS
        )
    except Exception as exc:  # the failure kind is the result; its message may echo request details
        failure = provider_error_details(exc)
        result.update(
            provider=identity.get("provider"), model=identity.get("model"),
            error=failure["type"], http_status=failure["http_status"], provider_code=failure["code"],
        )
        return result
    result.update(provider=identity["provider"], model=identity["model"])
    if not isinstance(vector, list) or not vector or not all(
        isinstance(value, (int, float)) and not isinstance(value, bool) for value in vector
    ):
        return {**result, "error": "unexpected_response"}
    return {**result, "ok": True, "dimensions": len(vector)}


def main(argv: list[str] | None = None) -> int:
    from dotenv import load_dotenv
    load_dotenv(PROJECT_ROOT / ".env")
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    result = asyncio.run(probe_embedding())
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
