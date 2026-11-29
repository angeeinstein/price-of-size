"""A node whose results go out slower than they come takes fewer jobs, and sends smaller
batches after a timeout (a slow coordinator piled up 2,600 results on node-1)."""

import uuid

import httpx
import pytest

from pos_shared import api
from pos_worker import runtime
from pos_worker.config import WorkerSettings
from pos_worker.runtime import Worker


def _worker(tmp_path, batch=200):
    return Worker(
        WorkerSettings(state_dir=tmp_path, result_batch_size=batch, max_http_slots=10),
        open_spool=False,
    )


def _spool(w, n):
    ids = [str(uuid.uuid4()) for _ in range(n)]
    for i in ids:
        w.spool.add_result(i, 1, {"job_id": i, "attempt": 1, "outcome": "done"})
    return ids


def test_unsent_results_beyond_two_batches_count_as_held_jobs(tmp_path):
    w = _worker(tmp_path, batch=20)
    full = w._free_slots()
    assert full == w.slots.http * runtime.JOB_OVERCOMMIT
    _spool(w, 40)  # two batches: normal
    assert w._free_slots() == full
    _spool(w, 15)
    assert w._free_slots() == full - 15
    _spool(w, 1000)
    assert w._free_slots() == 0


async def test_a_timed_out_batch_is_sent_again_in_halves(tmp_path, monkeypatch):
    w = _worker(tmp_path, batch=200)
    _spool(w, 300)
    sizes: list[int] = []

    async def push(batch):  # the coordinator is slow for a while, then recovers
        sizes.append(len(batch))
        if len(sizes) <= 2:
            raise httpx.ReadTimeout("")
        return api.ResultAck(accepted=[uuid.UUID(r["job_id"]) for r in batch])

    monkeypatch.setattr(w.client, "push_results", push)
    for _ in range(2):
        with pytest.raises(httpx.ReadTimeout):
            await w.flush_once()
    assert sizes == [200, 100] and w._batch_size == 50
    assert await w.flush_once() == 300  # then it gets through, growing back
    assert sizes[2:] == [50, 100, 150]  # 50, then 100, then the 150 left
    assert w._batch_size == 200
    assert w.spool.result_count() == 0
    # never below the minimum
    w._batch_size = runtime.MIN_RESULT_BATCH
    _spool(w, 5)

    async def slow(batch):
        raise httpx.ReadTimeout("")

    monkeypatch.setattr(w.client, "push_results", slow)
    with pytest.raises(httpx.ReadTimeout):
        await w.flush_once()
    assert w._batch_size == runtime.MIN_RESULT_BATCH
