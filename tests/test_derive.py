"""The extract stage: raw evidence -> products, offers, measurements; rebuild drill."""

import hashlib
import io
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
import zstandard
from sqlalchemy import func, select

from pos_coordinator.derive import fx, stage
from pos_coordinator.models import DeriveCursor, Measurement, Offer, Product, RawFetch
from pos_coordinator.progress import Progress
from pos_shared.extract.model import MeasurementCandidate
from pos_shared.ids import uuid7

NOW = timedelta(0)  # no settle window in tests


def test_gtin_check_digit():
    assert stage.gtin_valid("4006381333931")
    assert not stage.gtin_valid("4006381333932")
    assert stage.gtin_valid("96385074")  # GTIN-8
    assert not stage.gtin_valid("12345")


def test_density_catches_unit_mixups():
    ok = MeasurementCandidate("product", "labelled", 1.2, 0.8, 0.45, mass_kg=40)
    assert stage.measurement_flags(ok) == []
    mm_as_m = MeasurementCandidate("product", "labelled", 1200, 800, 450, mass_kg=40)
    assert set(stage.measurement_flags(mm_as_m)) == {"implausible_size", "implausible_density"}
    lead_feather = MeasurementCandidate("product", "labelled", 0.1, 0.1, 0.1, mass_kg=40)
    assert stage.measurement_flags(lead_feather) == ["implausible_density"]  # 40,000 kg/m³


def test_gross_not_below_net():
    product = MeasurementCandidate("product", "labelled", mass_kg=50, net_or_gross="net")
    package = MeasurementCandidate("package", "labelled", mass_kg=20)
    assert stage.cross_checks([product, package]) == {1: ["gross_lt_net"]}
    assert (
        stage.cross_checks([product, MeasurementCandidate("package", "labelled", mass_kg=55)]) == {}
    )


def test_ecb_csv():
    rows = fx.parse_ecb_csv("Date,USD,JPY,CYP,\n2026-11-20,1.0812,163.9,N/A,\n")
    assert {(r["currency"], r["rate_per_eur"]) for r in rows} == {
        ("USD", Decimal("1.0812")),
        ("JPY", Decimal("163.9")),
    }


def _evidence(
    gtin,
    price,
    currency,
    name="Regal",
    dims="80 x 40 x 180 cm",
    mass="23 kg",
    availability="InStock",
):
    ld = {
        "@type": "Product",
        "name": name,
        "gtin13": gtin,
        "offers": {
            "@type": "Offer",
            "price": price,
            "priceCurrency": currency,
            "availability": availability,
        },
    }
    return {
        "status": 200,
        "verdict": {"kind": "ok"},
        "snippets": {
            "lang": "de",
            "title": name,
            "json_ld": [json.dumps(ld)],
            "tables": [
                f"<table><tr><th>Maße</th><td>{dims}</td></tr>"
                f"<tr><th>Gewicht</th><td>{mass}</td></tr></table>"
            ],
            "definition_lists": [],
            "spec_blocks": [],
            "price_blocks": [],
        },
    }


async def _fetch(sm, store, evidence, url, source, fetched_at=None):
    blob = zstandard.ZstdCompressor().compress(json.dumps(evidence).encode())
    sha = hashlib.sha256(blob).hexdigest()
    store.put("snippets", sha, blob)
    async with sm() as s:
        f = RawFetch(
            id=uuid7(),
            fetched_at=fetched_at or datetime.now(UTC),
            url=url,
            final_url=url,
            status=200,
            mode="http",
            blob_sha256=sha,
            source=source,
        )
        s.add(f)
        await s.commit()
        return f.id


@pytest.fixture
async def world(app):
    sm, store = app.state.sessionmaker, app.state.rawstore
    async with sm() as s:
        await fx.store(
            s, [{"day": date(2026, 11, 20), "currency": "USD", "rate_per_eur": Decimal("1.0800")}]
        )
        await s.commit()
    return sm, store


