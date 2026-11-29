"""Regressions from the independent review of the crawl code (each was reproduced)."""

import asyncio
import re
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update

from pos_coordinator import queue, runtime_settings
from pos_coordinator.crawl import discovery, feedback, ratecontrol, robots, scheduler, urls
from pos_coordinator.models import DomainEgressState, DomainEvent, DomainState, Job, Node
from pos_shared.api import JobOutcome, JobResult
from pos_worker.fetch import blocks
from pos_worker.fetch import handlers as fetch_handlers

# --- pure functions ----------------------------------------------------------------


@pytest.mark.parametrize("bad", ["https://shop:99999/p", "http://[oops/p", "https://" + "a" * 9000])
def test_malformed_urls_raise_only_badurl(bad):
    with pytest.raises(urls.BadUrl):
        urls.normalize(bad)
    assert urls.host_of(bad) is None or isinstance(urls.host_of(bad), str)


def test_floor_never_beats_crawl_delay():
    top = ratecontrol.ceiling(2.0, 300.0, None)  # Crawl-delay: 300
    assert ratecontrol.clamp(0.0001, top) == pytest.approx(1 / 300)
    s = ratecontrol.RateState(rate_rps=1 / 300)
    d = ratecontrol.observe(s, "throttled", "http_429", 100, None, top)
    assert d.rate_rps <= 1 / 300 + 1e-12  # halving clamps at the floor, the ceiling wins


def test_one_challenge_page_is_a_suspicion_two_are_a_block():
    s = ratecontrol.RateState(rate_rps=1.0)
    first = ratecontrol.observe(s, "blocked", "captcha:recaptcha", 100, None, 2.0)
    assert (
        first.event == "block_suspected"
        and first.cooldown_s == ratecontrol.BlockPolicy().suspect_pause_s
    )
    ratecontrol.observe(s, "ok", None, 100, None, 2.0)  # a clean answer in between
    assert ratecontrol.observe(s, "blocked", "x", 100, None, 2.0).event == "block_suspected"
    assert ratecontrol.observe(s, "blocked", "x", 100, None, 2.0).event == "blocked"


def test_widgets_on_ordinary_pages_are_not_blocks():
    page = '<html><div class="g-recaptcha">' + "<p>Regal 80 x 40 cm, 49 €</p>" * 2000
    assert blocks.classify(200, page[:50_000]).kind == "ok"  # a newsletter widget
    tag = '<html><script src="https://js.datadome.co/tags.js"></script>' + "x" * 30_000
    assert blocks.classify(200, tag).kind == "ok"
    challenge = '<html><title>Verify</title><div class="g-recaptcha"></div></html>'
    assert blocks.classify(200, challenge).kind == "blocked"
    assert blocks.classify(403, page[:50_000]).kind == "blocked"  # a refusal status
    assert blocks.classify(None, "", "blocked_address").kind == "gone"


def test_robots_product_token_matching_and_request_rate_units():
    own = "User-agent: PriceOfSizeBot/1.0\nDisallow: /\n"
    assert not robots.allowed("rules", own, "https://a.example/p")
    other = "User-agent: bot\nDisallow: /\n\nUser-agent: Size\nDisallow: /\n"
    assert robots.allowed("rules", other, "https://a.example/p")  # not our groups
    rate = "User-agent: *\nRequest-rate: 1/10m\n"
    assert robots.crawl_delay("rules", rate) == 600.0


def test_same_site_redirects():
    assert feedback.same_site("https://shop.example/p", "https://www.shop.example/p")
    assert not feedback.same_site("https://shop.example/p", "https://tracker.example/r")
    assert not feedback.same_site("https://shop.example/p", "http://[oops/")


async def test_worker_spaces_requests_after_the_limiter():
    """Overdue jobs for one domain must not burst out when the limiter frees up."""
    from pos_worker.fetch import breaker

    breaker.reset()  # a pause left by another test would skip the fetches
    sent = []

    async def fake_fetch(client, url, max_bytes):
        sent.append(asyncio.get_running_loop().time())
        return fetch_handlers.http.Response(url=url, status=200)

    class Job:
        def __init__(self, i):
            self.payload = {"url": f"https://spacing.example/{i}", "delay_s": 0, "interval_s": 0.3}

    orig = fetch_handlers.http.fetch
    fetch_handlers.http.fetch = lambda c, u, max_bytes=0: fake_fetch(c, u, max_bytes)
    try:
        await asyncio.gather(
            *(fetch_handlers._gated_fetch(Job(i), Job(i).payload["url"], 10) for i in range(3))
        )
    finally:
        fetch_handlers.http.fetch = orig
    gaps = [b - a for a, b in zip(sent, sent[1:], strict=False)]
    assert len(sent) == 3, sent
    assert all(g >= 0.3 * 0.95 for g in gaps), gaps  # the coordinator's interval


