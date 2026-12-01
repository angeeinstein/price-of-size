"""Capture raw evidence from a page: everything an extractor might want later.

Collecting is slow and expensive; interpreting is cheap and repeatable. So this
module does not interpret anything: it copies the relevant parts of a page
verbatim (JSON-LD as text, tables as HTML, ...), generously but within size
caps, and the extraction stages parse them later, as often as needed.

Bump SNIPPETS_VERSION whenever what is captured changes.
"""

import json
import re
from functools import lru_cache
from typing import Any
from urllib.parse import urljoin, urlsplit

from lxml import etree, html

from pos_shared.extract.appstate import is_box_list_segment, is_package_segment

# 4: description, ratings, was and unit prices, shipping, variants, included lists
# 3: main_image
SNIPPETS_VERSION = "5"  # 5: state_attributes (name, value, unit) from inline state

MAX_ITEMS = 60  # per kind
MAX_ITEM_CHARS = 200_000  # per captured element
MAX_TOTAL_CHARS = 3_000_000  # per page, all kinds together

PRICE_HINT = re.compile(r"price|preis|prix|prezzo|precio|cost|amount|betrag", re.I)
BREADCRUMB_HINT = re.compile(r"breadcrumb|brotkrume|crumb", re.I)
SPEC_HINT = re.compile(
    r"spec|technical|technisch|datenblatt|abmessung|dimension|attribute|feature|detail|"
    r"eigenschaft|merkmal|product-info|produktinfo",
    re.I,
)
META_KEEP = re.compile(r"^(og:|product:|twitter:|article:|description$|keywords$|title$)", re.I)
# Wider capture (spec: storage per fetch). Matched against class and id of an element.
DESCRIPTION_HINT = re.compile(
    r"description|beschreibung|descripcion|descrizione|opis|описание|long-?desc|product-?text|"
    r"usp|bullet|highlights|key-?features",
    re.I,
)
RATING_HINT = re.compile(
    r"rating|review-?summary|stars|bewertung|aggregate|valoraci|avis|recens", re.I
)
# struck-through "was" prices, unit prices ("Grundpreis", "/kg"), quantity tiers
PRICE_EXTRA_HINT = re.compile(
    r"old-?price|was-?price|strike|uvp|statt|regular-?price|list-?price|rrp|msrp|"
    r"unit-?price|base-?price|grundpreis|price-?per|tier|staffel|bulk-?price|price-?break",
    re.I,
)
SHIPPING_HINT = re.compile(
    r"shipping|delivery|versand|liefer|zustell|dispatch|livraison|envio|spedizione|dostaw",
    re.I,
)
VARIANT_HINT = re.compile(
    r"variant|swatch|option|configurator|size-?select|color-?select|farb|groesse|größe", re.I
)
INCLUDED_HINT = re.compile(
    r"lieferumfang|included|in-?the-?box|scope-?of-?delivery|accessor|zubeh|spare|ersatzteil|"
    r"set-?content|bundle|contents",
    re.I,
)
# Headings above such lists ("Lieferumfang", "What's in the box"): the next element is kept
INCLUDED_HEADING = re.compile(
    r"lieferumfang|im lieferumfang|packungsinhalt|inhalt der packung|in the box|what'?s included|"
    r"included|scope of delivery|set (contains|includes)|bestehend aus|zubehör|accessories|"
    r"ersatzteile|spare parts|contenu|contenido|contenuto|zawartość",
    re.I,
)
TEXT_CAPS = {"description": 20_000, "ratings": 2_000, "shipping": 3_000}
# A cheap first test (substrings, in C): most elements match none of the hints, and a
# regular expression with dozens of alternatives is slow on long class names.
_HINT_STEMS = (
    "desc",
    "beschreib",
    "opis",
    "описан",
    "usp",
    "bullet",
    "highlight",
    "feature",
    "rating",
    "review",
    "stars",
    "bewert",
    "aggregat",
    "valorac",
    "avis",
    "recens",
    "price",
    "preis",
    "uvp",
    "statt",
    "strike",
    "rrp",
    "msrp",
    "tier",
    "staffel",
    "bulk",
    "ship",
    "deliver",
    "versand",
    "liefer",
    "zustell",
    "dispatch",
    "livraison",
    "envio",
    "spedizion",
    "dostaw",
    "variant",
    "swatch",
    "option",
    "configurator",
    "select",
    "farb",
    "groesse",
    "größe",
    "include",
    "box",
    "scope",
    "accessor",
    "zubeh",
    "spare",
    "ersatz",
    "set",
    "bundle",
    "content",
)


