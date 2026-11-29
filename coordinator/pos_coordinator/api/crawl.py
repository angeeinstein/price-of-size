"""Admin API for crawling: enqueue URLs, inspect and steer domains."""

from typing import Any

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from pos_coordinator import runtime_settings
from pos_coordinator.api.deps import CurrentAdmin, CurrentViewer, SensitiveAdmin, Session
from pos_coordinator.crawl import apisources, deferral, discovery, scheduler, thumbnails
from pos_coordinator.models import (
    AuditLog,
    DomainEgressState,
    DomainEvent,
    DomainState,
    Job,
    Source,
)

router = APIRouter(prefix="/api/admin")


class EnqueueUrls(BaseModel):
    urls: list[str] = Field(min_length=1, max_length=50_000)
    source: str | None = Field(None, max_length=100)
    priority: int = Field(0, ge=-100, le=100)


@router.post("/crawl/urls", status_code=status.HTTP_201_CREATED)
async def enqueue_urls(body: EnqueueUrls, admin: CurrentAdmin, session: Session):
    report = await scheduler.enqueue_urls(session, body.urls, body.source, body.priority)
    session.add(
        AuditLog(
            actor=admin.name,
            action="crawl.enqueue",
            target=body.source,
            details={
                "queued": report.queued,
                "duplicates": report.duplicates,
                "invalid": len(report.invalid or []),
            },
        )
    )
    await session.commit()
    return {
        "queued": report.queued,
        "duplicates": report.duplicates,
        "invalid": (report.invalid or [])[:100],
    }


def _domain_view(d: DomainState, groups: list[DomainEgressState], queued: int) -> dict[str, Any]:
    return {
        "domain": d.domain,
        "block_status": d.block_status,
        "block_reason": d.block_reason,
        "blocked_at": d.blocked_at,
        "fetch_mode": d.fetch_mode,
        "robots_status": d.robots_status,
        "robots_http_status": d.robots_http_status,
        "robots_crawl_delay_s": d.robots_crawl_delay_s,
        "robots_fetched_at": d.robots_fetched_at,
        "pages_fetched": d.pages_fetched,
        "last_fetch_at": d.last_fetch_at,
        "overrides": d.overrides,
        "queued_jobs": queued,
        "egress_groups": [
            {
                "egress_group": g.egress_group,
                "rate_rps": g.rate_rps,
                "cooldown_until": g.cooldown_until,
                "next_slot_at": g.next_slot_at,
                "throttle_count": g.throttle_count,
                "latency_ewma_ms": g.latency_ewma_ms,
            }
            for g in groups
        ],
    }


@router.get("/domains")
async def list_domains(
    admin: CurrentViewer, session: Session, limit: int = 100, blocked: bool | None = None
):
    q = select(DomainState).order_by(DomainState.last_fetch_at.desc().nullslast()).limit(limit)
    if blocked is not None:
        q = q.where((DomainState.block_status == "blocked") == blocked)
    domains = (await session.execute(q)).scalars().all()
    names = [d.domain for d in domains]
    groups: dict[str, list] = {}
    for g in (
        await session.execute(select(DomainEgressState).where(DomainEgressState.domain.in_(names)))
    ).scalars():
        groups.setdefault(g.domain, []).append(g)
    queued = dict(
        (
            await session.execute(
                select(Job.domain, func.count())
                .where(Job.domain.in_(names), Job.status == "queued")
                .group_by(Job.domain)
            )
        ).all()
    )
    return [_domain_view(d, groups.get(d.domain, []), queued.get(d.domain, 0)) for d in domains]


class DomainUpdate(BaseModel):
    unblock: bool = False
    rate_rps: float | None = Field(None, gt=0, le=50, description="per-domain rate cap")
    clear_rate_override: bool = False
    fetch_mode: str | None = Field(None, pattern="^(http|browser)$")
    # Per-domain block policy (see the block_* runtime settings); null clears one.
    block: dict[str, int | None] | None = None


@router.patch("/domains/{domain}")
async def update_domain(domain: str, body: DomainUpdate, admin: SensitiveAdmin, session: Session):
    d = await session.get(DomainState, domain, with_for_update=True)
    if d is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown domain")
    changes = body.model_dump(exclude_defaults=True)
    if body.unblock and d.block_status == "blocked":
        d.block_status, d.block_reason, d.blocked_at = "ok", None, None
        d.unblocked_at = func.now()
        session.add(DomainEvent(domain=domain, kind="unblocked", reason=f"admin:{admin.name}"))
        for g in (
            await session.execute(
                select(DomainEgressState).where(DomainEgressState.domain == domain)
            )
        ).scalars():
            g.cooldown_until, g.consecutive_403, g.consecutive_blocks = None, 0, 0
    overrides = dict(d.overrides or {})
    if body.rate_rps is not None:
        overrides["rate_rps"] = body.rate_rps
    if body.clear_rate_override:
        overrides.pop("rate_rps", None)
    for key, value in (body.block or {}).items():
        if key not in runtime_settings.BLOCK_KEYS:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, f"unknown block setting {key}"
            )
        if value is None:
            overrides.pop(key, None)
        elif key == "block_retry_after_h" and value == 0:
            overrides[key] = None  # this domain: never retried automatically
        elif not runtime_settings.VALIDATORS[key](value):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"invalid {key}: {value}")
        else:
            overrides[key] = value
    d.overrides = overrides
    if body.fetch_mode:
        d.fetch_mode = body.fetch_mode
    d.updated_at = func.now()
    session.add(AuditLog(actor=admin.name, action="domain.update", target=domain, details=changes))
    await session.commit()
    return {
        "domain": domain,
        "block_status": d.block_status,
        "overrides": d.overrides,
        "fetch_mode": d.fetch_mode,
    }


