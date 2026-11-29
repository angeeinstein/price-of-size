"""Tier 2: schema.org microdata and RDFa, read as JSON-LD.

Some shops mark their product up in the HTML itself (`itemscope itemtype=".../Product"`,
`itemprop="price"`, or RDFa `typeof="schema:Product" property="price"`) instead of a
JSON-LD script. The worker keeps those elements as snippets (`microdata`, `rdfa`);
here each item becomes the JSON-LD object it describes, following the W3C
"microdata to JSON" conversion, so the JSON-LD tier reads it with all its rules
(offers, prices, sizes, additionalProperty) instead of a second copy of them.

Values: a nested item becomes an object; otherwise `content` (shops put the machine
value there: `<span itemprop="price" content="12.99">12,99 €</span>`), then the
element's own attribute (meta content, a/link href, img src, time datetime, data value),
then its text. Untrusted input: element and depth counts are capped.
"""

import re
from typing import Any

from lxml import etree, html

MAX_NODES = 5000  # elements looked at per fragment
MAX_DEPTH = 40
MAX_VALUE_CHARS = 5000

_URL_ATTR = {
    "a": "href", "area": "href", "link": "href",
    "img": "src", "audio": "src", "embed": "src", "iframe": "src", "source": "src",
    "track": "src", "video": "src", "object": "data",
}  # fmt: skip
_SPACE = re.compile(r"\s+")


class _Syntax:
    def __init__(self, item_attr: str, prop_attr: str, type_attr: str):
        self.item_attr, self.prop_attr, self.type_attr = item_attr, prop_attr, type_attr

    def is_item(self, el) -> bool:
        return el.get(self.item_attr) is not None


MICRODATA = _Syntax("itemscope", "itemprop", "itemtype")
RDFA = _Syntax("typeof", "property", "typeof")


def _local(name: str) -> str:
    """`http://schema.org/Product`, `schema:price`, `Product` -> the last part."""
    name = name.strip()
    for sep in ("#", "/", ":"):
        if sep in name:
            name = name.rsplit(sep, 1)[-1]
    return name


def _literal(el) -> str:
    content = el.get("content")
    if content is not None:
        return content.strip()[:MAX_VALUE_CHARS]
    tag = el.tag.lower() if isinstance(el.tag, str) else ""
    if tag in _URL_ATTR and el.get(_URL_ATTR[tag]):
        return el.get(_URL_ATTR[tag]).strip()[:MAX_VALUE_CHARS]
    if tag == "time" and el.get("datetime"):
        return el.get("datetime").strip()
    if tag in ("data", "meter") and el.get("value") is not None:
        return el.get("value").strip()
    return _SPACE.sub(" ", el.text_content()).strip()[:MAX_VALUE_CHARS]


class _Walk:
    def __init__(self, syntax: _Syntax):
        self.s = syntax
        self.nodes = 0

    def item(self, el, depth: int = 0) -> dict[str, Any]:
        types = [_local(t) for t in (el.get(self.s.type_attr) or "").split() if t.strip()]
        obj: dict[str, Any] = {"@type": types[0] if len(types) == 1 else types} if types else {}
        if depth < MAX_DEPTH:
            self._props(el, obj, depth)
        return obj

    def _props(self, el, obj: dict[str, Any], depth: int) -> None:
        for child in el:
            if not isinstance(child.tag, str):  # comments, processing instructions
                continue
            self.nodes += 1
            if self.nodes > MAX_NODES:
                return
            names = [_local(n) for n in (child.get(self.s.prop_attr) or "").split() if n.strip()]
            if self.s.is_item(child):
                if names:  # a nested item belongs to this one; its own props are its own
                    value: Any = self.item(child, depth + 1)
                    for n in names:
                        _add(obj, n, value)
                continue  # an item without a property is another top-level item
            if names:
                value = _literal(child)
                for n in names:
                    _add(obj, n, value)
            self._props(child, obj, depth + 1)  # deeper properties still belong here


def _add(obj: dict[str, Any], name: str, value: Any) -> None:
    if not name or name.startswith("@"):
        return
    if name in obj:
        prev = obj[name]
        obj[name] = [*prev, value] if isinstance(prev, list) else [prev, value]
    else:
        obj[name] = value


def items(fragments: list[str], syntax: _Syntax) -> list[dict[str, Any]]:
    """The independent items of the captured fragments, as JSON-LD objects: those not
    inside another item, and those inside one without being its property (a Product
    scope within a WebPage scope is its own item, not part of the page)."""
    out: list[dict[str, Any]] = []
    for frag in fragments:
        if not isinstance(frag, str) or not frag.strip():
            continue
        try:
            root = html.fragment_fromstring(frag, create_parent="div")
        except (etree.ParserError, ValueError):
            continue
        walk = _Walk(syntax)
        tops = [el for el in root.iter() if isinstance(el.tag, str) and syntax.is_item(el)]
        for el in tops:
            if (el.get(syntax.prop_attr) or "").strip() == "":
                out.append(walk.item(el))  # no property of anything: its own item
                continue
            # a property item: only kept when no item of the fragment holds it
            parent = el.getparent()
            nested = False
            while parent is not None and parent is not root:
                if syntax.is_item(parent):
                    nested = True
                    break
                parent = parent.getparent()
            if not nested:
                out.append(walk.item(el))
    return out
