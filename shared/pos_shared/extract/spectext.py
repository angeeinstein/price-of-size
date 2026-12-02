"""Tier 3: spec tables and spec text -> label/value pairs -> size candidates.

Handles labels in German, English and about 15 more languages (Latin, Cyrillic,
CJK, Arabic, Hebrew, Thai script), decimal comma vs point by locale, mm/cm/m/inch,
g/kg/lb/oz and their local spellings, net/gross and product/package wording (see
pos_shared.units).
"""

import math
import re
from collections import defaultdict

from lxml import html as lxml_html

from pos_shared import units
from pos_shared.extract.model import MeasurementCandidate

# German and English first, then fr es it pt pl ru nl sv no fi cs, then ja zh ar he ko th
MASS_LABEL = re.compile(
    # "masse" without a leading boundary: "Gesamtmasse", "Nettomasse", "Bruttomasse"
    r"gewicht|weight|masse\b|\bmass\b|\bpoids\b|\bpeso\b|\bwaga\b|\bvikt\b|\bvekt\b|"
    r"\bpaino\b|\bhmotnost\b|вес|масса|重さ|重量|وزن|משקל|무게|중량|น้ำหนัก",
    re.I,
)
VOLUME_LABEL = re.compile(
    r"inhalt|volumen|fassungsverm|füllmenge|capacity|volume\b|contenance|capacidad|capacità|pojemno|объём|объем|容量|容積|سعة|נפח|용량|ความจุ",
    re.I,
)
DIMENSION_LABEL = re.compile(
    r"maße|masse\b|abmessung|dimension|größe\b|size\b|format|dimensions|medidas|dimensiones|dimensioni|dimensões|wymiar|размер|寸法|サイズ|尺寸|規格|规格|أبعاد|مقاس|מידות|크기|치수|ขนาด",
    re.I,
)
# What a thing can carry, not what it weighs: "Max. Benutzergewicht", "Tragkraft",
# "Belastbarkeit", "max. weight capacity", "zulässiges Gesamtgewicht", "payload".
LOAD_LABEL = re.compile(
    r"benutzer|belastbar|belastung|trag(?:kraft|last|fähig|faehig)|capacity|\bm[aá]x|zulässig|"
    r"zulaessig|payload|\bload\b|nutzlast|zuladung|"
    # fr es it pt pl ru; ja zh ar he ko th: "Peso máximo soportado", "Charge maximale"
    r"\bcharge\b|soporta|carga\b|portata|carico|suporta|nośno|obciąż|нагрузк|грузоподъ|"
    r"耐荷重|最大荷重|承重|负荷|負荷|حمولة|أقصى|עומס|하중|รับน้ำหนัก",
    re.I,
)
# Elements that end a line of text (lxml's text_content() drops the boundary).
LINE_BREAKS = {"br", "li", "p", "div", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "dt", "dd"}
MAX_PAIRS = 400


def pairs_from_html(fragments: list[str]) -> list[tuple[str, str]]:
    """Label/value pairs from table rows, definition lists and 'Label: value' lines."""
    out: list[tuple[str, str]] = []
    for frag in fragments:
        try:
            root = lxml_html.fragment_fromstring(frag, create_parent="div")
        except Exception:  # noqa: BLE001 - broken markup: skip this fragment
            continue
        for tr in root.iter("tr"):
            cells = [" ".join(c.text_content().split()) for c in tr if c.tag in ("th", "td")]
            if len(cells) >= 2 and cells[0] and cells[1]:
                out.append((cells[0].rstrip(":"), " ".join(cells[1:])))
        for dl in root.iter("dl"):
            label = None
            for el in dl:
                if el.tag == "dt":
                    label = " ".join(el.text_content().split()).rstrip(":")
                elif el.tag == "dd" and label:
                    out.append((label, " ".join(el.text_content().split())))
                    label = None
        if not root.findall(".//tr") and not root.findall(".//dl"):
            for el in root.iter():
                if el.tag in LINE_BREAKS and el is not root:
                    el.tail = "\n" + (el.tail or "")
            text = root.text_content()
            for line in re.split(r"[\n;•|]", text):
                if ":" in line:
                    label, _, value = line.partition(":")
                    if 0 < len(label.strip()) <= 60 and value.strip():
                        out.append((label.strip(), value.strip()))
        if len(out) >= MAX_PAIRS:
            break
    return out[:MAX_PAIRS]