@router.get("/domains/{domain}/events")
async def domain_events(domain: str, admin: CurrentViewer, session: Session, limit: int = 200):
    rows = (
        await session.execute(
            select(DomainEvent)
            .where(DomainEvent.domain == domain)
            .order_by(DomainEvent.at.desc())
            .limit(limit)
        )
    ).scalars()
    return [
        {
            "at": e.at,
            "kind": e.kind,
            "reason": e.reason,
            "egress_group": e.egress_group,
            "old_rate_rps": e.old_rate_rps,
            "new_rate_rps": e.new_rate_rps,
            "details": e.details,
        }
        for e in rows
    ]


# --- sources -----------------------------------------------------------------------


STOPPED = ("deferred", "disabled")  # sources whose crawl work ends at once


class SourceIn(BaseModel):
    type: str = Field("scraper", pattern="^(dataset|api|scraper|reference)$")
    status: str = Field("active", pattern="^(active|paused|disabled|deferred)$")
    config: dict[str, Any] = Field(default_factory=dict)


class SourceImportItem(BaseModel):
    """One source in an import. Type and status left out keep the existing source's
    (a hand-written list must not re-activate a deferred shop); new sources default
    to an active scraper."""

    model_config = ConfigDict(extra="forbid")  # a typo ("configs") is an error, not a no-op
    name: str = Field(min_length=1, max_length=100)
    type: str | None = Field(None, pattern="^(dataset|api|scraper|reference)$")
    status: str | None = Field(None, pattern="^(active|paused|disabled|deferred)$")
    config: dict[str, Any] = Field(default_factory=dict)


class SourcesImport(BaseModel):
    """The panel's export format ({"version": 1, "sources": [...]}), or the same list
    sent by hand. All sources are checked first; nothing is written if one is wrong."""

    model_config = ConfigDict(extra="forbid")
    version: int = 1
    sources: list[SourceImportItem] = Field(min_length=1, max_length=500)
    dry_run: bool = False  # check and report what would change, write nothing
    discover: bool = False  # afterwards, start discovery on every imported active source


def _source_view(s: Source) -> dict[str, Any]:
    return {
        "name": s.name,
        "type": s.type,
        "status": s.status,
        "config": s.config,
        "created_at": s.created_at,
        "discovered_at": s.discovered_at,
    }


def _crawl_config(config: dict[str, Any]) -> dict[str, Any]:
    """What decides what a source fetches (its deferral record and priority do not)."""
    return {k: v for k, v in (config or {}).items() if k not in ("deferred", "priority")}


def _check_source(name: str, body: SourceIn) -> None:
    """Raises SourceConfigError or DeferralError for a source that cannot be saved."""
    if not name or len(name) > 100:
        raise discovery.SourceConfigError("bad source name")
    if body.type == "api":
        apisources.validate_config(body.config)
    else:
        discovery.validate_config(body.config)
    if body.status == "deferred":
        deferral.validate(body.config)


async def _save_source(
    session: AsyncSession, name: str, body: SourceIn, admin: Any, action: str
) -> tuple[Source, str]:
    """Create or replace a source (checked already). Returns it and what happened:
    created, updated or unchanged."""
    src = (await session.execute(select(Source).where(Source.name == name))).scalar_one_or_none()
    if src is None:
        src = Source(name=name, type=body.type, status=body.status, config=body.config)
        session.add(src)
        change = "created"
    elif (src.type, src.status, src.config) == (body.type, body.status, body.config):
        change = "unchanged"
    else:
        src.type, src.status, src.config = body.type, body.status, body.config
        change = "updated"
    details = body.model_dump(include={"type", "status", "config"})
    if body.status in STOPPED:
        # a deferred (or disabled) shop gets no further requests: its queued fetches end
        cancelled = await session.execute(
            update(Job)
            .where(
                Job.status == "queued",
                Job.type.in_(scheduler.FETCH_TYPES),
                Job.payload["source"].astext == name,
            )
            .values(
                status="cancelled",
                last_error=f"source {body.status}",
                finished_at=func.now(),
                updated_at=func.now(),
            )
        )
        details["cancelled_jobs"] = cancelled.rowcount
    # saving a stopped source again still ends jobs that came back to the queue
    if change != "unchanged" or details.get("cancelled_jobs"):
        session.add(AuditLog(actor=admin.name, action=action, target=name, details=details))
    return src, change


