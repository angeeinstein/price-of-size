"""Fetch job handlers: `fetch_http` (a page) and `fetch_robots` (robots.txt).

Payload of fetch_http (set by the coordinator's crawl scheduler):
    url, source, delay_s (wait before fetching: the domain's rate slot),
    interval_s (the domain's spacing), keep_html (archive the full page), user_agent
Output metrics drive the coordinator's per-domain rate control.
"""

import asyncio
import contextlib
import hashlib
import json
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urljoin, urlsplit

import zstandard
from lxml import etree
from lxml import html as lxml_html

from pos_shared import api, htmlblocks
from pos_shared.ids import uuid7
from pos_shared.version import __version__
from pos_worker.fetch import blocks, breaker, http, sitemaps, snippets, thumbnails
from pos_worker.handlers import JobContext, done, handler

DEFAULT_UA = "Mozilla/5.0 (compatible; PriceOfSizeBot/0.1)"
ROBOTS_MAX_BYTES = 500 * 1024  # RFC 9309: crawlers parse at least 500 KiB
MAX_DELAY_S = 600
_zstd = zstandard.ZstdCompressor(level=12)


_CLIENTS: dict[str, Any] = {}


class _Limiter:
    """Concurrent requests of this worker, resizable when its slots change. Pages go
    first: a background request (an image) gets a free slot only while no page waits
    for one, so thumbnails use what pages leave."""

    def __init__(self, limit: int):
        self.limit = limit
        self.active = 0
        self.pages_waiting = 0
        self._cond: asyncio.Condition | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def _condition(self) -> asyncio.Condition:
        loop = asyncio.get_running_loop()
        if self._cond is None or self._loop is not loop:  # conditions are loop-bound
            self._cond, self._loop, self.active, self.pages_waiting = (
                asyncio.Condition(),
                loop,
                0,
                0,
            )
        return self._cond

    async def acquire(self, background: bool = False) -> None:
        cond = self._condition()
        async with cond:
            if background:
                await cond.wait_for(lambda: self.active < self.limit and self.pages_waiting == 0)
            else:
                self.pages_waiting += 1
                try:
                    await cond.wait_for(lambda: self.active < self.limit)
                finally:
                    self.pages_waiting -= 1
                    cond.notify_all()  # a background waiter may go now (or after a cancel)
            self.active += 1

    async def release(self) -> None:
        cond = self._condition()
        async with cond:
            self.active -= 1
            cond.notify_all()

    @contextlib.asynccontextmanager
    async def slot(self, background: bool = False):
        await self.acquire(background)
        try:
            yield
        finally:
            await self.release()

    async def __aenter__(self):
        await self.acquire()

    async def __aexit__(self, *exc):
        await self.release()

    def resize(self, limit: int) -> None:
        self.limit = max(1, limit)
        cond = self._cond
        if cond is None:
            return

        async def wake():  # waiters re-check against the new limit
            async with cond:
                cond.notify_all()

        with contextlib.suppress(RuntimeError):  # no running loop: nobody is waiting
            self._wake = asyncio.get_running_loop().create_task(wake())


_LIMIT = _Limiter(8)


def set_concurrency(http_slots: int) -> None:
    _LIMIT.resize(http_slots)


def client_for(user_agent: str):
    """One pooled HTTP client per user agent and event loop (clients are loop-bound)."""
    key = (id(asyncio.get_running_loop()), user_agent)
    c = _CLIENTS.get(key)
    if c is None or c.is_closed:
        c = _CLIENTS[key] = http.make_client(user_agent)
    return c


async def _store(ctx: JobContext, kind: str, data: bytes, compress: bool = True) -> str:
    blob = _zstd.compress(data) if compress else data  # images are compressed already
    sha = hashlib.sha256(blob).hexdigest()
    await ctx.upload_raw(kind, sha, blob)
    return sha


