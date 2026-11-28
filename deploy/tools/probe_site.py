#!/usr/bin/env python3
"""Look at a shop before adding it as a source: robots.txt, sitemaps, and whether
product pages carry structured data over plain HTTP.

    python3 probe_site.py www.obi.at www.interspar.at

Standard library only, so it runs on any installed machine. Polite: a handful of
requests per host, one second apart, with the crawler's user agent (or --ua).
Prints a short report to paste into a conversation or an issue.
"""

import argparse
import gzip
import html
import random
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

UA = "Mozilla/5.0 (compatible; PriceOfSizeBot/0.1)"
MAX_BYTES = 60_000_000


def get(url: str, ua: str) -> tuple[int, bytes]:
    time.sleep(1)
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept-Encoding": "gzip"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read(MAX_BYTES)
            if r.headers.get("Content-Encoding") == "gzip" or body[:2] == b"\x1f\x8b":
                body = gzip.decompress(body)
            return r.status, body
    except urllib.error.HTTPError as e:
        return e.code, e.read(20_000)
    except Exception as e:  # noqa: BLE001 - a report, not a crawler
        print(f"    error: {type(e).__name__}: {e}")
        return 0, b""


def robots_groups(text: str) -> list[tuple[str, list[str]]]:
    groups, agents, rules, last_was_agent = [], [], [], False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, value = (x.strip() for x in line.split(":", 1))
        if key.lower() == "user-agent":
            if not last_was_agent and agents:
                groups += [(a, rules) for a in agents]
                agents, rules = [], []
            agents.append(value)
            last_was_agent = True
        else:
            rules.append(f"{key}: {value}")
            last_was_agent = False
    groups += [(a, rules) for a in agents]
    return groups


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_sitemap(xml: bytes) -> tuple[bool, list[str]]:
    """(is it an index?, entry URLs): only the <loc> of each top-level <url> or
    <sitemap>, so image and video extensions (<image:loc>) are not entries; entities
    resolved (&amp;), any namespace prefix."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:  # broken XML: a best effort
        head = xml[:5000]
        index = re.search(rb"<(?:\w+:)?sitemapindex\b", head) is not None
        found = re.findall(rb"<(?:(?!image:|video:|news:)\w+:)?loc>\s*([^<]+?)\s*</", xml)
        return index, [html.unescape(m.decode("utf-8", "replace")).strip() for m in found]
    entries = []
    for entry in root:
        if _local(entry.tag) not in ("url", "sitemap"):
            continue
        for child in entry:
            if _local(child.tag) == "loc" and child.text and child.text.strip():
                entries.append(child.text.strip())
                break
    return _local(root.tag) == "sitemapindex", entries


def page_report(url: str, ua: str) -> None:
    code, body = get(url, ua)
    html = body.decode("utf-8", "replace")
    ld = len(re.findall(r"application/ld\+json", html))
    product = bool(re.search(r'"@type"\s*:\s*"(Product|ProductGroup)"', html))
    price = bool(re.search(r'"price"\s*:', html))
    lang = re.search(r'<html[^>]*\blang="([^"]+)"', html)
    blocked = re.search(
        r"captcha|cf-chl|access denied|are you a robot|datadome|perimeterx", html, re.I
    )
    print(
        f"    page {code} {len(body) // 1000} KB lang={lang.group(1) if lang else '?'} "
        f"json-ld={ld} product={product} price={price}"
        + (f" BLOCK-HINT={blocked.group(0)!r}" if blocked else "")
        + f"\n      {url}"
    )


def probe(host: str, ua: str, pages: int) -> None:
    print(f"== {host}")
    code, body = get(f"https://{host}/robots.txt", ua)
    print(f"  robots.txt: {code}")
    text = body.decode("utf-8", "replace")
    sitemaps = re.findall(r"(?im)^\s*sitemap:\s*(\S+)", text)
    for agent, rules in robots_groups(text):
        if agent == "*" or agent.lower() in ua.lower():
            shown = [r for r in rules if re.match(r"(?i)(crawl-delay|disallow:\s*/\s*$)", r)]
            print(f"    user-agent {agent}: {len(rules)} rules" + "".join(f"; {r}" for r in shown))
    if not sitemaps:
        sitemaps = [f"https://{host}/sitemap.xml"]
    for s in sitemaps[:6]:
        print(f"  sitemap: {s}")
    # walk down the first sitemap with the most product-looking children
    url, depth, leaf = sitemaps[0], 0, []
    while depth < 3:
        code, xml = get(url, ua)
        is_index, found = parse_sitemap(xml)
        print(f"    {'index' if is_index else 'urlset'} {code}: {len(found)} entries ({url})")
        if not is_index:
            leaf = found
            break
        for u in found[:12]:
            print(f"      {u}")
        if len(found) > 12:
            print(f"      ... {len(found) - 12} more")
        prod = [u for u in found if re.search(r"prod|product|artikel|item|p[-_]?\d", u, re.I)]
        url, depth = (prod or found or [None])[0], depth + 1
        if url is None:
            break
    if leaf:
        hosts = {urlsplit(u).netloc for u in leaf}
        print(f"  URLs in that sitemap: {len(leaf)} on {', '.join(sorted(hosts)[:3])}")
        for u in leaf[:5]:
            print(f"    {u}")
        for u in random.sample(leaf, min(pages, len(leaf))):
            page_report(u, ua)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("hosts", nargs="+")
    ap.add_argument("--ua", default=UA)
    ap.add_argument("--pages", type=int, default=3, help="sample pages per host")
    args = ap.parse_args()
    for h in args.hosts:
        probe(h, args.ua, args.pages)
    sys.stdout.flush()


if __name__ == "__main__":
    main()
