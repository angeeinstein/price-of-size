"""Tier 2: products marked up as microdata or RDFa are read like JSON-LD."""

import pytest

from pos_shared.extract import microdata
from pos_shared.extract.pipeline import extract_evidence
from pos_worker.fetch import snippets

SHOP = """
<html lang="de-AT"><head><title>Stagg Gitarrenständer</title></head><body>
<div itemscope itemtype="http://schema.org/Product">
  <h1 itemprop="name">Stagg SG-A108BK Gitarrenständer</h1>
  <meta itemprop="sku" content="123456">
  <meta itemprop="gtin13" content="4008178123456">
  <div itemprop="brand" itemscope itemtype="https://schema.org/Brand">
    <span itemprop="name">Stagg</span></div>
  <img itemprop="image" src="https://images.shop.example/pics/123456.jpg" alt="">
  <div itemprop="offers" itemscope itemtype="http://schema.org/Offer">
    <span itemprop="price" content="12.90">12,90 €</span>
    <meta itemprop="priceCurrency" content="EUR">
    <link itemprop="availability" href="http://schema.org/InStock">In stock
    <link itemprop="itemCondition" href="https://schema.org/NewCondition">
  </div>
  <div itemprop="weight" itemscope itemtype="http://schema.org/QuantitativeValue">
    <meta itemprop="value" content="1.2"><meta itemprop="unitCode" content="KGM">
  </div>
  <div itemprop="additionalProperty" itemscope itemtype="http://schema.org/PropertyValue">
    <span itemprop="name">Abmessungen</span> <span itemprop="value">40 x 35 x 60 cm</span>
  </div>
  <div class="reviews">
    <div itemscope itemtype="http://schema.org/Review"><span itemprop="author">X</span></div>
  </div>
</div>
</body></html>
"""

RDFA = """
<html lang="en"><body vocab="https://schema.org/">
<div typeof="Product">
  <span property="name">Folding table</span>
  <span property="brand" typeof="Brand"><span property="name">Acme</span></span>
  <div property="offers" typeof="Offer">
    <span property="priceCurrency" content="USD">$</span><span property="price">49.00</span>
  </div>
  <span property="weight" typeof="QuantitativeValue">
    <span property="value">7.5</span><span property="unitText">kg</span>
  </span>
</div>
</body></html>
"""


def _extract(page: str):
    snip = snippets.capture(page, "https://shop.example/p/1")
    return snip, extract_evidence({"snippets": snip})


def test_a_microdata_product_is_read_like_json_ld():
    snip, ex = _extract(SHOP)
    assert snip["has_structured_data"]
    assert ex.sources[0] == "microdata"
    assert ex.title == "Stagg SG-A108BK Gitarrenständer"
    assert ex.brand == "Stagg" and ex.gtin == "4008178123456"
    (offer,) = ex.offers
    assert offer.price == "12.90" or float(offer.price) == pytest.approx(12.9)
    assert offer.currency == "EUR"
    masses = [m.mass_kg for m in ex.measurements if m.mass_kg]
    assert masses and masses[0] == pytest.approx(1.2)
    dims = [m for m in ex.measurements if m.a_m]
    assert dims and (dims[0].a_m, dims[0].b_m, dims[0].c_m) == pytest.approx((0.6, 0.4, 0.35))


def test_an_rdfa_product_too():
    _, ex = _extract(RDFA)
    assert ex.sources[0] == "rdfa"
    assert ex.title == "Folding table" and ex.brand == "Acme"
    (offer,) = ex.offers
    assert float(offer.price) == pytest.approx(49.0) and offer.currency == "USD"
    assert any(m.mass_kg == pytest.approx(7.5) for m in ex.measurements)


def test_json_ld_wins_when_the_page_has_both():
    page = SHOP.replace(
        "<body>",
        '<body><script type="application/ld+json">{"@type": "Product", "name": "From JSON-LD",'
        ' "offers": {"@type": "Offer", "price": "9.99", "priceCurrency": "EUR"}}</script>',
    )
    _, ex = _extract(page)
    assert ex.sources[0] == "jsonld" and ex.title == "From JSON-LD"
    assert len(ex.offers) == 1  # not counted twice


def test_conversion_rules():
    (item,) = microdata.items(
        [
            '<div itemscope itemtype="http://schema.org/Product">'
            '<a itemprop="url" href="https://shop.example/p/1">link</a>'
            '<span itemprop="name color">Red chair</span>'
            '<time itemprop="releaseDate" datetime="2024-03-01">March</time>'
            '<span itemprop="sku">A1</span><span itemprop="sku">A2</span>'
            "</div>"
        ],
        microdata.MICRODATA,
    )
    assert item["@type"] == "Product" and item["url"] == "https://shop.example/p/1"
    assert item["name"] == item["color"] == "Red chair"
    assert item["releaseDate"] == "2024-03-01" and item["sku"] == ["A1", "A2"]


def test_hostile_markup_is_bounded():
    deep = "<div itemscope itemtype='x/Product'>" + "<div>" * 3000 + "</div>" * 3000 + "</div>"
    wide = "<div itemscope itemtype='x/Product'>" + "<span itemprop='a'>1</span>" * 20000 + "</div>"
    for frag in (deep, wide, "", "<<<", None):
        microdata.items([frag], microdata.MICRODATA)  # no exception, no hang
    (item,) = microdata.items([wide], microdata.MICRODATA)
    assert len(item["a"]) <= microdata.MAX_NODES


WRAPPED = """
<html lang="de"><body itemscope itemtype="https://schema.org/WebPage">
  <nav itemprop="breadcrumb">Home / Garten</nav>
  <div class="filler">{filler}</div>
  <div itemscope itemtype="https://schema.org/Product">
    <h1 itemprop="name">Gartenbank Eiche</h1>
    <div itemprop="offers" itemscope itemtype="https://schema.org/Offer">
      <meta itemprop="price" content="249.00"><meta itemprop="priceCurrency" content="EUR">
    </div>
  </div>
</body></html>
"""


def test_a_product_inside_a_page_scope_is_its_own_item():
    """Codex: a Product scope without itemprop inside a WebPage scope is an item of its
    own; neither the converter nor the capture may lose it under the page."""
    page = WRAPPED.format(filler="Lorem ipsum " * 20000)  # the page scope is far too big
    snip, ex = _extract(page)
    assert len(snip["microdata"]) == 1 and snip["microdata"][0].startswith("<div itemscope")
    assert ex.title == "Gartenbank Eiche"
    assert float(ex.offers[0].price) == pytest.approx(249.0)
    # and given the whole page scope, the converter still finds the product
    fragment = (
        '<div itemscope itemtype="https://schema.org/WebPage"><span itemprop="name">P</span>'
        '<div itemscope itemtype="https://schema.org/Product"><b itemprop="name">G</b></div></div>'
    )
    found = microdata.items([fragment], microdata.MICRODATA)
    assert [i.get("@type") for i in found] == ["WebPage", "Product"]


def test_a_products_page_main_entity_is_captured_as_the_product():
    page = WRAPPED.format(filler="x " * 50000).replace(
        '<div itemscope itemtype="https://schema.org/Product">',
        '<div itemprop="mainEntity" itemscope itemtype="https://schema.org/Product">',
    )
    snip, ex = _extract(page)
    assert len(snip["microdata"]) == 1 and "mainEntity" in snip["microdata"][0]
    assert ex.title == "Gartenbank Eiche"
