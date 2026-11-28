"""Numbers, units, dimensions and masses from shop text, to SI.

Pure functions, no I/O: the same code runs during extraction and in tests, and
re-running it over stored raw evidence gives the same answer for the same
UNITS_VERSION. Bump UNITS_VERSION whenever a result can change.

Numbers: "1.299,00" / "1,299.00" / "1 299" / "12,5" / "12.5". With a single
separator followed by exactly three digits ("1.299", "1,299") the reading
depends on the locale: languages that write the decimal with a comma (German,
French, Spanish, Polish, Russian, ...) group thousands with ".", the others
(English, Japanese, Chinese, Arabic, ...) with ","; callers pass the page language
as `locale` ("de", "de-CH", "pl-PL"). Full-width digits (１２０ｃｍ) and Arabic-Indic
digits (١٢٠) are read as ASCII digits; units are recognised in Latin, Cyrillic,
CJK, Arabic, Hebrew and Thai script.
"""

import re
import unicodedata
from dataclasses import dataclass, field

UNITS_VERSION = "3"  # 3: locales beyond de/en, non-Latin digits and unit words

# Languages that write "12,5" and group thousands with "." (or a space). Swiss
# German and Liechtenstein write "12.5" and "1'299" (see decimal_comma).
DECIMAL_COMMA = frozenset({
    "de", "fr", "es", "it", "pt", "pl", "ru", "uk", "be", "bg", "cs", "sk", "sl", "hr",
    "sr", "bs", "mk", "ro", "hu", "nl", "da", "sv", "nb", "nn", "no", "fi", "et", "lv",
    "lt", "is", "tr", "az", "kk", "ka", "el", "id", "vi", "ca", "gl", "eu", "sq",
})  # fmt: skip
_DOT_REGIONS = {"de-ch", "de-li", "it-ch", "fr-ch"}  # Swiss conventions: 1'299.50


def page_locale(lang: str | None) -> str | None:
    """The page's language tag as callers pass it here: whole, region included
    ("fr-CH", not "fr": Swiss pages write 1'299.50)."""
    tag = (lang or "").strip().lower().replace("_", "-")[:35]
    return tag or None


def decimal_comma(locale: str | None) -> bool:
    """Does the page write decimals with a comma? From its language tag."""
    tag = (locale or "").strip().lower().replace("_", "-")
    if not tag:
        return False
    if tag[:5] in _DOT_REGIONS:
        return False
    return tag.split("-", 1)[0] in DECIMAL_COMMA


# Arabic-Indic and Persian digits, Arabic decimal and thousands separators
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫٬", "01234567890123456789.,")


# Vulgar fractions as " n/d": NFKC alone makes "1½" into "11⁄2" (eleven halves)
_VULGAR = {
    c: f" {n}/{d}"
    for c, n, d in (
        ("½", 1, 2), ("⅓", 1, 3), ("⅔", 2, 3), ("¼", 1, 4), ("¾", 3, 4),
        ("⅛", 1, 8), ("⅜", 3, 8), ("⅝", 5, 8), ("⅞", 7, 8),
    )
}  # fmt: skip
_VULGAR_RE = re.compile("[" + "".join(_VULGAR) + "]")


def normalize(text: str) -> str:
    """Full-width forms to ASCII (NFKC: "１２０ｃｍ" -> "120cm"), non-Latin digits to
    ASCII digits, vulgar fractions to "n/d" ("1½" -> "1 1/2"), right-to-left marks
    removed."""
    # NFKC would turn the inch mark ″ into two primes (= feet), and Hebrew ״ is a quote
    text = text.replace("″", '"').replace("״", '"').replace("׳", "'")
    text = _VULGAR_RE.sub(lambda m: _VULGAR[m.group(0)], text)
    text = unicodedata.normalize("NFKC", text).translate(_DIGITS).replace("⁄", "/")
    return re.sub("[\u200e\u200f\u061c\u202a-\u202e\u2066-\u2069]", "", text)


