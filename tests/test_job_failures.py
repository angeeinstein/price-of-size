"""Failed jobs grouped by cause, and a group queued again in one go."""

from sqlalchemy import select, update

from pos_coordinator.models import AuditLog, Job


async def _fail(sessionmaker, ids, error):
    async with sessionmaker() as s:
        await s.execute(
            update(Job).where(Job.id.in_(ids)).values(status="failed", attempts=5, last_error=error)
        )
        await s.commit()


async def test_failures_are_grouped_and_a_group_is_retried(admin, sessionmaker):
    jobs = [{"type": "fetch_page", "domain": "a.example"}] * 3 + [
        {"type": "fetch_page", "domain": "b.example"}
    ]
    ids = (await admin.post("/api/admin/jobs", json={"jobs": jobs})).json()["ids"]
    # one page id in the error must not split the group; the traceback below is ignored
    await _fail(sessionmaker, ids[:1], "timeout after 30 s on 0193a1b2c3d4e5f6\ntraceback")
    await _fail(sessionmaker, ids[1:2], "timeout after 30 s on 0193ffffffffffff\nother")
    await _fail(sessionmaker, ids[2:3], "http_status:404")
    await _fail(sessionmaker, ids[3:], "timeout after 30 s on 0193a1b2c3d4e5f6")

    groups = (await admin.get("/api/admin/jobs/failures")).json()
    by = {(g["domain"], g["cause"]): g["count"] for g in groups}
    assert by == {
        ("a.example", "timeout after 30 s on #"): 2,
        ("a.example", "http_status:404"): 1,
        ("b.example", "timeout after 30 s on #"): 1,
    }
    assert groups[0]["count"] == 2

    r = await admin.post(
        "/api/admin/jobs/failures/retry",
        json={"type": "fetch_page", "domain": "a.example", "cause": "timeout after 30 s on #"},
    )
    assert r.json() == {"queued": 2}
    queued = (await admin.get("/api/admin/jobs", params={"status": "queued"})).json()
    assert {j["id"] for j in queued} == set(ids[:2])
    assert all(j["attempts"] == 0 for j in queued)
    left = {(g["domain"], g["cause"]) for g in (await admin.get("/api/admin/jobs/failures")).json()}
    assert left == {("a.example", "http_status:404"), ("b.example", "timeout after 30 s on #")}

    async with sessionmaker() as s:
        audit = (
            await s.execute(select(AuditLog).where(AuditLog.action == "jobs.retry_failed"))
        ).scalar_one()
        assert audit.details["count"] == 2


async def test_retry_failures_rejects_unknown_fields(admin):
    r = await admin.post(
        "/api/admin/jobs/failures/retry", json={"type": "x", "cause": "", "status": "done"}
    )
    assert r.status_code == 422


async def test_a_retry_queues_one_job_per_url_and_none_already_active(admin, sessionmaker):
    """Codex: a URL that failed in two rounds has two failed jobs with one dedup key;
    at most one job per key may be active, so a group retry takes one of them, and none
    for a key that already has a queued job. A single Retry refuses that case too."""
    ids = (
        await admin.post(
            "/api/admin/jobs",
            json={"jobs": [{"type": "fetch_page", "domain": "a.example"}] * 4},
        )
    ).json()["ids"]
    await _fail(sessionmaker, ids[:3], "timeout")  # ids[3] stays queued, with key k2
    async with sessionmaker() as s:
        for i, key in enumerate(["k1", "k1", "k2", "k2"]):
            await s.execute(update(Job).where(Job.id == ids[i]).values(dedup_key=key))
        await s.commit()
    r = await admin.post(
        "/api/admin/jobs/failures/retry",
        json={"type": "fetch_page", "domain": "a.example", "cause": "timeout"},
    )
    assert r.status_code == 200 and r.json() == {"queued": 1}  # one of the k1 pair
    async with sessionmaker() as s:
        rows = (await s.execute(select(Job.dedup_key, Job.status))).all()
    assert sorted(rows) == [
        ("k1", "failed"),
        ("k1", "queued"),
        ("k2", "failed"),
        ("k2", "queued"),
    ]
    r = await admin.post(f"/api/admin/jobs/{ids[2]}", json={"action": "retry"})
    assert r.status_code == 409
