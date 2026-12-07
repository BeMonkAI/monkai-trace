"""Async flush of MonkAIRunHooks (#72): no event-loop blocking, no silent record loss.

Only the upload boundary (``client.upload_records_batch``) is mocked.
"""

import asyncio
import logging
import threading
import time
from unittest.mock import Mock

import pytest

from monkai_trace.exceptions import MonkAIRecordDiscardedError
from monkai_trace.integrations import openai_agents
from monkai_trace.integrations.openai_agents import MonkAIRunHooks
from monkai_trace.models import ConversationRecord, Message


def _record(text):
    return ConversationRecord(
        namespace="ns", agent="A", session_id="s", msg=[Message(role="user", content=text)]
    )


def _hooks(upload):
    hooks = MonkAIRunHooks(tracer_token="tk_test", namespace="ns", batch_size=100)
    hooks.client.upload_records_batch = Mock(side_effect=upload)
    return hooks


def _texts(records):
    return [r.msg[0].content for r in records]


@pytest.mark.asyncio
async def test_upload_runs_off_the_event_loop_thread():
    loop_thread = threading.get_ident()
    seen = {}

    def upload(records):
        seen["thread"] = threading.get_ident()
        time.sleep(0.2)  # stands in for HTTP + backoff sleeps
        return {"total_inserted": len(records), "total_records": len(records), "failures": []}

    hooks = _hooks(upload)
    hooks._batch_buffer.append(_record("a"))

    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    task = asyncio.create_task(ticker())
    await hooks.flush()
    task.cancel()

    assert seen["thread"] != loop_thread
    assert ticks >= 5  # loop kept running during the 0.2 s upload
    assert hooks._batch_buffer == []


@pytest.mark.asyncio
async def test_records_appended_during_upload_are_kept():
    hooks = None

    def upload(records):
        hooks._batch_buffer.append(_record("late"))
        return {"total_inserted": len(records), "total_records": len(records), "failures": []}

    hooks = _hooks(upload)
    hooks._batch_buffer.append(_record("a"))
    await hooks.flush()

    assert _texts(hooks._batch_buffer) == ["late"]


@pytest.mark.asyncio
async def test_transient_chunk_failure_keeps_only_failed_records(caplog):
    # client default chunk_size is 100: 150 records = chunk 0 (100) + chunk 1 (50)
    def upload(records):
        return {
            "total_inserted": 100,
            "total_records": 150,
            "failures": [{"chunk_index": 1, "error": "Request failed after 3 attempts: timeout"}],
        }

    hooks = _hooks(upload)
    hooks._batch_buffer.extend(_record(str(i)) for i in range(150))
    with caplog.at_level(logging.WARNING, logger="monkai_trace.integrations.openai_agents"):
        await hooks.flush()

    assert _texts(hooks._batch_buffer) == [str(i) for i in range(100, 150)]
    assert any("50 records kept for retry" in r.getMessage() for r in caplog.records)
    assert not any("records lost" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_4xx_chunk_failure_is_dropped_as_lost(caplog):
    def upload(records):
        return {
            "total_inserted": 0,
            "total_records": 1,
            "failures": [{"chunk_index": 0, "error": "422 Unprocessable Entity: bad"}],
        }

    hooks = _hooks(upload)
    hooks._batch_buffer.append(_record("a"))
    with caplog.at_level(logging.WARNING, logger="monkai_trace.integrations.openai_agents"):
        await hooks.flush()

    assert hooks._batch_buffer == []
    assert any("1 records lost" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_upload_exception_requeues_everything_then_retries():
    calls = []

    def upload(records):
        calls.append(_texts(records))
        if len(calls) == 1:
            raise RuntimeError("boom")
        return {"total_inserted": len(records), "total_records": len(records), "failures": []}

    hooks = _hooks(upload)
    hooks._batch_buffer.extend([_record("a"), _record("b")])
    await hooks.flush()
    assert _texts(hooks._batch_buffer) == ["a", "b"]

    hooks._batch_buffer.append(_record("c"))
    await hooks.flush()
    assert calls[1] == ["a", "b", "c"]
    assert hooks._batch_buffer == []


@pytest.mark.asyncio
async def test_retry_buffer_is_capped(monkeypatch, caplog):
    monkeypatch.setattr(openai_agents, "_MAX_RETRY_RECORDS", 3)

    def upload(records):
        raise RuntimeError("down")

    hooks = _hooks(upload)
    hooks._batch_buffer.extend(_record(t) for t in "abcde")
    with caplog.at_level(logging.WARNING, logger="monkai_trace.integrations.openai_agents"):
        await hooks.flush()

    assert _texts(hooks._batch_buffer) == ["c", "d", "e"]
    assert any("2 oldest records lost" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_discarded_error_is_not_retried():
    def upload(records):
        raise MonkAIRecordDiscardedError("dup", dropped_count=1, inserted_count=0, total_received=1)

    hooks = _hooks(upload)
    hooks._batch_buffer.append(_record("a"))
    await hooks.flush()

    assert hooks._batch_buffer == []


def test_del_warns_instead_of_scheduling_upload(caplog):
    hooks = _hooks(lambda records: pytest.fail("no upload at GC"))
    hooks._batch_buffer.append(_record("a"))
    with caplog.at_level(logging.WARNING, logger="monkai_trace.integrations.openai_agents"):
        hooks.__del__()

    assert any("await hooks.flush()" in r.getMessage() for r in caplog.records)
    hooks.client.upload_records_batch.assert_not_called()
    hooks._batch_buffer.clear()
