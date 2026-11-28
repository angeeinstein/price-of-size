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

Settings: `capture_thumbnails` (on/off) and `thumbnail_px` (long side in pixels).
"""

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pos_coordinator.crawl import scheduler, urls
from pos_coordinator.models import Job, RawFetch, Source
from pos_shared.api import JobOutcome, JobResult

log = logging.getLogger(__name__)
JOB_TYPE = "fetch_image"
REFETCH = timedelta(days=365)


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
    px = cfg.thumbnail_px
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
        ):
            continue
        by_source.setdefault((job.payload.get("source"), job.priority), []).append(
            out["main_image"]
        )
    stopped = await _stopped_sources(session, {s for s, _ in by_source if s})
    by_source = {k: v for k, v in by_source.items() if k[0] not in stopped}
    fetched = await fetched_recently(session, [u for imgs in by_source.values() for u in imgs])
    queued = 0
    for (source, priority), images in by_source.items():
        images = [u for u in images if _normalized(u) not in fetched]
        plain = [u for u in images if _normalized(u) == u]
        # one call per image whose literal address differs from its key (fetch_url)
        batches = [(plain, {"px": px})] if plain else []
        batches += [
            ([u], {"px": px, "fetch_url": u})
            for u in images
            if _normalized(u) not in (None, u) and _same_host(u, _normalized(u))
        ]
        for batch, extra in batches:
            report = await scheduler.enqueue_urls(
                session,
                batch,
                source,
                priority,
                job_type=JOB_TYPE,
                extra_payload=extra,
                skip_done_within=REFETCH,
            )
            queued += report.queued
            if report.invalid:
                log.info("thumbnails: %d image URLs not valid, skipped", len(report.invalid))
    return queued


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
