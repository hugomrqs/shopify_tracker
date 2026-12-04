"""Precomputed KPIs over products_v2: assortment + price quartiles (spec T6).

Firestore has neither group-by nor percentiles, and the data only changes
once a day: the daily job aggregates products_v2 once, in memory, and the
dashboard reads a single document.

    kpis/{YYYY-MM-DD}   (and kpis/latest, a copy of the last one)
      computed_at, fx_date, include_low_confidence
      scope:       {active_references, excluded_no_category, excluded_no_price,
                    excluded_low_confidence, low_confidence, included_references,
                    excluded_zero_price, excluded_no_category_by_status}
      assortment:  {by_fn4: {fn4: {styles, references, brands}},
                    by_brand_fn4 / by_brand_fn5: {brand: {code: {styles, references}}}}
      quartiles:   {by_fn4 / by_fn5: {code: {n, min, q1, median, q3, max, promo_share}},
                    by_brand_fn4: {brand: {fn4: {...}}}}
      labels:      {fn4: {code: label}, fn5: {code: label}}

Scope: `status == active` references with a category AND a reference price.
`low_confidence` categories (fuzzy title guesses) are excluded by default
and counted in `scope` — `include_low_confidence=True` keeps them, to measure
how much the categorization quality (T7) moves the KPIs. Every excluded
reference is counted, never silently dropped.

Quartiles are on `reference_price.full_price_eur` (full price, so a sale
doesn't move a brand's positioning), linear interpolation between order
statistics — the same as numpy.percentile's default and SQL PERCENTILE_CONT:
position (n - 1) * p in the sorted values. n < 4 -> q1/median/q3 null.
A full price <= 0 EUR (free samples, gift items) is kept in the assortment
counts but left out of the quartiles, and counted in scope.excluded_zero_price.

The doc is always dated with the run date: products_v2 only holds the
current state, so a KPI doc can't be recomputed for a past date.

Usage:
    python -m crawler.kpis --dry-run [--include-low-confidence]
    python -m crawler.kpis --dry-run --source live [--dump docs.json]  # products_v2 still empty:
                                                  # build the docs from a live crawl (T4 dry-run path)
    python -m crawler.kpis --dry-run --source json --json docs.json
    python -m crawler.kpis --write                # real write (humans / daily job only)
"""

import argparse
import copy
import json
import logging
import math
import os
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timezone

logger = logging.getLogger(__name__)

KPI_COLLECTION = "kpis"
SOURCE_COLLECTION = "products_v2"
PROJECTION = ["status", "brand_slug", "style_id", "category", "category_mapping_status", "reference_price"]
PAGE_SIZE = 1000
MAX_DOC_BYTES = 900_000  # Firestore limit is 1 MiB; split by brand above this
MIN_N_FOR_QUARTILES = 4
NO_FN5 = "_none"


# --------------------------------------------------------------------------
# Pure aggregation
# --------------------------------------------------------------------------


def percentile(sorted_values: list[float], p: float) -> float:
    """Linear interpolation (numpy.percentile default / PERCENTILE_CONT)."""
    pos = (len(sorted_values) - 1) * p
    lo, hi = math.floor(pos), math.ceil(pos)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def price_summary(prices: list[float], on_sale: list[bool]) -> dict:
    values = sorted(prices)
    n = len(values)
    enough = n >= MIN_N_FOR_QUARTILES
    q = (lambda p: round(percentile(values, p), 2)) if enough else (lambda p: None)
    return {
        "n": n,
        "min": round(values[0], 2) if n else None,
        "q1": q(0.25),
        "median": q(0.5),
        "q3": q(0.75),
        "max": round(values[-1], 2) if n else None,
        "promo_share": round(sum(on_sale) / n, 4) if n else None,
    }


def _classify(doc: dict, include_low_confidence: bool) -> str:
    """Why a doc is (not) in scope: included / inactive / no_category / no_price / low_confidence."""
    if doc.get("status") != "active":
        return "inactive"
    category = doc.get("category") or {}
    if not category.get("fn4_code"):
        return "no_category"
    ref = doc.get("reference_price") or {}
    if ref.get("full_price_eur") is None:
        return "no_price"
    if doc.get("category_mapping_status") == "low_confidence" and not include_low_confidence:
        return "low_confidence"
    return "included"