async def test_requests_to_one_domain_overlap_up_to_the_cap(monkeypatch):
    """A domain allowed 5 requests per second gets them although each takes a second:
    starts are spaced by the interval, not by the previous request's end. The number
    open at once is capped."""
    from pos_worker.fetch import breaker

    breaker.reset()
    monkeypatch.setattr(fetch_handlers, "MAX_IN_FLIGHT_PER_DOMAIN", 3)
    monkeypatch.setattr(fetch_handlers, "_GATE", fetch_handlers._DomainGate())
    fetch_handlers.set_concurrency(16)
    open_now, most, starts = 0, 0, []

    async def slow_fetch(client, url, max_bytes=0):
        nonlocal open_now, most
        starts.append(asyncio.get_running_loop().time())
        open_now += 1
        most = max(most, open_now)
        await asyncio.sleep(0.5)
        open_now -= 1
        return fetch_handlers.http.Response(url=url, status=200)

    class Job:
        def __init__(self, i):
            self.payload = {"url": f"https://overlap.example/{i}", "delay_s": 0, "interval_s": 0.05}

    monkeypatch.setattr(fetch_handlers.http, "fetch", slow_fetch)
    t0 = asyncio.get_running_loop().time()
    await asyncio.gather(
        *(fetch_handlers._gated_fetch(Job(i), Job(i).payload["url"], 10) for i in range(6))
    )
    took = asyncio.get_running_loop().time() - t0
    gaps = [b - a for a, b in zip(starts, starts[1:], strict=False)]
    assert most == 3  # overlapping, but never more than the cap
    assert all(g >= 0.05 * 0.7 for g in gaps), gaps  # (the first start includes making the client)
    assert took < 2.0, took  # two waves of 0.5 s, not six requests one after another (3 s)


async def test_a_busy_domain_does_not_hold_the_slots_of_others(monkeypatch):
    """Two HTTP slots, four jobs for A spaced 0.3 s apart: B goes out at once, not
    after A's waiters (only the job whose turn is next holds a slot while waiting)."""
    from pos_worker.fetch import breaker

    breaker.reset()
    monkeypatch.setattr(fetch_handlers, "_GATE", fetch_handlers._DomainGate())
    fetch_handlers.set_concurrency(2)
    loop = asyncio.get_running_loop()
    started: dict[str, float] = {}

    async def quick_fetch(client, url, max_bytes=0):
        started[url] = loop.time()
        await asyncio.sleep(0.03)
        return fetch_handlers.http.Response(url=url, status=200)

    class Job:
        def __init__(self, url, interval):
            self.payload = {"url": url, "delay_s": 0, "interval_s": interval}

    monkeypatch.setattr(fetch_handlers.http, "fetch", quick_fetch)
    t0 = loop.time()
    jobs = [Job(f"https://a.example/{i}", 0.3) for i in range(4)]
    jobs.append(Job("https://b.example/1", 0.3))
    try:
        await asyncio.gather(*(fetch_handlers._gated_fetch(j, j.payload["url"], 10) for j in jobs))
    finally:
        fetch_handlers.set_concurrency(8)
    assert started["https://b.example/1"] - t0 < 0.25, started  # (0.63 s before the fix)


async def test_a_request_waiting_for_its_turn_respects_a_new_pause(monkeypatch):
    """An overlapping request trips the breaker (429) while the next one waits for its
    start time: the waiting one is not sent."""
    from pos_worker.fetch import breaker

    breaker.reset()
    monkeypatch.setattr(fetch_handlers, "_GATE", fetch_handlers._DomainGate())
    sent = []

    async def tripping_fetch(client, url, max_bytes=0):
        sent.append(url)
        await asyncio.sleep(0.1)
        breaker.trip("pause.example", "throttled", 30)
        return fetch_handlers.http.Response(url=url, status=429)

    class Job:
        def __init__(self, i):
            self.payload = {"url": f"https://pause.example/{i}", "delay_s": 0, "interval_s": 0.3}

    monkeypatch.setattr(fetch_handlers.http, "fetch", tripping_fetch)
    try:
        results = await asyncio.gather(
            *(fetch_handlers._gated_fetch(Job(i), Job(i).payload["url"], 10) for i in range(2))
        )
    finally:
        breaker.reset()
    assert sent == ["https://pause.example/0"] and results[1] is None