async def test_offers_from_two_shops_become_one_product(world):
    sm, store = world
    gtin = "4006381333931"
    sunday = datetime(2026, 11, 22, 12, tzinfo=UTC)  # ECB publishes nothing: Friday's rate
    await _fetch(sm, store, _evidence(gtin, "100.00", "EUR"), "https://a.example/p/1", "a")
    await _fetch(sm, store, _evidence(gtin, "129.60", "USD"), "https://b.example/x", "b", sunday)
    await _fetch(sm, store, _evidence(gtin, "0.01", "EUR"), "https://c.example/y", "c")
    await _fetch(
        sm,
        store,
        {"url": "https://a.example/robots.txt", "body": "..."},
        "https://a.example/robots.txt",
        "robots",
    )
    async with sm() as s:  # a fetch whose evidence went missing from the NAS
        s.add(
            RawFetch(
                id=uuid7(),
                fetched_at=datetime.now(UTC),
                url="https://d.example/",
                mode="http",
                blob_sha256="0" * 64,
                source="d",
            )
        )
        await s.commit()

    report = await stage.run_until_caught_up(sm, store, settle=NOW)
    assert (report.fetches, report.pages, report.products, report.missing_blobs) == (5, 3, 1, 1)
    async with sm() as s:
        product = (await s.execute(select(Product))).scalar_one()
        offers = (await s.execute(select(Offer).order_by(Offer.source))).scalars().all()
        ms = (await s.execute(select(Measurement))).scalars().all()
    assert product.match_key == f"gtin:0{gtin}" and product.dimensionality == "3d_object"
    a, b, c = offers
    assert b.price_eur == Decimal("120.0000") and b.fx_rate == Decimal("1.0800")
    assert "placeholder_price" in c.flags
    assert product.canonical_price_eur == Decimal("110.0000")  # median of 100 and 120
    assert all(m.a_m == pytest.approx(1.8) for m in ms if m.method == "spec_table")
    assert all(o.parser_version and o.validator_version for o in offers)

    # nothing new: a second run is a no-op (no duplicates)
    assert (await stage.run_until_caught_up(sm, store, settle=NOW)).fetches == 0
    async with sm() as s:
        assert (await s.execute(select(func.count()).select_from(Offer))).scalar_one() == 3


async def test_settle_window_protects_the_cursor(world):
    sm, store = world
    await _fetch(sm, store, _evidence("4006381333931", "10", "EUR"), "https://a.example/1", "a")
    assert (await stage.run_until_caught_up(sm, store)).fetches == 0  # too fresh
    assert (await stage.run_until_caught_up(sm, store, settle=NOW)).fetches == 1


async def test_missing_fx_rate_is_flagged_not_guessed(world):
    sm, store = world
    await _fetch(sm, store, _evidence("96385074", "5000", "JPY"), "https://jp.example/1", "jp")
    await stage.run_until_caught_up(sm, store, settle=NOW)
    async with sm() as s:
        offer = (await s.execute(select(Offer))).scalar_one()
        product = (await s.execute(select(Product))).scalar_one()
    assert offer.price_eur is None and "no_fx_rate" in offer.flags
    assert product.canonical_price_eur is None


async def test_rebuild_drill_reproduces_the_derived_layer(world):
    sm, store = world
    for i in range(12):
        await _fetch(
            sm,
            store,
            _evidence("", f"{10 + i}.00", "EUR", name=f"Item {i}"),
            f"https://a.example/p/{i}",
            "a",
        )
    await stage.run_until_caught_up(sm, store, limit=5, settle=NOW)
    result = await stage.rebuild(sm, store, settle=NOW)
    assert result["identical"], result
    assert result["after"]["product"] == 12 and result["fetches"] == 12
    async with sm() as s:
        cur = (await s.execute(select(DeriveCursor))).scalar_one()
    assert cur.version == stage.VERSION and cur.processed == 12


