"""Coming back to shops on a schedule: new products and price history.

* Re-discovery: active sources discovered before (by hand or here) are discovered
  again every `rediscover_interval_days`, for new products only: sitemap pages never
  fetched are queued, known ones are not (a weekly round must not re-crawl a shop).
* Re-fetch sample: a fixed share of the products (`refetch_share`, by a hash of the
  page, the same ones every time) is fetched again once its page is older than
  `refetch_interval_days`. Past prices, ratings and availability cannot be fetched
  later, so this panel is the price history. Re-fetches queue below new pages.

Runs from the maintenance loop, at most once an hour, and queues about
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
MAX_REFETCH_PER_RUN = 20_000  # pages queued per round (about: checked per chunk)
MAX_REFETCH_SCAN = 100_000  # due pages looked at per round
REFETCH_CHUNK = 2000
REFETCH_PRIORITY = -1  # below new pages (0); their images go one lower still
_last_run = 0.0
_refetch_after = ""  # URL order: where the next round of the re-fetch sample goes on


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
    """Queue the due pages of the sample, at most MAX_REFETCH_PER_RUN that can actually
    be queued: pages whose job is queued, running or recently done (enqueue_urls skips
    them; a page disallowed by robots.txt never gets a newer fetch) do not use up the
    round. The round continues after the last page the previous one looked at, in URL
    order, wrapping around once, so such pages cannot hold the front of the queue."""
    global _refetch_after
    share = float(cfg.get("refetch_share") or 0)
    days = int(cfg.get("refetch_interval_days") or 0)
    if share <= 0 or days <= 0:
        return 0
    interval = timedelta(days=days)
    queued = scanned = 0
    after, wrapped = _refetch_after, False
    while queued < MAX_REFETCH_PER_RUN and scanned < MAX_REFETCH_SCAN:
        rows = await _due(session, share, interval, after, MAX_REFETCH_SCAN - scanned)
        if not rows:
            if wrapped or not after:
                after = ""
                break
            after, wrapped = "", True
            continue
        scanned += len(rows)
        for i in range(0, len(rows), REFETCH_CHUNK):
            chunk = rows[i : i + REFETCH_CHUNK]
            by_source: dict[str, list[str]] = {}
            for url, source in chunk:
                by_source.setdefault(source, []).append(url)
            for source, pages in by_source.items():
                report = await scheduler.enqueue_urls(
                    session, pages, source, REFETCH_PRIORITY, skip_done_within=interval
                )
                queued += report.queued
            after = chunk[-1][0]
            if queued >= MAX_REFETCH_PER_RUN:
                break
        if wrapped and after >= _refetch_after:
            break  # round the whole sample once
    _refetch_after = after
    if queued:
        log.info("re-fetch sample: %d pages queued", queued)
    return queued


async def _due(
    session: AsyncSession, share: float, interval: timedelta, after: str, limit: int
) -> list[tuple[str, str]]:
    """Sampled products of active scraper sources without a recent fetch, after `after`."""
    rows = await session.execute(
        text(
            """
            SELECT p.url, p.source
            FROM product p
            JOIN source s ON s.name = p.source AND s.status = 'active' AND s.type = 'scraper'
            WHERE p.url IS NOT NULL AND p.url > :after
              AND ('x' || substr(md5(p.url), 1, 8))::bit(32)::bigint < :threshold
              AND NOT EXISTS (
                  SELECT 1 FROM raw_fetch r
                  WHERE r.url = p.url AND r.mode = 'http' AND r.fetched_at > now() - :interval)
            ORDER BY p.url
            LIMIT :limit
            """
        ),
        {"threshold": int(share * 2**32), "interval": interval, "after": after, "limit": limit},
    )
    return [(u, src) for u, src in rows.all()]
