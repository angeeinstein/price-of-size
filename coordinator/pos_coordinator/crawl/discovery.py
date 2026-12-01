"""Discovery: turn sitemaps into page fetches, per source.

A source's config (table `source`, type `scraper`) steers discovery:

    {
      "sitemaps": ["https://shop.example/sitemap.xml"],   # explicit entry points
      "domains": ["shop.example"],                        # + sitemaps from robots.txt
      "seeds": ["https://shop.example/c/shelves"],         # pages fetched directly
      "product_url_pattern": "/p/[^/]+-\\d+/?$",           # which sitemap URLs to fetch
      "sitemap_url_pattern": "prod-de-AT_\\d+\\.xml$",       # which child sitemaps to follow
      "allow_domains": ["cdn.shop.example"],               # beyond the sitemap's own host
      "sample_share": 0.2,                                 # fetch a fixed 20% of the pages
      "sample_key_pattern": "-(s?\\d{8})/?$",               # sample by this group (article no.)
      "priority": 0
    }

Sitemap indexes enqueue their child sitemaps (only those matching
`sitemap_url_pattern`, if set: a shop's index may list every country and catalogue,
hundreds of files of up to 50 MB each); urlsets enqueue the URLs that match the
product pattern (all URLs if there is none). Per the sitemaps protocol, URLs
on other hosts than the sitemap's are ignored unless allowed explicitly; so are
`Sitemap:` lines in a robots.txt that point to another host.

Sitemaps are untrusted input: an index may list itself or form cycles, so
nesting is capped and sitemaps (and pages) fetched recently are not queued again.
One broken sitemap result never blocks the rest of a result batch.

A sample (`sample_share`) is chosen by a hash of the page URL, or of the first
group of `sample_key_pattern` when it matches: the same pages on every discovery
round, and with a key such as the article number, the same products in every
country of a shop (one rate limit per domain makes whole catalogues slow).
"""

import hashlib
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import zstandard
from sqlalchemy import exc as sa_exc
from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from pos_coordinator.crawl import scheduler, urls
from pos_coordinator.models import DomainState, Job, RawFetch, Source
from pos_coordinator.rawstore import RawStore, StoreUnavailable
from pos_shared.api import JobOutcome, JobResult

log = logging.getLogger(__name__)
SITEMAP_PRIORITY = 50  # after robots.txt, before pages
MAX_SITEMAP_DEPTH = 4  # index -> index -> ... -> urlset
SITEMAP_REFETCH = timedelta(hours=12)  # cycles and repeated indexes
PAGE_REFETCH = timedelta(hours=20)  # one discovery round re-queues a page once a day
LISTING = "fetch_listing"
MAX_LISTING_DEPTH = 8  # category > subcategory > ... > page 2 of a listing


class SourceConfigError(ValueError):
    pass


