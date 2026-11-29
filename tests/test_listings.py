"""Discovery from category pages, for shops without a sitemap."""

import pytest
from sqlalchemy import select

from pos_coordinator.crawl import discovery, scheduler
from pos_coordinator.models import Job, Source
from pos_worker.fetch.handlers import MAX_LISTING_LINKS, listing_links

SHOP = "https://shop.example"
PAGE = """<html><head><link rel="next" href="/c/regale?page=2"></head><body>
<a href="/p/regal-1-123">Regal</a> <a href="/p/regal-1-123#reviews">again</a>
<a href="https://shop.example/p/tisch-456">Tisch</a>
<a href="/c/regale/metall">Metallregale</a> <a href="#top">top</a>
<a href="javascript:void(0)">x</a> <a href="mailto:a@b.c">mail</a>
<a href="https://tracker.example/r?u=1">ad</a> <a href="/hilfe">Hilfe</a>
</body></html>"""


def test_the_worker_returns_the_links_of_a_listing():
    links, truncated = listing_links(PAGE, f"{SHOP}/c/regale")
    assert not truncated
    assert links == [
        f"{SHOP}/c/regale?page=2",
        f"{SHOP}/p/regal-1-123",
        f"{SHOP}/p/tisch-456",
        f"{SHOP}/c/regale/metall",
        "https://tracker.example/r?u=1",
        f"{SHOP}/hilfe",
    ]
    many = "".join(f'<a href="/p/{i}">x</a>' for i in range(MAX_LISTING_LINKS + 10))
    links, truncated = listing_links(many, SHOP)
    assert truncated and len(links) == MAX_LISTING_LINKS
    assert listing_links("", SHOP) == ([], False)


def test_a_relative_base_is_resolved_against_the_page():
    """Codex: <base href="/"> must not turn every link into a bare path."""
    page = '<html><head><base href="/"></head><body><a href="p/regal-1-123">R</a></body></html>'
    assert listing_links(page, f"{SHOP}/c/regale/") == ([f"{SHOP}/p/regal-1-123"], False)
    other = '<base href="https://cdn.shop.example/de/"><a href="p/x">x</a>'
    assert listing_links(other, SHOP) == (["https://cdn.shop.example/de/p/x"], False)


async def test_two_sources_sharing_a_category_page_each_follow_it(sessionmaker):
    """Codex: the listing job carries its source's patterns, so it is one per source."""
    async with sessionmaker() as s:
        for name in ("a", "b"):
            src = Source(name=name, type="scraper", config={"listings": [f"{SHOP}/c/regale"]})
            s.add(src)
            await s.flush()
            assert (await discovery.discover(s, src))["listings"] == 1
        sources = (
            await s.execute(select(Job.payload["source"].astext).where(Job.type == "fetch_listing"))
        ).scalars()
        assert sorted(sources) == ["a", "b"]


async def test_listings_lead_to_products_and_more_listings(sessionmaker):
    config = discovery.validate_config(
        {
            "listings": [f"{SHOP}/c/regale"],
            "product_url_pattern": r"/p/[^/]+-\d+$",
            "listing_url_pattern": r"/c/|[?&]page=\d+",
        }
    )
    async with sessionmaker() as s:
        src = Source(name="shop", type="scraper", config=config)
        s.add(src)
        await s.flush()
        assert (await discovery.discover(s, src))["listings"] == 1
        job = (await s.execute(select(Job).where(Job.type == "fetch_listing"))).scalar_one()
        links, _ = listing_links(PAGE, f"{SHOP}/c/regale")
        await discovery._follow(s, job, {"links": links}, src)
        rows = (await s.execute(select(Job.type, Job.payload["url"].astext))).all()
    pages = sorted(u for t, u in rows if t == "fetch_http")
    listings = sorted(u for t, u in rows if t == "fetch_listing")
    assert pages == [f"{SHOP}/p/regal-1-123", f"{SHOP}/p/tisch-456"]
    assert listings == sorted(
        [f"{SHOP}/c/regale", f"{SHOP}/c/regale/metall", f"{SHOP}/c/regale?page=2"]
    )  # not the help page, not another host


async def test_listings_are_nested_only_so_deep(sessionmaker):
    config = {"product_url_pattern": "/p/", "listing_url_pattern": "/c/"}
    async with sessionmaker() as s:
        src = Source(name="shop", type="scraper", config=config)
        s.add(src)
        await s.flush()
        deep = Job(
            type="fetch_listing",
            payload={"url": f"{SHOP}/c/x", "depth": discovery.MAX_LISTING_DEPTH, "source": "shop"},
            domain="shop.example",
        )
        await discovery._follow(s, deep, {"links": [f"{SHOP}/c/y", f"{SHOP}/p/1"]}, src)
        types = (await s.execute(select(Job.type))).scalars().all()
    assert "fetch_listing" not in types and "fetch_http" in types


def test_listing_config_is_checked():
    with pytest.raises(discovery.SourceConfigError):
        discovery.validate_config({"listings": "https://shop.example/c"})
    with pytest.raises(discovery.SourceConfigError):
        discovery.validate_config({"listing_url_pattern": "("})
    assert "fetch_listing" in scheduler.PAGE_TYPES  # under robots.txt like any page