def _maybe_hinted(cid: str) -> bool:
    low = cid.lower()
    return any(stem in low for stem in _HINT_STEMS)


OUTER_CAPS = {"price_extra": 3_000, "variants": 20_000, "included": 30_000}


class _Budget:
    def __init__(self, total: int):
        self.left = total

    def take(self, text: str) -> str | None:
        text = text[:MAX_ITEM_CHARS]
        if len(text) > self.left:
            return None
        self.left -= len(text)
        return text


def _outer(el) -> str:
    return etree.tostring(el, encoding="unicode", method="html", with_tail=False)


def _text(el) -> str:
    return " ".join(el.text_content().split())


def _attr_text(el) -> str:
    return " ".join(f"{k}={v}" for k, v in el.attrib.items())


def capture(page: bytes | str, url: str | None = None) -> dict[str, Any]:
    """Return the snippets of a page as a JSON-serialisable dict."""
    budget = _Budget(MAX_TOTAL_CHARS)
    try:
        doc = html.fromstring(page)
    except (etree.ParserError, ValueError):
        return {"snippets_version": SNIPPETS_VERSION, "parse_error": True}

    out: dict[str, Any] = {"snippets_version": SNIPPETS_VERSION}
    out["lang"] = doc.get("lang") or doc.get("xml:lang")
    title = doc.find(".//title")
    out["title"] = _text(title)[:2000] if title is not None else None
    canonical = doc.xpath('//link[translate(@rel,"CANONICAL","canonical")="canonical"]/@href')
    out["canonical"] = canonical[0] if canonical else None

    meta: dict[str, list[str]] = {}
    for m in doc.xpath("//meta[@content]"):
        key = m.get("property") or m.get("name") or m.get("itemprop")
        if key and META_KEEP.search(key):
            meta.setdefault(key, []).append(m.get("content", "")[:5000])
    out["meta"] = meta

    def collect(kind: str, elements, render=_outer) -> None:
        items = []
        for el in elements:
            if len(items) >= MAX_ITEMS:
                out.setdefault("truncated", []).append(kind)
                break
            taken = budget.take(render(el))
            if taken is None:
                out.setdefault("truncated", []).append(kind)
                break
            items.append(taken)
        out[kind] = items

    # Structured data, verbatim. JSON-LD stays text: a parser bug must never lose it.
    collect(
        "json_ld",
        doc.xpath('//script[contains(translate(@type,"JSONLD","jsonld"),"ld+json")]'),
        render=lambda el: el.text or "",
    )
    out["app_state"] = _app_state(doc, budget)
    attributes = _state_attributes(doc)
    if attributes and budget.take(json.dumps(attributes)) is not None:
        out["state_attributes"] = attributes
    collect("microdata", _items(doc.xpath("//*[@itemscope][@itemtype]"), "itemprop", "itemtype"))
    collect("rdfa", _items(doc.xpath("//*[@typeof]"), "property", "typeof"))
    # Human-readable evidence
    collect(
        "breadcrumbs",
        _outermost(
            [
                el
                for el in doc.xpath("//nav|//ol|//ul|//div")
                if BREADCRUMB_HINT.search(_attr_text(el))
            ]
        ),
    )
    collect("tables", doc.xpath("//table"))
    collect("definition_lists", doc.xpath("//dl"))
    collect(
        "spec_blocks",
        _outermost(
            [
                el
                for el in doc.xpath("//section|//div|//ul")
                if SPEC_HINT.search(el.get("class", "") + " " + el.get("id", ""))
                and len(_text(el)) < 50_000
            ]
        ),
    )
    collect(
        "price_blocks",
        _innermost(
            [
                el
                for el in doc.xpath("//*[@itemprop='price' or @itemprop='offers' or @class or @id]")
                if el.get("itemprop") in ("price", "offers")
                or PRICE_HINT.search(el.get("class", "") + " " + el.get("id", ""))
            ]
        ),
    )
    collect("availability", doc.xpath("//*[@itemprop='availability']"))
    # Wider capture: one pass over the elements, classified by class and id
    for kind, elements in _wider(doc).items():
        if kind in TEXT_CAPS:
            cap = TEXT_CAPS[kind]
            collect(kind, elements, render=lambda el, cap=cap: _text(el)[:cap])
        else:
            cap = OUTER_CAPS[kind]
            collect(kind, elements, render=lambda el, cap=cap: _outer(el)[:cap])

    images = []
    for src in doc.xpath(
        '//meta[@property="og:image"]/@content | //*[@itemprop="image"]/@src '
        '| //*[@itemprop="image"]/@content | //img/@src'
    ):
        if src not in images:
            images.append(src[:2000])
        if len(images) >= 40:
            break
    out["image_urls"] = images
    out["main_image"] = main_image(out, _document_base(doc, url))

    out["has_structured_data"] = _has_product(out)
    out["chars"] = MAX_TOTAL_CHARS - budget.left
    return out


