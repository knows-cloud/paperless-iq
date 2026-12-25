"""Start fire-and-forget coroutines without losing the task or its errors."""

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

logger = logging.getLogger(__name__)

# The event loop only holds a weak reference to a task; this set keeps it alive.
_tasks: set[asyncio.Task[None]] = set()


def spawn(coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
    """Run ``coro`` as a task that is referenced until done, and log what it did not handle."""
    task = asyncio.create_task(coro, name=coro.__qualname__)
    _tasks.add(task)
    task.add_done_callback(_done)
    return task


def _done(task: asyncio.Task[None]) -> None:
    _tasks.discard(task)
    if not task.cancelled() and (exc := task.exception()) is not None:
        logger.error("Background task %s failed", task.get_name(), exc_info=exc)
