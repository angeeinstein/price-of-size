"""Deferred sources: left out for now, kept with the reason, never crawled."""

import pytest
from sqlalchemy import func, select

from pos_coordinator.crawl import deferral
from pos_coordinator.models import Job

DEFERRED = {
    "domains": ["www.rei.com"],
    "deferred": {
        "reason": "bot_block",
        "note": "403 on robots.txt and sitemap; the site works in a browser",
        "retry_with": "permission",
        "checked_on": "2026-11-28",
    },
}


async def test_a_deferred_source_is_kept_and_never_discovered(admin, sessionmaker):
    r = await admin.put("/api/admin/sources/rei", json={"status": "deferred", "config": DEFERRED})
    assert r.status_code == 200, r.text
    rows = (await admin.get("/api/admin/sources")).json()
    rei = next(s for s in rows if s["name"] == "rei")
    assert rei["status"] == "deferred" and rei["config"]["deferred"]["reason"] == "bot_block"
    r = await admin.post("/api/admin/sources/rei/discover")
    assert r.status_code == 409 and "deferred" in r.text
    async with sessionmaker() as s:
        assert (await s.execute(select(func.count()).select_from(Job))).scalar_one() == 0


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({"domains": ["x.example"]}, "needs"),
        ({"deferred": {"reason": "too_hard"}}, "reason must be one of"),
        ({"deferred": {"reason": "geo_block", "retry_with": "vpn"}}, "retry_with"),
        ({"deferred": {"reason": "geo_block", "checked_on": "yesterday"}}, "checked_on"),
        ({"deferred": {"reason": "geo_block", "when": "now"}}, "unknown deferred keys"),
        ({"deferred": {"reason": ["bot_block"]}}, "reason must be one of"),
        ({"deferred": {"reason": "geo_block", "retry_with": {"x": 1}}}, "retry_with"),
    ],
)
async def test_a_deferral_needs_a_known_reason(admin, config, message):
    r = await admin.put("/api/admin/sources/x", json={"status": "deferred", "config": config})
    assert r.status_code == 422 and message in r.text


async def test_an_api_source_can_be_deferred_too(admin):
    cfg = {
        "adapter": "wikidata",
        "classes": [{"id": "Q11446"}],
        "deferred": {"reason": "site_down"},
    }
    r = await admin.put(
        "/api/admin/sources/wd", json={"type": "api", "status": "deferred", "config": cfg}
    )
    assert r.status_code == 200, r.text
    # reactivated with its deferral record kept: discovery works
    r = await admin.put(
        "/api/admin/sources/wd", json={"type": "api", "status": "active", "config": cfg}
    )
    assert r.status_code == 200, r.text
    r = await admin.post("/api/admin/sources/wd/discover")
    assert r.status_code == 200, r.text


def test_every_reason_and_retry_method_is_explained():
    assert all(deferral.REASONS.values()) and all(deferral.RETRY_WITH.values())


async def test_deferring_a_running_shop_stops_its_crawl(admin, sessionmaker):
    """Deferred after a bot block was seen: queued fetches end, and a sitemap that
    answers afterwards queues nothing more (Codex)."""
    from pos_coordinator.crawl import discovery, scheduler
    from pos_coordinator.models import Source

    r = await admin.put("/api/admin/sources/shop", json={"config": {"domains": ["s.example"]}})
    assert r.status_code == 200
    async with sessionmaker() as s:
        await scheduler.enqueue_urls(s, [f"https://s.example/p/{i}" for i in range(5)], "shop")
        await scheduler.enqueue_urls(s, ["https://other.example/p/1"], "other")
        sitemap = Job(
            type="fetch_sitemap",
            payload={"url": "https://s.example/sm.xml", "source": "shop"},
            domain="s.example",
            status="leased",
        )
        s.add(sitemap)
        await s.commit()
        sitemap_id = sitemap.id

    cfg = {"domains": ["s.example"], "deferred": {"reason": "bot_block"}}
    r = await admin.put("/api/admin/sources/shop", json={"status": "deferred", "config": cfg})
    assert r.status_code == 200, r.text

    async with sessionmaker() as s:
        queued = sorted(
            (
                await s.execute(
                    select(Job.payload["source"].astext).where(
                        Job.type == "fetch_http", Job.status == "queued"
                    )
                )
            ).scalars()
        )
        assert queued == ["other"]  # the shop's pages ended, others untouched
        src = (await s.execute(select(Source).where(Source.name == "shop"))).scalar_one()
        job = await s.get(Job, sitemap_id)
        evidence = {"sitemaps": [], "urls": [{"loc": "https://s.example/p/99"}]}
        await discovery._follow(s, job, evidence, src)
        late = (
            await s.execute(
                select(func.count()).where(Job.payload["url"].astext == "https://s.example/p/99")
            )
        ).scalar_one()
    assert late == 0


async def test_saving_a_deferred_source_again_ends_jobs_that_came_back(admin, sessionmaker):
    from pos_coordinator.crawl import scheduler

    r = await admin.put("/api/admin/sources/rei", json={"status": "deferred", "config": DEFERRED})
    assert r.status_code == 200
    async with sessionmaker() as s:  # e.g. a lease that expired after the deferral
        await scheduler.enqueue_urls(s, ["https://www.rei.com/product/1"], "rei")
        await s.commit()
    r = await admin.put("/api/admin/sources/rei", json={"status": "deferred", "config": DEFERRED})
    assert r.status_code == 200
    async with sessionmaker() as s:
        statuses = (
            (await s.execute(select(Job.status).where(Job.type == "fetch_http"))).scalars().all()
        )
    assert statuses == ["cancelled"]