class _SeenBlocks:
    """Site-wide blocks this worker has met, per domain: a block goes to the block
    store from its second page on (the first page keeps it inline), so blocks unique
    to one page never become separate objects. Bounded (least recently used)."""

    def __init__(self, size: int = 20_000):
        self.size = size
        self._seen: OrderedDict[tuple[str, str], str | None] = OrderedDict()

    def stored_key(self, domain: str, digest: str) -> tuple[bool, str | None]:
        """(seen before?, its block-store key if already stored)."""
        k = (domain, digest)
        if k in self._seen:
            self._seen.move_to_end(k)
            return True, self._seen[k]
        self._seen[k] = None
        if len(self._seen) > self.size:
            self._seen.popitem(last=False)
        return False, None

    def remember(self, domain: str, digest: str, key: str) -> None:
        self._seen[(domain, digest)] = key


_BLOCKS = _SeenBlocks()


async def _store_html(ctx: JobContext, domain: str, body: bytes) -> str:
    """The page as a skeleton with its site-wide blocks stored apart (once per block),
    or plain when it has none worth it. The skeleton is joined back and compared
    before it is stored: a page is never kept in a form that cannot give it back."""
    parts, kept = [], {}
    for part in htmlblocks.split(body):
        if isinstance(part, bytes):
            if parts and isinstance(parts[-1], bytes):
                parts[-1] += part
            else:
                parts.append(part)
            continue
        block = part[0]
        digest = hashlib.sha256(block).hexdigest()
        seen, key = _BLOCKS.stored_key(domain, digest)
        if not seen:  # first time on this domain: inline
            if parts and isinstance(parts[-1], bytes):
                parts[-1] += block
            else:
                parts.append(block)
            continue
        if key is None:
            key = await _store(ctx, "html_block", block)
            _BLOCKS.remember(domain, digest, key)
        kept[key] = block
        parts.append(key)
    if not kept:
        return await _store(ctx, "html", body)
    skel = htmlblocks.skeleton(body, parts)
    try:
        htmlblocks.join(skel, kept.__getitem__)  # compares the hash of the result
    except (htmlblocks.BrokenSkeleton, KeyError):
        return await _store(ctx, "html", body)
    return await _store(ctx, "html", skel)


def _request(job: api.LeasedJob, res: http.Response) -> dict[str, Any]:
    """How the page was asked for: headers actually sent (language, cookies, user
    agent), the egress the coordinator leased it to, and this worker's version."""
    egress = job.payload.get("egress")
    return {
        "headers": res.request,
        "egress": egress if isinstance(egress, dict) else None,
        "worker_version": __version__,
    }


def _decode(body: bytes, content_type: str | None) -> str:
    charset = None
    if content_type and "charset=" in content_type.lower():
        charset = content_type.lower().split("charset=")[-1].split(";")[0].strip()
    for enc in (charset, "utf-8", "cp1252"):
        if not enc:
            continue
        try:
            return body.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("utf-8", errors="replace")


class _DomainGate:
    """Per domain on this worker: request starts spaced by the coordinator's interval,
    and at most MAX_IN_FLIGHT_PER_DOMAIN requests open at once.

    Slots come from the coordinator, but a job may get its turn only after the
    concurrency limiter let it through: without the spacing, every overdue job for
    one domain would go out at once when the limiter frees up. Requests may overlap
    (a 1 MB page takes about a second), so a domain allowed 5 requests per second
    gets them; a server that slows down is slowed further by the coordinator
    (rising latency halves the rate) and by the in-flight cap.
    """

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._open: dict[str, asyncio.Semaphore] = {}
        self._last: dict[str, float] = {}
        self._users: dict[str, int] = {}  # jobs inside _gated_fetch for the domain
        self._loop: asyncio.AbstractEventLoop | None = None

    def _same_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:  # locks are loop-bound (tests run several loops)
            self._locks, self._open, self._last, self._users = {}, {}, {}, {}
            self._loop = loop

    def _forget_idle(self) -> None:
        """Bounded memory: drop domains no job is using and none started recently
        (their spacing has run out anyway)."""
        if len(self._locks) <= MAX_GATE_DOMAINS:
            return
        cutoff = asyncio.get_running_loop().time() - IDLE_FORGET_S
        for d in [d for d in self._locks if not self._users.get(d)]:
            if self._last.get(d, 0.0) < cutoff:
                for table in (self._locks, self._open, self._last, self._users):
                    table.pop(d, None)

    @contextlib.asynccontextmanager
    async def use(self, domain: str):
        """The domain's gate state, kept while this job needs it."""
        self._same_loop()
        self._forget_idle()
        self._users[domain] = self._users.get(domain, 0) + 1
        self._locks.setdefault(domain, asyncio.Lock())
        self._open.setdefault(domain, asyncio.Semaphore(MAX_IN_FLIGHT_PER_DOMAIN))
        try:
            yield
        finally:
            self._users[domain] -= 1

    def lock(self, domain: str) -> asyncio.Lock:
        """Held while waiting for the next start time, not during the request."""
        return self._locks[domain]

    def in_flight(self, domain: str) -> asyncio.Semaphore:
        return self._open[domain]

    async def wait(self, domain: str, interval_s: float) -> None:
        loop = asyncio.get_running_loop()
        last = self._last.get(domain)
        if last is not None:
            gap = last + interval_s - loop.time()
            if gap > 0:
                await asyncio.sleep(min(gap, MAX_DELAY_S))
        self._last[domain] = loop.time()


