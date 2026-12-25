"""Tests for backend.background.spawn."""

import asyncio
import logging

import pytest

from backend.background import _tasks, spawn


async def _finish(task: asyncio.Task[None]) -> None:
    await asyncio.wait([task])
    await asyncio.sleep(0)  # let the done callback run


async def test_task_is_referenced_while_running_and_released_after() -> None:
    release = asyncio.Event()

    async def work() -> None:
        await release.wait()

    task = spawn(work())
    await asyncio.sleep(0)
    assert task in _tasks

    release.set()
    await _finish(task)
    assert task not in _tasks


async def test_unhandled_exception_is_logged_with_task_name(caplog: pytest.LogCaptureFixture) -> None:
    async def exploding_job() -> None:
        raise ValueError("boom")

    with caplog.at_level(logging.ERROR, logger="backend.background"):
        task = spawn(exploding_job())
        await _finish(task)

    [record] = [r for r in caplog.records if r.name == "backend.background"]
    assert "exploding_job" in record.getMessage()
    assert record.exc_info is not None and record.exc_info[0] is ValueError
    assert task not in _tasks


async def test_cancelled_task_is_not_logged_as_error(caplog: pytest.LogCaptureFixture) -> None:
    async def forever() -> None:
        await asyncio.Event().wait()

    with caplog.at_level(logging.DEBUG, logger="backend.background"):
        task = spawn(forever())
        await asyncio.sleep(0)
        task.cancel()
        await _finish(task)

    assert task.cancelled()
    assert task not in _tasks
    assert not [r for r in caplog.records if r.name == "backend.background"]
