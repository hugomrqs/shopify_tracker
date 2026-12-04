"""Color-extraction coverage report over the bronze `products` collection.

Read-only: runs crawler/colors.py over every stored product and prints, per
brand, the share of colored references with a `color` and with a
`color_family`, where colors came from (option/tags/title/handle), the
written justification of brands under the target, a sample of products
still without color, and a sample of title -> name for the manual "name no
longer contains the color" check.

Usage:
    GOOGLE_CLOUD_PROJECT=<project-id> python -m crawler.colors_report
    python -m crawler.colors_report --brand Soeur --samples 20
    python -m crawler.colors_report --from-json dump.json   # offline, same report

Bronze docs only keep image URLs (no variant -> image links), so per-color
image filtering isn't exercised here; colors/names/families are.
"""

import argparse
import json
import os
import random
import re
from collections import Counter, defaultdict

from crawler import colors
from crawler.slugs import fold

COLOR_TARGET = 0.95
FAMILY_TARGET = 0.85


def bronze_to_shopify(doc: dict) -> dict | None:
    """Rebuild the raw-Shopify shape colors.extract_color_refs expects from
    a bronze `products` doc (its top-level fields mirror the home market).

    Returns None for docs that only exist through a secondary market (no
    home-market title/variants — e.g. a Frankie Shop EU-only product): they
    have no home identity and products_v2 ignores them (spec T4).
    """
    if not doc.get("title") or "variants" not in doc:
        return None
    return {
        "id": doc.get("shopify_id"),
        "title": doc.get("title"),
        "handle": doc.get("handle"),
        "tags": doc.get("tags") or [],
        "product_type": doc.get("product_type"),
        "options": doc.get("options") or [],
        "variants": doc.get("variants") or [],
        "images": doc.get("images") or [],
    }


def _iter_docs(from_json: str | None):
    if from_json:
        with open(from_json, encoding="utf-8") as f:
            yield from json.load(f)
        return
    # Imported lazily so --from-json works without Firestore credentials.
    from normalize_categories import _iter_all
    from crawler import firestore_store

    db = firestore_store.get_client(os.environ.get("GOOGLE_CLOUD_PROJECT"))
    for snap in _iter_all(db.collection("products")):
        yield snap.to_dict()


def color_left_in_name(name: str, color: str | None) -> bool:
    """True when the raw color value still appears (whole words, case- and
    accent-insensitive) in the derived name."""
    if not color:
        return False
    pattern = re.escape(fold(color).strip()).replace(r"\ ", r"[\s\-]+")
    return re.search(rf"(?<![^\W_]){pattern}(?![^\W_])", fold(name)) is not None


def _pct(n: int, d: int) -> str:
    return f"{100 * n / d:5.1f}%" if d else "   - "


