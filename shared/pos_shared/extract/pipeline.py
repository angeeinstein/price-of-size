"""Run all extraction tiers over one fetch's raw evidence."""

import json
from typing import Any

from pos_shared import units
from pos_shared.extract import (
    EXTRACT_VERSION,
    appstate,
    jsonld,
    microdata,
    price_rules,
    spectext,
    wikidata,
)
from pos_shared.extract.model import Extraction


def extract_evidence(
    evidence: dict[str, Any], *, state_attributes: bool = False, title: bool = True
) -> Extraction:
    """`evidence` is the snippets blob a worker stored for a fetch_http job.

    `state_attributes`: use the (name, value, unit) attributes the worker found in the
    page's state scripts. They carry no owner, so only for sources whose state holds
    the page's product alone (source config `state_attributes: true`, e.g. Lagerhaus):
    elsewhere a recommendation's weight could join the product's sizes.

    `title`: apply the title's size (apply_title) here; the derive stage turns this off
    and applies it after the site-parser and LLM tiers, so a weak title size never
    hides a gap those would fill."""
    snip = evidence.get("snippets") or {}
    locale = units.page_locale(snip.get("lang"))
    ex = Extraction(extract_version=EXTRACT_VERSION)
    pairs = jsonld.extract(snip.get("json_ld") or [], ex, locale)
    if "jsonld" not in ex.sources:
        # tier 2: the same product marked up as microdata or RDFa, read as JSON-LD
        for kind, syntax in (("microdata", microdata.MICRODATA), ("rdfa", microdata.RDFA)):
            found = microdata.items(snip.get(kind) or [], syntax)
            if found:
                pairs += jsonld.extract([json.dumps(found)], ex, locale)
                if "jsonld" in ex.sources:
                    ex.sources[ex.sources.index("jsonld")] = kind
                    break
    state_pairs = appstate.pairs(
        snip.get("app_state") or [], locale, {"gtin": ex.gtin, "sku": ex.sku, "mpn": ex.mpn}
    )
    if state_pairs:
        ex.sources.append("app_state")
        pairs += state_pairs
    html_pairs = spectext.pairs_from_html(
        (snip.get("tables") or [])
        + (snip.get("definition_lists") or [])
        + (snip.get("spec_blocks") or [])
    )
    if html_pairs:
        ex.sources.append("spec_table")
    ex.measurements += spectext.measurements(pairs + html_pairs, locale)
    attributes = _attribute_pairs(snip.get("state_attributes")) if state_attributes else []
    if attributes:
        found = spectext.measurements(attributes, "en")  # machine values: decimal point
        for m in found:
            m.method = "state_attributes"
        if found:
            ex.sources.append("state_attributes")
            ex.measurements += found
    if not ex.title:
        ex.title = snip.get("title")
    if title:
        apply_title(ex, locale)
    image = snip.get("main_image")
    if isinstance(image, str) and image.startswith(("http://", "https://")) and len(image) <= 8000:
        ex.image_url = image
    price_rules.apply(ex, snip.get("price_blocks") or [])
    verdict = (evidence.get("verdict") or {}).get("kind")
    if verdict and verdict != "ok":
        ex.flags.append(f"fetch_{verdict}")
    return ex


def apply_title(ex: Extraction, locale: str | None) -> None:
    """The title's size: a check of the measurements found (conflicts_title), and the
    product's size when they give none (or fewer dimensions). Run it last."""
    from_title = spectext.check_against_title(
        ex.measurements, spectext.title_measurement(ex.title, locale)
    )
    if from_title:
        ex.sources.append("title")
        ex.measurements += from_title


def _attribute_pairs(raw: Any) -> list[tuple[str, str]]:
    """The worker's state_attributes ([name, value, unit]) as spec pairs; a decimal
    comma becomes a point (values in state are machine values, without grouping)."""
    out = []
    for item in raw if isinstance(raw, list) else []:
        if not (
            isinstance(item, list) and len(item) == 3 and all(isinstance(x, str) for x in item)
        ):
            continue
        name, value, unit = item
        out.append((name, f"{value.replace(',', '.')} {unit}"))
    return out


def api_records(evidence: dict[str, Any]) -> list[wikidata.Record]:
    """Records of an API response (`evidence["api"]`), by adapter; unknown adapters
    give none (their raw responses stay, a later version can read them)."""
    api = evidence.get("api") or {}
    if (evidence.get("status") or 0) != 200 or not isinstance(api, dict):
        return []
    if api.get("adapter") == wikidata.ADAPTER:
        params = api.get("params") if isinstance(api.get("params"), dict) else {}
        label = params.get("class_label") or params.get("class")
        return wikidata.records(api, label if isinstance(label, str) else None)
    return []
