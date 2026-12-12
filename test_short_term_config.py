"""Redis configuration must reach the actual short-term message client."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from memory import short_term


@pytest.mark.parametrize(
    ("configured_url", "explicit_url", "expected_url"),
    [
        ("redis://redis:6379/0", None, "redis://redis:6379/0"),
        (None, None, "redis://localhost:6379/0"),
        ("redis://redis:6379/0", "redis://test:6380/2", "redis://test:6380/2"),
    ],
)
def test_short_term_uses_configured_redis_and_persists_messages(
    monkeypatch, configured_url, explicit_url, expected_url
):
    if configured_url is None:
        monkeypatch.delenv("REDIS_URL", raising=False)
    else:
        monkeypatch.setenv("REDIS_URL", configured_url)

    client = AsyncMock()
    client.lrange.return_value = [json.dumps({"role": "user", "content": "hello"})]
    factory = Mock(return_value=client)
    mysql = Mock()
    monkeypatch.setattr(short_term.aioredis, "from_url", factory)
    monkeypatch.setattr(short_term, "mysql_store", mysql)
    memory = (
        short_term.ShortTermMemory()
        if explicit_url is None
        else short_term.ShortTermMemory(redis_url=explicit_url)
    )

    async def exercise():
        await memory.add_message("config-test", "user", "hello", user_id="u1")
        assert await memory.get_history("config-test") == [
            {"role": "user", "content": "hello"}
        ]

    asyncio.run(exercise())

    factory.assert_called_once()
    assert factory.call_args.args == (expected_url,)
    assert factory.call_args.kwargs["decode_responses"] is True
    client.rpush.assert_awaited_once()
    key, message_json = client.rpush.await_args.args
    assert key == "smartcs:short_term:config-test"
    assert json.loads(message_json)["content"] == "hello"
    client.expire.assert_awaited_once_with(key, 1800)
    mysql.add_message.assert_called_once()
    session_id, user_id, message = mysql.add_message.call_args.args
    assert (session_id, user_id, message["content"]) == ("config-test", "u1", "hello")
    mysql.get_messages.assert_not_called()