def run(from_json: str | None, brand_filter: str | None, samples: int, seed: int) -> None:
    stats: dict[str, Counter] = defaultdict(Counter)
    sources: dict[str, Counter] = defaultdict(Counter)
    missing: dict[str, list] = defaultdict(list)
    no_family: dict[str, Counter] = defaultdict(Counter)
    name_rows: dict[str, list] = defaultdict(list)

    for doc in _iter_docs(from_json):
        brand = doc.get("brand") or ""
        if brand_filter and brand != brand_filter:
            continue
        product = bronze_to_shopify(doc)
        if product is None:
            stats[brand]["orphans"] += 1
            continue
        refs = colors.extract_color_refs(product, brand)
        stats[brand]["products"] += 1
        if len(refs) > 1:
            stats[brand]["multicolor_products"] += 1
        for ref in refs:
            stats[brand]["refs"] += 1
            sources[brand][ref["color_source"] or "none"] += 1
            if ref["color"]:
                stats[brand]["color"] += 1
                if color_left_in_name(ref["name"], ref["color"]):
                    stats[brand]["color_in_name"] += 1
            else:
                missing[brand].append((product.get("product_type") or "(none)", product["title"], product["handle"]))
            if ref["color_family"]:
                stats[brand]["family"] += 1
            elif ref["color"]:
                no_family[brand][ref["color"]] += 1
            name_rows[brand].append((product["title"], ref))

    brands = sorted(stats)
    header = f"{'brand':<20} {'products':>8} {'refs':>6} {'multi':>6} {'color':>7} {'family':>7} {'orphans':>8}  sources"
    print("Color coverage per brand (bronze `products`, read-only)")
    print(header)
    print("-" * len(header))
    total = Counter()
    for brand in brands:
        s = stats[brand]
        total.update(s)
        src = ", ".join(f"{k}: {v}" for k, v in sources[brand].most_common())
        print(
            f"{brand:<20} {s['products']:>8} {s['refs']:>6} {s['multicolor_products']:>6} "
            f"{_pct(s['color'], s['refs']):>7} {_pct(s['family'], s['refs']):>7} {s['orphans']:>8}  {src}"
        )
    print("-" * len(header))
    print(
        f"{'TOTAL':<20} {total['products']:>8} {total['refs']:>6} {total['multicolor_products']:>6} "
        f"{_pct(total['color'], total['refs']):>7} {_pct(total['family'], total['refs']):>7} {total['orphans']:>8}"
    )
    family_ok = total["refs"] and total["family"] / total["refs"] >= FAMILY_TARGET
    print(
        f"\ncolor_family overall: {_pct(total['family'], total['refs']).strip()} "
        f"(target {FAMILY_TARGET:.0%}: {'OK' if family_ok else 'NOT MET'}); "
        f"among refs with a color: {_pct(total['family'], total['color']).strip()}"
    )
    print(f"refs whose name still contains the color value: {total['color_in_name']}")

    print(f"\nBrands under the {COLOR_TARGET:.0%} color target:")
    under = [b for b in brands if stats[b]["refs"] and stats[b]["color"] / stats[b]["refs"] < COLOR_TARGET]
    if not under:
        print("  none")
    for brand in under:
        s = stats[brand]
        note = colors.load_brand_rules(brand).coverage_note or "NO WRITTEN JUSTIFICATION (add coverage_note to the brand's taxonomy/colors file)"
        print(f"\n  {brand} — {_pct(s['color'], s['refs']).strip()} ({s['refs'] - s['color']} refs without color)")
        print(f"    Justification: {note}")
        by_type = Counter(pt for pt, _, _ in missing[brand])
        print("    Without color, by product_type: " + ", ".join(f"{pt} ({n})" for pt, n in by_type.most_common(8)))

    rng = random.Random(seed)
    for brand in brands:
        print(f"\n=== {brand}")
        if missing[brand]:
            print("  Products without color (sample):")
            for pt, title, handle in rng.sample(missing[brand], min(8, len(missing[brand]))):
                print(f"    [{pt}] {title!r} ({handle})")
        if no_family[brand]:
            print("  Colors without family (most frequent): " + ", ".join(f"{c!r} ({n})" for c, n in no_family[brand].most_common(12)))
        if samples:
            print(f"  Name check, {samples} random references (title -> name | color | family | source):")
            rows = name_rows[brand]
            for title, ref in rng.sample(rows, min(samples, len(rows))):
                flag = "  <-- COLOR STILL IN NAME" if color_left_in_name(ref["name"], ref["color"]) else ""
                print(f"    {title!r} -> {ref['name']!r} | {ref['color']!r} | {ref['color_family']} | {ref['color_source']}{flag}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--brand", help="only this brand (exact name as in crawler/shops.py)")
    parser.add_argument("--samples", type=int, default=20, help="references per brand in the name check (0 = none)")
    parser.add_argument("--seed", type=int, default=0, help="sampling seed, for a reproducible report")
    parser.add_argument("--from-json", help="read a local JSON dump (list of products docs) instead of Firestore")
    args = parser.parse_args()
    run(args.from_json, args.brand, args.samples, args.seed)


if __name__ == "__main__":
    main()
