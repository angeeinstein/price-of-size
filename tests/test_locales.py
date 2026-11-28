"""Numbers, units and labels beyond German and English."""

import pytest

from pos_shared import units
from pos_shared.extract import spectext


@pytest.mark.parametrize(
    ("text", "locale", "expected"),
    [
        ("1.299", "de", 1299.0),
        ("1.299", "pl-PL", 1299.0),  # Polish, Spanish, French ... group with "."
        ("1.299", "es", 1299.0),
        ("1.299", "ru", 1299.0),
        ("1.299", "en-US", 1.299),
        ("1.299", "ja-JP", 1.299),
        ("1.299", "de-CH", 1.299),  # Swiss German writes 12.5 and 1'299
        ("1'299.50", "de-CH", 1299.5),
        ("1,299", "en", 1299.0),
        ("1,299", "fr", 1.299),
        ("12,5", "ja", 12.5),  # unambiguous either way
        ("１２０", None, 120.0),  # full-width
        ("١٢٠٫٥", "ar", 120.5),  # Arabic-Indic digits and decimal separator
        ("۱۲۰", "fa", 120.0),  # Persian digits
    ],
)
def test_numbers_by_locale(text, locale, expected):
    assert units.parse_number(text, locale) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("text", "kind", "value"),
    [
        ("120 см", "length", 1.2),
        ("5 кг", "mass", 5.0),
        ("80厘米", "length", 0.8),
        ("2公斤", "mass", 2.0),
        ("45センチ", "length", 0.45),
        ("1.5リットル", "volume", 0.0015),
        ("١٢٠ سم", "length", 1.2),
        ("3 كجم", "mass", 3.0),
        ('40 ס"מ', "length", 0.4),
        ("12 ซม.", "length", 0.12),
        ("500 กรัม", "mass", 0.5),
        ("１２０ｃｍ", "length", 1.2),
        ("10″", "length", 0.254),  # the inch mark survives normalisation
    ],
)
def test_units_in_other_scripts(text, kind, value):
    q = units.parse_quantity(text, kind)
    assert q is not None and q.value == pytest.approx(value)


def test_a_unit_letter_followed_by_a_word_is_not_a_unit():
    assert units.parse_quantity("2 مقعد", "length") is None  # "2 seats", not 2 m
    assert units.parse_quantity("3 мешка", "length") is None


def test_dimensions_with_rtl_marks_and_arabic_units():
    d = units.parse_dimensions("‎81x37x201 سم‏")
    assert d and (d.a, d.b, d.c) == pytest.approx((2.01, 0.81, 0.37))


@pytest.mark.parametrize(
    ("pairs", "a", "mass"),
    [
        ([("幅", "80 cm"), ("奥行き", "40 cm"), ("高さ", "120 cm"), ("重量", "12 kg")], 1.2, 12),
        (
            [("العرض", "80 سم"), ("العمق", "40 سم"), ("الارتفاع", "120 سم"), ("الوزن", "12 كجم")],
            1.2,
            12,
        ),
        (
            [
                ("Szerokość", "80 cm"),
                ("Głębokość", "40 cm"),
                ("Wysokość", "120 cm"),
                ("Waga", "12 kg"),
            ],
            1.2,
            12,
        ),
        (
            [("Ширина", "80 см"), ("Глубина", "40 см"), ("Высота", "120 см"), ("Вес", "12 кг")],
            1.2,
            12,
        ),
        (
            [
                ("Largeur", "80 cm"),
                ("Profondeur", "40 cm"),
                ("Hauteur", "120 cm"),
                ("Poids", "12 kg"),
            ],
            1.2,
            12,
        ),
        ([("宽", "80厘米"), ("深", "40厘米"), ("高", "120厘米"), ("重量", "12公斤")], 1.2, 12),
    ],
)
def test_spec_labels_in_other_languages(pairs, a, mass):
    ms = spectext.measurements(pairs, None)
    assert len(ms) == 1
    m = ms[0]
    assert m.a_m == pytest.approx(a) and m.mass_kg == pytest.approx(mass)
    assert (m.b_m, m.c_m) == pytest.approx((0.8, 0.4))