def _image_urls(value: Any, depth: int = 0):
    """schema.org `image`: a URL, an ImageObject, or a list of either, in order."""
    if depth > 3:
        return
    if isinstance(value, list):
        for v in value[:20]:
            yield from _image_urls(v, depth + 1)
    elif isinstance(value, dict):
        yield from _image_urls(value.get("contentUrl") or value.get("url"), depth + 1)
    elif isinstance(value, str) and value.strip():
        yield value.strip()


def _products(node: Any, depth: int = 0):
    if depth > 6:
        return
    if isinstance(node, list):
        for n in node:
            yield from _products(n, depth + 1)
    elif isinstance(node, dict):
        types = node.get("@type")
        types = types if isinstance(types, list) else [types]
        if any(t in ("Product", "ProductGroup", "IndividualProduct") for t in types):
            yield node
        for key in ("@graph", "hasVariant", "mainEntity", "itemListElement", "item"):
            if key in node:
                yield from _products(node[key], depth + 1)


# Not a product photo, whatever the page says: logos, icons, rating stars, payment and
# trust badges, placeholders. Whole words of the image URL's path only, so a product
# slug ("star-wars-lego", "banner-stand") is not mistaken for one.
NOT_PRODUCT_WORDS = frozenset({
    "logo", "logos", "favicon", "icon", "icons", "sprite", "sprites", "placeholder",
    "noimage", "nophoto", "payment", "payments", "paypal", "klarna", "mastercard", "visa",
    "badge", "badges", "rating", "ratings", "stars",
})  # fmt: skip


def _product_photo(src: str | None) -> bool:
    if not src or src.startswith("data:"):
        return False
    try:
        path = urlsplit(src).path.lower()
    except ValueError:
        return False
    words = set(re.split(r"[^a-z0-9]+", path))
    words |= {"noimage" for w in ("no-image", "no_image") if w in path}
    return not words & NOT_PRODUCT_WORDS


def _document_base(doc, url: str | None) -> str | None:
    """Where relative URLs resolve: the first <base href>, else the page URL."""
    for href in doc.xpath("//base/@href")[:1]:
        try:
            return urljoin(url or "", href.strip())
        except ValueError:
            break
    return url


MAX_IMAGE_URL = 8000  # below the raw layer's 8192 for a fetch URL


def main_image(out: dict[str, Any], url: str | None) -> str | None:
    """The product's main image: the schema.org Product's first image, else og:image;
    never an arbitrary <img> of the page (stars, logos, payment icons). URLs that name
    a logo, icon, badge or placeholder are skipped. Absolute, http(s) only; the
    thumbnail is fetched from it as its own job. An og:image that is the shop's logo
    on every page is fetched once (one image URL, one fetch) and recognisable later as
    shared by unrelated products."""
    found = None
    for text in out.get("json_ld") or []:
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):  # deeply nested JSON: no image, page kept
            continue
        for product in _products(data):
            found = next((u for u in _image_urls(product.get("image")) if _product_photo(u)), None)
            if found:
                break
        if found:
            break
    if not found:
        og = [o.strip() for o in (out.get("meta") or {}).get("og:image") or []]
        found = next((o for o in og if _product_photo(o)), None)
    if not found:
        return None
    try:
        absolute = urljoin(url or "", found)
        ok = urlsplit(absolute).scheme in ("http", "https")
    except ValueError:  # "http://[broken/x.jpg": the image is optional, the page is not
        return None
    # never shortened: a cut signed CDN URL fails; too long to fetch is no image
    return absolute if ok and len(absolute) <= MAX_IMAGE_URL else None