async def test_gate_state_of_a_busy_domain_is_never_forgotten(monkeypatch):
    """Past the domain limit, idle domains are dropped, but not one with requests open
    (its spacing and in-flight cap would start over)."""
    from pos_worker.fetch import breaker

    breaker.reset()
    gate = fetch_handlers._DomainGate()
    monkeypatch.setattr(fetch_handlers, "_GATE", gate)
    monkeypatch.setattr(fetch_handlers, "MAX_GATE_DOMAINS", 2)
    monkeypatch.setattr(fetch_handlers, "IDLE_FORGET_S", 0.0)
    release = asyncio.Event()

    async def held_fetch(client, url, max_bytes=0):
        if "busy" in url:
            await release.wait()
        return fetch_handlers.http.Response(url=url, status=200)

    class Job:
        def __init__(self, url):
            self.payload = {"url": url, "delay_s": 0, "interval_s": 0.05}

    monkeypatch.setattr(fetch_handlers.http, "fetch", held_fetch)
    busy = asyncio.create_task(
        fetch_handlers._gated_fetch(Job("https://busy.example/1"), "https://busy.example/1", 10)
    )
    await asyncio.sleep(0.05)
    sem = gate.in_flight("busy.example")
    for i in range(4):  # idle domains push the table over its limit
        u = f"https://idle{i}.example/"
        await fetch_handlers._gated_fetch(Job(u), u, 10)
    assert gate.in_flight("busy.example") is sem and "idle0.example" not in gate._locks
    release.set()
    await busy


# --- with the database -------------------------------------------------------------


async def _node(s, group="1.1.1.1") -> Node:
    n = Node(name=group, public_key=uuid.uuid4().bytes * 2, egress_group=group)
    s.add(n)
    await s.flush()
    return n


async def _cfg(s, **overrides) -> scheduler.CrawlConfig:
    cfg = await runtime_settings.get_all(s)
    cfg.update({"base_rate_rps": 1.0, **overrides})
    return scheduler.CrawlConfig.from_settings(cfg, html_quota_ok=True)


async def _ready(s, domain, robots_txt=None, pages_fetched=scheduler.SLOW_START_PAGES):
    await s.execute(
        update(DomainState)
        .where(DomainState.domain == domain)
        .values(
            robots_status="rules" if robots_txt else "none",
            robots_txt=robots_txt,
            robots_crawl_delay_s=robots.crawl_delay("rules", robots_txt) if robots_txt else None,
            robots_next_check_at=func.now() + timedelta(days=1),
            pages_fetched=pages_fetched,
        )
    )
    await s.execute(
        update(Job).where(Job.type == "fetch_robots", Job.domain == domain).values(status="done")
    )


async def test_crawl_delay_holds_across_egress_groups(sessionmaker):
    async with sessionmaker() as s:
        await scheduler.enqueue_urls(s, [f"https://slow.example/p/{i}" for i in range(6)], "t")
        await _ready(s, "slow.example", "User-agent: *\nCrawl-delay: 30\n")
        cfg = await _cfg(s, max_rate_rps=10, base_rate_rps=10)
        nodes = [await _node(s, f"10.0.0.{i}") for i in range(3)]
        got = []
        for n in nodes:
            got += await scheduler.lease_fetch(s, n, ["fetch_http"], 10, cfg)
        delays = sorted(h.delay_s for h in got)
        assert 2 <= len(got) <= 3  # 60 s of lookahead, slots >= 30 s apart, site-wide
        assert all(b - a >= 29.9 for a, b in zip(delays, delays[1:], strict=False))
        assert all(h.extra["interval_s"] >= 30 for h in got)


async def test_waiting_domains_do_not_starve_ready_ones(sessionmaker):
    async with sessionmaker() as s:
        n = await _node(s)
        cfg = await _cfg(s)
        # many new domains whose robots.txt is in flight (leased): nothing to hand out
        for i in range(60):
            await scheduler.enqueue_urls(s, [f"https://new{i:02d}.example/"], "t")
        await s.execute(update(Job).where(Job.type == "fetch_robots").values(status="leased"))
        await scheduler.enqueue_urls(s, [f"https://zzz.example/p/{i}" for i in range(5)], "t")
        await _ready(s, "zzz.example")
        got = []
        for _ in range(5):  # a few lease rounds, as workers poll
            got += await scheduler.lease_fetch(s, n, ["fetch_http", "fetch_robots"], 1, cfg)
            if got:
                break
        assert got and got[0].job.domain == "zzz.example"


