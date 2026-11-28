"""Importing many sources at once (the panel's JSON export, or a hand-written file)."""

from sqlalchemy import select

from pos_coordinator.models import AuditLog, Job

SHOP = {"sitemaps": ["https://shop.example/sitemap.xml"], "product_url_pattern": "/p/"}
DEFER = {
    "domains": ["www.blocked.example"],
    "deferred": {"reason": "bot_block", "retry_with": "permission", "checked_on": "2026-11-28"},
}


async def _names(admin):
    return {s["name"]: s for s in (await admin.get("/api/admin/sources")).json()}


async def test_import_creates_updates_and_reports(admin):
    await admin.put("/api/admin/sources/old", json={"config": SHOP})
    await admin.put("/api/admin/sources/same", json={"config": SHOP})
    body = {
        "version": 1,
        "sources": [
            {"name": "new", "config": SHOP},
            {"name": "old", "status": "paused", "config": SHOP},
            {"name": "same", "type": "scraper", "status": "active", "config": SHOP},
            {"name": "blocked", "status": "deferred", "config": DEFER},
        ],
    }
    r = await admin.post("/api/admin/sources/import", json=body)
    assert r.status_code == 200, r.text
    assert {x["name"]: x["change"] for x in r.json()["sources"]} == {
        "new": "created",
        "old": "updated",
        "same": "unchanged",
        "blocked": "created",
    }
    rows = await _names(admin)
    assert rows["old"]["status"] == "paused" and rows["blocked"]["status"] == "deferred"


async def test_dry_run_writes_nothing(admin):
    r = await admin.post(
        "/api/admin/sources/import",
        json={"dry_run": True, "sources": [{"name": "new", "config": SHOP}]},
    )
    assert r.status_code == 200 and r.json()["sources"][0]["change"] == "created"
    assert "new" not in await _names(admin)


async def test_one_bad_source_and_nothing_is_written(admin):
    r = await admin.post(
        "/api/admin/sources/import",
        json={
            "sources": [
                {"name": "good", "config": SHOP},
                {"name": "bad", "status": "deferred", "config": {"deferred": {"reason": "x"}}},
                {"name": "good", "config": SHOP},
            ]
        },
    )
    assert r.status_code == 422
    assert "bad: " in r.text and "good: listed twice" in r.text
    assert await _names(admin) == {}


async def test_typos_are_errors_not_silently_ignored(admin):
    r = await admin.post(
        "/api/admin/sources/import", json={"sources": [{"name": "a", "configs": SHOP}]}
    )
    assert r.status_code == 422


async def test_import_can_start_discovery_of_active_sources(admin, sessionmaker):
    r = await admin.post(
        "/api/admin/sources/import",
        json={
            "discover": True,
            "sources": [
                {"name": "a", "config": SHOP},
                {"name": "b", "status": "paused", "config": SHOP},
            ],
        },
    )
    assert r.status_code == 200, r.text
    rows = {x["name"]: x for x in r.json()["sources"]}
    assert "discovered" in rows["a"] and "discovered" not in rows["b"]
    async with sessionmaker() as s:
        jobs = (await s.execute(select(Job.type, Job.payload))).all()
        assert any(t == "fetch_robots" for t, _ in jobs)  # a waits for robots.txt first
        actions = (await s.execute(select(AuditLog.action, AuditLog.target))).all()
    assert ("source.import", "a") in actions and ("source.discover", "a") in actions


async def test_a_missing_status_keeps_the_existing_one(admin):
    """A hand-written list must not re-activate a deferred shop."""
    await admin.put("/api/admin/sources/blocked", json={"status": "deferred", "config": DEFER})
    r = await admin.post(
        "/api/admin/sources/import",
        json={"sources": [{"name": "blocked", "config": DEFER}, {"name": "fresh", "config": SHOP}]},
    )
    assert r.status_code == 200, r.text
    rows = await _names(admin)
    assert rows["blocked"]["status"] == "deferred" and rows["fresh"]["status"] == "active"


async def test_the_same_shop_under_another_name_is_flagged(admin):
    await admin.put("/api/admin/sources/ikea-pl", json={"config": SHOP})
    r = await admin.post(
        "/api/admin/sources/import",
        json={
            "dry_run": True,
            "sources": [
                {"name": "IKEA-PL", "config": {**SHOP, "priority": 3}},
                {"name": "other", "config": {**SHOP, "product_url_pattern": "/q/"}},
            ],
        },
    )
    rows = {x["name"]: x for x in r.json()["sources"]}
    assert rows["IKEA-PL"]["warning"] == "same crawl config as ikea-pl"
    assert "warning" not in rows["other"]
