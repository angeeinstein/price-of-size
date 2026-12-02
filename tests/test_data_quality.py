"""Sizes the shops hide or get wrong: attributes in packed state (Lagerhaus), sizes in
titles, and the checks that catch unit slips (OBI marketplace sellers)."""

import pytest

from pos_coordinator.derive import stage
from pos_shared.extract import spectext
from pos_shared.extract.model import MeasurementCandidate
from pos_shared.extract.pipeline import extract_evidence
from pos_worker.fetch import snippets

# Lagerhaus: one product's attributes in a packed cache, strings side by side
PACKED = (
    "<html lang='de-AT'><head><title>Dachpappenstifte verzinkt 25x30 mm 2,5 kg</title></head>"
    '<body><script>window.__INITIAL_DATA_CACHE__ = {"data":[["classificationCategory",'
    '"Länge","30","mm","o|c6|c7","Gewicht","2500","g","Inhalt in Kilogramm","2.5","kg",'
    '"max. Traglast","85","kg","L\\u00e4nge","30","mm","1234","5","kg"]]};</script></body></html>'
)


def test_the_worker_keeps_attributes_of_packed_state():
    snip = snippets.capture(PACKED, "https://lagerhaus.at/p/1")
    assert snip["state_attributes"] == [
        ["Länge", "30", "mm"],
        ["Gewicht", "2500", "g"],
        ["Inhalt in Kilogramm", "2.5", "kg"],
        ["max. Traglast", "85", "kg"],
    ]  # the escaped "Länge" is the same one; a name without a letter is no name


def test_attributes_become_sizes_with_the_usual_label_rules():
    evidence = {"snippets": snippets.capture(PACKED, "https://lagerhaus.at/p/1")}
    # without the source's consent they are not used: they carry no owner, a
    # recommendation's weight could join the product's sizes (Codex)
    assert not any(m.method == "state_attributes" for m in extract_evidence(evidence).measurements)
    ex = extract_evidence(evidence, state_attributes=True)
    state = [m for m in ex.measurements if m.method == "state_attributes"]
    assert len(state) == 1 and state[0].a_m == pytest.approx(0.03)
    assert state[0].mass_kg == pytest.approx(2.5)  # Gewicht 2500 g; not the load
    assert "state_attributes" in ex.sources
    # "Inhalt in Kilogramm" alone is the content's net mass
    alone = extract_evidence(
        {"snippets": {"lang": "de", "state_attributes": [["Inhalt in Kilogramm", "7", "kg"]]}},
        state_attributes=True,
    )
    assert alone.measurements[0].mass_kg == 7 and alone.measurements[0].net_or_gross == "net"


@pytest.mark.parametrize(
    ("title", "a", "b", "mass"),
    [
        ("SCHULTE Grund + Anbauregal 16 Böden Weiß 180x380x35 cm", 3.8, 1.8, None),
        ("BigDean 2X Blumentopf XXL Durchmesser 60 Cm Classic", 0.6, None, None),
        ("DEROMA Pflanzschale Ø 38 cm", 0.38, None, None),
        ("Dachpappenstifte verzinkt 25x30 mm 2,5 kg", 0.03, 0.025, 2.5),
        ("AVANIA Kalkfarbe 7 kg", None, None, 7.0),
        ("BIOHORT Gerätehaus A6 260x260x218 cm", 2.6, 2.6, None),  # not "6 260" (62.6 m)
        ("テーブル120×80×45cm", 1.2, 0.8, None),  # CJK runs into the size (Codex)
        ("桌子120×80×45厘米", 1.2, 0.8, None),
        ("Bauernbrot 1 250 g", None, None, 1.25),  # thousands groups (Codex)
        ("Kaffee ganze Bohne 1 100 g", None, None, 1.1),
    ],
)
def test_sizes_in_titles(title, a, b, mass):
    m = spectext.title_measurement(title, "de")
    assert m is not None and m.method == "title" and m.confidence < 0.6
    assert m.a_m == pytest.approx(a) if a else m.a_m is None
    assert m.b_m == pytest.approx(b) if b else m.b_m is None
    assert m.mass_kg == pytest.approx(mass) if mass else m.mass_kg is None


@pytest.mark.parametrize(
    "title",
    [
        "BigDean Campingstuhl Faltbar Bis 150 KG Klappstuhl",  # load, not weight
        "BigDean Gartentrolley 50 Liter 60 kg Belastbar",
        "Unkrautvlies 50 g/m² 10 m",  # grammage
        "STIHL Bundhose Advance X-Light M-6",
        "Joghurt Natur 10 x 100 g",  # per unit: not the product's mass (Codex)
        "BigDean 12x Glasflaschen 500 g",
        "6er Set Dipschalen 200 g",
    ],
)
def test_titles_without_a_size_of_the_product(title):
    m = spectext.title_measurement(title, "de")
    assert m is None or m.mass_kg is None


