"""Coming back to shops on a schedule: new products and price history.

* Re-discovery: active sources discovered before (by hand or here) are discovered
  again every `rediscover_interval_days`, for new products only: sitemap pages never
  fetched are queued, known ones are not (a weekly round must not re-crawl a shop).
* Re-fetch sample: a fixed share of the products (`refetch_share`, by a hash of the
  page, the same ones every time) is fetched again once its page is older than
  `refetch_interval_days`. Past prices, ratings and availability cannot be fetched
  later, so this panel is the price history. Re-fetches queue below new pages.

Runs from the maintenance loop, at most once an hour, and queues at most
MAX_REFETCH_PER_RUN pages per round so a large backlog spreads over hours.
"""

import logging
import time
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from pos_coordinator import runtime_settings
from pos_coordinator.crawl import discovery, scheduler
from pos_coordinator.models import Source

log = logging.getLogger(__name__)
INTERVAL_S = 3600.0
MAX_REFETCH_PER_RUN = 20_000
REFETCH_PRIORITY = -1  # below new pages (0); their images go one lower still
_last_run = 0.0


async def maybe_run(session: AsyncSession, force: bool = False) -> dict[str, Any]:
    """At most every INTERVAL_S (the maintenance loop asks every round)."""
    global _last_run
    if not force and time.monotonic() - _last_run < INTERVAL_S:
        return {}
    _last_run = time.monotonic()
    cfg = await runtime_settings.get_all(session)
    return {
        "rediscovered": await rediscover(session, cfg),
        "refetch_queued": await refetch(session, cfg),
    }


async def rediscover(session: AsyncSession, cfg: dict[str, Any]) -> int:
    days = int(cfg.get("rediscover_interval_days") or 0)
    if days <= 0:
        return 0
    due = (
        (
            await session.execute(
                select(Source).where(
                    Source.status == "active",
                    Source.type == "scraper",
                    Source.discovered_at.is_not(None),  # never discovered: not started yet
                    Source.discovered_at < func.now() - timedelta(days=days),
                )
            )
        )
        .scalars()
        .all()
    )
    for source in due:
        try:
            result = await discovery.discover(session, source, new_only=True)
        except discovery.SourceConfigError as e:
            log.warning("re-discovery of %s failed: %s", source.name, e)
            continue
        log.info("re-discovery of %s (new pages only): %s", source.name, result)
    return len(due)


async def refetch(session: AsyncSession, cfg: dict[str, Any]) -> int:
    share = float(cfg.get("refetch_share") or 0)
    days = int(cfg.get("refetch_interval_days") or 0)
    if share <= 0 or days <= 0:
        return 0
    interval = timedelta(days=days)
    rows = (
        await session.execute(
            text(
                """
            SELECT p.url, p.source
            FROM product p
            JOIN source s ON s.name = p.source AND s.status = 'active' AND s.type = 'scraper'
            WHERE p.url IS NOT NULL
              AND ('x' || substr(md5(p.url), 1, 8))::bit(32)::bigint < :threshold
              AND NOT EXISTS (
                  SELECT 1 FROM raw_fetch r
                  WHERE r.url = p.url AND r.mode = 'http' AND r.fetched_at > now() - :interval)
            LIMIT :cap
        """
            ),
            {"threshold": int(share * 2**32), "interval": interval, "cap": MAX_REFETCH_PER_RUN},
        )
    ).all()
    by_source: dict[str, list[str]] = {}
    for url, source in rows:
        by_source.setdefault(source, []).append(url)
    queued = 0
    for source, pages in by_source.items():
        report = await scheduler.enqueue_urls(
            session, pages, source, REFETCH_PRIORITY, skip_done_within=interval
        )
        queued += report.queued
    if queued:
        log.info("re-fetch sample: %d pages queued", queued)
    return queued
