"""Thumbnails: after a product page, its main image is fetched as its own job.

The worker names the page's main image (`main_image`: the schema.org Product's
first image, else og:image). The image is fetched under its own host's robots.txt
and rate schedule, like any page, and kept as a small WebP (raw kind `thumbnail`,
raw fetch mode `image`). Once per image URL: an image shared by variants, or
seen again on a re-fetch, is not fetched again for a year. "Fetched" is read from
the raw layer (raw_fetch), not from job rows, which are pruned after days.
An image that redirects has its target as the raw fetch's `final_url`; the
target's own fetch holds the thumbnail.

The job is keyed by the normalised URL (dedup, rate, robots.txt), but the worker
requests the address exactly as the page gave it (`fetch_url`): image CDNs often sign
the literal path and query, and normalising them ("%20" to "+", dropped tracking
parameters) would break the signature.

Pages come first: an image job is queued one priority below its page, a node's lease
is filled with pages before images, and on the node a page waiting for an HTTP slot
goes before any image. So thumbnails only use capacity pages leave.

The image address is also kept with the offer (`offer.image_url`), so thumbnails can
be fetched later (`backfill`): for products that missed them, or only for the ones
that turned out usable.

Settings: `capture_thumbnails` (on/off), `thumbnail_px` (long side in pixels) and
`thumbnail_share` (part of the products, chosen by a hash of the page, so the same
ones every time).
"""

import hashlib
import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from pos_coordinator.crawl import scheduler, urls
from pos_coordinator.models import Job, RawFetch, Source
from pos_shared.api import JobOutcome, JobResult

log = logging.getLogger(__name__)
JOB_TYPE = "fetch_image"
REFETCH = timedelta(days=365)
IMAGE_PRIORITY_FLOOR = -100
BACKFILL_PAGE = 5000


async def process_results(
    session: AsyncSession,
    jobs: dict[Any, Job],
    results: list[JobResult],
    cfg: scheduler.CrawlConfig,
) -> int:
    """Queue the main image of every product page that came back fine. Returns the
    number of images queued."""
    if not cfg.capture_thumbnails:
        return 0
    by_source: dict[tuple[str | None, int], list[str]] = {}
    for r in results:
        job = jobs.get(r.job_id)
        out = r.output or {}
        if (
            job is None
            or job.type != "fetch_http"
            or r.outcome != JobOutcome.done
            or out.get("verdict") != "ok"
            or not out.get("has_structured_data")
            or not isinstance(out.get("main_image"), str)
            or not in_share(job.payload.get("url", ""), cfg.thumbnail_share)
        ):
            continue
        by_source.setdefault((job.payload.get("source"), job.priority), []).append(
            out["main_image"]
        )
    queued = 0
    for (source, priority), images in by_source.items():
        queued += await queue_images(session, images, source, priority, cfg.thumbnail_px)
    return queued


def in_share(page_url: str, share: float) -> bool:
    """A fixed part of the products, chosen by a hash of the page: the same products
    every time (also on a re-fetch and in a backfill), not a new random set."""
    if share >= 1:
        return True
    if share <= 0:
        return False
    h = hashlib.sha256(page_url.encode()).digest()
    return int.from_bytes(h[:8], "big") / 2**64 < share


async def queue_images(
    session: AsyncSession, images: list[str], source: str | None, priority: int, px: int
) -> int:
    """Queue image fetches below the priority of the pages they belong to (`priority`
    is the page's): pages always come first, images fill what is left."""
    if source and source in await _stopped_sources(session, {source}):
        return 0
    fetched = await fetched_recently(session, images)
    images = list(dict.fromkeys(u for u in images if _normalized(u) not in fetched))
    plain = [u for u in images if _normalized(u) == u]
    # one call per image whose literal address differs from its key (fetch_url)
    batches = [(plain, {"px": px})] if plain else []
    batches += [
        ([u], {"px": px, "fetch_url": u})
        for u in images
        if _normalized(u) not in (None, u) and _same_host(u, _normalized(u))
    ]
    queued = 0
    for batch, extra in batches:
        report = await scheduler.enqueue_urls(
            session,
            batch,
            source,
            max(priority - 1, IMAGE_PRIORITY_FLOOR),
            job_type=JOB_TYPE,
            extra_payload=extra,
            skip_done_within=REFETCH,
        )
        queued += report.queued
        if report.invalid:
            log.info("thumbnails: %d image URLs not valid, skipped", len(report.invalid))
    return queued