_GATE = _DomainGate()
# The coordinator's interval is the rate (`max_rate_rps` and the adaptive control);
# this floor only guards against a missing or broken one (20 requests per second).
MIN_INTERVAL_S = 0.05
BACKGROUND_TYPES = ("fetch_image",)  # get an HTTP slot only while no page waits
MAX_IN_FLIGHT_PER_DOMAIN = 8
MAX_GATE_DOMAINS = 5000  # above this many, idle domains are forgotten
IDLE_FORGET_S = 60.0


async def _gated_fetch(job: api.LeasedJob, url: str, max_bytes: int, **fetch_kw):
    """Wait for the rate slot, then fetch politely. None if the domain is paused."""
    domain = urlsplit(url).hostname or ""
    delay = float(job.payload.get("delay_s", 0) or 0)
    if delay > 0:
        await asyncio.sleep(min(delay, MAX_DELAY_S))
    interval = max(float(job.payload.get("interval_s") or 0), MIN_INTERVAL_S)
    breaker.release_if_unblocked(domain, job.payload)
    background = getattr(job, "type", None) in BACKGROUND_TYPES
    async with _GATE.use(domain), _GATE.in_flight(domain):
        if breaker.paused(domain):
            return None
        async with contextlib.AsyncExitStack() as slot:
            # Jobs of one domain queue on its lock *outside* the limiter: only the one
            # whose turn is next holds an HTTP slot while it waits for its start time,
            # so a busy domain's waiting jobs never take the slots of other domains.
            async with _GATE.lock(domain):
                await slot.enter_async_context(_LIMIT.slot(background=background))
                if breaker.paused(domain):  # tripped while we waited for a slot
                    return None
                await _GATE.wait(domain, interval)
                if breaker.paused(domain):  # an overlapping request tripped it meanwhile
                    return None
            client = client_for(str(job.payload.get("user_agent") or DEFAULT_UA))
            fetched_at = datetime.now(UTC)
            res = await http.fetch(client, url, max_bytes=max_bytes, **fetch_kw)
    return fetched_at, res


def _skipped(job: api.LeasedJob, domain: str) -> api.JobResult:
    """Not fetched: the domain refused us moments ago (see breaker)."""
    return api.JobResult(
        job_id=job.id,
        attempt=job.attempt,
        outcome=api.JobOutcome.failed,
        error=f"skipped:domain_paused:{domain}",
        retryable=True,
    )


