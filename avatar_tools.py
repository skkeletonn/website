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


# Skin-tone detection: a rough first-pass filter for obviously NSFW avatars
# (e.g. "corn or gore"). It flags images where an overwhelming majority of
# pixels fall in the skin-tone color range. This is a heuristic, not a real
# content classifier - the owner can always override via the admin flags.
_SKIN_R = (95, 200, 255)
_SKIN_G = (40, 165, 220)
_SKIN_B = (20, 140, 200)
_SKIN_MIN = 0.60  # fraction of skin-tone pixels that triggers a flag


def _is_skin(r, g, b):
    return (r >= _SKIN_R[0] and r <= _SKIN_R[1] and
            g >= _SKIN_G[0] and g <= _SKIN_G[1] and
            b >= _SKIN_B[0] and b <= _SKIN_B[1])


def check_avatar_content(raw):
    """Return (flagged, reason). flagged=True means the image looks like it
    should be reviewed (heuristic skin-tone dominance)."""
    try:
        img = Image.open(io.BytesIO(raw))
        img.seek(0)
        img = img.convert("RGB")
        img = img.resize((64, 64), Image.LANCZOS)
        px = img.load()
        total = 0
        skin = 0
        for y in range(64):
            for x in range(64):
                r, g, b = px[x, y]
                total += 1
                if _is_skin(r, g, b):
                    skin += 1
        ratio = skin / total if total else 0
        if ratio >= _SKIN_MIN:
            return True, "looks like a photo of skin (auto-flagged for review)"
        return False, ""
    except Exception:
        return False, ""
