"""Deferred sources: left out for now, kept with the reason, never crawled."""

import pytest
from sqlalchemy import func, select

from pos_coordinator.crawl import deferral
from pos_coordinator.models import Job

DEFERRED = {
    "domains": ["www.rei.com"],
    "deferred": {
        "reason": "bot_block",
        "note": "403 on robots.txt and sitemap; the site works in a browser",
        "retry_with": "permission",
        "checked_on": "2026-11-28",
    },
}


async def test_a_deferred_source_is_kept_and_never_discovered(admin, sessionmaker):
    r = await admin.put("/api/admin/sources/rei", json={"status": "deferred", "config": DEFERRED})
    assert r.status_code == 200, r.text
    rows = (await admin.get("/api/admin/sources")).json()
    rei = next(s for s in rows if s["name"] == "rei")
    assert rei["status"] == "deferred" and rei["config"]["deferred"]["reason"] == "bot_block"
    r = await admin.post("/api/admin/sources/rei/discover")
    assert r.status_code == 409 and "deferred" in r.text
    async with sessionmaker() as s:
        assert (await s.execute(select(func.count()).select_from(Job))).scalar_one() == 0


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({"domains": ["x.example"]}, "needs"),
        ({"deferred": {"reason": "too_hard"}}, "reason must be one of"),
        ({"deferred": {"reason": "geo_block", "retry_with": "vpn"}}, "retry_with"),
        ({"deferred": {"reason": "geo_block", "checked_on": "yesterday"}}, "checked_on"),
        ({"deferred": {"reason": "geo_block", "when": "now"}}, "unknown deferred keys"),
        ({"deferred": {"reason": ["bot_block"]}}, "reason must be one of"),
        ({"deferred": {"reason": "geo_block", "retry_with": {"x": 1}}}, "retry_with"),
    ],
)
async def test_a_deferral_needs_a_known_reason(admin, config, message):
    r = await admin.put("/api/admin/sources/x", json={"status": "deferred", "config": config})
    assert r.status_code == 422 and message in r.text


async def test_an_api_source_can_be_deferred_too(admin):
    cfg = {
        "adapter": "wikidata",
        "classes": [{"id": "Q11446"}],
        "deferred": {"reason": "site_down"},
    }
    r = await admin.put(
        "/api/admin/sources/wd", json={"type": "api", "status": "deferred", "config": cfg}
    )
    assert r.status_code == 200, r.text
    # reactivated with its deferral record kept: discovery works
    r = await admin.put(
        "/api/admin/sources/wd", json={"type": "api", "status": "active", "config": cfg}
    )
    assert r.status_code == 200, r.text
    r = await admin.post("/api/admin/sources/wd/discover")
    assert r.status_code == 200, r.text


def test_every_reason_and_retry_method_is_explained():
    assert all(deferral.REASONS.values()) and all(deferral.RETRY_WITH.values())