# --- embedded application state ------------------------------------------------------
# Shops that render in the browser ship their data as JSON (Next.js __NEXT_DATA__, Nuxt,
# <script type="application/json"> or "text/hydrate"): the package weight and size are
# often only there. Pages can carry megabytes of it, so only the small objects that
# describe a size are kept, each with its path ("product.packageMeasurements[0]").
STATE_SCRIPT = (
    '//script[@id="__NEXT_DATA__" or contains(translate(@type,"JSONHYDRATE","jsonhydrate"),'
    '"application/json") or contains(translate(@type,"HYDRATE","hydrate"),"hydrate")]'
)
SIZE_KEYS = {
    "weight", "netweight", "grossweight", "height", "width", "depth", "length",
    "diameter", "volume", "dimensions", "measurements", "packagemeasurements",
}  # fmt: skip
# Pixel sizes of images and videos are not product sizes: such subtrees are skipped.
MEDIA_HINT = re.compile(
    r"image|img|media|picture|photo|icon|thumb|logo|video|banner|aspect|avatar|sprite", re.I
)
MAX_STATE_SCRIPT_CHARS = 8_000_000
MAX_STATE_NODES = 40
MAX_STATE_NODE_CHARS = 3_000


@lru_cache(maxsize=65536)
def _norm_key(k: str) -> str:
    return _NOT_LETTER.sub("", k.lower())


_NOT_LETTER = re.compile(r"[^a-z]")


def _compact(node: dict) -> dict:
    """Scalars and small {text, value, unit} objects only: what describes a size."""
    out = {}
    for k, v in node.items():
        if (
            isinstance(v, str | int | float | bool)
            or v is None
            or isinstance(v, dict)
            and all(isinstance(x, str | int | float | bool) or x is None for x in v.values())
        ):
            out[k] = v
    return out


MEDIA_KEYS = {"src", "srcset", "imagefilename", "mimetype", "aspectratio", "alt", "alttext"}
MEDIA_FILE = re.compile(r"\.(jpe?g|png|webp|avif|gif|svg|tiff?|mp4|webm|mov)(\?|#|$)", re.I)


def _is_media(obj: dict, keys: set[str]) -> bool:
    """An image or video descriptor, not a product: media keys, or a URL to a media file.
    A product object with its own page URL is not one (its sizes must not be lost)."""
    if keys & MEDIA_KEYS:
        return True
    url = next((v for k, v in obj.items() if _norm_key(k) in ("url", "href")), None)
    return isinstance(url, str) and bool(MEDIA_FILE.search(url))


# Keys that identify a product: the nearest object with one owns the sizes below it,
# so extraction can tell the page's product from recommended or related ones.
ID_KEYS = {
    "sku", "gtin", "gtin8", "gtin12", "gtin13", "gtin14", "ean", "mpn", "productid",
    "productnumber", "itemno", "itemnumber", "articlenumber", "articleno", "artnr",
}  # fmt: skip


_OWNER_KEYS = ID_KEYS | {"id", "name", "title"}


def _owner_ids(obj: dict) -> dict[str, str]:
    ids = {}
    for k, v in obj.items():
        nk = _norm_key(k)
        if nk in _OWNER_KEYS and isinstance(v, str | int) and v != "":
            ids[nk] = str(v)[:120]
    if ids.keys() & ID_KEYS or ("id" in ids and ids.keys() & {"name", "title"}):
        return ids
    return {}


def _inside_package(path: str, owner) -> bool:
    """A box with its own item number belongs to the product around it, not to itself
    (a product with SKU A shipped in two numbered boxes is one product)."""
    below = path[len(owner["path"]) :] if owner else path
    return any(is_package_segment(seg) for seg in _PATH_SPLIT.split(below) if seg)


_PATH_SPLIT = re.compile(r"[.\[\]]+")
_LIST_ENTRY = re.compile(r"([^.\[\]]+)\[\d+\]$")


def _box_entry(path: str) -> bool:
    """An entry of a list of boxes ("product.packages[2]")."""
    if not path.endswith("]"):  # cheap: most objects are not list entries
        return False
    m = _LIST_ENTRY.search(path)
    return bool(m and is_box_list_segment(m.group(1)))