async def test_scatter_for_the_log_log_plot(world, app):
    import httpx

    from pos_coordinator.app import create_app  # noqa: F401
    from tests.conftest import ADMIN_TOKEN

    sm, store = world
    things = [
        ("10", "1 kg", "10 x 10 x 10 cm"),
        ("100", "10 kg", "20 x 20 x 20 cm"),
        ("1000", "100 kg", "50 x 50 x 40 cm"),
    ]  # all with plausible densities
    for i, (price, mass, dims) in enumerate(things):
        await _fetch(
            sm,
            store,
            _evidence("", price, "EUR", name=f"Thing {i}", mass=mass, dims=dims),
            f"https://s.example/{i}",
            "s",
        )
    await _fetch(
        sm,
        store,
        _evidence("", "50", "EUR", name="Lead brick", mass="900 kg", dims="10 x 10 x 10 cm"),
        "https://s.example/lead",
        "s",
    )
    await stage.run_until_caught_up(sm, store, settle=NOW)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://c",
        headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
    ) as c:
        r = (await c.get("/api/panel/scatter", params={"x": "mass"})).json()
        assert (await c.get("/api/panel/scatter", params={"x": "bogus"})).status_code == 422
        # a sample: fewer points, but the count and the fit cover every product, and
        # the same sample comes back on every load
        small = (await c.get("/api/panel/scatter", params={"x": "mass", "limit": 2})).json()
        again = (await c.get("/api/panel/scatter", params={"x": "mass", "limit": 2})).json()
        other = (await c.get("/api/panel/scatter", params={"x": "mass", "source": "x"})).json()
        cov = (await c.get("/api/panel/coverage", params={"x": "mass"})).json()
        assert (await c.get("/api/panel/coverage", params={"x": "bogus"})).status_code == 422
    # one product per decade (1, 10, 100 kg), none classified yet
    assert cov["total"] == 3
    assert [(x["top"], x["decade"], x["n"]) for x in cov["cells"]] == [
        (None, 0, 1),
        (None, 1, 1),
        (None, 2, 1),
    ]
    assert (small["n"], small["total"]) == (2, 3)
    assert small["fit"]["slope"] == pytest.approx(1.0)
    assert [p["id"] for p in small["points"]] == [p["id"] for p in again["points"]]
    assert (other["n"], other["total"], other["fit"]) == (0, 0, None)
    # the implausible lead brick (900,000 kg/m³) is not plotted
    assert r["n"] == 3 and {p["t"] for p in r["points"]} == {"Thing 0", "Thing 1", "Thing 2"}
    assert r["fit"]["slope"] == pytest.approx(1.0)  # price ∝ mass in this toy world


def _o(i, url, day, price, flags=()):
    return (i, url, datetime(2026, 11, day, tzinfo=UTC), Decimal(price), list(flags))


def test_one_page_one_vote():
    # shop a fetched five times at 100, shop b once at 130: the median is 115, not 100
    offers = [_o(i, "https://a/1", 1 + i, "100") for i in range(5)]
    offers.append(_o(9, "https://b/1", 3, "130"))
    flags, canonical = stage.price_checks(offers)
    assert canonical == Decimal("115") and not any(flags.values())


def test_cross_source_outlier_and_disagreement():
    offers = [
        _o(1, "https://a/1", 1, "100"),
        _o(2, "https://b/1", 1, "110"),
        _o(3, "https://c/1", 1, "999"),  # a marketplace seller with an absurd price
    ]
    flags, canonical = stage.price_checks(offers)
    assert flags[3] == {"cross_source_outlier"} and canonical == Decimal("105")
    pair = [offers[0], offers[2]]
    flags, canonical = stage.price_checks(pair)
    assert flags[1] == flags[3] == {"price_disagreement"} and canonical is None
    # derived flags are recomputed, rule flags kept: a third shop settles it
    again = [(*o[:4], sorted(flags[o[0]] | {"seen_by_rule"})) for o in pair] + [offers[1]]
    flags, canonical = stage.price_checks(again)
    assert flags[1] == {"seen_by_rule"} and flags[3] == {"seen_by_rule", "cross_source_outlier"}
    assert canonical == Decimal("105")


def test_price_jump_between_visits():
    offers = [_o(1, "https://a/1", 1, "1299"), _o(2, "https://a/1", 2, "1.299")]
    flags, canonical = stage.price_checks(offers)
    assert flags == {1: set(), 2: {"price_jump"}}
    assert canonical == Decimal("1.299")  # flagged for review; no second page to compare


async def test_repeated_fetches_do_not_outvote_other_shops(world):
    sm, store = world
    gtin = "4006381333931"
    for day in (1, 2, 3):
        when = datetime(2026, 11, day, 12, tzinfo=UTC)
        await _fetch(sm, store, _evidence(gtin, "100", "EUR"), "https://a.example/p", "a", when)
    await _fetch(sm, store, _evidence(gtin, "130", "EUR"), "https://b.example/p", "b")
    await _fetch(sm, store, _evidence(gtin, "5000", "EUR"), "https://c.example/p", "c")
    await stage.run_until_caught_up(sm, store, settle=NOW)
    async with sm() as s:
        product = (await s.execute(select(Product))).scalar_one()
        outliers = (
            (
                await s.execute(
                    select(Offer.source).where(Offer.flags.contains(["cross_source_outlier"]))
                )
            )
            .scalars()
            .all()
        )
    assert outliers == ["c"] and product.canonical_price_eur == Decimal("115.0000")