LENGTH_M = {
    "mm": 0.001,
    "millimeter": 0.001,
    "millimetre": 0.001,
    "cm": 0.01,
    "centimeter": 0.01,
    "centimetre": 0.01,
    "zentimeter": 0.01,
    "dm": 0.1,
    "m": 1.0,
    "meter": 1.0,
    "metre": 1.0,
    "km": 1000.0,
    "in": 0.0254,
    "inch": 0.0254,
    "inches": 0.0254,
    "zoll": 0.0254,
    '"': 0.0254,
    "″": 0.0254,
    "ft": 0.3048,
    "foot": 0.3048,
    "feet": 0.3048,
    "'": 0.3048,
    "′": 0.3048,
    # Cyrillic, CJK, Arabic, Hebrew, Thai
    "мм": 0.001,
    "см": 0.01,
    "м": 1.0,
    "毫米": 0.001,
    "厘米": 0.01,
    "公分": 0.01,
    "公尺": 1.0,
    "米": 1.0,
    "ミリ": 0.001,
    "ミリメートル": 0.001,
    "センチ": 0.01,
    "センチメートル": 0.01,
    "メートル": 1.0,
    "مم": 0.001,
    "ملم": 0.001,
    "سم": 0.01,
    "سنتيمتر": 0.01,
    "م": 1.0,
    "متر": 1.0,
    'מ"מ': 0.001,
    'ס"מ': 0.01,
    "סמ": 0.01,
    "מטר": 1.0,
    "มม.": 0.001,
    "มม": 0.001,
    "ซม.": 0.01,
    "ซม": 0.01,
    "ม.": 1.0,
    "เมตร": 1.0,
}
MASS_KG = {
    "mg": 1e-6,
    "g": 0.001,
    "gr": 0.001,
    "gramm": 0.001,
    "gram": 0.001,
    "grams": 0.001,
    "kg": 1.0,
    "kilo": 1.0,
    "kilogramm": 1.0,
    "kilogram": 1.0,
    "kilograms": 1.0,
    "t": 1000.0,
    "tonne": 1000.0,
    "tonnen": 1000.0,
    "tons": 1000.0,
    "lb": 0.45359237,
    "lbs": 0.45359237,
    "pound": 0.45359237,
    "pounds": 0.45359237,
    "oz": 0.028349523125,
    "ounce": 0.028349523125,
    "ounces": 0.028349523125,
    "мг": 1e-6,
    "г": 0.001,
    "кг": 1.0,
    "т": 1000.0,
    "毫克": 1e-6,
    "克": 0.001,
    "公斤": 1.0,
    "千克": 1.0,
    "グラム": 0.001,
    "キロ": 1.0,
    "キログラム": 1.0,
    "ملغ": 1e-6,
    "جم": 0.001,
    "غ": 0.001,
    "غرام": 0.001,
    "جرام": 0.001,
    "كجم": 1.0,
    "كغ": 1.0,
    "كيلو": 1.0,
    "كيلوغرام": 1.0,
    "كيلوجرام": 1.0,
    "גרם": 0.001,
    'ק"ג': 1.0,
    "קג": 1.0,
    "กรัม": 0.001,
    "กก.": 1.0,
    "กก": 1.0,
}
VOLUME_M3 = {
    "ml": 1e-6,
    "cl": 1e-5,
    "dl": 1e-4,
    "l": 1e-3,
    "liter": 1e-3,
    "litre": 1e-3,
    "ltr": 1e-3,
    "m3": 1.0,
    "m³": 1.0,
    "cbm": 1.0,
    "cm3": 1e-6,
    "cm³": 1e-6,
    "ccm": 1e-6,
    "dm3": 1e-3,
    "dm³": 1e-3,
    "gal": 0.003785411784,
    "gallon": 0.003785411784,
    "мл": 1e-6,
    "л": 1e-3,
    "毫升": 1e-6,
    "升": 1e-3,
    "ミリリットル": 1e-6,
    "リットル": 1e-3,
    "مل": 1e-6,
    "لتر": 1e-3,
    'מ"ל': 1e-6,
    "ליטר": 1e-3,
    "มล.": 1e-6,
    "มล": 1e-6,
    "ลิตร": 1e-3,
}
# UN/CEFACT common codes used by schema.org QuantitativeValue.unitCode
UNIT_CODES = {
    "MMT": ("length", 0.001),
    "CMT": ("length", 0.01),
    "DMT": ("length", 0.1),
    "MTR": ("length", 1.0),
    "INH": ("length", 0.0254),
    "FOT": ("length", 0.3048),
    "GRM": ("mass", 0.001),
    "KGM": ("mass", 1.0),
    "TNE": ("mass", 1000.0),
    "LBR": ("mass", 0.45359237),
    "ONZ": ("mass", 0.028349523125),
    "MLT": ("volume", 1e-6),
    "LTR": ("volume", 1e-3),
    "MTQ": ("volume", 1.0),
    "CMQ": ("volume", 1e-6),
}