@lru_cache(maxsize=65536)
def _media_key(key: str) -> bool:
    return bool(MEDIA_HINT.search(key))


def _state_nodes(obj, path: str, found: list, meta: dict, depth: int = 0, owner=None) -> None:
    """Collect size nodes into `found`; `meta["truncated"]` when one had to be left out
    (limits): then the capture is incomplete and package totals must not be summed."""
    if meta["truncated"]:
        return
    if depth > 40:
        meta["truncated"] = True
        return
    if isinstance(obj, dict):
        keys = {_norm_key(k) for k in obj}
        if _is_media(obj, keys):
            return  # an image or file descriptor: its width and height are pixels
        ids = _owner_ids(obj)
        if ids and not _inside_package(path, owner):
            owner = {"path": path, "ids": ids}
        sized = len(keys & SIZE_KEYS)
        box_entry = _box_entry(path)
        if (
            sized >= 2
            or {"weight", "netweight", "grossweight"} & keys
            or (sized and _inside_package(path, None))
            or box_entry
        ):
            # Inside a package every box counts, also one with only "dimensions" or no
            # size at all: a box without a known weight must stop a total, not vanish.
            node = _compact(obj)
            if not node and not box_entry:
                pass
            elif len(found) >= MAX_STATE_NODES or (
                len(json.dumps(node, default=str)) > MAX_STATE_NODE_CHARS
            ):
                meta["truncated"] = True
                return
            else:
                found.append({"path": path, "node": node, **({"owner": owner} if owner else {})})
        for k, v in obj.items():
            if isinstance(v, dict | list) and not _media_key(str(k)):
                _state_nodes(v, f"{path}.{k}" if path else str(k), found, meta, depth + 1, owner)
    elif isinstance(obj, list):
        # No cap on the length: the script itself is bounded (MAX_STATE_SCRIPT_CHARS).
        for i, v in enumerate(obj):
            _state_nodes(v, f"{path}[{i}]", found, meta, depth + 1, owner)


def _app_state(doc, budget) -> list[dict]:
    """Size nodes of the page's state; a last {"truncated": true} entry if limits cut
    the capture short."""
    found: list[dict] = []
    meta = {"truncated": False}
    for el in doc.xpath(STATE_SCRIPT):
        text = el.text or ""
        if not text.strip() or len(text) > MAX_STATE_SCRIPT_CHARS:
            continue
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            continue
        _state_nodes(data, "", found, meta)
        if meta["truncated"]:
            break
    kept = []
    for item in found:
        if budget.take(json.dumps(item, default=str)) is None:
            meta["truncated"] = True
            break
        kept.append(item)
    if meta["truncated"]:
        kept.append({"truncated": True})
    return kept


# A product attribute in a state script that is not plain JSON (Lagerhaus: a packed
# cache in `window.__INITIAL_DATA_CACHE__ = ...`, strings listed side by side):
# "Breite","195","cm". Name with a letter, a plain number, a unit of size or mass.
ATTRIBUTE_TRIPLE = re.compile(
    r'"((?:[^"\\]|\\.){2,60})","(\d{1,9}(?:[.,]\d{1,6})?)",'
    r'"(mm|cm|dm|m|km|mg|g|kg|t|ml|cl|dl|l|m²|m2|m³|m3|in|ft|lb|lbs|oz)"'
)
MAX_STATE_ATTRIBUTES = 100


def _state_attributes(doc) -> list[list[str]]:
    """(name, value, unit) triples from inline scripts, in page order, once each."""
    out: list[list[str]] = []
    seen: set[tuple[str, str, str]] = set()
    for el in doc.xpath("//script[not(@src)]"):
        text = el.text or ""
        if len(text) > MAX_STATE_SCRIPT_CHARS or '","' not in text:
            continue
        for m in ATTRIBUTE_TRIPLE.finditer(text):
            try:
                name = json.loads(f'"{m.group(1)}"')
            except ValueError:
                continue
            if not re.search(r"[^\W\d_]", name):
                continue
            key = (name.strip(), m.group(2), m.group(3))
            if key in seen:
                continue
            seen.add(key)
            out.append(list(key))
            if len(out) >= MAX_STATE_ATTRIBUTES:
                return out
    return out


