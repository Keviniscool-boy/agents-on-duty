"""Bound individual cache/database I/O waits on the single-host deployment."""
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from redis.backoff import NoBackoff
from redis.maint_notifications import MaintNotificationsConfig

REDIS_IO_SECONDS = 0.5
MYSQL_IO_SECONDS = 2


def redis_url(url: str) -> str:
    # redis-py gives query parameters precedence over keyword arguments. These
    # three options must not silently disable the application's fallback bound.
    parsed = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
             if k not in {"socket_timeout", "socket_connect_timeout", "retry_on_timeout"}]
    return urlunsplit(parsed._replace(query=urlencode(query)))


def redis_options(*, asynchronous=False):
    if asynchronous:
        from redis.asyncio.retry import Retry
    else:
        from redis.retry import Retry
    return {
        "decode_responses": True,
        "socket_connect_timeout": REDIS_IO_SECONDS,
        "socket_timeout": REDIS_IO_SECONDS,
        "retry_on_timeout": False,
        "retry": Retry(NoBackoff(), 0),
        # redis-py 8 can temporarily relax timeouts on maintenance notifications.
        "maint_notifications_config": MaintNotificationsConfig(enabled=False),
    }
