"""Profile picture processing for Wifiskeleton Drive.

Uploads are decoded with Pillow, cropped to a square, resized to 256x256 and
re-encoded as WebP. Re-encoding strips EXIF/GPS data and anything that was not
actually image pixels, so what gets stored is always a plain small image.
"""

import io
from PIL import Image, ImageOps

MAX_UPLOAD_BYTES = 3 * 1024 * 1024
MAX_PIXELS = 25_000_000
SIZE = 256

Image.MAX_IMAGE_PIXELS = MAX_PIXELS


def process_avatar(raw):
    """Return (webp_bytes, error). Exactly one of them is None."""
    if not raw:
        return None, "Choose an image first."
    if len(raw) > MAX_UPLOAD_BYTES:
        return None, "That image is too big (3 MB max)."
    try:
        probe = Image.open(io.BytesIO(raw))
        probe.verify()
        img = Image.open(io.BytesIO(raw))
        if img.format not in ("PNG", "JPEG", "WEBP", "GIF"):
            return None, "Use a PNG, JPG, WebP or GIF."
        if img.width * img.height > MAX_PIXELS:
            return None, "That image is too large."
        img.seek(0)  # first frame of animated files
        img = ImageOps.exif_transpose(img)
        img = img.convert("RGBA")
        img = ImageOps.fit(img, (SIZE, SIZE), Image.LANCZOS, centering=(0.5, 0.4))
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[3])
        out = io.BytesIO()
        bg.save(out, "WEBP", quality=86, method=4)
        return out.getvalue(), None
    except Exception:
        return None, "That file isn't a valid image."