@handler("fetch_http")
async def fetch_http(job: api.LeasedJob, ctx: JobContext) -> api.JobResult:
    url = str(job.payload["url"])
    domain = urlsplit(url).hostname or ""
    got = await _gated_fetch(job, url, http.MAX_BODY_BYTES)
    if got is None:
        return _skipped(job, domain)
    fetched_at, res = got

    text = (
        _decode(res.body, res.content_type)
        if res.body and http.is_textual(res.content_type)
        else ""
    )
    snip = snippets.capture(text, url) if text else {"snippets_version": snippets.SNIPPETS_VERSION}
    verdict = blocks.classify(res.status, text[:50_000], res.error)
    if verdict.kind == "blocked" and res.status == 200 and snip.get("has_structured_data"):
        verdict = blocks.Verdict("ok")  # a product page that merely mentions robots
    breaker.trip(domain, verdict.kind, res.retry_after_s, breaker.block_pause(job.payload))

    evidence = {
        "url": url,
        "final_url": res.final_url,
        "status": res.status,
        "headers": res.headers,
        "fetched_at": fetched_at.isoformat(),
        "elapsed_ms": res.elapsed_ms,
        "error": res.error,
        "truncated": res.truncated,
        "verdict": {"kind": verdict.kind, "reason": verdict.reason},
        "snippets": snip,
        "request": _request(job, res),
    }
    snippets_sha = await _store(ctx, "snippets", json.dumps(evidence, sort_keys=True).encode())
    # The full page: when asked (retention policy), when the snippets found nothing
    # to work with, and for refusals (evidence for the block log).
    keep = (
        bool(job.payload.get("keep_html"))
        or not snip.get("has_structured_data")
        or verdict.kind == "blocked"
    )
    html_sha = None
    if keep and res.body:
        if job.payload.get("html_blocks"):
            html_sha = await _store_html(ctx, urlsplit(url).hostname or "", res.body)
        else:
            html_sha = await _store(ctx, "html", res.body)

    fetch = api.FetchRecord(
        id=uuid7(),
        url=url,
        final_url=res.final_url,
        status=res.status,
        fetched_at=fetched_at,
        mode="http",
        content_type=(res.content_type or "")[:200] or None,
        response_bytes=len(res.body),
        blob_sha256=snippets_sha,
        html_sha256=html_sha,
        content_sha256=hashlib.sha256(res.body).hexdigest() if res.body else None,
        source=job.payload.get("source"),
        error=res.error,
    )
    output = {
        "status": res.status,
        "elapsed_ms": res.elapsed_ms,
        "bytes": len(res.body),
        "error": res.error,
        "retry_after_s": res.retry_after_s,
        "verdict": verdict.kind,
        "reason": verdict.reason,
        "has_structured_data": bool(snip.get("has_structured_data")),
        "final_url": res.final_url,
        "redirect_to": res.redirected_to,
        "main_image": snip.get("main_image"),
    }
    # Every outcome is a result, never a retry from the worker's side: whether and when
    # to try again is the coordinator's decision (rate control, blocks, robots).
    return done(job, output, fetches=[fetch])


IMAGE_MAX_BYTES = 15_000_000


def _literal_url(value: object, domain: str) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return value if urlsplit(value).hostname == domain else None
    except ValueError:
        return None


@handler("fetch_image")
async def fetch_image(job: api.LeasedJob, ctx: JobContext) -> api.JobResult:
    """A product's main image, kept as a small WebP thumbnail (raw kind `thumbnail`).
    The raw fetch row (mode `image`) carries the image URL; the product page's
    snippets name the same URL as `main_image`, which links the two."""
    url = str(job.payload["url"])
    domain = urlsplit(url).hostname or ""
    # the address exactly as the page gave it (signed CDN URLs), on the job's own host
    target = _literal_url(job.payload.get("fetch_url"), domain) or url
    got = await _gated_fetch(job, target, IMAGE_MAX_BYTES)
    if got is None:
        return _skipped(job, domain)
    fetched_at, res = got
    text = (
        _decode(res.body[:200_000], res.content_type)
        if res.body and http.is_textual(res.content_type)
        else ""
    )
    verdict = blocks.classify(res.status, text[:50_000], res.error)
    breaker.trip(domain, verdict.kind, res.retry_after_s, breaker.block_pause(job.payload))
    thumb, info, error = None, {}, res.error
    if verdict.kind == "ok" and res.status == 200 and res.body and not res.truncated:
        try:
            thumb, info = await asyncio.to_thread(
                thumbnails.make, res.body, int(job.payload.get("px") or 256)
            )
        except thumbnails.NotAnImage as e:
            error = f"not_an_image:{e}"[:2000]
    sha = await _store(ctx, "thumbnail", thumb, compress=False) if thumb else None
    fetch = api.FetchRecord(
        id=uuid7(),
        url=url,
        # an image that redirects: where it points, so the page's main_image stays
        # linked to the thumbnail stored under the target (the job is pruned later)
        final_url=(res.redirected_to or res.final_url or "")[:8192] or None,
        status=res.status,
        fetched_at=fetched_at,
        mode="image",
        content_type=(res.content_type or "")[:200] or None,
        response_bytes=len(res.body),
        blob_sha256=sha,
        content_sha256=hashlib.sha256(res.body).hexdigest() if res.body else None,
        source=job.payload.get("source"),
        error=error,
    )
    output = {
        "status": res.status,
        "elapsed_ms": res.elapsed_ms,
        "bytes": len(res.body),
        "error": error,
        "retry_after_s": res.retry_after_s,
        "verdict": verdict.kind,
        "reason": verdict.reason,
        "final_url": res.final_url,
        "redirect_to": res.redirected_to,
        **info,
    }
    return done(job, output, fetches=[fetch])