def test_a_spec_table_a_power_of_ten_off_the_title_is_flagged():
    """OBI: 'Blumentopf Durchmesser 60 Cm' with 5.20 x 5.80 x 5.80 m in the table."""
    table = MeasurementCandidate(basis="product", basis_method="labelled", a_m=5.8, b_m=5.8,
                                 c_m=5.2, method="spec_table")  # fmt: skip
    title = spectext.title_measurement("BigDean 2X Blumentopf XXL Durchmesser 60 Cm", "de")
    assert spectext.check_against_title([table], title) == []  # the table has more axes
    assert table.flags == ["conflicts_title"]
    fine = MeasurementCandidate(basis="product", basis_method="labelled", a_m=0.58,
                                method="spec_table")  # fmt: skip
    spectext.check_against_title([fine], title)
    assert fine.flags == []  # 58 vs 60 cm agree
    # a diameter is one axis, not the longest: a 1 m pipe of 10 cm is fine (Codex)
    pipe = MeasurementCandidate(basis="product", basis_method="labelled", a_m=1.0, b_m=0.1,
                                c_m=0.1, method="spec_table")  # fmt: skip
    spectext.check_against_title([pipe], spectext.title_measurement("Rohr Durchmesser 10 cm", "de"))
    assert pipe.flags == []
    # a partial table: its one axis is not the longest side (Codex)
    board = MeasurementCandidate(basis="product", basis_method="labelled", a_m=0.1,
                                 mass_kg=0.5, method="spec_table")  # fmt: skip
    spectext.check_against_title([board], spectext.title_measurement("Brett 100 x 10 x 5 cm", "de"))
    assert board.flags == []
    # nothing on the page: the title's size is used
    assert spectext.check_against_title([], title) == [title]


def test_checks_of_mass_and_lone_dimensions():
    def cand(**kw):
        return MeasurementCandidate(basis="product", basis_method="labelled", **kw)

    flags = stage.measurement_flags
    # BigDean: 2 camping chairs, 105 EUR, 5.8 billion kg with box sizes that hide it
    chairs = cand(a_m=1060.0, b_m=500.0, c_m=500.0, mass_kg=5.8e9)
    assert "implausible_price_per_mass" in flags(chairs, stage.Decimal("105.11"))
    assert "implausible_price_per_mass" not in flags(chairs)  # no price, no check
    gravel = cand(mass_kg=1000.0)  # a big bag of gravel at 30 EUR: 3 cents a kg
    assert flags(gravel, stage.Decimal("30")) == []
    assert "placeholder_mass" in flags(cand(mass_kg=0.001, a_m=1.8, b_m=0.9), stage.Decimal("999"))
    assert flags(cand(a_m=0.00022)) == ["lone_small_dimension"]  # a sitar string's gauge
    assert flags(cand(a_m=0.016)) == []  # a 16 mm screw
    assert flags(cand(a_m=0.0005, b_m=0.03, c_m=0.025)) == []  # a pick: thin, not alone


def test_the_title_comes_after_the_stronger_tiers():
    """Codex: a title-only size must not look like a found size to the site parser
    and LLM tiers (their gap check), so the derive stage applies it last."""
    from pos_shared.extract import llm_page
    from pos_shared.extract.pipeline import apply_title

    evidence = {"snippets": {"lang": "de", "title": "DEROMA Pflanzschale Ø 38 cm"}}
    ex = extract_evidence(evidence, title=False)
    assert ex.measurements == [] and "size" in llm_page.gaps(ex)
    apply_title(ex, "de")
    assert [m.method for m in ex.measurements] == ["title"]
    assert [m.method for m in extract_evidence(evidence).measurements] == ["title"]


@pytest.mark.parametrize(
    ("title", "axes", "mass", "flagged"),
    [
        # cases from the first rebuild (live data, 2026-12)
        ("Melkfett Eutra 500 g", (), 500.0, True),  # g stored as kg: x1000
        ("Wagner Lenkrolle RO 1580 Ø 80 mm 50 kg", (0.12, 0.107, 0.08), 0.391, False),  # a load
        ("Doppler Schirmständer LIFE 150 kg Befüllbar", (0.9, 0.9, 0.22), 16.8, False),
        ("FN Neuhofer Rundstab Buche glatt 1900 mm ⌀ 20 mm", (1.9,), None, False),
        ("KWB Klett-Haftscheibe gelocht K320 Ø 125 m", (0.125,), None, False),  # title typo
        ("BigDean 2X Blumentopf XXL Durchmesser 60 Cm", (5.8, 5.8, 5.2), None, True),
        ("BIOHORT Gerätehaus A6 260x260x218 cm", (0.245,), None, True),  # a stray number
    ],
)
def test_title_conflicts_from_the_first_rebuild(title, axes, mass, flagged):
    a, b, c = (list(axes) + [None, None, None])[:3]
    cand = MeasurementCandidate(basis="product", basis_method="labelled", a_m=a, b_m=b,
                                c_m=c, mass_kg=mass, method="spec_table")  # fmt: skip
    spectext.check_against_title([cand], spectext.title_measurement(title, "de"))
    assert ("conflicts_title" in cand.flags) is flagged