def aggregate(docs, include_low_confidence: bool = False) -> dict:
    """scope + assortment + quartiles from products_v2 docs (any iterable)."""
    scope = Counter()
    no_category_by_status = Counter()
    fx_dates = Counter()
    # (dimension key tuple) -> {"styles": set, "refs": int, "brands": set, "prices": [], "sale": []}
    groups: dict = defaultdict(lambda: {"styles": set(), "refs": 0, "brands": set(), "prices": [], "sale": []})

    for doc in docs:
        kind = _classify(doc, include_low_confidence)
        if kind == "inactive":
            continue
        scope["active_references"] += 1
        if doc.get("category_mapping_status") == "low_confidence" and kind in ("included", "low_confidence"):
            scope["low_confidence"] += 1
        if kind == "no_category":
            no_category_by_status[doc.get("category_mapping_status") or "none"] += 1
        if kind != "included":
            scope[f"excluded_{kind}"] += 1
            continue
        scope["included_references"] += 1
        brand = doc["brand_slug"]
        fn4 = doc["category"]["fn4_code"]
        fn5 = doc["category"].get("fn5_code") or NO_FN5
        ref = doc["reference_price"]
        full = float(ref["full_price_eur"])
        sale = ref.get("amount_eur") is not None and float(ref["amount_eur"]) < full
        priced = full > 0
        if not priced:
            scope["excluded_zero_price"] += 1
        if ref.get("fx_date"):
            fx_dates[ref["fx_date"]] += 1
        for key in (("fn4", fn4), ("fn5", fn5), ("brand_fn4", brand, fn4), ("brand_fn5", brand, fn5)):
            g = groups[key]
            g["styles"].add(doc["style_id"])
            g["refs"] += 1
            g["brands"].add(brand)
            if priced:
                g["prices"].append(full)
                g["sale"].append(sale)

    def counts(g, with_brands=False):
        out = {"styles": len(g["styles"]), "references": g["refs"]}
        if with_brands:
            out["brands"] = len(g["brands"])
        return out

    assortment = {"by_fn4": {}, "by_brand_fn4": defaultdict(dict), "by_brand_fn5": defaultdict(dict)}
    quartiles = {"by_fn4": {}, "by_fn5": {}, "by_brand_fn4": defaultdict(dict)}
    for key, g in sorted(groups.items()):
        dim = key[0]
        if dim == "fn4":
            assortment["by_fn4"][key[1]] = counts(g, with_brands=True)
            quartiles["by_fn4"][key[1]] = price_summary(g["prices"], g["sale"])
        elif dim == "fn5":
            quartiles["by_fn5"][key[1]] = price_summary(g["prices"], g["sale"])
        elif dim == "brand_fn4":
            assortment["by_brand_fn4"][key[1]][key[2]] = counts(g)
            quartiles["by_brand_fn4"][key[1]][key[2]] = price_summary(g["prices"], g["sale"])
        elif dim == "brand_fn5":
            assortment["by_brand_fn5"][key[1]][key[2]] = counts(g)

    for name in ("active_references", "excluded_no_category", "excluded_no_price", "excluded_low_confidence", "low_confidence", "included_references", "excluded_zero_price"):
        scope.setdefault(name, 0)
    return {
        "scope": {**scope, "excluded_no_category_by_status": dict(no_category_by_status)},
        "assortment": {k: dict(v) for k, v in assortment.items()},
        "quartiles": {k: dict(v) for k, v in quartiles.items()},
        "fx_date": fx_dates.most_common(1)[0][0] if fx_dates else None,
        "include_low_confidence": include_low_confidence,
    }


def check_consistency(agg: dict) -> None:
    """Sum of by_brand_fn4 references == active - every exclusion."""
    s = agg["scope"]
    total = sum(c["references"] for fn4s in agg["assortment"]["by_brand_fn4"].values() for c in fn4s.values())
    expected = s["active_references"] - s["excluded_no_category"] - s["excluded_no_price"] - s["excluded_low_confidence"]
    if total != expected or total != s["included_references"]:
        raise AssertionError(f"KPI inconsistency: by_brand_fn4 sums to {total}, scope says {expected}")


def build_kpi_doc(agg: dict, computed_at: datetime, labels: dict | None = None) -> dict:
    return {
        "computed_at": computed_at,
        "fx_date": agg["fx_date"],
        "include_low_confidence": agg["include_low_confidence"],
        "scope": agg["scope"],
        "assortment": agg["assortment"],
        "quartiles": agg["quartiles"],
        "labels": labels or {},
    }


