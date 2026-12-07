"""Idle nodes and coordinators give memory back (the model alone is ~830 MB)."""

import time
from types import SimpleNamespace

from pos_coordinator.classify import knn
from pos_shared import memory
from pos_worker import embed
from pos_worker.runtime import Worker


def test_trim_and_rss_work_on_linux():
    memory.trim()
    rss = memory.rss_bytes()
    assert rss is None or rss > 1_000_000


def test_the_embedding_model_leaves_after_idle(monkeypatch):
    trims = []
    monkeypatch.setattr(memory, "trim", lambda: trims.append(1))
    monkeypatch.setattr(embed, "_MODEL", object())
    monkeypatch.setattr(embed, "_LAST_USED", time.monotonic())
    assert embed.unload_if_idle(300) is False and embed._MODEL is not None  # in use
    monkeypatch.setattr(embed, "_LAST_USED", time.monotonic() - 301)
    assert embed.unload_if_idle(300) is True and embed._MODEL is None
    assert trims == [1]
    assert embed.unload_if_idle(300) is False  # nothing loaded


def test_an_idle_worker_trims_once_until_it_works_again(monkeypatch):
    trims = []
    monkeypatch.setattr(memory, "trim", lambda: trims.append(1))
    monkeypatch.setattr(embed, "unload_if_idle", lambda: False)
    w = SimpleNamespace(active={}, _trimmed=False)
    release = Worker._release_memory
    release(w)
    release(w)
    assert trims == [1]  # once per idle phase
    w.active = {"job": 1}
    release(w)
    w.active = {}
    release(w)
    assert trims == [1, 1]


def test_knn_examples_are_dropped_after_their_lifetime(monkeypatch):
    ex = SimpleNamespace(loaded_at=time.monotonic())
    monkeypatch.setattr(knn, "_examples", ex)
    assert knn.release_if_idle() is False and knn._examples is ex
    ex.loaded_at = time.monotonic() - knn.EXAMPLES_TTL_S - 1
    assert knn.release_if_idle() is True and knn._examples is None


def test_unloading_never_waits_for_a_model_being_loaded(monkeypatch):
    """Codex: the event loop must not block while a job loads (downloads) the model."""
    monkeypatch.setattr(embed, "_MODEL", object())
    monkeypatch.setattr(embed, "_LAST_USED", time.monotonic() - 10_000)
    assert embed._LOCK.acquire()
    try:
        started = time.monotonic()
        assert embed.unload_if_idle(1) is False
        assert time.monotonic() - started < 0.5 and embed._MODEL is not None
    finally:
        embed._LOCK.release()


async def test_leasing_jobs_rearms_the_idle_trim(tmp_path, monkeypatch):
    """Codex: a burst that starts and ends between two polls still trims afterwards."""
    import uuid

    from pos_worker.config import WorkerSettings

    w = Worker(WorkerSettings(state_dir=tmp_path), open_spool=False)
    w._trimmed = True
    job = SimpleNamespace(id=uuid.uuid4(), type="noop", lease_seconds=60)

    async def lease(types, n):
        return [job]

    async def execute(j):
        return None

    monkeypatch.setattr(w.client, "lease", lease)
    monkeypatch.setattr(w, "_execute", execute)
    monkeypatch.setattr(w, "_job_types", lambda: ["noop"])
    assert await w.lease_once() == 1
    assert w._trimmed is False
