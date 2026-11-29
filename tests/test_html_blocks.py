"""Site-wide blocks stored once: a page skeleton plus shared blocks, byte for byte."""

import hashlib

import pytest
import zstandard

from pos_coordinator.rawstore import RawStore
from pos_shared import htmlblocks as hb
from pos_worker.fetch import handlers
from pos_worker.handlers import JobContext

NAV = b"<nav class='main'>" + b"<a href='/c/x'>Kategorie</a>" * 200 + b"</nav>"
CSS = b"<style>" + b".x{color:red}" * 400 + b"</style>"


def _page(n: int) -> bytes:
    unique = f"<script>window.__STATE__={{'id': {n}, 'pad': '{'p' * 3000}'}}</script>".encode()
    return (
        b"<!DOCTYPE html>\n<html><head>" + CSS + b"</head><body>" + NAV
        + b"<main><h1>Produkt " + str(n).encode() + b"</h1>\xe4\xff</main>" + unique
        + b"<footer>tiny</footer></body></html>"
    )  # fmt: skip


def test_split_and_join_give_the_page_back_byte_for_byte():
    page = _page(1)
    parts = hb.split(page)
    assert b"".join(p if isinstance(p, bytes) else p[0] for p in parts) == page
    blocks = [p[0] for p in parts if isinstance(p, tuple)]
    assert CSS in blocks and NAV in blocks  # large blocks; the tiny footer stays literal
    assert all(len(b) >= hb.MIN_BLOCK for b in blocks)
    keyed = {hashlib.sha256(b).hexdigest(): b for b in blocks}
    skel = hb.skeleton(
        page,
        [hashlib.sha256(p[0]).hexdigest() if isinstance(p, tuple) else p for p in parts],
    )
    assert hb.is_skeleton(skel) and not hb.is_skeleton(page)
    assert hb.join(skel, keyed.__getitem__) == page


def test_nested_and_broken_markup():
    nested = b"<nav>" + b"<nav>" + b"x" * 3000 + b"</nav>" + b"y" * 10 + b"</nav><p>after</p>"
    parts = hb.split(nested)
    assert parts[0] == (nested[: nested.index(b"<p>")],)  # the outer nav, whole
    unclosed = b"<html><script>" + b"z" * 5000
    assert hb.split(unclosed) == [unclosed]


def test_a_wrong_block_or_a_broken_record_is_refused():
    page = _page(2)
    parts = hb.split(page)
    keys = [hashlib.sha256(p[0]).hexdigest() if isinstance(p, tuple) else p for p in parts]
    skel = hb.skeleton(page, keys)
    with pytest.raises(hb.BrokenSkeleton):
        hb.join(skel, lambda k: b"something else")
    with pytest.raises(hb.BrokenSkeleton):
        hb.join(skel[:-10], lambda k: b"")
    with pytest.raises(hb.BrokenSkeleton):
        hb.join(b"<html>not a skeleton", lambda k: b"")


async def test_the_worker_stores_shared_blocks_once_and_the_coordinator_reads_pages_back(
    tmp_path,
):
    store = RawStore(tmp_path)
    store.bind(None)
    uploads: list[tuple[str, str]] = []

    async def upload(kind: str, sha: str, data: bytes) -> None:
        uploads.append((kind, sha))
        store.put(kind, sha, data)

    ctx = JobContext(upload_raw=upload)
    handlers._BLOCKS = handlers._SeenBlocks()
    first = await handlers._store_html(ctx, "shop.example", _page(1))
    second = await handlers._store_html(ctx, "shop.example", _page(2))
    third = await handlers._store_html(ctx, "shop.example", _page(3))
    other = await handlers._store_html(ctx, "other.example", _page(4))
    kinds = [k for k, _ in uploads]
    assert kinds.count("html_block") == 2  # CSS and nav, once each; per-page scripts inline
    assert store.read_html(first) == _page(1)  # first page: plain
    assert store.read_html(second) == _page(2) and store.read_html(third) == _page(3)
    assert store.read_html(other) == _page(4)  # another shop: its first page is plain
    # the skeleton holds only what is not shared
    raw = zstandard.ZstdDecompressor().decompress(store.get("html", third))
    assert hb.is_skeleton(raw) and len(raw) < len(_page(3)) - len(NAV) - len(CSS) + 500
