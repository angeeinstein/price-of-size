"""Thumbnails on the worker, and the choice of a page's main image."""

import io
import json

import pytest
from PIL import Image

from pos_worker.fetch import snippets, thumbnails


def _png(size, mode="RGB", color=(10, 120, 200)):
    buf = io.BytesIO()
    Image.new(mode, size, color).save(buf, "PNG")
    return buf.getvalue()


def test_a_large_photo_becomes_a_small_colour_webp():
    buf = io.BytesIO()
    Image.new("RGB", (4000, 3000), (220, 40, 40)).save(buf, "JPEG", quality=90)
    out, info = thumbnails.make(buf.getvalue(), 256)
    im = Image.open(io.BytesIO(out))
    assert im.format == "WEBP" and im.size == (256, 192)
    assert info["width"] == 4000 and info["format"] == "JPEG"
    assert info["thumb_bytes"] == len(out) < 12_000
    r, g, b = im.convert("RGB").getpixel((100, 100))
    assert r > 180 and g < 90  # colour, not grey


def test_transparency_survives_and_small_images_are_not_enlarged():
    out, info = thumbnails.make(_png((100, 50), "RGBA", (0, 0, 0, 0)), 256)
    im = Image.open(io.BytesIO(out))
    assert im.size == (100, 50) and im.mode == "RGBA"
    assert im.getpixel((5, 5))[3] == 0


@pytest.mark.parametrize("mode", ["RGB", "L"])
def test_a_colour_key_transparency_survives(mode):
    """A PNG with a tRNS colour key and no alpha channel: still transparent."""
    im = Image.new(mode, (40, 20), 0 if mode == "L" else (0, 0, 0))
    im.putpixel((30, 10), 255 if mode == "L" else (255, 0, 0))
    buf = io.BytesIO()
    im.save(buf, "PNG", transparency=0 if mode == "L" else (0, 0, 0))
    out, _ = thumbnails.make(buf.getvalue(), 256)
    thumb = Image.open(io.BytesIO(out))
    assert thumb.mode == "RGBA" and thumb.getpixel((2, 2))[3] == 0
    assert thumb.getpixel((30, 10))[3] == 255


@pytest.mark.parametrize("data", [b"", b"<html>404</html>", b"\x89PNG\r\n\x1a\n broken", b"<svg/>"])
def test_what_is_not_an_image_is_reported(data):
    with pytest.raises(thumbnails.NotAnImage):
        thumbnails.make(data, 256)


def test_a_decompression_bomb_is_refused_before_decoding():
    # a valid header claiming 20,000 x 20,000 pixels: refused on the size alone
    buf = io.BytesIO()
    Image.new("1", (20_000, 20_000)).save(buf, "PNG")
    with pytest.raises(thumbnails.NotAnImage):
        thumbnails.make(buf.getvalue(), 256)


def _page(ld=None, og=None):
    head = ""
    if ld is not None:
        head += f"<script type='application/ld+json'>{json.dumps(ld)}</script>"
    if og is not None:
        head += f"<meta property='og:image' content='{og}'>"
    return f"<html><head>{head}</head><body><img src='/logo.png'></body></html>"


@pytest.mark.parametrize(
    ("ld", "og", "expected"),
    [
        ({"@type": "Product", "image": "/i/a.jpg"}, "/og.jpg", "https://shop.example/i/a.jpg"),
        (
            {
                "@graph": [
                    {
                        "@type": "Product",
                        "image": [{"@type": "ImageObject", "url": "//cdn.example/b.jpg"}],
                    }
                ]
            },
            None,
            "https://cdn.example/b.jpg",
        ),
        (
            {"@type": "Organization", "logo": "/x.png"},
            "https://shop.example/og.jpg",
            "https://shop.example/og.jpg",
        ),
        ({"@type": "Product", "image": "data:image/png;base64,AAAA"}, None, None),
        (None, None, None),  # never the first <img> (a logo, a banner)
        ({"@type": "Product", "image": "http://[broken/x.jpg"}, None, None),
        (
            {"@type": "Product", "image": "/static/logo-shop.png"},
            "/media/p/123.jpg",
            "https://shop.example/media/p/123.jpg",
        ),  # a logo as Product image: og instead
        (None, "https://shop.example/assets/payment/klarna-badge.svg", None),
        (
            {"@type": "Product", "image": "/p/star-wars-lego-banner-stand.jpg"},
            None,
            "https://shop.example/p/star-wars-lego-banner-stand.jpg",
        ),  # words in a slug are fine
        ({"@type": "Product", "image": "/img/no-image.png"}, None, None),
        (
            {"@type": "Product", "image": ["/img/placeholder.png", "/img/p/9.jpg"]},
            None,
            "https://shop.example/img/p/9.jpg",
        ),
    ],
)
def test_the_main_image_is_the_products(ld, og, expected):
    out = snippets.capture(_page(ld, og), "https://shop.example/p/1")
    assert out["main_image"] == expected


def test_a_long_signed_image_url_is_kept_whole():
    long = "https://cdn.example/p/1.jpg?sig=" + "a" * 3000
    out = snippets.capture(_page({"@type": "Product", "image": long}), "https://shop.example/p/1")
    assert out["main_image"] == long
    too_long = "https://cdn.example/p/1.jpg?sig=" + "a" * 9000
    out = snippets.capture(
        _page({"@type": "Product", "image": too_long}), "https://shop.example/p/1"
    )
    assert out["main_image"] is None


def test_deeply_nested_json_ld_costs_the_image_not_the_page():
    deep = "[" * 100_000 + "]" * 100_000
    page = f"<html><head><script type='application/ld+json'>{deep}</script>"
    page += "<meta property='og:image' content='/media/p/1.jpg'></head></html>"
    out = snippets.capture(page, "https://shop.example/p/1")
    assert out["main_image"] == "https://shop.example/media/p/1.jpg"


def test_relative_images_resolve_against_the_document_base():
    page = (
        "<html><head><base href='https://cdn.example/images/'>"
        "<script type='application/ld+json'>"
        + json.dumps({"@type": "Product", "image": "photo.jpg"})
        + "</script></head></html>"
    )
    out = snippets.capture(page, "https://shop.example/p/1")
    assert out["main_image"] == "https://cdn.example/images/photo.jpg"
