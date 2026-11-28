"""Thumbnails: after a product page, its main image is fetched as its own job.

The worker names the page's main image (`main_image`: the schema.org Product's
first image, else og:image). The image is fetched under its own host's robots.txt
and rate schedule, like any page, and kept as a small WebP (raw kind `thumbnail`,
raw fetch mode `image`). Once per image URL: an image shared by variants, or
seen again on a re-fetch, is not fetched again for a year.

Settings: `capture_thumbnails` (on/off) and `thumbnail_px` (long side in pixels).
"""

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from pos_coordinator.crawl import scheduler
from pos_coordinator.models import Job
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
    queued = 0
    for (source, priority), images in by_source.items():
        report = await scheduler.enqueue_urls(
            session,
            images,
            source,
            priority,
            job_type=JOB_TYPE,
            extra_payload={"px": px},
            skip_done_within=REFETCH,
        )
        queued += report.queued
        if report.invalid:
            log.info("thumbnails: %d image URLs not valid, skipped", len(report.invalid))
    return queued