def test_placeholder_and_short_gtins_are_not_identities():
    assert not stage.gtin_usable("0000000000000")  # a filler: valid check digit, no product
    assert not stage.gtin_usable("17")  # an internal id, would pass once padded
    assert not stage.gtin_usable("1111111111116")
    assert stage.gtin_usable("4006381333931") and stage.gtin_usable("96385074")


async def test_a_poisonous_fetch_is_skipped_not_blocking(world, monkeypatch):
    sm, store = world
    good = _evidence("4006381333931", "10", "EUR", name="Good")
    await _fetch(sm, store, _evidence("", "10", "EUR", name="Bad"), "https://a.example/bad", "a")
    await _fetch(
        sm, store, _evidence("", "12345678901234", "EUR", name="Huge"), "https://a.example/x", "a"
    )
    await _fetch(sm, store, good, "https://a.example/good", "a")
    real = stage.extract_evidence

    def explode(evidence, **kw):
        if evidence["snippets"]["title"] == "Bad":
            raise RecursionError("a parser bug")
        return real(evidence, **kw)

    monkeypatch.setattr(stage, "extract_evidence", explode)
    report = await stage.run_until_caught_up(sm, store, settle=NOW)
    assert (report.fetches, report.errors) == (3, 1)
    async with sm() as s:
        cur = (await s.execute(select(DeriveCursor))).scalar_one()
        titles = set((await s.execute(select(Product.title))).scalars())
        huge = (
            await s.execute(select(Offer).where(Offer.flags.contains(["invalid_price"])))
        ).scalar_one()
    assert titles == {"Good", "Huge"} and cur.errors == 1 and "RecursionError" in cur.last_error
    assert huge.price is None  # 1.2e13 does not fit (nor is it a price): flagged, not stored


async def test_an_unmounted_store_pauses_derivation(world):
    sm, store = world
    await _fetch(sm, store, _evidence("", "10", "EUR"), "https://a.example/1", "a")
    store.bind(store.expected_id or "x")
    marker = store.root / ".pos-rawstore"
    saved = marker.read_text()
    marker.unlink()  # what an unmounted NAS looks like: an empty directory
    try:
        report = await stage.run_until_caught_up(sm, store, settle=NOW)
        assert report.store_unavailable and report.fetches == 0
        async with sm() as s:
            assert (await s.execute(select(func.count()).select_from(Offer))).scalar_one() == 0
    finally:
        marker.write_text(saved)
    assert (await stage.run_until_caught_up(sm, store, settle=NOW)).fetches == 1


async def test_offers_waiting_for_a_rate_are_converted_when_it_arrives(world):
    """Codex finding: a temporary ECB outage must not exclude observations for good."""
    sm, store = world
    gtin = "4006381333931"
    await _fetch(sm, store, _evidence(gtin, "100", "EUR"), "https://a.example/p", "a")
    await _fetch(sm, store, _evidence(gtin, "11000", "JPY"), "https://jp.example/p", "jp")
    await stage.run_until_caught_up(sm, store, settle=NOW)
    async with sm() as s:
        assert (await s.execute(select(Product))).scalar_one().canonical_price_eur == 100
    async with sm() as s:  # the ECB rates arrive later
        await fx.store(
            s, [{"day": date.today(), "currency": "JPY", "rate_per_eur": Decimal("100")}]
        )
        await s.commit()
    assert await stage.backfill_fx(sm) == 1
    async with sm() as s:
        jp = (await s.execute(select(Offer).where(Offer.source == "jp"))).scalar_one()
        product = (await s.execute(select(Product))).scalar_one()
    assert jp.price_eur == Decimal("110.0000") and "no_fx_rate" not in jp.flags
    assert product.canonical_price_eur == Decimal("105.0000")  # both pages count now
    assert await stage.backfill_fx(sm) == 0  # nothing left


