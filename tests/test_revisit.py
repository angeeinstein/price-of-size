"""Coming back on a schedule: new products of known shops, and a re-fetch sample."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update

from pos_coordinator import runtime_settings
from pos_coordinator.crawl import discovery, revisit
from pos_coordinator.models import Job, Product, RawFetch, Source

SHOP = "https://shop.example"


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


async def test_the_refetch_sample_is_fixed_and_waits_for_the_interval(sessionmaker):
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