_SKIP_TAGS = {"script", "style", "noscript", "svg", "head", "meta", "link", "template", "path"}
_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "strong", "b", "dt", "summary", "button"}


def _wider(doc) -> dict[str, list]:
    """Elements of the wider capture, in document order. Description, ratings and
    shipping are kept as text (outermost: one block, not its parts); "was" and unit
    prices as the specific element (innermost); variant selectors and included or
    accessory lists as HTML, for their quantities and links."""
    found: dict[str, list] = {k: [] for k in (*TEXT_CAPS, *OUTER_CAPS)}
    for el in doc.iter():
        tag = el.tag if isinstance(el.tag, str) else ""
        if not tag or tag in _SKIP_TAGS:
            continue
        if tag in _HEADINGS:
            text = _text(el)
            if len(text) <= 80 and INCLUDED_HEADING.search(text):
                target = el.getnext() if el.getnext() is not None else el.getparent()
                if target is not None:
                    found["included"].append(target)
        if tag in ("del", "s", "strike"):
            found["price_extra"].append(el)
        cid = f"{el.get('class', '')} {el.get('id', '')}"
        itemprop = el.get("itemprop")
        if itemprop == "description":
            found["description"].append(el)
        elif itemprop == "aggregateRating":
            found["ratings"].append(el)
        if not _maybe_hinted(cid) and not (tag == "select" and el.get("name")):
            continue
        if DESCRIPTION_HINT.search(cid):
            found["description"].append(el)
        if RATING_HINT.search(cid):
            found["ratings"].append(el)
        if PRICE_EXTRA_HINT.search(cid):
            found["price_extra"].append(el)
        if SHIPPING_HINT.search(cid):
            found["shipping"].append(el)
        if (tag == "select" and VARIANT_HINT.search(f"{cid} {el.get('name', '')}")) or (
            tag != "select" and tag != "option" and VARIANT_HINT.search(cid)
        ):
            found["variants"].append(el)
        if INCLUDED_HINT.search(cid):
            found["included"].append(el)
    out = {}
    for kind, elements in found.items():
        unique = list(dict.fromkeys(elements))
        out[kind] = _innermost(unique) if kind == "price_extra" else _outermost(unique)
    return out


def _outermost(elements):
    """Drop elements nested in another element of the same list (avoid duplicates)."""
    chosen = set(elements)
    return [el for el in elements if not any(a in chosen for a in el.iterancestors())]


_PAGE_TYPES = re.compile(
    r"(?:^|[/#:\s])(?:WebPage|ItemPage|CollectionPage|WebSite|SearchResultsPage|AboutPage"
    r"|ContactPage|CheckoutPage|ProfilePage|QAPage|FAQPage)(?:\s|$)"
)
_PRODUCT_TYPES = re.compile(
    r"(?:^|[/#:\s])(?:Product|ProductGroup|IndividualProduct|ProductModel|SomeProducts)(?:\s|$)"
)


def _items(elements, prop_attr: str, type_attr: str):
    """The microdata/RDFa items to keep: items that are not another item's property, and
    products even when they are one (a page's mainEntity). A page-type scope (WebPage on
    <body>) holding such an item is left out, so the snippet is the product, not the page;
    nested ones are dropped as duplicates."""
    cands = [
        el
        for el in elements
        if not (el.get(prop_attr) or "").strip() or _PRODUCT_TYPES.search(el.get(type_attr) or "")
    ]
    chosen = set(cands)
    cands = [
        el
        for el in cands
        if not (
            _PAGE_TYPES.search(el.get(type_attr) or "")
            and any(d in chosen for d in el.iterdescendants())
        )
    ]
    return _outermost(cands)


def _innermost(elements):
    """Keep elements that contain no other element of the list (the specific ones)."""
    chosen = set(elements)
    return [el for el in elements if not any(d in chosen for d in el.iterdescendants())]


_PRODUCT = re.compile(r'"@type"\s*:\s*(\[[^\]]*)?"(Product|ProductGroup|Offer|IndividualProduct)"')


def _has_product(out: dict[str, Any]) -> bool:
    if any(_PRODUCT.search(j) for j in out.get("json_ld", [])):
        return True
    for el in out.get("microdata", []) + out.get("rdfa", []):
        if re.search(r"schema\.org/(Product|Offer|IndividualProduct)|typeof=\"[^\"]*Product", el):
            return True
    return False
