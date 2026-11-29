"""Coming back on a schedule: new products of known shops, and a re-fetch sample."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from pos_coordinator import runtime_settings
from pos_coordinator.crawl import discovery, feedback, revisit
from pos_coordinator.models import DomainState, Job, Product, RawFetch, Source

SHOP = "https://shop.example"
PAGE_URLS = select(Job.payload["url"].astext).where(Job.type == "fetch_http")


async def _fetched(s, url, days_ago):
    s.add(
        RawFetch(
            id=uuid.uuid4(),
            url=url,
            mode="http",
            status=200,
            fetched_at=datetime.now(UTC) - timedelta(days=days_ago),
            source="shop",
        )
    )


async def test_rediscovery_queues_only_new_pages(sessionmaker):
    async with sessionmaker() as s:
        src = Source(
            name="shop",
            type="scraper",
            config={"sitemaps": [f"{SHOP}/sitemap.xml"], "product_url_pattern": "/p/"},
            discovered_at=datetime.now(UTC) - timedelta(days=8),
        )
        s.add_all(
            [
                src,
                Source(
                    name="fresh",
                    type="scraper",
                    config={"sitemaps": [f"{SHOP}/f.xml"]},
                    discovered_at=datetime.now(UTC) - timedelta(days=1),
                ),
                Source(name="never", type="scraper", config={"sitemaps": [f"{SHOP}/n.xml"]}),
            ]
        )
        await _fetched(s, f"{SHOP}/p/old", 30)
        await s.flush()
        cfg = await runtime_settings.get_all(s)
        assert await revisit.rediscover(s, cfg) == 1  # only "shop" is due
        sitemap = (await s.execute(select(Job).where(Job.type == "fetch_sitemap"))).scalar_one()
        assert sitemap.payload["new_only"] is True and sitemap.payload["source"] == "shop"
        assert src.discovered_at is not None
        # the sitemap answers: a known page and a new one; a child sitemap keeps the mode
        evidence = {
            "sitemaps": [f"{SHOP}/more.xml"],
            "urls": [{"loc": f"{SHOP}/p/old"}, {"loc": f"{SHOP}/p/new"}],
        }
        await discovery._follow(s, sitemap, evidence, src)
        pages = (
            (await s.execute(select(Job.payload["url"].astext).where(Job.type == "fetch_http")))
            .scalars()
            .all()
        )
        assert pages == [f"{SHOP}/p/new"]
        child = (
            await s.execute(
                select(Job.payload).where(Job.payload["url"].astext == f"{SHOP}/more.xml")
            )
        ).scalar_one()
        assert child["new_only"] is True


async def test_new_only_survives_waiting_for_robots_and_redirects(sessionmaker):
    """Codex: a re-discovery that waits for robots.txt, or whose sitemap redirects to
    another host of the site, stays new-pages-only."""
    async with sessionmaker() as s:
        src = Source(name="shop", type="scraper", config={"domains": ["wait.example"]})
        s.add(src)
        await s.flush()
        await discovery.discover(s, src, new_only=True)
        ds = await s.get(DomainState, "wait.example")
        assert ds.pending_discovery == [{"source": "shop", "new_only": True}]
        assert discovery.pending(ds.pending_discovery) == {"shop": True}
        # robots.txt arrives
        ds.robots_status, ds.sitemaps = "rules", ["https://wait.example/sm.xml"]
        await discovery.resume(s, "wait.example", ds.pending_discovery)
        sitemap = (await s.execute(select(Job).where(Job.type == "fetch_sitemap"))).scalar_one()
        assert sitemap.payload["new_only"] is True
        # ...and redirects to the www host
        await feedback._follow_redirect(s, sitemap, "https://www.wait.example/sm.xml")
        moved = (
            await s.execute(
                select(Job.payload).where(
                    Job.payload["url"].astext == "https://www.wait.example/sm.xml"
                )
            )
        ).scalar_one()
        assert moved["new_only"] is True


def test_a_full_discovery_waiting_wins_over_a_new_only_one():
    entries = discovery.add_pending(None, "a", True)
    assert discovery.add_pending(entries, "a", False) == ["a"]
    assert discovery.add_pending(["a"], "a", True) == ["a"]
    assert discovery.pending(["a", {"source": "b", "new_only": True}, 7, {}]) == {
        "a": False,
        "b": True,
    }


async def test_rediscovery_can_be_switched_off(sessionmaker):
    async with sessionmaker() as s:
        s.add(
            Source(
                name="shop",
                type="scraper",
                config={"sitemaps": [f"{SHOP}/s.xml"]},
                discovered_at=datetime.now(UTC) - timedelta(days=30),
            )
        )
        await s.flush()
        cfg = await runtime_settings.get_all(s)
        assert await revisit.rediscover(s, {**cfg, "rediscover_interval_days": 0}) == 0


async def test_the_refetch_sample_is_fixed_and_waits_for_the_interval(sessionmaker, monkeypatch):
    monkeypatch.setattr(revisit, "_refetch_after", "")
    async with sessionmaker() as s:
        s.add(Source(name="shop", type="scraper", config={}))
        s.add(Source(name="gone", type="scraper", config={}, status="deferred"))
        for i in range(400):
            url = f"{SHOP}/p/{i}"
            s.add(Product(source="shop", url=url, title=str(i)))
            await _fetched(s, url, 100 if i % 2 else 10)  # odd ones are old
        s.add(Product(source="gone", url=f"{SHOP}/p/x", title="x"))
        await s.flush()
        cfg = {**await runtime_settings.get_all(s), "refetch_share": 0.25}
        n = await revisit.refetch(s, cfg)
        assert 25 < n < 80  # about a quarter of the 200 old ones
        queued = set(
            (
                await s.execute(
                    select(Job.payload["url"].astext, Job.priority).where(Job.type == "fetch_http")
                )
            ).all()
        )
        assert all(int(u.rsplit("/", 1)[1]) % 2 == 1 for u, _ in queued)  # only old pages
        assert {p for _, p in queued} == {revisit.REFETCH_PRIORITY}
        assert f"{SHOP}/p/x" not in {u for u, _ in queued}  # not for a deferred shop
        # the same products next time, and none twice while queued
        await s.execute(update(Job).values(status="done", finished_at=datetime.now(UTC)))
        assert await revisit.refetch(s, cfg) == 0  # done within the interval
        assert await revisit.refetch(s, {**cfg, "refetch_share": 0}) == 0


async def test_pages_that_cannot_be_queued_do_not_use_up_the_round(sessionmaker, monkeypatch):
    """Codex: the cap counts pages actually queued; due pages whose jobs are running or
    were skipped (robots.txt) must not hold the front of every round."""
    monkeypatch.setattr(revisit, "_refetch_after", "")
    monkeypatch.setattr(revisit, "MAX_REFETCH_PER_RUN", 10)
    monkeypatch.setattr(revisit, "REFETCH_CHUNK", 10)
    async with sessionmaker() as s:
        s.add(Source(name="shop", type="scraper", config={}))
        for i in range(60):
            url = f"{SHOP}/p/{i:03d}"
            s.add(Product(source="shop", url=url, title=str(i)))
            await _fetched(s, url, 200)
        await s.flush()
        cfg = {**await runtime_settings.get_all(s), "refetch_share": 1.0}
        assert await revisit.refetch(s, cfg) == 10
        # those ten never get a newer fetch (disallowed meanwhile): their jobs end done
        await s.execute(update(Job).values(status="done", finished_at=datetime.now(UTC)))
        assert await revisit.refetch(s, cfg) == 10  # ten others, not nothing
        assert await revisit.refetch(s, cfg) == 10
        urls = (await s.execute(PAGE_URLS)).scalars().all()
        assert len(set(urls)) == 30
        # the rest, then the round wraps: the done ones are skipped, nothing is lost
        for _ in range(4):
            await revisit.refetch(s, cfg)
        urls = (await s.execute(PAGE_URLS)).scalars().all()
        assert len(set(urls)) == 60 and len(urls) == 60
