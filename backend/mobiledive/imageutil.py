"""Image helpers: PNG size parsing, optional Pillow downscale/JPEG encoding."""

from __future__ import annotations

import base64
import struct

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def png_size(data: bytes) -> tuple[int, int]:
    """Read (width, height) from a PNG byte string without Pillow."""
    if len(data) < 24 or data[:8] != PNG_SIGNATURE or data[12:16] != b"IHDR":
        raise ValueError("not a PNG image")
    width, height = struct.unpack(">II", data[16:24])
    if width <= 0 or height <= 0:
        raise ValueError("invalid PNG dimensions")
    return int(width), int(height)


def prepare_image(
    png: bytes,
    max_side: int = 1024,
    jpeg_quality: int = 70,
    crop: tuple[int, int, int, int] | list[int] | None = None,
) -> tuple[bytes, str]:
    """Downscale and re-encode a screenshot for a vision model.

    ``crop`` is an optional normalized (0-1000) rectangle ``(x1, y1, x2, y2)``
    relative to the screenshot; useful for focusing a board or dialog while
    sending fewer pixels.  Uses Pillow when available; otherwise returns the
    original PNG untouched (crop is ignored without Pillow).
    """
    try:
        from PIL import Image
    except Exception:
        return png, "image/png"
    try:
        import io

        with Image.open(io.BytesIO(png)) as source:
            img = source.convert("RGB")
            if crop is not None:
                try:
                    x1, y1, x2, y2 = [int(round(float(v))) for v in crop]
                except Exception:
                    raise ValueError("crop must be [x1, y1, x2, y2] in 0-1000 normalized coordinates")
                x1, x2 = sorted((max(0, min(1000, x1)), max(0, min(1000, x2))))
                y1, y2 = sorted((max(0, min(1000, y1)), max(0, min(1000, y2))))
                if x2 - x1 < 10 or y2 - y1 < 10:
                    raise ValueError("crop rectangle is too small")
                w, h = img.size
                box = (
                    int(round(x1 * w / 1000.0)),
                    int(round(y1 * h / 1000.0)),
                    int(round(x2 * w / 1000.0)),
                    int(round(y2 * h / 1000.0)),
                )
                img = img.crop(box)
            w, h = img.size
            longest = max(w, h)
            if longest > max_side:
                scale = max_side / float(longest)
                img = img.resize((max(1, int(round(w * scale))), max(1, int(round(h * scale)))), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=int(jpeg_quality), optimize=False)
            return buf.getvalue(), "image/jpeg"
    except ValueError:
        raise
    except Exception:
        return png, "image/png"


def data_url(image: bytes, mime: str) -> str:
    return f"data:{mime};base64," + base64.b64encode(image).decode("ascii")