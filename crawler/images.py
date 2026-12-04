"""Download product images, rename them, and re-host them on GCS.

Renaming scheme: {brand-slug}_{handle-slug}_{NN}[_packshot].{ext}
- NN is the 1-based position in the product's original `images` order.
- _packshot is appended when the packshot heuristic (see `_looks_like_packshot`)
  decides the image is a product-on-plain-background shot rather than a
  lifestyle/model photo. This is a best-effort local heuristic (border-pixel
  uniformity), not a trained classifier — expect it to be wrong on some
  brands, particularly ones that shoot packshots on a non-white background
  or lifestyle shots with a lot of empty backdrop.
"""

import logging
import re
from io import BytesIO
from urllib.parse import urlparse

import numpy as np
import requests
from google.cloud import storage
from PIL import Image

logger = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (compatible; SoeurMarketWatch/1.0; contact hmarques@soeur.fr)"
TIMEOUT_SECONDS = 30

# Border strip sampled from each edge, as a fraction of width/height.
BORDER_FRACTION = 0.05
# A packshot background is expected to be bright and near-uniform.
BRIGHTNESS_THRESHOLD = 225
UNIFORMITY_STDDEV_THRESHOLD = 12


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def _extension_from_url(url: str) -> str:
    path = urlparse(url).path
    ext = path.rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else "jpg"
    # Shopify CDN URLs sometimes carry a size suffix before the real
    # extension gets lost to query params; keep it simple and safe.
    if ext not in {"jpg", "jpeg", "png", "webp", "gif"}:
        ext = "jpg"
    return ext


def _looks_like_packshot(image_bytes: bytes) -> bool | None:
    """Best-effort heuristic: uniform, bright border pixels => plain background.

    Returns None when the image can't be analyzed (corrupt/unsupported data),
    so the caller can skip the _packshot suffix rather than guess.
    """
    try:
        img = Image.open(BytesIO(image_bytes))
        # Cap decode size before touching pixels: source photos can be
        # several thousand px per side, and decoding those to a full-size
        # numpy array under 16-way concurrency is what OOM-killed the first
        # full-catalog run. The border-uniformity check only needs a coarse
        # view, so downscaling first is free accuracy-wise and cuts peak
        # memory/CPU per image by orders of magnitude.
        img.thumbnail((512, 512))
        arr = np.asarray(img.convert("RGB"))
    except Exception:
        return None

    h, w = arr.shape[:2]
    if h < 10 or w < 10:
        return None

    bh = max(1, int(h * BORDER_FRACTION))
    bw = max(1, int(w * BORDER_FRACTION))
    border_pixels = np.concatenate(
        [
            arr[:bh, :, :].reshape(-1, 3),
            arr[-bh:, :, :].reshape(-1, 3),
            arr[:, :bw, :].reshape(-1, 3),
            arr[:, -bw:, :].reshape(-1, 3),
        ]
    )

    brightness = float(border_pixels.mean())
    uniformity = float(border_pixels.std())
    return brightness > BRIGHTNESS_THRESHOLD and uniformity < UNIFORMITY_STDDEV_THRESHOLD


def build_filename(brand: str, handle: str, position: int, is_packshot: bool | None, ext: str) -> str:
    suffix = "_packshot" if is_packshot else ""
    return f"{_slugify(brand)}_{_slugify(handle)}_{position:02d}{suffix}.{ext}"


def migrate_product_images(
    storage_client: storage.Client,
    bucket_name: str,
    brand: str,
    handle: str,
    source_urls: list[str],
    session: requests.Session | None = None,
) -> list[str]:
    """Download each source image, classify it, upload it renamed to GCS.

    Returns the new public GCS URLs in the same order as source_urls. A URL
    that fails to download/upload is dropped (logged, not raised) so one bad
    image doesn't block the rest of the product's images.
    """
    bucket = storage_client.bucket(bucket_name)
    session = session or requests.Session()
    session.headers.setdefault("User-Agent", USER_AGENT)

    new_urls = []
    for position, source_url in enumerate(source_urls, start=1):
        try:
            resp = session.get(source_url, timeout=TIMEOUT_SECONDS)
            resp.raise_for_status()
            content = resp.content
        except Exception:
            logger.exception("%s / %s: failed to download image %s", brand, handle, source_url)
            continue

        is_packshot = _looks_like_packshot(content)
        ext = _extension_from_url(source_url)
        filename = build_filename(brand, handle, position, is_packshot, ext)
        blob_path = f"{_slugify(brand)}/{filename}"

        blob = bucket.blob(blob_path)
        content_type = f"image/{'jpeg' if ext == 'jpg' else ext}"
        try:
            blob.upload_from_string(content, content_type=content_type)
        except Exception:
            logger.exception("%s / %s: failed to upload image %s as %s", brand, handle, source_url, blob_path)
            continue

        new_urls.append(f"https://storage.googleapis.com/{bucket_name}/{blob_path}")

    return new_urls