async def test_sitemap_cycles_end(sessionmaker, tmp_path):
    async with sessionmaker() as s:
        index = "https://shop.example/sitemap.xml"
        await scheduler.enqueue_urls(s, [index], "t", job_type="fetch_sitemap")
        job = (await s.execute(select(Job).where(Job.type == "fetch_sitemap"))).scalar_one()
        job.status, job.finished_at = "done", func.now()
        await s.flush()
        evidence = {"sitemaps": [index, "https://shop.example/b.xml", "http://[bad/"], "urls": []}
        await discovery._follow(s, job, evidence, None)
        queued = (
            await s.execute(
                select(Job.payload["url"].astext, Job.payload["depth"].astext).where(
                    Job.type == "fetch_sitemap", Job.status == "queued"
                )
            )
        ).all()
        assert queued == [("https://shop.example/b.xml", "1")]  # not itself, not the bad one
        deep = Job(
            type="fetch_sitemap",
            payload={"url": "https://shop.example/c.xml", "depth": discovery.MAX_SITEMAP_DEPTH},
            domain="shop.example",
        )
        await discovery._follow(s, deep, {"sitemaps": ["https://shop.example/d.xml"]}, None)
        urls_now = set(
            (await s.execute(select(Job.payload["url"].astext).where(Job.status == "queued")))
            .scalars()
            .all()
        )
        assert "https://shop.example/d.xml" not in urls_now


async def test_skipped_jobs_do_not_use_up_attempts(sessionmaker):
    async with sessionmaker() as s:
        n = await _node(s)
        await scheduler.enqueue_urls(s, ["https://a.example/p"], "t")
        await _ready(s, "a.example")
        job = (await s.execute(select(Job).where(Job.type == "fetch_http"))).scalar_one()
        budget = job.max_attempts
        for _ in range(job.max_attempts + 2):
            job.status, job.node_id, job.attempts = "leased", n.id, job.attempts + 1
            await s.flush()
            r = JobResult(
                job_id=job.id,
                attempt=job.attempts,
                outcome=JobOutcome.failed,
                error="skipped:domain_paused:a.example",
            )
            await queue.complete(s, n.id, [r], {})
            await s.flush()
        assert job.status == "queued" and job.max_attempts - job.attempts == budget


async def test_feedback_survives_an_egress_change_and_bad_output(sessionmaker):
    async with sessionmaker() as s:
        n = await _node(s, "2.2.2.2")
        cfg = await _cfg(s)
        await scheduler.enqueue_urls(s, ["https://a.example/p", "https://a.example/q"], "t")
        await _ready(s, "a.example")
        jobs = (await s.execute(select(Job).where(Job.type == "fetch_http"))).scalars().all()
        ok = JobResult(
            job_id=jobs[0].id,
            attempt=1,
            outcome=JobOutcome.done,
            output={"verdict": "throttled", "reason": "http_429", "retry_after_s": 120},
        )
        bad = JobResult(
            job_id=jobs[1].id,
            attempt=1,
            outcome=JobOutcome.done,
            output={"verdict": "ok", "elapsed_ms": "not a number"},
        )
        # no egress row for 2.2.2.2 exists yet (the node's IP changed after the lease)
        await feedback.apply(s, n, {j.id: j for j in jobs}, [bad, ok], cfg)
        eg = await s.get(DomainEgressState, ("a.example", "2.2.2.2"))
        assert eg is not None and eg.cooldown_until is not None  # the 429 counted
        kinds = (await s.execute(select(DomainEvent.kind))).scalars().all()
        assert "rate_down" in kinds


async def test_cross_host_redirect_goes_through_the_scheduler(sessionmaker):
    async with sessionmaker() as s:
        n = await _node(s)
        cfg = await _cfg(s)
        await scheduler.enqueue_urls(s, ["https://shop.example/p"], "t")
        job = (await s.execute(select(Job).where(Job.type == "fetch_http"))).scalar_one()
        out = {"verdict": "ok", "status": 301, "redirect_to": "https://www.shop.example/p"}
        r = JobResult(job_id=job.id, attempt=1, outcome=JobOutcome.done, output=out)
        await feedback.apply(s, n, {job.id: job}, [r], cfg)
        moved = (
            await s.execute(
                select(Job).where(Job.domain == "www.shop.example", Job.type == "fetch_http")
            )
        ).scalar_one()
        assert moved.payload["redirect_hops"] == 1
        # a robots.txt job for the new host comes first, like for any new domain
        assert await s.get(DomainState, "www.shop.example") is not None
        away = {**out, "redirect_to": "https://tracker.example/r"}
        r2 = JobResult(job_id=moved.id, attempt=1, outcome=JobOutcome.done, output=away)
        await feedback.apply(s, n, {moved.id: moved}, [r2], cfg)
        assert await s.get(DomainState, "tracker.example") is None