# Digits with "." / "," inside, or thousands grouped by (thin) spaces or apostrophes:
# "1 299,50", "1'299.50". A space only groups exactly three digits, so lists such
# as "20, 25, 30 cm" stay separate numbers.
_NUM = r"\d{1,3}(?:[ \u00a0\u202f\u2009'’]\d{3})+(?:[.,]\d+)?(?![\d.,])|\d[\d.,]*\d|\d"
# Quantities may also be fractions: "1/2 in", "1 1/2 inch", "1-3/4\"", "½ kg". Only
# the usual fraction denominators, numerator below it: "20/30 cm" (two sizes) and
# dates are not fractions. Prices never are (parse_number).
_FRAC = r"(?<![\d/.,])(?:(\d+)[ \u00a0-]+)?([1-9]\d?)/(2|3|4|8|16|32|64)(?![\d/])"
_QNUM = rf"{_FRAC}|{_NUM}"
_QNUM_GROUPS = 3  # capture groups inside _QNUM (all in _FRAC)


def _quantity_number(raw: str, locale: str | None) -> float | None:
    m = re.fullmatch(_FRAC, raw.strip())
    if m is None:
        return parse_number(raw, locale)
    whole, num, den = int(m.group(1) or 0), int(m.group(2)), int(m.group(3))
    return whole + num / den if num < den else None


def parse_number(text: str, locale: str | None = None) -> float | None:
    """'1.299,50' -> 1299.5; '1,299.50' -> 1299.5; '12,5' -> 12.5; None if no number."""
    m = re.search(_NUM, normalize(text))
    if not m:
        return None
    s = re.sub(r"['’ \u00a0\u202f\u2009]", "", m.group(0))  # spaces, apostrophes
    commas, dots = s.count(","), s.count(".")
    if commas and dots:
        dec = "," if s.rfind(",") > s.rfind(".") else "."
        s = s.replace("." if dec == "," else ",", "").replace(dec, ".")
    elif commas or dots:
        sep = "," if commas else "."
        n = commas or dots
        tail = s.rsplit(sep, 1)[1]
        if n > 1:
            s = s.replace(sep, "")  # several: thousands separators
        elif len(tail) == 3 and len(s.split(sep)[0]) <= 3 and s.split(sep)[0] != "0":
            # ("0.250" is a decimal in every locale: no thousands group starts with 0)
            # "1.299" / "1,299": ambiguous; the locale decides which one groups thousands
            thousands = "." if decimal_comma(locale) else ","
            s = s.replace(sep, "") if sep == thousands else s.replace(sep, ".")
        else:
            s = s.replace(sep, ".")
    try:
        return float(s)
    except ValueError:
        return None


@dataclass(frozen=True)
class Quantity:
    kind: str  # length | mass | volume
    value: float  # SI: m, kg, m³
    raw: str
    unit: str


def _unit_table(kind: str) -> dict[str, float]:
    return {"length": LENGTH_M, "mass": MASS_KG, "volume": VOLUME_M3}[kind]


def _unit_pattern(kind: str) -> str:
    units = sorted(_unit_table(kind), key=len, reverse=True)
    return "|".join(re.escape(u) for u in units)