def measurements(pairs: list[tuple[str, str]], locale: str | None) -> list[MeasurementCandidate]:
    """Group sizes by what they describe (product / package / unknown)."""
    groups: dict[str, MeasurementCandidate] = {}
    axes: dict[str, dict[str, float]] = defaultdict(dict)

    def group(label: str) -> MeasurementCandidate:
        basis = units.basis_of(label)
        if basis not in groups:
            groups[basis] = MeasurementCandidate(
                basis=basis,
                basis_method="labelled" if basis != "unknown" else "parser_rule",
                method="spec_table",
                confidence=0.85 if basis != "unknown" else 0.7,
            )
        return groups[basis]

    for label, value in pairs:
        if LOAD_LABEL.search(label) and not DIMENSION_LABEL.search(label):
            continue
        if MASS_LABEL.search(label):
            q = units.parse_quantity(value, "mass", locale)
            if q:
                g = group(label)
                ng = units.net_or_gross(label)
                # keep the first mass per group; a gross mass never replaces a net one
                if g.mass_kg is None or (ng == "net" and g.net_or_gross != "net"):
                    g.mass_kg, g.net_or_gross = q.value, ng
                    g.raw[label] = value
                continue
            # no mass: Swiss "Masse" means dimensions (Maße); fall through
        if VOLUME_LABEL.search(label):
            q = units.parse_quantity(value, "volume", locale)
            if q:
                g = group(label)
                g.true_volume_m3 = g.true_volume_m3 or q.value
                g.raw[label] = value
                continue
            # "Inhalt in Kilogramm: 7 kg", "Inhalt: 315 g": the content's net mass
            q = units.parse_quantity(value, "mass", locale)
            if q and not LOAD_LABEL.search(label):
                g = group(label)
                if g.mass_kg is None:
                    g.mass_kg, g.net_or_gross = q.value, "net"
                    g.raw[label] = value
                continue
        dims = units.parse_dimensions(value, locale)
        if dims and (DIMENSION_LABEL.search(label) or units.basis_of(label) != "unknown"):
            g = group(label)
            if g.a_m is None:
                g.a_m, g.b_m, g.c_m = dims.a, dims.b, dims.c
                g.raw[label] = value
            continue
        axis = units.axis_of(label)
        if axis:
            q = units.parse_quantity(value, "length", locale)
            if q:
                basis = units.basis_of(label)
                axes[basis].setdefault(axis, q.value)
                group(label).raw[label] = value

    for basis, found in axes.items():
        g = groups[basis]
        if g.a_m is not None:
            continue  # a full dimension string wins over single axes
        values = sorted(found.values(), reverse=True)[:3]
        values += [None] * (3 - len(values))
        g.a_m, g.b_m, g.c_m = values
    return [g for g in groups.values() if g.has_size]


# --- sizes in the title ------------------------------------------------------------
# A weak source: used when the page gives no size at all, and as a check of the ones
# it does give (a spec table saying 5.8 m for a "Blumentopf Durchmesser 60 cm").
TITLE_DIAMETER = re.compile(
    r"(?:Ø|⌀|\bdurchmesser\b|\bdiameter\b|\bdiam\.)\s*:?\s*(?:ca\.?\s*|von\s*)?"
    r"(\d+(?:[.,]\d+)?\s*(?:mm|cm|m)\b)",
    re.I,
)
# the whole number, thousands groups included ("Brot 1 250 g" is 1.25 kg, not 250 g)
TITLE_MASS = re.compile(
    r"(?<![\w.,/])(\d{1,3}(?:[ \u00a0\u202f.]\d{3})+(?:,\d+)?|\d+(?:[.,]\d+)?)\s*(kg|g)\b(?!\s*/)",
    re.I,
)
# "bis 150 kg", "60 kg belastbar", "max. 85 kg": what it carries, not what it weighs
TITLE_LOAD = re.compile(
    r"\bbis\b|\bmax|\bup to\b|belastbar|belastung|trag(?:kraft|last|fähig)|"
    r"\bload|capacity|nutzlast|zuladung|benutzer",
    re.I,
)
TITLE_CONFIDENCE = 0.5
# "Joghurt 10 x 100 g", "12x Glasflaschen", "2 Stück", "6er Set": a mass in such a
# title is often per unit; it is neither used nor compared
TITLE_PACK = re.compile(
    r"\b\d+\s*[x×]\s*\d+(?:[.,]\d+)?\s*(?:g|kg|ml|l)\b|(?:^|\s)\d+\s*[x×](?=\s|$)|"
    r"\b\d+\s*(?:er|stk\.?|stück|pcs|pack|tlg\.?|teilig)\b|\bset\b|\bpack\b",
    re.I,
)