# --- Codex findings ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("rules", "path", "ok"),
    [
        ("Disallow: /*?secret=", "/p?secret=1", False),
        ("Disallow: /\nAllow: /products/", "/products/123", True),  # longest match wins
        ("Disallow: /\nAllow: /products/", "/about", False),
        ("Disallow: /*.pdf$", "/a/b.pdf", False),
        ("Disallow: /*.pdf$", "/a/b.pdf?x=1", True),  # $ anchors the end
        ("Disallow: /fish\nAllow: /fish/salmon", "/fish/salmon.html", True),
        ("Disallow: /fish\nAllow: /fish/salmon", "/fish.html", False),
        ("Allow: /page\nDisallow: /page", "/page", True),  # tie: the less restrictive
        ("Disallow: /%7Euser", "/~user/x", False),  # percent-encoding normalised
        ("Disallow:", "/anything", True),  # empty disallow allows everything
        ("Disallow: /", "/robots.txt", True),  # always fetchable
        ("Disallow: /\nAllow: /public/", "/public%2Fprivate", False),  # %2F is not "/"
        ("Disallow: /\nAllow: /public/", "/public/x", True),
        ("Disallow: /a%2Ab", "/aXb", True),  # an encoded "*" is no wildcard
        ("Disallow: /a%2Ab", "/a%2ab", False),  # but matches itself, any hex case
    ],
)
def test_robots_rfc9309_matching(rules, path, ok):
    text = f"User-agent: *\n{rules}\n"
    assert robots.allowed("rules", text, f"https://a.example{path}") is ok


async def test_discovery_waits_for_robots_of_new_domains(sessionmaker):
    from pos_coordinator.models import Source

    async with sessionmaker() as s:
        n = await _node(s)
        cfg = await _cfg(s)
        src = Source(name="shop", type="scraper", config={"domains": ["shop.example"]})
        other = Source(name="other", type="scraper", config={"domains": ["plain.example"]})
        s.add_all([src, other])
        await s.flush()
        assert (await discovery.discover(s, src))["waiting_for_robots"] == 1
        assert (await discovery.discover(s, other))["waiting_for_robots"] == 1
        robots_jobs = {
            j.domain: j
            for j in (await s.execute(select(Job).where(Job.type == "fetch_robots"))).scalars()
        }
        assert set(robots_jobs) == {"shop.example", "plain.example"}
        with_sitemap = "User-agent: *\nAllow: /\nSitemap: https://shop.example/sm.xml\n"
        results = [
            JobResult(
                job_id=robots_jobs["shop.example"].id,
                attempt=1,
                outcome=JobOutcome.done,
                output={"verdict": "ok", "status": 200, "body": with_sitemap},
            ),
            JobResult(
                job_id=robots_jobs["plain.example"].id,
                attempt=1,
                outcome=JobOutcome.done,
                output={"verdict": "gone", "status": 404},
            ),
        ]
        await feedback.apply(s, n, {j.id: j for j in robots_jobs.values()}, results, cfg)
        sitemaps = {
            (j.payload["url"], j.payload["source"])
            for j in (await s.execute(select(Job).where(Job.type == "fetch_sitemap"))).scalars()
        }
        assert sitemaps == {
            ("https://shop.example/sm.xml", "shop"),
            ("https://plain.example/sitemap.xml", "other"),  # none named: the convention
        }
        assert (await s.get(DomainState, "shop.example")).pending_discovery is None


def test_an_empty_group_for_us_replaces_the_star_group():
    text = "User-agent: *\nDisallow: /\n\nUser-agent: PriceOfSizeBot\nDisallow:\n"
    assert robots.allowed("rules", text, "https://a.example/p/1")
    only_ua = "User-agent: *\nDisallow: /\n\nUser-agent: PriceOfSizeBot\n"
    assert robots.allowed("rules", only_ua, "https://a.example/p/1")


async def test_huge_sitemaps_are_queued_in_parts(sessionmaker):
    """20,000 URLs at 6 bind parameters each would exceed PostgreSQL's 65,535 limit."""
    async with sessionmaker() as s:
        urls_ = [f"https://big.example/p/{i}" for i in range(20_000)]
        r = await scheduler.enqueue_urls(s, urls_, "t", skip_done_within=timedelta(hours=1))
        assert r.queued == 20_000
        again = await scheduler.enqueue_urls(s, urls_, "t", skip_done_within=timedelta(hours=1))
        assert (again.queued, again.duplicates) == (0, 20_000)


def test_an_unresolved_robots_redirect_is_not_allow_all():
    assert robots.status_kind(301) == "unreachable"
    assert robots.status_kind(204) == "rules"