@handler("fetch_robots")
async def fetch_robots(job: api.LeasedJob, ctx: JobContext) -> api.JobResult:
    url = str(job.payload["url"])  # https://host/robots.txt
    domain = urlsplit(url).hostname or ""
    got = await _gated_fetch(job, url, ROBOTS_MAX_BYTES, follow_redirects=True)
    if got is None:
        return _skipped(job, domain)
    fetched_at, res = got
    if res.error == "too_large":
        # RFC 9309: parse at least the first 500 KiB, ignore the rest.
        res.error = None
    body = res.body.decode("utf-8", errors="replace") if res.body else ""
    sha = (
        await _store(
            ctx,
            "snippets",
            json.dumps(
                {
                    "url": url,
                    "status": res.status,
                    "headers": res.headers,
                    "body": body,
                    "fetched_at": fetched_at.isoformat(),
                    "error": res.error,
                    "request": _request(job, res),
                },
                sort_keys=True,
            ).encode(),
        )
        if (res.body or res.status)
        else None
    )
    fetch = api.FetchRecord(
        id=uuid7(),
        url=url,
        final_url=res.final_url,
        status=res.status,
        fetched_at=fetched_at,
        mode="http",
        content_type=(res.content_type or "")[:200] or None,
        response_bytes=len(res.body),
        blob_sha256=sha,
        source="robots",
        error=res.error,
    )
    verdict = blocks.classify(res.status, body[:20_000], res.error)
    breaker.trip(domain, verdict.kind, res.retry_after_s, breaker.block_pause(job.payload))
    return done(
        job,
        {
            "status": res.status,
            "body": body if res.status == 200 else None,
            "error": res.error,
            "elapsed_ms": res.elapsed_ms,
            "retry_after_s": res.retry_after_s,
            "verdict": verdict.kind,
            "reason": verdict.reason,
        },
        fetches=[fetch],
    )


MAX_LISTING_LINKS = 5000


def listing_links(text: str, base: str) -> tuple[list[str], bool]:
    """The links of a category or listing page: absolute, without fragments, http(s)
    only, in page order, at most MAX_LISTING_LINKS (and whether there were more). The
    coordinator decides which are products and which more listings."""
    try:
        doc = lxml_html.fromstring(text)
    except (etree.ParserError, ValueError):
        return [], False
    declared = next(iter(doc.xpath("//base/@href")), "").strip()
    if declared:  # <base href="/"> is relative too: resolved against the page itself
        with contextlib.suppress(ValueError):
            base = urljoin(base, declared)
    out: dict[str, None] = {}
    for href in doc.xpath("//a/@href | //link[@rel='next']/@href"):
        href = href.strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        try:
            absolute = urljoin(base, href).split("#", 1)[0]
        except ValueError:
            continue
        if absolute.startswith(("http://", "https://")) and len(absolute) <= 2000:
            out.setdefault(absolute, None)
            if len(out) >= MAX_LISTING_LINKS:
                return list(out), True
    return list(out), False