def _title_dimensions(text: str, locale: str | None):
    """Dimensions in a title, not glued to a model code: in "Gerätehaus A6 260x260x218
    cm" the "6 260" would read as one grouped number (62.6 m)."""
    pos = 0
    for _ in range(5):
        dims = units.parse_dimensions(text[pos:], locale)
        if dims is None:
            return None
        at = text.find(dims.raw, pos)
        before = text[at - 1] if at > 0 else ""
        # model codes are Latin letters and digits; CJK titles run the size into the
        # name without a space ("テーブル120×80×45cm"), which is no model code
        if not (before.isascii() and before.isalnum()):
            return dims
        pos = at + 1  # starts inside a word: look again from the next character
    return None


def title_measurement(title: str | None, locale: str | None) -> MeasurementCandidate | None:
    if not title:
        return None
    text = " ".join(title.split())[:300]
    cand = MeasurementCandidate(
        basis="unknown", basis_method="heuristic", method="title", confidence=TITLE_CONFIDENCE
    )
    dims = _title_dimensions(text, locale)
    if dims:
        cand.a_m, cand.b_m, cand.c_m = dims.a, dims.b, dims.c
        cand.raw["title_dimensions"] = dims.raw
    else:
        dm = TITLE_DIAMETER.search(text)
        q = units.parse_quantity(dm.group(1), "length", locale) if dm else None
        if q and q.value <= TITLE_MAX_DIAMETER_M:
            cand.a_m = q.value
            cand.raw["title_diameter"] = dm.group(1)
    for mm in [] if TITLE_PACK.search(text) else TITLE_MASS.finditer(text):
        around = text[max(0, mm.start() - 20) : mm.end() + 15]
        if TITLE_LOAD.search(around):
            continue
        q = units.parse_quantity(mm.group(0), "mass", locale)
        if q:
            cand.mass_kg = q.value
            cand.raw["title_mass"] = mm.group(0)
            break
    return cand if cand.has_size else None


def _power_of_ten_apart(a: float | None, b: float | None, min_exponent: int = 1) -> bool:
    """A factor of about 10**k (k >= min_exponent) between two values: a unit slip."""
    if not a or not b or a <= 0 or b <= 0:
        return False
    exponent = math.log10(max(a, b) / min(a, b))
    k = round(exponent)
    return k >= min_exponent and abs(exponent - k) < 0.12


# Lengths slip by 10 (mm/cm), 100 (cm/m) or 1000 (mm/m); masses by 1000 (g/kg) or more.
# A factor of 10 or 100 between a title's mass and the page's is a coincidence: the
# title's number is often a load ("Lenkrolle Ø 80 mm 50 kg", "Schirmständer 150 kg").
MASS_SLIP_MIN_EXPONENT = 3
TITLE_MAX_DIAMETER_M = 10.0  # "Haftscheibe Ø 125 m" means mm: a typo, not a size


def check_against_title(
    cands: list[MeasurementCandidate], title: MeasurementCandidate | None
) -> list[MeasurementCandidate]:
    """Flag candidates a power of ten away from the title's size (`conflicts_title`);
    the title's own candidate when the page gives no size of the product, or fewer
    dimensions than the title."""
    if title is None:
        return []
    own = [c for c in cands if c.basis != "package" and c.has_size]
    title_axes = [v for v in (title.a_m, title.b_m, title.c_m) if v]
    for c in own:
        axes = [v for v in (c.a_m, c.b_m, c.c_m) if v]
        # Axes of unknown rank on either side ("Breite: 10 cm" of a "100 x 10 x 5 cm"
        # board, a diameter of a 1 m pipe): a slip only when no axis matches any of
        # the title's, every one a power of ten off
        # a diameter alone may be any axis: compared only with a page giving two or
        # more ("Rundstab 1900 mm ⌀ 20 mm" with "Länge 1.9 m" is no slip)
        comparable = len(axes) >= 2 or "title_diameter" not in title.raw
        size_slip = (
            comparable
            and bool(axes and title_axes)
            and all(_power_of_ten_apart(v, t) for v in axes for t in title_axes)
        )
        mass_slip = _power_of_ten_apart(c.mass_kg, title.mass_kg, MASS_SLIP_MIN_EXPONENT)
        if size_slip or mass_slip:
            c.flags.append("conflicts_title")
    title_dims = sum(v is not None for v in (title.a_m, title.b_m, title.c_m))
    best_dims = max((sum(v is not None for v in (c.a_m, c.b_m, c.c_m)) for c in own), default=0)
    if not own or title_dims > best_dims:
        return [title]
    return []