def parse_quantity(text: str, kind: str, locale: str | None = None) -> Quantity | None:
    """First '<number> <unit>' of the given kind, e.g. '12,5 kg' -> 12.5 kg."""
    pattern = rf"({_QNUM})\s*({_unit_pattern(kind)})(?![^\W\d_])"
    m = re.search(pattern, normalize(text), re.I)
    if not m:
        return None
    value = _quantity_number(m.group(1), locale)
    if value is None:
        return None
    unit = m.group(2 + _QNUM_GROUPS).lower()
    return Quantity(kind, value * _unit_table(kind)[unit], m.group(0), unit)


@dataclass(frozen=True)
class Dimensions:
    a: float  # m, sorted a >= b >= c
    b: float | None
    c: float | None
    raw: str
    unit: str
    labels: tuple[str, ...] = field(default=())  # e.g. ("B", "H", "T") in the source order

    @property
    def values(self) -> tuple[float, ...]:
        return tuple(v for v in (self.a, self.b, self.c) if v is not None)


_SEP = r"\s*[x×*X]\s*"
_L = r"([A-ZÄÖÜa-zäöü])"
# "B×H×T:", "(B x H x T):", "L/B/H =" : the axis letters in source order
_LABELS = re.compile(rf"\(?\s*\b{_L}\s*[x×*X/]\s*{_L}(?:\s*[x×*X/]\s*{_L})?\b\s*\)?\s*[:=]")


def parse_dimensions(text: str, locale: str | None = None) -> Dimensions | None:
    """'120 x 80 x 45 cm', '120×80×45cm', '1,2 m x 80 cm', 'B×H×T: 120×80×45 cm'."""
    units = _unit_pattern("length")
    num_unit = rf"({_QNUM})\s*({units})?"
    text = normalize(text)
    m = re.search(rf"{num_unit}{_SEP}{num_unit}(?:{_SEP}{num_unit})?(?![^\W\d_])", text, re.I)
    if not m:
        return None
    step = 2 + _QNUM_GROUPS  # number, its fraction parts, unit
    nums = [m.group(1 + i * step) for i in range(3)]
    unit_groups = [m.group(2 + _QNUM_GROUPS + i * step) for i in range(3)]
    trailing = next((u for u in reversed(unit_groups) if u), None)
    if trailing is None:
        return None  # dimensions without any unit are too risky to guess
    values = []
    for n, u in zip(nums, unit_groups, strict=True):
        if n is None:
            continue
        v = _quantity_number(n, locale)
        if v is None:
            return None
        values.append(v * LENGTH_M[(u or trailing).lower()])
    values.sort(reverse=True)
    labels = ()
    lm = _LABELS.search(text)
    if lm:
        labels = tuple(g.upper() for g in lm.groups() if g)
    padded = values + [None] * (3 - len(values))
    return Dimensions(padded[0], padded[1], padded[2], m.group(0), trailing.lower(), labels)


# --- what a value describes ------------------------------------------------------------

PACKAGE_WORDS = re.compile(
    r"verpack|paket|karton|versand|lieferung|package|packag|shipping|carton|parcel|box\b|"
    # fr es it pt pl ru; ja zh ar he ko th
    r"emballage|colis|embalaje|paquete|imballo|imballaggio|confezione|embalagem|"
    r"opakowani|paczk|упаков|коробк|梱包|パッケージ|包装|箱|تغليف|عبوة|طرد|אריזה|포장|บรรจุ",
    re.I,
)
PRODUCT_WORDS = re.compile(
    r"\bprodukt|\bartikel|aufgebaut|montiert|assembled|\bproduct\b|\bitem\b|\bnetto\b", re.I
)
NET_WORDS = re.compile(
    r"netto|\bnet\b|eigengewicht|leergewicht|\bneto\b|нетто|正味|净重|صافي", re.I
)
GROSS_WORDS = re.compile(
    r"brutto|gross|gesamtgewicht|versandgewicht|shipping weight|\bbruto\b|брутто|総重量|毛重|"
    r"إجمالي",
    re.I,
)


