"""Site-wide blocks of a page stored once: a page skeleton plus shared blocks.

A shop's product pages repeat the same large blocks byte for byte: the navigation
catalogue (IKEA: ~850 KB of app state), stylesheets, icon sprites, header, footer.
Compression barely helps across pages (the blocks are larger than a compressor's
window), so the archive would hold each copy again.

`split` cuts a page into literal runs and blocks (top-level <script>, <style>, <svg>,
<template>, <header>, <nav>, <footer> of at least MIN_BLOCK bytes), working on the raw
bytes so `join` gives the page back byte for byte. The caller decides which blocks
are kept apart (on a worker: those already seen on another page of the domain);
the others stay inline. The skeleton is a small binary record:

    MAGIC, sha256 of the whole page (32 bytes), part count (4 bytes), then per part:
    type 0 (literal) + length (4 bytes) + bytes, or type 1 (block) + key (64 ASCII hex)

A reader recognises a skeleton by MAGIC (no HTML page starts with it), joins it with
the blocks and checks the hash of the result.
"""

import hashlib
import re
import struct
from collections.abc import Callable

MAGIC = b"\x00POS-HTML-BLOCKS-1\n"
MIN_BLOCK = 2048
_OPEN = re.compile(rb"<(script|style|svg|template|header|nav|footer)\b[^>]*>", re.I)
_NO_NESTING = {b"script", b"style"}  # their content is raw text: the first close ends them


class BrokenSkeleton(ValueError):
    pass


def _block_end(body: bytes, tag: bytes, start: int) -> int | None:
    """Index just past the closing tag that matches the element opened at `start`."""
    close = re.compile(rb"</" + tag + rb"\s*>", re.I)
    if tag.lower() in _NO_NESTING:
        m = close.search(body, start)
        return m.end() if m else None
    opener = re.compile(rb"<" + tag + rb"\b[^>]*>", re.I)
    depth, pos = 1, start
    while depth:
        c = close.search(body, pos)
        if c is None:
            return None
        o = opener.search(body, pos, c.start())
        if o is not None:
            depth += 1
            pos = o.end()
        else:
            depth -= 1
            pos = c.end()
    return pos


def split(body: bytes) -> list[bytes | tuple[bytes]]:
    """Literal runs (bytes) and candidate blocks (1-tuples of bytes), in order; joined
    they are `body`. Blocks inside a block are not split further."""
    parts: list[bytes | tuple[bytes]] = []
    pos = last = 0
    while (m := _OPEN.search(body, pos)) is not None:
        end = _block_end(body, m.group(1), m.end())
        if end is None:  # unclosed: the rest stays literal
            break
        if end - m.start() >= MIN_BLOCK:
            if m.start() > last:
                parts.append(body[last : m.start()])
            parts.append((body[m.start() : end],))
            last = end
        pos = end
    if last < len(body):
        parts.append(body[last:])
    return parts


def skeleton(body: bytes, parts: list[bytes | str]) -> bytes:
    """The skeleton record: `parts` are literal bytes or block keys (64-char hex str)."""
    out = [MAGIC, hashlib.sha256(body).digest(), struct.pack(">I", len(parts))]
    for p in parts:
        if isinstance(p, str):
            key = p.encode()
            if len(key) != 64:
                raise ValueError("block keys are 64-character hex")
            out += [b"\x01", key]
        else:
            out += [b"\x00", struct.pack(">I", len(p)), p]
    return b"".join(out)


def is_skeleton(data: bytes) -> bool:
    return data.startswith(MAGIC)


def keys(data: bytes) -> list[str]:
    return [p for p in _parts(data)[1] if isinstance(p, str)]


def _parts(data: bytes) -> tuple[bytes, list[bytes | str]]:
    if not is_skeleton(data):
        raise BrokenSkeleton("not a skeleton")
    try:
        i = len(MAGIC)
        digest = data[i : i + 32]
        (count,) = struct.unpack(">I", data[i + 32 : i + 36])
        i += 36
        parts: list[bytes | str] = []
        for _ in range(count):
            kind = data[i]
            i += 1
            if kind == 0:
                (n,) = struct.unpack(">I", data[i : i + 4])
                parts.append(data[i + 4 : i + 4 + n])
                i += 4 + n
            elif kind == 1:
                parts.append(data[i : i + 64].decode("ascii"))
                i += 64
            else:
                raise BrokenSkeleton(f"unknown part type {kind}")
    except (struct.error, IndexError, UnicodeDecodeError) as e:
        raise BrokenSkeleton(str(e)) from e
    return digest, parts


def join(data: bytes, block: Callable[[str], bytes]) -> bytes:
    """The page a skeleton stands for; `block(key)` gives a block's bytes. Raises
    BrokenSkeleton when the result is not the page that was split."""
    digest, parts = _parts(data)
    body = b"".join(block(p) if isinstance(p, str) else p for p in parts)
    if hashlib.sha256(body).digest() != digest:
        raise BrokenSkeleton("the joined page does not match its hash")
    return body
