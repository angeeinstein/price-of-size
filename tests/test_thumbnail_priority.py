"""Thumbnails never slow the crawl: pages first on the coordinator and on the node, a
share setting, and a backfill from the image addresses kept with the offers."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select, update

from pos_coordinator import runtime_settings
from pos_coordinator.crawl import scheduler, thumbnails
from pos_coordinator.models import DomainState, Job, Measurement, Node, Offer, Product, RawFetch
from pos_worker.fetch import handlers as fetch_handlers


async def _ready(s, urls, source, job_type="fetch_http", priority=0):
    await scheduler.enqueue_urls(s, urls, source, priority, job_type=job_type)
    await s.execute(
        update(DomainState).values(
            robots_status="none",
            robots_next_check_at=func.now() + timedelta(days=1),
            pages_fetched=scheduler.SLOW_START_PAGES,
        )
    )
    await s.execute(update(Job).where(Job.type == "fetch_robots").values(status="done"))


async def _cfg(s):
    cfg = await runtime_settings.get_all(s)
    cfg.update({"base_rate_rps": 5.0, "max_rate_rps": 5.0})
    return scheduler.CrawlConfig.from_settings(cfg, html_quota_ok=True)


async def _node(s):
    n = Node(name="n", public_key=uuid.uuid4().bytes * 2, egress_group="1.1.1.1")
    s.add(n)
    await s.flush()
    return n


async def test_a_lease_holds_pages_first_and_a_quarter_for_images(sessionmaker):
    async with sessionmaker() as s:
        n = await _node(s)
        for d in "abcde":
            await _ready(s, [f"https://{d}.example/p/{i}" for i in range(20)], "shop")
        for d in "xy":
            urls = [f"https://img-{d}.example/{i}.jpg" for i in range(20)]
            await _ready(s, urls, "shop", job_type="fetch_image", priority=-1)
        types = ["fetch_http", "fetch_image"]
        h = await scheduler.lease_fetch(s, n, types, 20, await _cfg(s))
        kinds = [x.job.type for x in h]
        assert kinds.count("fetch_http") == 15 and kinds.count("fetch_image") == 5
        assert kinds[:15] == ["fetch_http"] * 15  # pages were taken first
        per_domain = {}
        for x in h:
            per_domain[x.job.domain] = per_domain.get(x.job.domain, 0) + 1
        assert max(per_domain.values()) <= scheduler.MAX_BATCH_PER_DOMAIN


async def test_pages_take_the_room_images_leave(sessionmaker):
    async with sessionmaker() as s:
        n = await _node(s)
        for d in "abcde":
            await _ready(s, [f"https://{d}.example/p/{i}" for i in range(20)], "shop")
        h = await scheduler.lease_fetch(s, n, ["fetch_http", "fetch_image"], 20, await _cfg(s))
        assert len(h) == 20 and {x.job.type for x in h} == {"fetch_http"}
        per_domain = {}
        for x in h:
            per_domain[x.job.domain] = per_domain.get(x.job.domain, 0) + 1
        assert max(per_domain.values()) <= scheduler.MAX_BATCH_PER_DOMAIN


async def test_on_the_node_a_waiting_page_goes_before_an_image():
    limiter = fetch_handlers._Limiter(1)
    order = []
    await limiter.acquire()  # the one slot is busy

    async def take(name, background):
        async with limiter.slot(background=background):
            order.append(name)
            await asyncio.sleep(0.01)

    image = asyncio.create_task(take("image", True))
    await asyncio.sleep(0.01)  # the image waits first...
    page = asyncio.create_task(take("page", False))
    await asyncio.sleep(0.01)
    await limiter.release()
    await asyncio.gather(image, page)
    assert order == ["page", "image"]  # ...but the page gets the slot


def test_the_share_is_the_same_products_every_time():
    urls = [f"https://shop.example/p/{i}" for i in range(2000)]
    picked = [u for u in urls if thumbnails.in_share(u, 0.2)]
    assert 300 < len(picked) < 500
    assert picked == [u for u in urls if thumbnails.in_share(u, 0.2)]
    assert all(thumbnails.in_share(u, 1) for u in urls[:10])
    assert not any(thumbnails.in_share(u, 0) for u in urls[:10])
    assert set(picked) <= {u for u in urls if thumbnails.in_share(u, 0.5)}  # nested


async def _product(s, n, image, *, valid=True, source="shop"):
    p = Product(
        source=source,
        url=f"https://shop.example/p/{n}",
        title=f"P{n}",
        canonical_price_eur=Decimal("10") if valid else None,
    )
    s.add(p)
    await s.flush()
    s.add(
        Offer(
            product_id=p.id,
            source=source,
            url=p.url,
            observed_on=datetime.now(UTC),
            image_url=image,
        )
    )
    s.add(Measurement(product_id=p.id, mass_kg=1.0))
    await s.flush()


async def test_backfill_queues_missing_thumbnails_below_pages(admin, sessionmaker):
    async with sessionmaker() as s:
        await _product(s, 1, "https://cdn.example/1.jpg")
        await _product(s, 2, "https://cdn.example/2.jpg", valid=False)
        await _product(s, 3, "https://cdn.example/3.jpg")
        await _product(s, 4, None)
        await _product(s, 5, "https://cdn.example/5.jpg", source="other")
        s.add(  # fetched this year already
            RawFetch(
                id=uuid.uuid4(),
                url="https://cdn.example/3.jpg",
                mode="image",
                status=200,
                fetched_at=datetime.now(UTC),
                source="shop",
            )
        )
        await s.commit()
    r = await admin.post("/api/admin/thumbnails/backfill", json={"dry_run": True})
    assert r.json() == {"offers_with_image": 3, "in_share": 3, "missing": 2, "queued": 0}
    r = await admin.post("/api/admin/thumbnails/backfill", json={"source": "shop"})
    assert r.status_code == 200 and r.json()["queued"] == 1
    r = await admin.post("/api/admin/thumbnails/backfill", json={"valid_only": False})
    assert r.json()["queued"] == 2  # product 2 (no price) and the other shop's
    async with sessionmaker() as s:
        query = select(Job.payload["url"].astext, Job.priority).where(Job.type == "fetch_image")
        rows = (await s.execute(query)).all()
    images = dict(rows)
    assert set(images) == {
        "https://cdn.example/1.jpg",
        "https://cdn.example/2.jpg",
        "https://cdn.example/5.jpg",
    }
    assert set(images.values()) == {-1}


def test_the_page_image_reaches_the_extraction():
    from pos_shared.extract.pipeline import extract_evidence

    ex = extract_evidence({"snippets": {"main_image": "https://cdn.example/a.jpg"}})
    assert ex.image_url == "https://cdn.example/a.jpg"
    assert extract_evidence({"snippets": {"main_image": "javascript:x"}}).image_url is None


async def test_a_one_job_lease_goes_to_a_page(sessionmaker):
    async with sessionmaker() as s:
        n = await _node(s)
        await _ready(s, ["https://a.example/p/1"], "shop")
        await _ready(s, ["https://img.example/1.jpg"], "shop", job_type="fetch_image", priority=-1)
        h = await scheduler.lease_fetch(s, n, ["fetch_http", "fetch_image"], 1, await _cfg(s))
        assert [x.job.type for x in h] == ["fetch_http"]


async def test_pages_and_images_of_one_host_share_its_batch_cap(sessionmaker):
    async with sessionmaker() as s:
        n = await _node(s)
        await _ready(s, [f"https://shop.example/p/{i}" for i in range(20)], "shop")
        imgs = [f"https://shop.example/img/{i}.jpg" for i in range(20)]
        await _ready(s, imgs, "shop", job_type="fetch_image", priority=-1)
        await _ready(s, [f"https://b.example/p/{i}" for i in range(20)], "b")
        h = await scheduler.lease_fetch(s, n, ["fetch_http", "fetch_image"], 30, await _cfg(s))
        on_shop = [x for x in h if x.job.domain == "shop.example"]
        assert len(on_shop) <= scheduler.MAX_BATCH_PER_DOMAIN


async def test_backfill_reaches_past_what_it_looked_at_before(admin, sessionmaker, monkeypatch):
    monkeypatch.setattr(thumbnails, "BACKFILL_PAGE", 2)
    async with sessionmaker() as s:
        for i in range(6):
            await _product(s, 10 + i, f"https://cdn.example/{i}.jpg")
        for i in range(3):  # the first addresses were fetched already
            s.add(
                RawFetch(
                    id=uuid.uuid4(),
                    url=f"https://cdn.example/{i}.jpg",
                    mode="image",
                    status=200,
                    fetched_at=datetime.now(UTC),
                    source="shop",
                )
            )
        await s.commit()
    r = await admin.post("/api/admin/thumbnails/backfill", json={"limit": 2})
    assert r.json()["queued"] == 2  # 3.jpg and 4.jpg, beyond the first pages
    r = await admin.post("/api/admin/thumbnails/backfill", json={"limit": 2})
    assert r.json()["queued"] == 1  # 5.jpg (3 and 4 are queued now, not missing twice)


async def test_images_of_a_batch_are_queued_in_one_call(sessionmaker, monkeypatch):
    """Finished jobs are looked up once per batch, not once per image whose literal
    address differs from its key; that one keeps its literal address (fetch_url)."""
    calls = []
    real = scheduler.enqueue_urls

    async def counting(*a, **kw):
        calls.append(a[1])
        return await real(*a, **kw)

    monkeypatch.setattr(scheduler, "enqueue_urls", counting)
    signed = "https://IMG.shop.example:443/c.jpg?sig=X%2fY"
    images = ["https://img.shop.example/a.jpg", signed, "https://img.shop.example/b.jpg"]
    async with sessionmaker() as s:
        assert await thumbnails.queue_images(s, images, None, 0, 160) == 3
        payloads = {
            p["url"]: p
            for p in (
                await s.execute(select(Job.payload).where(Job.type == "fetch_image"))
            ).scalars()
        }
    assert len(calls) == 1
    assert payloads["https://img.shop.example/c.jpg?sig=X%2FY"]["fetch_url"] == signed
    assert "fetch_url" not in payloads["https://img.shop.example/a.jpg"]
    assert all(p["px"] == 160 for p in payloads.values())