# "Gewicht ohne Verpackung", "Maße (unverpackt)", "weight without packaging"
# ... and "Poids sans emballage", "Peso sin embalaje", "Waga bez opakowania", "Вес без
# упаковки", "不含包装", "梱包なし", "بدون تغليف", "ללא אריזה"
NOT_PACKAGED = re.compile(
    r"unverpackt|\b(?:ohne|without|excl\.?|exkl\.?|excluding|not including|sans|hors|sin|sem|"
    r"senza|bez|без|zonder|utan|uten|ilman)\s+(?:\w+\s+)?"
    r"(?:verpack|packag|karton|carton|box|emballage|embalaje|embalagem|imballo|imballaggio|"
    r"confezione|opakowani|упаков|verpakking|förpackning|emballasje|pakkau)|"
    r"(?:不含|无|無)包装|(?:梱包|包装)なし|بدون\s*(?:تغليف|عبوة)|ללא\s*אריזה",
    re.I,
)


def basis_of(label: str) -> str:
    """'product' | 'package' | 'unknown' from a label such as 'Paketmaße'."""
    if NOT_PACKAGED.search(label):
        return "product"
    if PACKAGE_WORDS.search(label):
        return "package"
    if PRODUCT_WORDS.search(label):
        return "product"
    return "unknown"


def net_or_gross(label: str) -> str | None:
    if GROSS_WORDS.search(label):
        return "gross"
    if NET_WORDS.search(label):
        return "net"
    return None


# --- single axes from labelled values ----------------------------------------------------

AXIS_WORDS = {
    "width": re.compile(
        r"\bbreite\b|\bwidth\b|\bbreit\b|\blargeur\b|\bancho\b|\banchura\b|\blarghezza\b|\blargura\b|\bszeroko|\bширин|\bbredde\b|\bbredd\b|\bleveys\b|\bšířk|\bbreedte\b|幅|宽|寬|عرض|רוחב|너비|폭|ความกว้าง|^b$",
        re.I,
    ),
    "height": re.compile(
        r"\bhöhe\b|\bhoehe\b|\bheight\b|\bhoch\b|\bhauteur\b|\baltura\b|\balto\b|\baltezza\b|\bwysoko|\bвысот|\bhöjd\b|\bhøyde\b|\bkorkeus\b|\bvýšk|\bhoogte\b|高さ|高度|高|ارتفاع|גובה|높이|ความสูง|^h$",
        re.I,
    ),
    "depth": re.compile(
        r"\btiefe\b|\bdepth\b|\btief\b|\bprofondeur\b|\bprofundidad\b|\bfondo\b|\bprofondità\b|\bprofundidade\b|\bgłęboko|\bглубин|\bdjup\b|\bdybde\b|\bsyvyys\b|\bhloubk|\bdiepte\b|奥行|深度|深|عمق|עומק|깊이|ความลึก|^t$|^d$",
        re.I,
    ),
    "length": re.compile(
        r"\blänge\b|\blaenge\b|\blength\b|\blang\b|\blongueur\b|\blongitud\b|\blargo\b|\blunghezza\b|\bcomprimento\b|\bdługo|\bдлин|\blängd\b|\blengde\b|\bpituus\b|\bdélk|\blengte\b|長さ|长度|長度|长|長|طول|אורך|길이|ความยาว|^l$",
        re.I,
    ),
    "diameter": re.compile(
        r"durchmesser|diameter|\bdiamètre\b|\bdiámetro\b|\bdiametro\b|\bdiâmetro\b|\bśrednic|\bдиаметр|ø|⌀|直径|直徑|قطر|קוטר|지름|직경|เส้นผ่า",
        re.I,
    ),
    "thickness": re.compile(
        r"\bstärke\b|\bdicke\b|thickness|\bépaisseur\b|\bespesor\b|\bspessore\b|\bespessura\b|\bgrubo|\bтолщин|厚さ|厚度|厚|سمك|עובי|두께|ความหนา",
        re.I,
    ),
}


def axis_of(label: str) -> str | None:
    for axis, pattern in AXIS_WORDS.items():
        if pattern.search(label.strip()):
            return axis
    return None