async def test_a_same_host_redirect_is_queued_through_robots(sessionmaker):
    """Codex finding: /product -> /private/product must face Disallow: /private/."""
    async with sessionmaker() as s:
        n = await _node(s)
        cfg = await _cfg(s)
        await scheduler.enqueue_urls(s, ["https://shop.example/product"], "t")
        await _ready(s, "shop.example", "User-agent: *\nDisallow: /private/\n")
        job = (await s.execute(select(Job).where(Job.type == "fetch_http"))).scalar_one()
        job.status = "done"
        out = {"verdict": "ok", "status": 301, "redirect_to": "https://shop.example/private/p"}
        r = JobResult(job_id=job.id, attempt=1, outcome=JobOutcome.done, output=out)
        await feedback.apply(s, n, {job.id: job}, [r], cfg)
        moved = (
            await s.execute(select(Job).where(Job.payload["url"].astext.like("%/private/%")))
        ).scalar_one()
        assert moved.status == "queued"
        assert await scheduler.lease_fetch(s, n, ["fetch_http"], 5, cfg) == []
        await s.refresh(moved)
        assert (moved.status, moved.last_error) == ("failed", "robots_disallowed")


async def test_disabled_robots_enforcement_crawls_despite_unreachable_robots(sessionmaker):
    async with sessionmaker() as s:
        n = await _node(s)
        await scheduler.enqueue_urls(s, ["https://down.example/p/1"], "t")
        await s.execute(
            update(DomainState).values(
                robots_status="unreachable",
                robots_next_check_at=func.now() + timedelta(hours=1),
                pages_fetched=scheduler.SLOW_START_PAGES,
            )
        )
        await s.execute(update(Job).where(Job.type == "fetch_robots").values(status="done"))
        assert await scheduler.lease_fetch(s, n, ["fetch_http"], 5, await _cfg(s)) == []
        off = await _cfg(s, respect_robots_txt=False)
        got = await scheduler.lease_fetch(s, n, ["fetch_http"], 5, off)
        assert [h.job.payload["url"] for h in got] == ["https://down.example/p/1"]


async def test_pending_discovery_survives_a_robots_job_that_ran_out(sessionmaker):
    from pos_coordinator.models import Source

    async with sessionmaker() as s:
        src = Source(name="shop", type="scraper", config={"domains": ["gone.example"]})
        s.add(src)
        await s.flush()
        await discovery.discover(s, src)
        # the robots job fails for good (outage), robots.txt stays unknown
        await s.execute(
            update(Job).where(Job.type == "fetch_robots").values(status="failed", attempts=10)
        )
        assert await discovery.retry_pending_robots(s) == 1  # due: a new one
        assert await discovery.retry_pending_robots(s) == 0  # one active is enough
        await s.execute(update(Job).where(Job.type == "fetch_robots").values(status="failed"))
        await discovery.discover(s, src)  # a click on Discover also brings one back
        active = (
            await s.execute(
                select(func.count()).where(
                    Job.type == "fetch_robots", Job.status.in_(("queued", "leased"))
                )
            )
        ).scalar_one()
        assert active == 1


def test_a_byte_order_mark_hides_no_rules():
    text = "﻿User-agent: *\nDisallow: /private\nCrawl-delay: 7\nSitemap: https://a.example/s.xml\n"
    assert not robots.allowed("rules", text, "https://a.example/private")
    assert robots.crawl_delay("rules", text) == 7.0
    assert robots.sitemaps(text) == ["https://a.example/s.xml"]


async def test_robots_rules_follow_the_configured_user_agent(sessionmaker):
    """Codex finding: requests go out as `user_agent`; its robots.txt group applies."""
    async with sessionmaker() as s:
        n = await _node(s)
        await scheduler.enqueue_urls(s, ["https://own.example/p/1"], "t")
        rules = "User-agent: CustomCrawler\nDisallow: /\n\nUser-agent: *\nAllow: /\n"
        await _ready(s, "own.example", rules)
        default = await _cfg(s)
        assert len(await scheduler.lease_fetch(s, n, ["fetch_http"], 5, default)) == 1
        await s.execute(update(Job).values(status="queued", attempts=0))
        await s.execute(update(DomainEgressState).values(next_slot_at=None))
        custom = await _cfg(s, user_agent="CustomCrawler/1.0")
        assert await scheduler.lease_fetch(s, n, ["fetch_http"], 5, custom) == []
        job = (await s.execute(select(Job).where(Job.type == "fetch_http"))).scalar_one()
        assert job.last_error == "robots_disallowed"
    agent_delay = "User-agent: CustomCrawler\nCrawl-delay: 30\n\nUser-agent: *\nCrawl-delay: 1\n"
    assert robots.crawl_delay("rules", agent_delay, "CustomCrawler/1.0") == 30.0
    assert robots.crawl_delay("rules", agent_delay) == 1.0