async def backfill(
    session: AsyncSession,
    cfg: scheduler.CrawlConfig,
    *,
    source: str | None = None,
    valid_only: bool = True,
    limit: int = 100_000,
    dry_run: bool = False,
) -> dict[str, int]:
    """Queue thumbnails for products seen without one: image addresses from the offers
    (offer.image_url), within `thumbnail_share`, not fetched in the last year.
    `valid_only`: only products with a canonical price and a plausible measurement,
    the ones the analysis uses. Pages come first (images queue below them)."""
    where = ["o.image_url IS NOT NULL", "o.image_url > :after"]
    params: dict[str, Any] = {"page": BACKFILL_PAGE}
    if source:
        where.append("o.source = :source")
        params["source"] = source
    if valid_only:
        where.append(
            "p.canonical_price_eur IS NOT NULL AND EXISTS (SELECT 1 FROM measurement m "
            "WHERE m.product_id = p.id AND cardinality(m.flags) = 0)"
        )
    query = text(
        f"""
        SELECT DISTINCT ON (o.image_url) o.image_url, o.source, o.url
        FROM offer o JOIN product p ON p.id = o.product_id
        WHERE {" AND ".join(where)}
        ORDER BY o.image_url, o.observed_on DESC
        LIMIT :page
    """
    )
    # Page through all addresses (by address), so `limit` counts missing thumbnails,
    # not addresses looked at: a second backfill reaches past what the first one queued.
    scanned, in_share_n, missing, after = 0, 0, [], ""
    while len(missing) < limit:
        rows = (await session.execute(query, {**params, "after": after})).all()
        if not rows:
            break
        after = rows[-1].image_url
        scanned += len(rows)
        candidates = [r for r in rows if in_share(r.url or r.image_url, cfg.thumbnail_share)]
        in_share_n += len(candidates)
        images = [r.image_url for r in candidates]
        fetched = await fetched_recently(session, images)
        waiting = await _queued(session, images)  # queued already: not missing twice
        missing += [
            r
            for r in candidates
            if (n := _normalized(r.image_url)) not in fetched and n not in waiting
        ]
    missing = missing[:limit]
    report = {"offers_with_image": scanned, "in_share": in_share_n, "missing": len(missing)}
    if dry_run:
        return report | {"queued": 0}
    by_source: dict[str, list[str]] = {}
    for r in missing:
        by_source.setdefault(r.source, []).append(r.image_url)
    queued = 0
    for src, images in by_source.items():
        for i in range(0, len(images), 5000):
            queued += await queue_images(session, images[i : i + 5000], src, 0, cfg.thumbnail_px)
    return report | {"queued": queued}


async def _stopped_sources(session: AsyncSession, names: set[str]) -> set[str]:
    """Sources deferred or disabled meanwhile: their pages bring no more images."""
    if not names:
        return set()
    rows = await session.execute(
        select(Source.name).where(
            Source.name.in_(names), Source.status.in_(("deferred", "disabled"))
        )
    )
    return set(rows.scalars())


def _same_host(a: str, b: str | None) -> bool:
    return b is not None and urls.host_of(a) == urls.host_of(b)


def _normalized(url: str) -> str | None:
    try:
        return urls.normalize(url)
    except urls.BadUrl:
        return None


async def _queued(session: AsyncSession, images: list[str]) -> set[str]:
    """Image URLs (normalised) with a queued or running image job."""
    keys = {f"{JOB_TYPE}:{urls.dedup_key(n)}": n for u in images if (n := _normalized(u))}
    if not keys:
        return set()
    rows = await session.execute(
        select(Job.dedup_key).where(
            Job.dedup_key.in_(list(keys)), Job.status.in_(("queued", "leased"))
        )
    )
    return {keys[k] for k in rows.scalars()}


async def fetched_recently(session: AsyncSession, images: list[str]) -> set[str]:
    """Image URLs with an answered image fetch in the raw layer within REFETCH."""
    wanted = list({n for u in images if (n := _normalized(u))})
    if not wanted:
        return set()
    rows = await session.execute(
        select(RawFetch.url).where(
            RawFetch.url.in_(wanted),
            RawFetch.mode == "image",
            RawFetch.status.is_not(None),
            RawFetch.fetched_at > func.now() - REFETCH,
        )
    )
    return set(rows.scalars())
