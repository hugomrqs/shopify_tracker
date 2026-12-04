"""One-off diagnostic: inspect products_normalized to see whether it has
the migrated GCS image URLs or stale/missing data. Not part of the regular
pipeline — safe to delete after use.
"""

import os
from collections import Counter

from crawler import firestore_store


def main() -> None:
    project_id = os.environ.get("GOOGLE_CLOUD_PROJECT")
    db = firestore_store.get_client(project_id)

    normalized = list(db.collection("products_normalized").stream())
    print(f"products_normalized: {len(normalized)} docs")

    brand_counts = Counter()
    with_images = 0
    gcs_images = 0
    sample_missing = []
    sample_stale = []
    crawl_dates = Counter()

    for doc in normalized:
        d = doc.to_dict()
        brand_counts[d.get("brand", "?")] += 1
        images = d.get("images") or []
        crawl_dates[d.get("last_crawl_date", "?")] += 1
        if images:
            with_images += 1
            if any("storage.googleapis.com" in u for u in images):
                gcs_images += 1
            elif len(sample_stale) < 3:
                sample_stale.append((doc.id, images[0]))
        elif len(sample_missing) < 5:
            sample_missing.append(doc.id)

    print(f"with non-empty images[]: {with_images} / {len(normalized)}")
    print(f"with GCS images: {gcs_images}")
    print(f"last_crawl_date distribution: {dict(crawl_dates)}")
    print(f"brand distribution: {dict(brand_counts)}")
    print(f"sample docs with NO images: {sample_missing}")
    print(f"sample docs with STALE (non-GCS) images: {sample_stale}")

    raw = list(db.collection("products").stream())
    print(f"\nraw products: {len(raw)} docs")
    status_counts = Counter(d.to_dict().get("category_mapping_status", "?") for d in raw)
    raw_brand_counts = Counter(d.to_dict().get("brand", "?") for d in raw)
    print(f"category_mapping_status distribution: {dict(status_counts)}")
    print(f"raw brand distribution: {dict(raw_brand_counts)}")


if __name__ == "__main__":
    main()
