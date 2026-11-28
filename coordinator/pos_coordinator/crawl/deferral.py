"""Deferred sources: shops we chose not to crawl yet, kept with the reason.

A shop left out is a possible systematic error (no prices from shops that block
crawlers, none from shops that render in the browser, none from abroad). Recording
which shops are missing, why, and what would make them reachable lets the analysis
account for the gap and lets a later stage retry them with that method.

A deferred source is never discovered or crawled. Its config carries:

    "deferred": {
      "reason": "bot_block",                 # one of REASONS
      "note": "403 on robots.txt and pages",  # what was seen (optional)
      "retry_with": "permission",             # one of RETRY_WITH (optional)
      "checked_on": "2026-11-28"              # when it was last checked (optional)
    }
"""

import re
from typing import Any

REASONS = {
    "bot_block": "refuses crawlers (403, CAPTCHA, bot wall), wherever we connect from",
    "geo_block": "serves only visitors from its own country",
    "needs_browser": "pages carry no product data without running their JavaScript",
    "no_sitemap": "no sitemap; needs discovery through category pages",
    "site_down": "unavailable or in maintenance when checked",
    "no_structured_data": "pages carry no structured product data (LLM parsers needed)",
    "other": "see the note",
}
RETRY_WITH = {
    "browser": "browser fetching (Playwright)",
    "egress_country": "a node in the shop's country",
    "category_discovery": "discovery through category pages",
    "permission": "asking the shop for access or a data feed",
    "dataset": "a published dataset instead of crawling",
    "later": "checking again later",
}
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class DeferralError(ValueError):
    pass


def validate(config: dict[str, Any]) -> dict[str, Any]:
    d = config.get("deferred")
    if not isinstance(d, dict):
        raise DeferralError('a deferred source needs "deferred": {"reason": ...} in its config')
    unknown = set(d) - {"reason", "note", "retry_with", "checked_on"}
    if unknown:
        raise DeferralError(f"unknown deferred keys: {', '.join(sorted(unknown))}")
    if not isinstance(d.get("reason"), str) or d["reason"] not in REASONS:
        raise DeferralError(f"deferred.reason must be one of: {', '.join(sorted(REASONS))}")
    retry = d.get("retry_with")
    if retry is not None and (not isinstance(retry, str) or retry not in RETRY_WITH):
        raise DeferralError(f"deferred.retry_with must be one of: {', '.join(sorted(RETRY_WITH))}")
    note = d.get("note")
    if note is not None and (not isinstance(note, str) or len(note) > 2000):
        raise DeferralError("deferred.note must be text of at most 2000 characters")
    checked = d.get("checked_on")
    if checked is not None and (not isinstance(checked, str) or not DATE.match(checked)):
        raise DeferralError("deferred.checked_on must be a date, YYYY-MM-DD")
    return config