@handler("fetch_listing")
async def fetch_listing(job: api.LeasedJob, ctx: JobContext) -> api.JobResult:
    """A category or listing page of a shop without a sitemap: its links are the
    evidence (like a sitemap's URLs); the coordinator follows them."""
    url = str(job.payload["url"])
    domain = urlsplit(url).hostname or ""
    got = await _gated_fetch(job, url, http.MAX_BODY_BYTES)
    if got is None:
        return _skipped(job, domain)
    fetched_at, res = got
    text = (
        _decode(res.body, res.content_type)
        if res.body and http.is_textual(res.content_type)
        else ""
    )
    verdict = blocks.classify(res.status, text[:50_000], res.error)
    breaker.trip(domain, verdict.kind, res.retry_after_s, breaker.block_pause(job.payload))
    links, truncated = [], False
    if res.status == 200 and text and verdict.kind == "ok":
        links, truncated = listing_links(text, res.final_url or url)
    evidence = {
        "url": url,
        "final_url": res.final_url,
        "status": res.status,
        "headers": res.headers,
        "fetched_at": fetched_at.isoformat(),
        "error": res.error,
        "kind": "listing",
        "links": links,
        "truncated": truncated,
        "request": _request(job, res),
    }
    sha = await _store(ctx, "snippets", json.dumps(evidence, sort_keys=True).encode())
    fetch = api.FetchRecord(
        id=uuid7(),
        url=url,
        final_url=res.final_url,
        status=res.status,
        fetched_at=fetched_at,
        mode="http",
        content_type=(res.content_type or "")[:200] or None,
        response_bytes=len(res.body),
        blob_sha256=sha,
        source=job.payload.get("source"),
        error=res.error,
    )
    return done(
        job,
        {
            "status": res.status,
            "elapsed_ms": res.elapsed_ms,
            "error": res.error,
            "retry_after_s": res.retry_after_s,
            "verdict": verdict.kind,
            "reason": verdict.reason,
            "redirect_to": res.redirected_to,
            "link_count": len(links),
            "evidence_sha256": sha,
        },
        fetches=[fetch],
    )


@handler("fetch_sitemap")
async def fetch_sitemap(job: api.LeasedJob, ctx: JobContext) -> api.JobResult:
    """Fetch and parse a sitemap. The discovered URLs are evidence too: they go to the
    raw store, and only counts travel in the result."""
    url = str(job.payload["url"])
    domain = urlsplit(url).hostname or ""
    got = await _gated_fetch(job, url, sitemaps.MAX_BYTES)
    if got is None:
        return _skipped(job, domain)
    fetched_at, res = got
    verdict = blocks.classify(res.status, res.body[:20_000].decode("utf-8", "replace"), res.error)
    breaker.trip(domain, verdict.kind, res.retry_after_s, breaker.block_pause(job.payload))
    parsed, parse_error = None, None
    if res.status == 200 and res.body and verdict.kind == "ok":
        try:
            parsed = sitemaps.parse(res.body)
        except sitemaps.SitemapError as e:
            parse_error = str(e)[:500]
    evidence = {
        "url": url,
        "final_url": res.final_url,
        "status": res.status,
        "headers": res.headers,
        "fetched_at": fetched_at.isoformat(),
        "error": res.error,
        "parse_error": parse_error,
        "kind": parsed.kind if parsed else None,
        "urls": parsed.urls if parsed else [],
        "sitemaps": parsed.sitemaps if parsed else [],
        "truncated": parsed.truncated if parsed else False,
        "request": _request(job, res),
    }
    sha = await _store(ctx, "snippets", json.dumps(evidence, sort_keys=True).encode())
    fetch = api.FetchRecord(
        id=uuid7(),
        url=url,
        final_url=res.final_url,
        status=res.status,
        fetched_at=fetched_at,
        mode="http",
        content_type=(res.content_type or "")[:200] or None,
        response_bytes=len(res.body),
        blob_sha256=sha,
        source=job.payload.get("source"),
        error=res.error or parse_error,
    )
    return done(
        job,
        {
            "status": res.status,
            "elapsed_ms": res.elapsed_ms,
            "error": res.error,
            "retry_after_s": res.retry_after_s,
            "verdict": verdict.kind,
            "reason": verdict.reason,
            "redirect_to": res.redirected_to,
            "sitemap_kind": parsed.kind if parsed else None,
            "url_count": len(parsed.urls) if parsed else 0,
            "sitemap_count": len(parsed.sitemaps) if parsed else 0,
            "parse_error": parse_error,
            "evidence_sha256": sha,
        },
        fetches=[fetch],
    )