async def test_the_overview_stream_gives_back_its_request_connection():
    """Codex finding: an open Overview tab must not hold a pooled connection."""
    from unittest.mock import AsyncMock, MagicMock

    from pos_coordinator.panel import api as panel_api

    session = AsyncMock()
    request = MagicMock()
    await panel_api.stream(request, viewer=MagicMock(), session=session)
    session.close.assert_awaited_once()


async def test_sitemap_url_pattern_limits_followed_children(sessionmaker):
    from pos_coordinator.models import Source

    async with sessionmaker() as s:
        src = Source(
            name="ikea",
            type="scraper",
            config=discovery.validate_config({"sitemap_url_pattern": r"prod-de-AT_\d+\.xml$"}),
        )
        s.add(src)
        await s.flush()
        index = Job(
            type="fetch_sitemap",
            payload={"url": "https://www.ikea.com/sitemaps/sitemap.xml", "source": "ikea"},
            domain="www.ikea.com",
        )
        children = [
            f"https://www.ikea.com/sitemaps/{n}.xml"
            for n in ("prod-de-AT_1", "prod-de-AT_2", "prod-fr-FR_1", "cat-de-AT_1")
        ]
        await discovery._follow(s, index, {"sitemaps": children, "urls": []}, src)
        queued = sorted(
            (
                await s.execute(
                    select(Job.payload["url"].astext).where(Job.type == "fetch_sitemap")
                )
            ).scalars()
        )
        assert queued == children[:2]
    with pytest.raises(discovery.SourceConfigError):
        discovery.validate_config({"sitemap_url_pattern": "("})


async def test_a_source_sample_is_stable_and_keyed(sessionmaker):
    """sample_share keeps a fixed part of the pages; with a key pattern, the same
    article is in or out in every country."""
    from pos_coordinator.models import Source

    key = re.compile(
        discovery.validate_config({"sample_share": 0.3, "sample_key_pattern": r"-(\d{8})/?$"})[
            "sample_key_pattern"
        ]
    )
    arts = [f"{n:08d}" for n in range(10_000_000, 10_002_000)]
    at = [discovery.in_sample(f"https://www.ikea.com/at/de/p/x-{a}/", 0.3, key) for a in arts]
    jp = [discovery.in_sample(f"https://www.ikea.com/jp/ja/p/y-{a}/", 0.3, key) for a in arts]
    assert at == jp
    assert 0.25 < sum(at) / len(at) < 0.35
    assert discovery.in_sample("https://x.example/p/1", None, None)
    # a first group that took no part in the match: the whole match is the key
    alt = re.compile(r"(?:/item/(\d+)|/p/\d+)$")
    assert discovery.in_sample("https://x.example/p/123", 0.5, alt) == discovery.in_sample(
        "https://y.example/p/123", 0.5, alt
    )

    async with sessionmaker() as s:
        src = Source(
            name="ikea-jp",
            type="scraper",
            config=discovery.validate_config({"sample_share": 0.5}),
        )
        s.add(src)
        await s.flush()
        sitemap = Job(
            type="fetch_sitemap",
            payload={"url": "https://www.ikea.com/sitemaps/prod-ja-JP_1.xml", "source": "ikea-jp"},
            domain="www.ikea.com",
        )
        locs = [f"https://www.ikea.com/jp/ja/p/p-{n}/" for n in range(200)]
        await discovery._follow(
            s, sitemap, {"sitemaps": [], "urls": [{"loc": u} for u in locs]}, src
        )
        queued = set(
            (
                await s.execute(select(Job.payload["url"].astext).where(Job.type == "fetch_http"))
            ).scalars()
        )
        assert queued == {u for u in locs if discovery.in_sample(u, 0.5, None)}
        assert 60 < len(queued) < 140

    for bad in (
        {"sample_share": 0},
        {"sample_share": 1.5},
        {"sample_share": True},
        {"sample_key_pattern": "-(\\d+)"},
    ):
        with pytest.raises(discovery.SourceConfigError):
            discovery.validate_config(bad)


async def test_a_redirected_image_keeps_its_thumbnail_size(sessionmaker):
    async with sessionmaker() as s:
        job = Job(
            type="fetch_image",
            payload={"url": "https://shop.example/img/a.jpg", "source": "x", "px": 512},
            domain="shop.example",
            priority=0,
        )
        await feedback._follow_redirect(s, job, "https://shop.example/img/b.jpg")
        payload = (
            await s.execute(select(Job.payload).where(Job.type == "fetch_image"))
        ).scalar_one()
    assert payload["px"] == 512 and payload["url"] == "https://shop.example/img/b.jpg"


