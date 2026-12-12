"""Keep synchronous storage off the event loop without abandoning ordered writes."""
import asyncio
from typing import Callable, TypeVar

import anyio

T = TypeVar("T")


async def call_storage(function: Callable[..., T], *args, **kwargs) -> T:
    """Propagate context into a worker and drain it before propagating cancellation.

    asyncio.to_thread alone can return on cancellation while its synchronous
    write keeps running. Callers must retain their session/transaction guards
    until the worker returns. Backend I/O timeouts still apply; this function
    neither retries writes nor supplies a total request deadline.
    """
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # AnyIO disconnect cancellation and repeated native Task.cancel() both
        # occur in this application. Preserve cancellation after the worker ends.
        while not task.done():
            try:
                with anyio.CancelScope(shield=True):
                    await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()  # Consume a late worker failure; cancellation wins.
        raise
