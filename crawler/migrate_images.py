"""One-off backfill: move product images from brand CDNs to our own GCS
bucket, renamed to {brand}_{handle}_{NN}[_packshot].{ext}.

Run locally:
    GOOGLE_CLOUD_PROJECT=<project-id> python -m crawler.migrate_images --brand "Musier Paris"
    GOOGLE_CLOUD_PROJECT=<project-id> python -m crawler.migrate_images   # all brands

Safe to re-run: a product whose `images` are already GCS URLs (bucket name
in every URL) is skipped, unless --force is passed.
"""

import argparse
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from google.cloud import firestore, storage

from crawler import firestore_store, images

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

BUCKET_NAME = "soeur-shopify-product-images"
MAX_WORKERS = 16

_thread_local = threading.local()


def _thread_session() -> requests.Session:
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        _thread_local.session = session
    return session


def _already_migrated(product_images: list[str]) -> bool:
    return bool(product_images) and all(f"storage.googleapis.com/{BUCKET_NAME}/" in url for url in product_images)


def _migrate_one(storage_client: storage.Client, doc: firestore.DocumentSnapshot) -> str:
    """Returns "migrated", "skipped", or "failed" for logging/counting."""
    data = doc.to_dict()
    source_images = data.get("source_images") or data.get("images") or []
    if not source_images:
        return "skipped"

    handle = data.get("handle") or doc.id
    try:
        new_urls = images.migrate_product_images(
            storage_client, BUCKET_NAME, data.get("brand", "unknown"), handle, source_images, _thread_session()
        )
    except Exception:
        logger.exception("%s: image migration failed", doc.id)
        return "failed"

    if not new_urls:
        logger.warning("%s: no images migrated (all downloads/uploads failed)", doc.id)
        return "failed"

    doc.reference.update({"images": new_urls, "source_images": source_images})
    logger.info("%s: migrated %d/%d image(s)", doc.id, len(new_urls), len(source_images))
    return "migrated"


def migrate(brand: str | None, force: bool, limit: int | None) -> None:
    project_id = os.environ.get("GOOGLE_CLOUD_PROJECT")
    db = firestore_store.get_client(project_id)
    storage_client = storage.Client(project=project_id)

    query = db.collection("products")
    if brand:
        query = query.where(filter=firestore.FieldFilter("brand", "==", brand))

    docs = list(query.stream())
    if not force:
        docs = [d for d in docs if not _already_migrated(d.to_dict().get("images") or [])]
    if limit:
        docs = docs[:limit]

    logger.info(
        "Migrating images for %d product(s)%s with %d workers", len(docs), f" (brand={brand})" if brand else "", MAX_WORKERS
    )

    counts = {"migrated": 0, "skipped": 0, "failed": 0}
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = [pool.submit(_migrate_one, storage_client, doc) for doc in docs]
        for future in as_completed(futures):
            counts[future.result()] += 1

    logger.info("Done. migrated=%d skipped=%d failed=%d", counts["migrated"], counts["skipped"], counts["failed"])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--brand", default=None, help="Only migrate this brand (exact match, e.g. 'Musier Paris')")
    parser.add_argument("--force", action="store_true", help="Re-migrate even if already on GCS")
    parser.add_argument("--limit", type=int, default=None, help="Cap number of products (testing)")
    args = parser.parse_args()
    migrate(args.brand, args.force, args.limit)


if __name__ == "__main__":
    main()