# What an API job may ask for: the response formats the adapters read. Anything else
# in the payload is ignored (node input is untrusted both ways).
API_ACCEPT = {"application/sparql-results+json", "application/json"}
API_MAX_BYTES = 30 * 1024 * 1024


@handler("fetch_api")
async def fetch_api(job: api.LeasedJob, ctx: JobContext) -> api.JobResult:
    """Fetch an API response (a SPARQL query, a JSON endpoint) as raw evidence. The
    whole response is the evidence: the derive stage reads it by adapter. Only a row
    count travels in the result, for the coordinator's pagination."""
    url = str(job.payload["url"])
    domain = urlsplit(url).hostname or ""
    accept = job.payload.get("accept")
    headers = {"Accept": accept if accept in API_ACCEPT else "application/json"}
    got = await _gated_fetch(job, url, API_MAX_BYTES, headers=headers)
    if got is None:
        return _skipped(job, domain)
    fetched_at, res = got
    text = _decode(res.body, res.content_type) if res.body else ""
    verdict = blocks.classify(res.status, text[:20_000], res.error)
    body, parse_error, rows = None, None, None
    if res.status == 200 and text and not res.truncated:
        try:
            body = json.loads(text)
        except ValueError as e:
            parse_error = f"json: {e}"[:500]
    if isinstance(body, dict):
        bindings = (body.get("results") or {}).get("bindings")
        rows = len(bindings) if isinstance(bindings, list) else None
    if body is not None and verdict.kind == "blocked":
        verdict = blocks.Verdict("ok")  # data that mentions a captcha is not a challenge
    breaker.trip(domain, verdict.kind, res.retry_after_s, breaker.block_pause(job.payload))
    params = job.payload.get("params")
    evidence = {
        "url": url,
        "final_url": res.final_url,
        "status": res.status,
        "headers": res.headers,
        "fetched_at": fetched_at.isoformat(),
        "elapsed_ms": res.elapsed_ms,
        "error": res.error,
        "truncated": res.truncated,
        "verdict": {"kind": verdict.kind, "reason": verdict.reason},
        "request": _request(job, res),
        "api": {
            "adapter": str(job.payload.get("adapter") or "")[:50] or None,
            "params": params if isinstance(params, dict) else None,
            "parse_error": parse_error,
            "body": body,
            # a response that is not JSON (an error page) is kept as text, shortened
            "text": text[:20_000] if body is None else None,
        },
    }
    sha = await _store(ctx, "snippets", json.dumps(evidence, sort_keys=True).encode())
    fetch = api.FetchRecord(
        id=uuid7(),
        url=url,
        final_url=res.final_url,
        status=res.status,
        fetched_at=fetched_at,
        mode="api",
        content_type=(res.content_type or "")[:200] or None,
        response_bytes=len(res.body),
        blob_sha256=sha,
        content_sha256=hashlib.sha256(res.body).hexdigest() if res.body else None,
        source=job.payload.get("source"),
        error=res.error or parse_error,
    )
    return done(
        job,
        {
            "status": res.status,
            "elapsed_ms": res.elapsed_ms,
            "bytes": len(res.body),
            "error": res.error or parse_error,
            "retry_after_s": res.retry_after_s,
            "verdict": verdict.kind,
            "reason": verdict.reason,
            "rows": rows,
            "evidence_sha256": sha,
        },
        fetches=[fetch],
    )