def firestore_size(value) -> int:
    """Storage size as Firestore counts it (firebase.google.com/docs/firestore/storage-size):
    string = UTF-8 bytes + 1, number/timestamp 8, bool/null 1, map = sum of
    (field name bytes + 1 + value), array = sum of values."""
    if value is None or isinstance(value, bool):
        return 1
    if isinstance(value, (int, float, datetime)):
        return 8
    if isinstance(value, str):
        return len(value.encode("utf-8")) + 1
    if isinstance(value, dict):
        return sum(len(str(k).encode("utf-8")) + 1 + firestore_size(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return sum(firestore_size(v) for v in value)
    raise TypeError(type(value))


def doc_size(doc_id: str, doc: dict) -> int:
    """Document size = name (collection + id path) + fields + 32 bytes."""
    return len(f"{KPI_COLLECTION}/{doc_id}".encode("utf-8")) + 1 + 16 + firestore_size(doc) + 32


BRAND_SECTIONS = (("assortment", "by_brand_fn4"), ("assortment", "by_brand_fn5"), ("quartiles", "by_brand_fn4"))


def split_if_too_big(doc_id: str, doc: dict, max_bytes: int = MAX_DOC_BYTES) -> tuple[dict, dict[str, dict]]:
    """(main doc, {brand-slug: sub doc}). Only splits when the doc would
    exceed `max_bytes`: by_brand_* sections move to kpis/{date}/brands/{brand}."""
    if doc_size(doc_id, doc) <= max_bytes:
        return doc, {}
    main = copy.deepcopy(doc)
    subs: dict[str, dict] = defaultdict(dict)
    for section, key in BRAND_SECTIONS:
        for brand, data in main[section].pop(key).items():
            subs[brand].setdefault(section, {})[key] = data
    main["brands_split"] = sorted(subs)
    return main, dict(subs)


# --------------------------------------------------------------------------
# I/O
# --------------------------------------------------------------------------


def iter_products_v2(db):
    """Single cursor-paginated read of products_v2 with a projection on the
    fields the KPIs need (no images/prices history transferred)."""
    query = db.collection(SOURCE_COLLECTION).select(PROJECTION).order_by("__name__").limit(PAGE_SIZE)
    last = None
    while True:
        page = list((query.start_after(last) if last else query).stream())
        for snap in page:
            yield snap.to_dict()
        if len(page) < PAGE_SIZE:
            return
        last = page[-1]


def write_kpis(db, kpi_date: str, doc: dict) -> None:
    """Idempotent: overwrites kpis/{date} (and its brand sub-docs) and kpis/latest."""
    main, subs = split_if_too_big(kpi_date, doc)
    col = db.collection(KPI_COLLECTION)
    batch = db.batch()
    batch.set(col.document(kpi_date), main)
    batch.set(col.document("latest"), {**main, "date": kpi_date})
    for brand, sub in subs.items():
        batch.set(col.document(kpi_date).collection("brands").document(brand), sub)
    batch.commit()


def labels() -> dict:
    from crawler.taxonomy import load_fn4, load_fn5

    return {"fn4": load_fn4(), "fn5": load_fn5()}


def run(db, kpi_date: str, include_low_confidence: bool = False, now: datetime | None = None) -> dict:
    """Daily job entry point: read products_v2, aggregate, write."""
    agg = aggregate(iter_products_v2(db), include_low_confidence)
    check_consistency(agg)
    doc = build_kpi_doc(agg, now or datetime.now(timezone.utc), labels())
    write_kpis(db, kpi_date, doc)
    return doc


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def live_docs(brands=None) -> list[dict]:
    """products_v2 docs as T4's dry-run would write them (live crawl, no write)."""
    from crawler import products_v2
    from crawler.shops import SHOPS

    store = products_v2.ReadOnlyStore(None)
    run_date = date.today().isoformat()
    fx = products_v2.prepare_fx(store, run_date)
    categories = products_v2.CategoryContext.load()
    docs = []
    for shop in SHOPS:
        if brands and shop["brand"] not in brands:
            continue
        result = products_v2.process_brand(shop, products_v2.crawl_shop(shop), store, run_date, fx, categories)
        docs += list(result.docs.values())
    return docs


def _print_report(agg: dict, doc: dict, kpi_date: str, lbl: dict) -> None:
    s = agg["scope"]
    print(f"\nKPIs {kpi_date} — include_low_confidence={agg['include_low_confidence']}, fx_date={agg['fx_date']}")
    print("scope:", json.dumps(s, ensure_ascii=False))
    by_brand = agg["assortment"]["by_brand_fn4"]
    fn4s = sorted(agg["assortment"]["by_fn4"], key=lambda c: -agg["assortment"]["by_fn4"][c]["references"])
    print("\nAssortment brand x FN4 (styles/references):")
    header = f"{'brand':<18}" + "".join(f"{c:>10}" for c in fn4s) + f"{'TOTAL':>12}"
    print(header)
    for brand in sorted(by_brand):
        cells = "".join(
            f"{(str(by_brand[brand][c]['styles']) + '/' + str(by_brand[brand][c]['references'])) if c in by_brand[brand] else '.':>10}" for c in fn4s
        )
        tot_s = sum(v["styles"] for v in by_brand[brand].values())
        tot_r = sum(v["references"] for v in by_brand[brand].values())
        print(f"{brand[:18]:<18}{cells}{str(tot_s) + '/' + str(tot_r):>12}")
    tot = agg["assortment"]["by_fn4"]
    print(f"{'ALL (styles/refs)':<18}" + "".join(f"{str(tot[c]['styles']) + '/' + str(tot[c]['references']):>10}" for c in fn4s))
    print(f"{'brands':<18}" + "".join(f"{tot[c]['brands']:>10}" for c in fn4s))
    print("\nQuartiles by FN4 (full price EUR):")
    print(f"{'fn4':<5}{'label':<22}{'n':>6}{'min':>9}{'q1':>9}{'median':>9}{'q3':>9}{'max':>9}{'promo':>7}")
    for c in fn4s:
        q = agg["quartiles"]["by_fn4"][c]
        f = lambda v: f"{v:>9.0f}" if v is not None else f"{'-':>9}"  # noqa: E731
        print(f"{c:<5}{lbl['fn4'].get(c, '?')[:21]:<22}{q['n']:>6}{f(q['min'])}{f(q['q1'])}{f(q['median'])}{f(q['q3'])}{f(q['max'])}{q['promo_share']:>7.0%}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--write", action="store_true", help="really write kpis/{date} + kpis/latest")
    parser.add_argument("--include-low-confidence", action="store_true", help="keep low_confidence categories in the KPIs")
    parser.add_argument("--source", choices=["firestore", "live", "json"], default="firestore")
    parser.add_argument("--json", help="--source json: products_v2 docs dump to read")
    parser.add_argument("--dump", help="--source live: save the built docs to this JSON file")
    parser.add_argument("--brand", action="append")
    args = parser.parse_args()
    if args.write and args.source != "firestore":
        parser.error("--write only from --source firestore")

    started = time.monotonic()
    db = None
    if args.source == "firestore":
        from crawler import firestore_store

        db = firestore_store.get_client(os.environ.get("GOOGLE_CLOUD_PROJECT"))
        docs = list(iter_products_v2(db))
    elif args.source == "live":
        docs = live_docs(args.brand)
        if args.dump:
            with open(args.dump, "w", encoding="utf-8") as f:
                json.dump(docs, f, default=str, ensure_ascii=False)
    else:
        with open(args.json, encoding="utf-8") as f:
            docs = json.load(f)
    loaded = time.monotonic()
    kpi_date = date.today().isoformat()

    lbl = labels()
    agg = aggregate(docs, args.include_low_confidence)
    check_consistency(agg)
    doc = build_kpi_doc(agg, datetime.now(timezone.utc), lbl)
    main_doc, subs = split_if_too_big(kpi_date, doc)
    _print_report(agg, doc, kpi_date, lbl)

    other = aggregate(docs, not args.include_low_confidence)
    check_consistency(other)
    print(f"\nImpact of low_confidence ({len(docs)} docs): included refs {agg['scope']['included_references']} "
          f"-> {other['scope']['included_references']} with include_low_confidence={other['include_low_confidence']}")
    print(f"{'fn4':<5}{'refs':>7}{'refs*':>7}{'median':>9}{'median*':>9}   (* = other mode)")
    for c in sorted(set(agg["quartiles"]["by_fn4"]) | set(other["quartiles"]["by_fn4"])):
        a, b = agg["quartiles"]["by_fn4"].get(c, {}), other["quartiles"]["by_fn4"].get(c, {})
        m = lambda q: f"{q['median']:>9.0f}" if q.get("median") is not None else f"{'-':>9}"  # noqa: E731
        print(f"{c:<5}{a.get('n', 0):>7}{b.get('n', 0):>7}{m(a)}{m(b)}")

    size = doc_size(kpi_date, doc)
    print(f"\nkpis/{kpi_date}: {size} bytes (Firestore size), split into brand sub-docs: {bool(subs)}")
    print(f"load {loaded - started:.1f}s, aggregate+report {time.monotonic() - loaded:.1f}s, total {time.monotonic() - started:.1f}s")
    if args.write:
        write_kpis(db, kpi_date, doc)
        print("written")
    else:
        print("[DRY RUN] nothing written")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    main()