@router.put("/sources/{name}")
async def put_source(name: str, body: SourceIn, admin: CurrentAdmin, session: Session):
    try:
        _check_source(name, body)
    except (discovery.SourceConfigError, deferral.DeferralError) as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from e
    src, _ = await _save_source(session, name, body, admin, "source.put")
    await session.commit()
    return _source_view(src)


@router.post("/sources/import")
async def import_sources(body: SourcesImport, admin: CurrentAdmin, session: Session):
    """Create or replace many sources at once (all or nothing), optionally followed by
    discovery of the active ones. Sources not in the file are left as they are."""
    existing = {src.name: src for src in (await session.execute(select(Source))).scalars().all()}
    errors: dict[str, str] = {}
    seen: set[str] = set()
    resolved: list[tuple[str, SourceIn]] = []
    for item in body.sources:
        if item.name in seen:
            errors[item.name] = "listed twice"
        seen.add(item.name)
        old = existing.get(item.name)
        full = SourceIn(
            type=item.type or (old.type if old else "scraper"),
            status=item.status or (old.status if old else "active"),
            config=item.config,
        )
        resolved.append((item.name, full))
        try:
            _check_source(item.name, full)
        except (discovery.SourceConfigError, deferral.DeferralError) as e:
            errors.setdefault(item.name, str(e))
    if errors:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "; ".join(f"{n}: {e}" for n, e in errors.items()),
        )
    # the same shop under another name: pages are fetched once anyway, sitemaps would not be
    crawl_configs = {
        name: _crawl_config(src.config) for name, src in existing.items() if name not in seen
    }
    for name, full in resolved:
        crawl_configs.setdefault(name, _crawl_config(full.config))
    results: list[dict[str, Any]] = []
    saved: list[Source] = []
    for name, full in resolved:
        src, change = await _save_source(session, name, full, admin, "source.import")
        row: dict[str, Any] = {"name": name, "change": change, "status": full.status}
        twins = sorted(
            other
            for other, cfg in crawl_configs.items()
            if other != name and cfg and cfg == _crawl_config(full.config)
        )
        if twins:
            row["warning"] = f"same crawl config as {', '.join(twins)}"
        results.append(row)
        saved.append(src)
    if body.dry_run:
        await session.rollback()
        return {"dry_run": True, "sources": results}
    await session.commit()
    if body.discover:
        for src, row in zip(saved, results, strict=True):
            if src.status != "active":
                continue
            try:
                if src.type == "api":
                    row["discovered"] = await apisources.discover(session, src)
                else:
                    row["discovered"] = await discovery.discover(session, src)
            except discovery.SourceConfigError as e:
                row["discover_error"] = str(e)
                continue
            session.add(
                AuditLog(
                    actor=admin.name,
                    action="source.discover",
                    target=src.name,
                    details=row["discovered"],
                )
            )
            await session.commit()
    return {"dry_run": False, "sources": results}


class ThumbnailBackfill(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str | None = Field(None, max_length=100)
    valid_only: bool = True  # only products with a price and a plausible measurement
    limit: int = Field(100_000, ge=1, le=2_000_000)
    dry_run: bool = False


@router.post("/thumbnails/backfill")
async def backfill_thumbnails(body: ThumbnailBackfill, admin: CurrentAdmin, session: Session):
    """Queue missing thumbnails from the image addresses kept with the offers: for
    products crawled while thumbnails were off or outside the share, or only for the
    ones that turned out usable. They queue below pages, so the crawl goes first."""
    cfg = scheduler.CrawlConfig.from_settings(
        await runtime_settings.get_all(session), html_quota_ok=True
    )
    report = await thumbnails.backfill(
        session,
        cfg,
        source=body.source,
        valid_only=body.valid_only,
        limit=body.limit,
        dry_run=body.dry_run,
    )
    if not body.dry_run:
        session.add(
            AuditLog(
                actor=admin.name,
                action="thumbnails.backfill",
                target=body.source or "*",
                details={**body.model_dump(), **report},
            )
        )
        await session.commit()
    return report


@router.get("/sources")
async def list_sources(admin: CurrentViewer, session: Session):
    rows = (await session.execute(select(Source).order_by(Source.name))).scalars()
    return [_source_view(s) for s in rows]


@router.post("/sources/{name}/discover")
async def discover_source(name: str, admin: CurrentAdmin, session: Session):
    src = (await session.execute(select(Source).where(Source.name == name))).scalar_one_or_none()
    if src is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown source")
    if src.status != "active":
        raise HTTPException(status.HTTP_409_CONFLICT, f"source is {src.status}")
    try:
        if src.type == "api":
            queued = await apisources.discover(session, src)
        else:
            queued = await discovery.discover(session, src)
    except discovery.SourceConfigError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from e
    session.add(AuditLog(actor=admin.name, action="source.discover", target=name, details=queued))
    await session.commit()
    return queued
