"""Product thumbnails: one small colour image per product, made on the worker.

The image a shop serves can be large (several MB, 4000 px) and its URL can die;
what is kept is a WebP of at most `px` pixels on the long side (about 5–12 KB at
256 px), colour and transparency kept. Images are untrusted input: the pixel count
is capped before decoding (decompression bombs), and anything Pillow cannot read
(SVG, HTML error pages, truncated files) is reported, not raised.
"""

import io
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_PIXELS = 60_000_000  # 7,700 px square; product photos are far below
MIN_PX, MAX_PX = 32, 1024
QUALITY = 80

Image.MAX_IMAGE_PIXELS = MAX_PIXELS  # Pillow raises DecompressionBombError above 2x


class NotAnImage(ValueError):
    pass


def make(data: bytes, px: int) -> tuple[bytes, dict[str, Any]]:
    """WebP thumbnail of `data`, at most `px` on the long side (never enlarged)."""
    px = max(MIN_PX, min(MAX_PX, int(px)))
    try:
        with Image.open(io.BytesIO(data)) as im:
            fmt = im.format
            width, height = im.size
            if width * height > MAX_PIXELS:
                raise NotAnImage(f"too many pixels ({width}x{height})")
            im.draft("RGB", (px * 2, px * 2))  # JPEG: decode at a reduced scale, faster
            frame = ImageOps.exif_transpose(im)  # first frame of an animation
            # an alpha channel, or a tRNS colour key (palette, RGB and greyscale PNGs)
            alpha = frame.mode in ("RGBA", "LA", "PA") or "transparency" in frame.info
            frame = frame.convert("RGBA" if alpha else "RGB")
            frame.thumbnail((px, px), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            frame.save(buf, "WEBP", quality=QUALITY, method=6)
    except NotAnImage:
        raise
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError, ValueError) as e:
        raise NotAnImage(type(e).__name__) from e
    out = buf.getvalue()
    return out, {
        "format": fmt,
        "width": width,
        "height": height,
        "thumb_width": frame.width,
        "thumb_height": frame.height,
        "thumb_bytes": len(out),
    }