def test_package_and_gross_words_in_other_languages():
    assert units.basis_of("Opakowanie") == "package"
    assert units.basis_of("梱包サイズ") == "package"
    assert units.basis_of("أبعاد العبوة") == "package"
    assert units.net_or_gross("Вес брутто") == "gross"
    assert units.net_or_gross("正味重量") == "net"


@pytest.mark.parametrize(
    "label",
    [
        "Poids sans emballage",
        "Peso sin embalaje",
        "Peso sem embalagem",
        "Waga bez opakowania",
        "Вес без упаковки",
        "重量（不含包装）",
        "梱包なし重量",
        "الوزن بدون تغليف",
        "משקל ללא אריזה",
    ],
)
def test_weight_without_packaging_is_the_product(label):
    assert units.basis_of(label) == "product"


@pytest.mark.parametrize(
    "pairs",
    [
        [("Peso máximo soportado", "150 kg"), ("Peso", "12 kg")],
        [("Charge maximale", "150 kg"), ("Poids", "12 kg")],
        [("Nośność", "150 kg"), ("Waga", "12 kg")],
        [("Максимальная нагрузка", "150 кг"), ("Вес", "12 кг")],
        [("耐荷重", "150 kg"), ("重量", "12 kg")],
    ],
)
def test_load_limits_are_not_the_weight(pairs):
    (m,) = spectext.measurements(pairs, None)
    assert m.mass_kg == pytest.approx(12)


def test_german_compound_diameters_still_count():
    (m,) = spectext.measurements([("Außendurchmesser", "80 cm"), ("Höhe", "40 cm")], "de")
    assert (m.a_m, m.b_m) == pytest.approx((0.8, 0.4))


@pytest.mark.parametrize(
    ("text", "kind", "value"),
    [
        ("½ kg", "mass", 0.5),
        ("1½ inches", "length", 1.5 * 0.0254),
        ("1 1/2 inch", "length", 1.5 * 0.0254),
        ('1-3/4"', "length", 1.75 * 0.0254),
        ("3/4 l", "volume", 0.75e-3),
        ("１¼ｉｎ", "length", 1.25 * 0.0254),
    ],
)
def test_fractions_are_values_not_denominators(text, kind, value):
    q = units.parse_quantity(text, kind, "en")
    assert q is not None and q.value == pytest.approx(value)


def test_fraction_like_pairs_are_not_fractions():
    assert units.parse_quantity("5/4 in", "length") is None  # improper: not a measurement
    assert units.parse_quantity("Ø 20/30 cm", "length", "de").value == pytest.approx(0.3)


def test_fractional_dimensions():
    d = units.parse_dimensions("1 1/2 x 3 1/2 x 8 in", "en")
    assert d.values == pytest.approx((8 * 0.0254, 3.5 * 0.0254, 1.5 * 0.0254))


@pytest.mark.parametrize("label", ["Gesamtmasse", "Nettomasse", "Bruttomasse", "Masse"])
def test_german_compound_mass_labels(label):
    found = spectext.measurements([(label, "12 kg")], "de")
    assert [m.mass_kg for m in found] == [pytest.approx(12)]


@pytest.mark.parametrize(("lang", "kg"), [("fr-CH", 1.299), ("fr-FR", 1299), ("de_CH", 1.299)])
def test_extraction_keeps_the_region_of_the_page_language(lang, kg):
    from pos_shared.extract.pipeline import extract_evidence

    dl = "<dl><dt>Poids</dt><dd>1.299 kg</dd></dl>"
    ex = extract_evidence({"snippets": {"lang": lang, "definition_lists": [dl]}})
    assert [m.mass_kg for m in ex.measurements] == [pytest.approx(kg)]
