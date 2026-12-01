"""Wider capture: what a page says beyond price and size (spec, storage per fetch)."""

from pos_worker.fetch import snippets

PAGE = """
<html lang="de"><body>
<nav class="breadcrumb"><a href="/">Start</a> / <a href="/c/werkzeug">Werkzeug</a></nav>
<div class="product-description"><h2>Beschreibung</h2>
  <p>Robuste Werkbank aus Buche. Belastbar bis 300 kg.</p>
  <ul class="usp-list"><li>Massivholz</li><li>Höhenverstellbar</li></ul></div>
<div class="price-box">
  <span class="price">199,00 €</span>
  <del>249,00 €</del>
  <span class="base-price">Grundpreis: 199,00 € / Stück</span>
  <table class="tier-prices"><tr><td>ab 3 Stück</td><td>189,00 €</td></tr></table>
</div>
<div class="product-rating"><span>4,6 von 5</span> <a href="#reviews">(128 Bewertungen)</a></div>
<div class="delivery-info">Lieferzeit 2-4 Werktage, Versand per Spedition 39,00 €</div>
<select name="variant" id="size-select"><option>120 cm</option><option>150 cm</option></select>
<h3>Lieferumfang</h3>
<ul><li>1x Werkbank</li><li>2x Schublade</li><li><a href="/p/123">Montageset</a></li></ul>
<div class="accessories"><a href="/p/555">Werkbank-Lampe</a></div>
<script>var tracking = "description shipping";</script>
</body></html>
"""


def test_the_wider_snippets_are_kept():
    out = snippets.capture(PAGE, "https://shop.example/p/1")
    assert out["snippets_version"] == "5"
    desc = " ".join(out["description"])
    assert "Robuste Werkbank aus Buche" in desc and "Höhenverstellbar" in desc
    assert len(out["description"]) == 1  # one block, not its parts
    extra = " ".join(out["price_extra"])
    assert "249,00" in extra and "Grundpreis" in extra and "ab 3 Stück" in extra
    assert any("128 Bewertungen" in r for r in out["ratings"])
    assert any("Lieferzeit 2-4 Werktage" in s for s in out["shipping"])
    assert any("150 cm" in v for v in out["variants"])
    included = " ".join(out["included"])
    assert "2x Schublade" in included and 'href="/p/123"' in included
    assert 'href="/p/555"' in included  # accessories, with their links
    assert not any("tracking" in x for k in ("description", "shipping") for x in out[k])


def test_caps_hold_on_huge_blocks():
    page = "<html><body><div class='description'>" + "Text " * 50_000 + "</div></body></html>"
    out = snippets.capture(page, "https://shop.example/p/1")
    assert len(out["description"][0]) <= snippets.TEXT_CAPS["description"]
    assert out["chars"] <= snippets.MAX_TOTAL_CHARS