async def test_currencies_pegged_to_the_dollar_convert_through_the_usd_rate(world):
    """IKEA Saudi Arabia: the ECB does not quote SAR; it is pegged at 3.75 per USD."""
    sm, store = world
    await _fetch(sm, store, _evidence("4006381333931", "375", "SAR"), "https://sa.example/p", "sa")
    await stage.run_until_caught_up(sm, store, settle=NOW)
    async with sm() as s:
        assert "no_fx_rate" in (await s.execute(select(Offer))).scalar_one().flags
    async with sm() as s:  # no SAR rate, only the dollar's
        await fx.store(
            s, [{"day": date.today(), "currency": "USD", "rate_per_eur": Decimal("1.25")}]
        )
        await s.commit()
    assert await stage.backfill_fx(sm) == 1
    async with sm() as s:
        offer = (await s.execute(select(Offer))).scalar_one()
        product = (await s.execute(select(Product))).scalar_one()
    # 375 SAR = 100 USD = 80 EUR
    assert offer.price_eur == Decimal("80.0000") and offer.fx_rate == Decimal("4.6875")
    assert "fx_usd_peg" in offer.flags and "no_fx_rate" not in offer.flags
    assert product.canonical_price_eur == Decimal("80.0000")


def test_a_page_with_several_offers_votes_once_whatever_their_order():
    """Codex finding: a placeholder after the real price must not void the page."""
    real, placeholder = _o(1, "https://a/1", 1, "100"), _o(2, "https://a/1", 1, "0.01")
    placeholder[4].append("placeholder_price")
    for order in ([real, placeholder], [placeholder, real]):
        flags, canonical = stage.price_checks(order)
        assert canonical == Decimal("100") and flags[1] == set()
    variants = [_o(1, "https://a/1", 2, "499"), _o(2, "https://a/1", 2, "549")]
    assert stage.price_checks(variants)[1] == Decimal("524")  # one vote: their median
    older = _o(3, "https://a/1", 1, "50000")  # a jump to the next visit flags that visit
    flags, _ = stage.price_checks([older, *variants])
    assert flags[1] == flags[2] == {"price_jump"}


async def test_derived_measurements_carry_the_new_flags(world):
    sm, store = world
    evidence = _evidence("", "105.11", "EUR", name="Campingstuhl 2 Stück", mass="5800000000 kg")
    await _fetch(sm, store, evidence, "https://www.obi.at/p/1", "obi")
    await stage.run_until_caught_up(sm, store, settle=NOW)
    async with sm() as s:
        m = (await s.execute(select(Measurement))).scalars().all()
    assert any("implausible_price_per_mass" in x.flags for x in m)


async def test_state_attributes_are_used_for_sources_that_turn_them_on(world):
    from pos_coordinator.models import Source

    sm, store = world
    stage._SOURCE_OPTIONS.clear()
    evidence = _evidence("", "9.99", "EUR", name="Kalkfarbe", dims="", mass="")
    evidence["snippets"]["state_attributes"] = [["Inhalt in Kilogramm", "7", "kg"]]
    async with sm() as s:
        s.add(Source(name="lagerhaus", type="scraper", config={"state_attributes": True}))
        s.add(Source(name="other", type="scraper", config={}))
        await s.commit()
    await _fetch(sm, store, evidence, "https://lagerhaus.at/p/1", "lagerhaus")
    await _fetch(sm, store, evidence, "https://other.example/p/1", "other")
    await stage.run_until_caught_up(sm, store, settle=NOW)
    async with sm() as s:
        rows = (await s.execute(select(Measurement.method, Measurement.mass_kg))).all()
    assert rows == [("state_attributes", 7.0)]  # only the source that turned them on
    stage._SOURCE_OPTIONS.clear()


class _Tty(io.StringIO):
    def isatty(self):
        return True


async def test_the_rebuild_reports_its_phases(world):
    sm, store = world
    for i in range(3):
        await _fetch(sm, store, _evidence("", f"{10 + i}", "EUR", name=f"Item {i}"),
                     f"https://a.example/p/{i}", "a")  # fmt: skip
    await stage.run_until_caught_up(sm, store, settle=NOW)
    out = _Tty()
    result = await stage.rebuild(sm, store, settle=NOW, progress=Progress(stream=out, interval_s=0))
    assert result["identical"], result
    text = out.getvalue()
    for phase in ("counting the derived rows", "Deleting offer", "Deriving 3 stored pages",
                  "[100%] pages 3 of 3", "categories", "Rebuild finished"):  # fmt: skip
        assert phase in text, (phase, text)