async def test_robots_is_checked_against_the_literal_image_address(sessionmaker):
    """The worker requests an image's literal address (fetch_url); a rule that only
    that spelling matches must still keep it from being fetched (Codex)."""
    literal = "https://shop.example/p.jpg?txt=hello%20world"
    async with sessionmaker() as s:
        n = await _node(s)
        cfg = await _cfg(s)
        await scheduler.enqueue_urls(
            s, [literal], "t", job_type="fetch_image", extra_payload={"fetch_url": literal}
        )
        await _ready(s, "shop.example", "User-agent: *\nDisallow: /p.jpg?txt=hello%20world\n")
        job = (await s.execute(select(Job).where(Job.type == "fetch_image"))).scalar_one()
        assert job.payload["url"] != literal  # the key is normalised ("+")
        assert robots.allowed(
            "rules", "User-agent: *\nDisallow: /p.jpg?txt=hello%20world\n", job.payload["url"]
        )  # so the key alone would pass
        assert await scheduler.lease_fetch(s, n, ["fetch_image"], 5, cfg) == []
        await s.refresh(job)
        assert (job.status, job.last_error) == ("failed", "robots_disallowed")


async def test_a_redirect_to_an_image_fetched_this_year_is_not_queued(sessionmaker):
    from datetime import UTC, datetime

    from pos_coordinator.models import RawFetch
    from pos_shared.ids import uuid7

    async with sessionmaker() as s:
        s.add(
            RawFetch(
                id=uuid7(),
                fetched_at=datetime.now(UTC),
                url="https://shop.example/img/b.jpg",
                status=200,
                mode="image",
                source="x",
            )
        )
        job = Job(
            type="fetch_image",
            payload={"url": "https://shop.example/img/a.jpg", "source": "x", "px": 256},
            domain="shop.example",
            priority=0,
        )
        await feedback._follow_redirect(s, job, "https://shop.example/img/b.jpg")
        n = (await s.execute(select(func.count()).where(Job.type == "fetch_image"))).scalar_one()
    assert n == 0


async def test_images_count_as_fetches_only_until_slow_start_ends(sessionmaker):
    """An image-only host (a CDN) must leave slow start; on a shop's own host,
    images do not keep eating the 'first pages' HTML budget (Codex)."""
    async with sessionmaker() as s:
        n = await _node(s)
        cfg = await _cfg(s)
        urls_ = [f"https://cdn.example/i/{i}.jpg" for i in range(scheduler.SLOW_START_PAGES + 3)]
        await scheduler.enqueue_urls(s, urls_, "t", job_type="fetch_image")
        await _ready(s, "cdn.example", pages_fetched=0)
        jobs = (await s.execute(select(Job).where(Job.type == "fetch_image"))).scalars().all()
        for job in jobs:
            job.status = "leased"
            r = JobResult(
                job_id=job.id,
                attempt=1,
                outcome=JobOutcome.done,
                output={"verdict": "ok", "status": 200},
            )
            await feedback.apply(s, n, {job.id: job}, [r], cfg)
        d = await s.get(DomainState, "cdn.example")
        assert d.pages_fetched == scheduler.SLOW_START_PAGES  # out of slow start, then no more


@pytest.mark.parametrize(
    "agent",
    [
        "PriceOfSizeBot/0.1",
        "Mozilla/5.0 (compatible; PriceOfSizeBot/0.1)",
        "Mozilla/5.0 (compatible; PriceOfSizeBot/0.1; +https://example.org/bot)",
    ],
)
def test_robots_groups_follow_the_crawlers_own_name(agent):
    """The usual crawler form starts with "Mozilla/5.0 (compatible; ...)": the rules of
    our own name apply, never a site's rules for browsers ("User-agent: Mozilla")."""
    ours = "User-agent: *\nAllow: /\n\nUser-agent: PriceOfSizeBot\nDisallow: /\n"
    assert not robots.allowed("rules", ours, "https://a.example/p/1", agent)
    browsers = "User-agent: Mozilla\nDisallow: /\n\nUser-agent: *\nAllow: /\n"
    assert robots.allowed("rules", browsers, "https://a.example/p/1", agent)
    delays = "User-agent: *\nCrawl-delay: 1\n\nUser-agent: PriceOfSizeBot\nCrawl-delay: 7\n"
    assert robots.crawl_delay("rules", delays, agent) == 7