def validate_config(config: dict[str, Any]) -> dict[str, Any]:
    for key in (
        "product_url_pattern",
        "sitemap_url_pattern",
        "sample_key_pattern",
        "listing_url_pattern",
    ):
        pattern = config.get(key)
        if pattern is None:
            continue
        if not isinstance(pattern, str):
            raise SourceConfigError(f"{key} must be a string")
        try:
            re.compile(pattern)
        except re.error as e:
            raise SourceConfigError(f"{key}: {e}") from e
    for key in ("sitemaps", "domains", "seeds", "allow_domains", "listings"):
        value = config.get(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise SourceConfigError(f"{key} must be a list of strings")
    if not isinstance(config.get("state_attributes", False), bool):
        raise SourceConfigError("state_attributes must be true or false")
    if not isinstance(config.get("priority", 0), int):
        raise SourceConfigError("priority must be an integer")
    share = config.get("sample_share")
    if share is not None and (
        isinstance(share, bool) or not isinstance(share, int | float) or not 0 < share <= 1
    ):
        raise SourceConfigError("sample_share must be a number above 0 and at most 1")
    if config.get("sample_key_pattern") is not None and share is None:
        raise SourceConfigError("sample_key_pattern needs sample_share")
    return config


def in_sample(url: str, share: float | None, key_pattern: "re.Pattern[str] | None") -> bool:
    """Deterministic: a page (or its key) is in or out of the sample on every round."""
    if share is None or share >= 1:
        return True
    key = url
    if key_pattern is not None and (m := key_pattern.search(url)):
        # the first group, unless it took no part in the match (an alternative)
        key = m.group(1) if m.re.groups and m.group(1) is not None else m.group(0)
    h = int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big")
    return h < share * 2**64


def _base_url(cfg: dict[str, Any], domain: str) -> str:
    """Scheme and port for a bare domain: from the source's own URLs on that host if it
    has any (a seed or a sitemap), else https."""
    for u in [*cfg.get("seeds", []), *cfg.get("sitemaps", [])]:
        if isinstance(u, str) and urls.host_of(u) == domain:
            try:
                parts = urlsplit(urls.normalize(u))
            except urls.BadUrl:
                continue
            return f"{parts.scheme}://{parts.netloc}/"
    return f"https://{domain}/"


def _domain_sitemaps(
    ds: DomainState, domain: str, allowed: set[str], cfg: dict[str, Any]
) -> list[str]:
    """Sitemaps of a domain from its robots.txt (only on the shop's own or allowed
    hosts: robots.txt may name any host), or the conventional /sitemap.xml."""
    named = [u for u in (ds.sitemaps or []) if urls.host_of(u) in {domain, *allowed}]
    return named or [_base_url(cfg, domain) + "sitemap.xml"]


async def discover(
    session: AsyncSession, source: Source, *, new_only: bool = False
) -> dict[str, int]:
    """Queue the entry points of a source: its sitemaps (explicit and from robots.txt)
    and its seed pages. Domains whose robots.txt is not known yet get it fetched first;
    their sitemaps are queued when it arrives (`resume`).

    `new_only` (scheduled re-discovery): the sitemaps queue only pages never fetched,
    so a weekly round finds new products instead of re-crawling the shop; old pages
    come back through the re-fetch sample (crawl/revisit.py)."""
    source.discovered_at = datetime.now(UTC)
    cfg = source.config or {}
    allowed = {d.lower() for d in cfg.get("allow_domains", [])}
    sitemap_urls = list(cfg.get("sitemaps", []))
    waiting = 0
    for raw in cfg.get("domains", []):
        domain = raw.strip().lower().rstrip(".")
        if not domain:
            continue
        await scheduler.ensure_domains(session, {domain: _base_url(cfg, domain)})
        ds = await session.get(DomainState, domain, with_for_update=True, populate_existing=True)
        if ds is None:
            continue
        if ds.robots_status in (None, "unreachable"):
            ds.pending_discovery = add_pending(ds.pending_discovery, source.name, new_only)
            # also after an earlier robots job ran out of attempts (dedup: at most one)
            await scheduler.ensure_robots_job(
                session, domain, _base_url(cfg, domain) + "robots.txt"
            )
            waiting += 1
            continue
        sitemap_urls += _domain_sitemaps(ds, domain, allowed, cfg)
    s = await scheduler.enqueue_urls(
        session,
        sitemap_urls,
        source.name,
        SITEMAP_PRIORITY,
        job_type="fetch_sitemap",
        extra_payload={"new_only": True} if new_only else None,
        skip_done_within=SITEMAP_REFETCH,
    )
    # category and listing pages, for shops without a sitemap: their links are followed
    listings = await scheduler.enqueue_urls(
        session,
        list(cfg.get("listings", [])),
        source.name,
        SITEMAP_PRIORITY,
        job_type=LISTING,
        extra_payload={"depth": 0, **({"new_only": True} if new_only else {})},
        skip_done_within=SITEMAP_REFETCH,
    )
    seeds = list(cfg.get("seeds", []))
    if new_only:
        seeds = await _unfetched(session, seeds)
    p = await scheduler.enqueue_urls(session, seeds, source.name, int(cfg.get("priority", 0)))
    return {
        "sitemaps": s.queued,
        "listings": listings.queued,
        "seeds": p.queued,
        "waiting_for_robots": waiting,
    }


async def _unfetched(session: AsyncSession, pages: list[str]) -> list[str]:
    """The pages without a fetch in the raw layer (by normalised URL)."""
    by_key = {n: u for u in pages if (n := _normalized(u))}
    known: set[str] = set()
    keys = list(by_key)
    for i in range(0, len(keys), 5000):
        part = keys[i : i + 5000]
        known |= set(
            (
                await session.execute(
                    select(RawFetch.url).where(RawFetch.url.in_(part), RawFetch.mode == "http")
                )
            ).scalars()
        )
    return [u for n, u in by_key.items() if n not in known]


def pending(entries: list | None) -> dict[str, bool]:
    """`domain_state.pending_discovery`: source name -> new pages only. An entry is a
    name (a full discovery; rows from before scheduled re-discovery) or
    {"source": name, "new_only": true}."""
    out: dict[str, bool] = {}
    for e in entries or []:
        if isinstance(e, str):
            name, new_only = e, False
        elif isinstance(e, dict):
            name, new_only = e.get("source"), bool(e.get("new_only"))
        else:
            continue
        if isinstance(name, str) and name:
            out[name] = out.get(name, True) and new_only  # a full one wins
    return out


def add_pending(entries: list | None, name: str, new_only: bool) -> list:
    waiting = pending(entries)
    waiting[name] = waiting.get(name, True) and new_only
    return [{"source": n, "new_only": True} if no else n for n, no in sorted(waiting.items())]


async def resume(session: AsyncSession, domain: str, entries: list) -> None:
    """robots.txt of `domain` arrived: queue its sitemaps for the sources waiting on it
    (`entries` as in `domain_state.pending_discovery`)."""
    ds = await session.get(DomainState, domain)
    if ds is None:
        return
    for name, new_only in pending(entries).items():
        source = (
            await session.execute(select(Source).where(Source.name == name))
        ).scalar_one_or_none()
        if source is None or source.status != "active":
            continue
        cfg = source.config or {}
        allowed = {d.lower() for d in cfg.get("allow_domains", [])}
        await scheduler.enqueue_urls(
            session,
            _domain_sitemaps(ds, domain, allowed, cfg),
            name,
            SITEMAP_PRIORITY,
            job_type="fetch_sitemap",
            extra_payload={"new_only": True} if new_only else None,
            skip_done_within=SITEMAP_REFETCH,
        )


async def process_results(
    session: AsyncSession,
    applied: dict[Any, Job],
    results: list[JobResult],
    store: RawStore,
) -> None:
    """Follow up on stored fetch_sitemap results."""
    sources: dict[str, Source | None] = {}
    for r in results:
        job = applied.get(r.job_id)
        followed = ("fetch_sitemap", LISTING)
        if job is None or job.type not in followed or r.outcome != JobOutcome.done:
            continue
        sha = (r.output or {}).get("evidence_sha256")
        if not sha or not store.exists("snippets", sha):
            continue
        evidence = json.loads(zstandard.ZstdDecompressor().decompress(store.get("snippets", sha)))
        name = job.payload.get("source")
        if name not in sources:
            sources[name] = (
                (
                    await session.execute(select(Source).where(Source.name == name))
                ).scalar_one_or_none()
                if name
                else None
            )
        try:
            async with session.begin_nested():
                await _follow(session, job, evidence, sources[name])
        except (sa_exc.DBAPIError, StoreUnavailable):
            raise  # deadlocks are retried by the caller; the store comes back
        except Exception:  # noqa: BLE001 - a malformed sitemap must not block the batch
            log.exception("sitemap %s: following its URLs failed", job.payload.get("url"))


async def _follow(session: AsyncSession, job: Job, evidence: dict, source: Source | None) -> None:
    if source is not None and source.status in ("deferred", "disabled"):
        return  # a sitemap answered after its shop was deferred: nothing more is queued
    cfg = (source.config if source else None) or {}
    name = source.name if source else job.payload.get("source")
    host = urls.host_of(job.payload["url"]) or ""
    allowed_hosts = {host, *(d.lower() for d in cfg.get("allow_domains", []))}

    def same_site(u: Any) -> bool:
        return isinstance(u, str) and urls.host_of(u) in allowed_hosts

    depth = int(job.payload.get("depth") or 0) + 1
    me = _normalized(job.payload["url"])
    if job.type == LISTING:
        await _follow_listing(session, job, evidence, cfg, name, same_site, depth, me)
        return
    wanted = re.compile(cfg["sitemap_url_pattern"]) if cfg.get("sitemap_url_pattern") else None
    children = [
        u
        for u in evidence.get("sitemaps", [])
        if same_site(u) and _normalized(u) != me and (wanted is None or wanted.search(u))
    ]
    new_only = bool(job.payload.get("new_only"))
    if children and depth <= MAX_SITEMAP_DEPTH:
        await scheduler.enqueue_urls(
            session,
            children,
            name,
            SITEMAP_PRIORITY,
            job_type="fetch_sitemap",
            extra_payload={"depth": depth, **({"new_only": True} if new_only else {})},
            skip_done_within=SITEMAP_REFETCH,
        )
    elif children:
        log.warning("sitemap %s: nested too deep, children ignored", job.payload["url"])
    pattern = re.compile(cfg["product_url_pattern"]) if cfg.get("product_url_pattern") else None
    share = cfg.get("sample_share")
    key_pattern = re.compile(cfg["sample_key_pattern"]) if cfg.get("sample_key_pattern") else None
    pages = [
        e["loc"]
        for e in evidence.get("urls", [])
        if isinstance(e, dict)
        and same_site(e.get("loc"))
        and (pattern is None or pattern.search(e["loc"]))
        and in_sample(e["loc"], share, key_pattern)
    ]
    if pages and new_only:
        pages = await _unfetched(session, pages)
    if pages:
        report = await scheduler.enqueue_urls(
            session, pages, name, int(cfg.get("priority", 0)), skip_done_within=PAGE_REFETCH
        )
        log.info(
            "sitemap %s: %d pages queued (%d known)",
            job.payload["url"],
            report.queued,
            report.duplicates,
        )


async def _follow_listing(
    session: AsyncSession, job: Job, evidence: dict, cfg: dict, name, same_site, depth, me
) -> None:
    """A category or listing page: its links to products are queued as pages, its links
    to more listings (subcategories, the next page: `listing_url_pattern`) as listings,
    nested at most MAX_LISTING_DEPTH deep and each at most once per SITEMAP_REFETCH."""
    links = [u for u in evidence.get("links", []) if same_site(u) and _normalized(u) != me]
    product = re.compile(cfg["product_url_pattern"]) if cfg.get("product_url_pattern") else None
    more = re.compile(cfg["listing_url_pattern"]) if cfg.get("listing_url_pattern") else None
    share = cfg.get("sample_share")
    key_pattern = re.compile(cfg["sample_key_pattern"]) if cfg.get("sample_key_pattern") else None
    new_only = bool(job.payload.get("new_only"))
    # without a product pattern a listing cannot tell products from other links
    pages = [
        u
        for u in links
        if product is not None and product.search(u) and in_sample(u, share, key_pattern)
    ]
    listings = [u for u in links if more is not None and more.search(u) and u not in pages]
    if listings and depth <= MAX_LISTING_DEPTH:
        await scheduler.enqueue_urls(
            session,
            listings,
            name,
            SITEMAP_PRIORITY,
            job_type=LISTING,
            extra_payload={"depth": depth, **({"new_only": True} if new_only else {})},
            skip_done_within=SITEMAP_REFETCH,
        )
    if pages and new_only:
        pages = await _unfetched(session, pages)
    if pages:
        report = await scheduler.enqueue_urls(
            session, pages, name, int(cfg.get("priority", 0)), skip_done_within=PAGE_REFETCH
        )
        log.info(
            "listing %s: %d pages queued (%d known)",
            job.payload["url"],
            report.queued,
            report.duplicates,
        )


def _normalized(url: Any) -> str | None:
    try:
        return urls.normalize(url) if isinstance(url, str) else None
    except urls.BadUrl:
        return None


async def retry_pending_robots(session: AsyncSession) -> int:
    """Domains whose discovery waits for robots.txt, and whose robots.txt job is gone
    (ran out of attempts during an outage): queue another when it is due. Without this
    such a domain, with no other jobs queued, would never be leased again."""
    due = (
        (
            await session.execute(
                select(DomainState).where(
                    DomainState.pending_discovery.is_not(None),
                    or_(
                        DomainState.robots_next_check_at.is_(None),
                        DomainState.robots_next_check_at <= func.now(),
                    ),
                    ~exists().where(
                        Job.domain == DomainState.domain,
                        Job.type == "fetch_robots",
                        Job.status.in_(("queued", "leased")),
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    for ds in due:
        source = (
            await session.execute(
                select(Source).where(Source.name.in_(list(pending(ds.pending_discovery)))).limit(1)
            )
        ).scalar_one_or_none()
        base = _base_url((source.config or {}) if source else {}, ds.domain)
        await scheduler.ensure_robots_job(session, ds.domain, base + "robots.txt")
    return len(due)
