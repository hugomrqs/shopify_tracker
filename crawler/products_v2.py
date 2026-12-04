"""products_v2 — one Firestore doc per colored reference, with per-currency
price history (docs/specs/products_v2.md, T4).

    products_v2/{brand-slug}_{home_shopify_id}_{color-slug}

Unlike the bronze `products` upsert (one read-modify-write per product per
market), a brand is processed in one go: every market of the brand is
crawled first and kept in memory, the colored references are built from
all of them, existing docs are read in batches (`get_all`), and each
reference is written once (`batch`).

Layers, so the logic is testable without Firestore or network:
  - `build_brand()` — pure: markets' raw Shopify products -> references
    with this run's price observations per currency;
  - `merge_doc()` — pure: existing doc + this run -> new doc;
  - `process_brand()` — orchestration against a store (`FirestoreV2Store`
    for real, `ReadOnlyStore` for --dry-run, fakes in tests).

Usage:
    python -m crawler.products_v2 --dry-run [--brand Rains ...]   # live crawl, no write
    python -m crawler.products_v2 --write [--brand Rains ...]     # real write (humans only)
The daily job (crawler/main.py) calls `process_brand()` after its crawl.
"""

import argparse
import json
import logging
import os
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from urllib.parse import urlsplit, urlunsplit

from crawler import colors
from crawler import fx as fxmod
from crawler.exclusions import load_exclusions
from crawler.firestore_store import _market_key
from crawler.price_history import apply_price, compute_current_and_stats, normalize_amount
from crawler.slugs import slugify

logger = logging.getLogger(__name__)

COLLECTION = "products_v2"
FX_COLLECTION = "fx_rates"
GET_ALL_CHUNK = 300  # spec: get_all by batches of <= 300 refs
BATCH_MAX_OPS = 500  # Firestore batch limit
MARKET_DELAY_SECONDS = 2
# Mass-discontinue guard: a home market answering 200 with an empty or
# truncated catalog (anti-bot page, pagination breaking early) must not
# discontinue a whole brand in one run. Above this share of the brand's
# active references (and at least that many), nothing is discontinued.
DISCONTINUE_GUARD_RATIO = 0.20
DISCONTINUE_GUARD_MIN = 50


# --------------------------------------------------------------------------
# Inputs / intermediate results
# --------------------------------------------------------------------------


@dataclass
class MarketCrawl:
    """One market's crawl result. `products is None` means the crawl failed."""

    base_url: str
    products: list[dict] | None
    currency: str | None = None

    @property
    def ok(self) -> bool:
        return self.products is not None

    @property
    def key(self) -> str:
        return _market_key(self.base_url)


@dataclass
class Observation:
    amount: float
    compare_at: object  # raw Shopify value; normalized by price_history
    market: str  # market key that provided this currency


@dataclass
class RefBuild:
    """One colored reference as seen in this run."""

    doc_id: str
    identity: dict
    home_currency: str | None
    observations: dict[str, Observation] = field(default_factory=dict)


@dataclass
class BrandBuild:
    brand: str
    brand_slug: str
    home_ok: bool
    refs: dict[str, RefBuild] = field(default_factory=dict)
    stats: Counter = field(default_factory=Counter)
    excluded: Counter = field(default_factory=Counter)
    currencies: dict[str, str] = field(default_factory=dict)  # market key -> currency
    failed_markets: set[str] = field(default_factory=set)


@dataclass
class CategoryContext:
    """FN4/FN5 codebooks + per-brand mappings, loaded once per run."""

    fn4: dict
    fn5: dict
    mappings: dict = field(default_factory=dict)

    @classmethod
    def load(cls) -> "CategoryContext":
        from crawler.taxonomy import load_fn4, load_fn5

        return cls(load_fn4(), load_fn5())

    def resolve(self, brand: str, product: dict) -> dict:
        # Reuse normalize_categories.resolve (no copy of the logic).
        import normalize_categories

        if brand not in self.mappings:
            self.mappings[brand] = normalize_categories.load_mapping(brand)
        update, _ = normalize_categories.resolve(
            {"product_type": product.get("product_type"), "title": product.get("title"), "tags": product.get("tags") or []},
            self.mappings[brand],
            self.fn4,
            self.fn5,
        )
        return update


# --------------------------------------------------------------------------
# Pure building blocks
# --------------------------------------------------------------------------


def product_url(base_url: str, handle: str) -> str:
    """{base_url}/products/{handle}, keeping a market's query string
    ("...?country=GB") after the path instead of before it."""
    parts = urlsplit(base_url)
    path = parts.path.rstrip("/") + f"/products/{handle}"
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


def instance_prefix(base_url: str) -> str:
    """Id prefix of an included secondary orphan: the market host's first
    label ("eu.thefrankieshop.com" -> "eu"). Markets sharing a host share a
    Shopify instance (same ids), so they map to the same prefix."""
    return slugify(urlsplit(base_url).netloc.split(".")[0])


def ref_price(variants: list[dict]) -> tuple[float, object] | None:
    """(min price, compare_at of that variant) over the reference's variants."""
    best = None
    for variant in variants:
        try:
            amount = normalize_amount(variant.get("price"))
        except ValueError:
            continue
        if best is None or amount < best[0]:
            best = (amount, variant.get("compare_at_price"))
    return best


def sizes_available(product: dict, variants: list[dict]) -> list[str]:
    """Sizes (non-color option values) of the available variants."""
    color_option = colors.find_color_option(product)
    color_field = color_option[0] if color_option else None
    fields = [
        f"option{option.get('position') or i + 1}"
        for i, option in enumerate(product.get("options") or [])
        if isinstance(option, dict) and (option.get("name") or "").strip().lower() != "title"
    ]
    fields = [f for f in fields if f != color_field]
    sizes: list[str] = []
    for variant in variants:
        if not variant.get("available"):
            continue
        size = " / ".join(str(variant[f]) for f in fields if variant.get(f))
        if size and size not in sizes:
            sizes.append(size)
    return sizes


def _identity(brand, brand_slug, id_part, product, cref, crawl: MarketCrawl, categories: CategoryContext, orphan: bool) -> dict:
    return {
        "brand": brand,
        "brand_slug": brand_slug,
        "name": cref["name"],
        "title": product.get("title"),
        "color": cref["color"],
        "color_slug": cref["color_slug"],
        "color_family": cref["color_family"],
        "color_source": cref["color_source"],
        "style_id": f"{brand_slug}_{id_part}",
        "shopify_id": product.get("id"),
        "handle": product.get("handle"),
        "product_type": product.get("product_type"),
        "source_url": product_url(crawl.base_url, product.get("handle") or ""),
        "images": cref["images"],
        **categories.resolve(brand, product),
        "available": any(v.get("available") for v in cref["variants"]),
        "sizes_available": sizes_available(product, cref["variants"]),
        "home_market": crawl.key,
        "secondary_orphan": orphan,
    }


def _observe(ref: RefBuild, variants: list[dict], crawl: MarketCrawl) -> None:
    if not crawl.currency or crawl.currency in ref.observations:
        return
    price = ref_price(variants)
    if price is not None:
        ref.observations[crawl.currency] = Observation(price[0], price[1], crawl.key)


def _match_color(sec_ref: dict, entries: list[tuple[dict, RefBuild]], n_sec_refs: int) -> RefBuild | None:
    """Home reference a secondary market's colored reference belongs to:
    shared variant ids (Markets-shared catalogs), else same color slug, else
    the only color on both sides (separate instance, titles translated)."""
    sec_ids = {v.get("id") for v in sec_ref["variants"]}
    for cref, ref in entries:
        if sec_ids & {v.get("id") for v in cref["variants"]}:
            return ref
    for cref, ref in entries:
        if cref["color_slug"] == sec_ref["color_slug"]:
            return ref
    if len(entries) == 1 and n_sec_refs == 1:
        return entries[0][1]
    return None


def build_brand(shop: dict, crawls: list[MarketCrawl], categories: CategoryContext) -> BrandBuild:
    """References of one brand from this run's crawls (pure).

    - home market = first of shop["markets"]; if it failed, nothing is built
      (identity comes from it, and nothing may be marked discontinued);
    - non-products (taxonomy/exclusions.json) are skipped and counted;
    - secondary products match home ones by shopify id, then handle (as
      handle_to_home_id in main.py), colors by variant id / color slug;
    - two markets with the same currency: the first in shops.py order wins;
    - secondary-only products: ignored, or included under their own
      instance id when shop["secondary_orphans"] == "include".
    """
    brand = shop["brand"]
    brand_slug = slugify(brand)
    build = BrandBuild(brand, brand_slug, home_ok=bool(crawls) and crawls[0].ok)
    build.failed_markets = {c.key for c in crawls if not c.ok}
    if not build.home_ok:
        logger.warning("%s: home market failed, products_v2 not updated", brand)
        return build
    exclusions = load_exclusions(brand)
    policy = shop.get("secondary_orphans", "ignore")

    usable: list[MarketCrawl] = []
    currency_owner: dict[str, str] = {}
    for crawl in crawls:
        if not crawl.ok:
            continue
        build.currencies[crawl.key] = crawl.currency
        if not crawl.currency:
            logger.warning("%s / %s: currency unknown, prices skipped", brand, crawl.base_url)
            build.stats["markets_without_currency"] += 1
        elif crawl.currency in currency_owner:
            logger.warning("%s / %s: currency %s already provided by %s, market ignored", brand, crawl.base_url, crawl.currency, currency_owner[crawl.currency])
            build.stats["duplicate_currency_markets"] += 1
            continue
        else:
            currency_owner[crawl.currency] = crawl.key
        usable.append(crawl)

    home = crawls[0]
    # id / handle -> [(color ref, RefBuild)], or None for an excluded product
    # (so its secondary copies are neither priced nor counted as orphans).
    by_id: dict = {}
    by_handle: dict = {}

    def add_product(product, crawl, id_part, orphan):
        entries = []
        for cref in colors.extract_color_refs(product, brand):
            doc_id = f"{brand_slug}_{id_part}_{cref['color_slug']}"
            ref = RefBuild(doc_id, _identity(brand, brand_slug, id_part, product, cref, crawl, categories, orphan), crawl.currency)
            _observe(ref, cref["variants"], crawl)
            build.refs[doc_id] = ref
            entries.append((cref, ref))
        return entries

    for product in home.products:
        build.stats["shopify_products"] += 1
        reason = exclusions.reason(product)
        entries = None
        if reason:
            build.excluded[reason] += 1
        else:
            entries = add_product(product, home, product["id"], orphan=False)
        by_id[product.get("id")] = entries
        if product.get("handle"):
            by_handle.setdefault(product["handle"], entries)

    missing = object()
    orphans: dict = {}  # (prefix, id or handle) -> entries
    ignored: set = set()
    for crawl in usable:
        if crawl is home:
            continue
        prefix = instance_prefix(crawl.base_url)
        for product in crawl.products:
            entries = by_id.get(product.get("id"), missing)
            if entries is missing:
                entries = by_handle.get(product.get("handle"), missing)
            if entries is None:
                continue
            if entries is missing:
                if exclusions.reason(product):
                    build.stats["excluded_secondary"] += 1
                    continue
                okey = (prefix, product.get("id"))
                hkey = (prefix, "h:" + str(product.get("handle")))
                if policy != "include":
                    if okey not in ignored:
                        ignored.add(okey)
                        logger.debug("%s / %s: orphan %s ignored", brand, crawl.base_url, product.get("handle"))
                    continue
                entries = orphans.get(okey) or orphans.get(hkey)
                if entries is None:
                    entries = add_product(product, crawl, f"{prefix}-{product['id']}", orphan=True)
                    orphans[okey] = orphans[hkey] = entries
                    build.stats["orphans_included"] += 1
                    continue
            sec_refs = colors.extract_color_refs(product, brand)
            for sec_ref in sec_refs:
                ref = _match_color(sec_ref, entries, len(sec_refs))
                if ref is None:
                    build.stats["unmatched_secondary_colors"] += 1
                    continue
                _observe(ref, sec_ref["variants"], crawl)
    build.stats["orphans_ignored"] = len(ignored)
    if ignored:
        logger.info("%s: %d secondary-only products ignored", brand, len(ignored))
    build.stats["refs"] = len(build.refs)
    build.stats["excluded"] = sum(build.excluded.values())
    return build


def merge_doc(
    existing: dict | None,
    ref: RefBuild,
    run_date: str,
    fx: fxmod.FxRates | None,
    failed_markets: set[str],
    now: datetime,
) -> tuple[dict, dict]:
    """New products_v2 doc for `ref`, and flags {created, prices_changed, revived}.

    current_prices only lists currencies seen *this run* (with last_seen);
    a currency not seen this run leaves current_prices (its history stays in
    `prices`) — unless the market that provides it failed this run, in which
    case its previous current entry is kept as is: a crawl failure is not a
    product withdrawal.
    """
    prices = (existing or {}).get("prices") or {}
    changed = False
    for currency, obs in sorted(ref.observations.items()):
        prices, currency_changed = apply_price(prices, currency, obs.amount, obs.compare_at, run_date)
        changed = changed or currency_changed
    all_current, price_stats = compute_current_and_stats(prices)
    previous_current = (existing or {}).get("current_prices") or {}
    current = {}
    for currency, entry in all_current.items():
        if currency in ref.observations:
            current[currency] = {**entry, "last_seen": run_date, "market": ref.observations[currency].market}
        elif currency in previous_current and previous_current[currency].get("market") in failed_markets:
            current[currency] = previous_current[currency]
    doc = {
        **ref.identity,
        "prices": prices,
        "current_prices": current,
        "price_stats": price_stats,
        "reference_price": fxmod.reference_price(current, ref.home_currency, fx),
        "status": "active",
        "first_seen_at": (existing or {}).get("first_seen_at") or now,
        "last_seen_at": now,
        "last_crawl_date": run_date,
    }
    flags = {
        "created": existing is None,
        "prices_changed": existing is not None and changed,
        "revived": existing is not None and existing.get("status") == "discontinued",
    }
    return doc, flags


# --------------------------------------------------------------------------
# Stores
# --------------------------------------------------------------------------


class FirestoreV2Store:
    """Batched reads/writes of products_v2 and fx_rates."""

    def __init__(self, db):
        self.db = db
        self.col = db.collection(COLLECTION)

    def get_many(self, doc_ids: list[str]) -> dict[str, dict]:
        out = {}
        for i in range(0, len(doc_ids), GET_ALL_CHUNK):
            refs = [self.col.document(d) for d in doc_ids[i : i + GET_ALL_CHUNK]]
            for snap in self.db.get_all(refs):
                if snap.exists:
                    out[snap.id] = snap.to_dict()
        return out

    def active_ids(self, brand_slug: str) -> dict[str, str | None]:
        """{doc id: source market key} of the brand's active references —
        projection on `home_market` only, no full doc read."""
        from google.cloud.firestore import FieldFilter

        query = (
            self.col.where(filter=FieldFilter("brand_slug", "==", brand_slug))
            .where(filter=FieldFilter("status", "==", "active"))
            .select(["home_market"])
            .order_by("__name__")
            .limit(1000)
        )
        ids: dict[str, str | None] = {}
        last = None
        while True:
            page = list((query.start_after(last) if last else query).stream())
            ids.update({snap.id: (snap.to_dict() or {}).get("home_market") for snap in page})
            if len(page) < 1000:
                return ids
            last = page[-1]

    def write(self, docs: dict[str, dict], patches: dict[str, dict]) -> None:
        ops = [("set", i, d) for i, d in docs.items()] + [("update", i, p) for i, p in patches.items()]
        for start in range(0, len(ops), BATCH_MAX_OPS):
            batch = self.db.batch()
            for kind, doc_id, data in ops[start : start + BATCH_MAX_OPS]:
                getattr(batch, kind)(self.col.document(doc_id), data)
            batch.commit()

    def latest_fx(self) -> fxmod.FxRates | None:
        docs = list(self.db.collection(FX_COLLECTION).order_by("__name__", direction="DESCENDING").limit(1).stream())
        return fxmod.FxRates.from_doc(docs[0].to_dict()) if docs else None

    def save_fx(self, rates: fxmod.FxRates) -> None:
        self.db.collection(FX_COLLECTION).document(rates.date).set(rates.to_doc())


class ReadOnlyStore:
    """--dry-run store: reads go to `reader` (or see an empty collection
    when None), writes are only recorded in memory — never sent."""

    def __init__(self, reader=None):
        self.reader = reader
        self.written: dict[str, dict] = {}
        self.patched: dict[str, dict] = {}

    def get_many(self, doc_ids):
        return self.reader.get_many(doc_ids) if self.reader else {}

    def active_ids(self, brand_slug):
        return self.reader.active_ids(brand_slug) if self.reader else {}

    def write(self, docs, patches):
        self.written.update(docs)
        self.patched.update(patches)

    def latest_fx(self):
        return self.reader.latest_fx() if self.reader else None

    def save_fx(self, rates):
        pass


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------


@dataclass
class BrandResult:
    brand: str
    summary: dict
    docs: dict[str, dict] = field(default_factory=dict)


def process_brand(shop, crawls, store, run_date, fx, categories, now=None) -> BrandResult:
    """Build, merge and write one brand. Marks discontinued only when the
    home market succeeded (build_brand returns home_ok=False otherwise)."""
    now = now or datetime.now(timezone.utc)
    build = build_brand(shop, crawls, categories)
    summary = {**build.stats, "excluded_by_reason": dict(build.excluded), "currencies": build.currencies, "failed_markets": sorted(build.failed_markets)}
    if not build.home_ok:
        summary["skipped"] = "home market failed"
        return BrandResult(build.brand, summary)
    existing = store.get_many(list(build.refs))
    docs, counts = {}, Counter()
    for doc_id, ref in build.refs.items():
        doc, flags = merge_doc(existing.get(doc_id), ref, run_date, fx, build.failed_markets, now)
        docs[doc_id] = doc
        counts.update(k for k, v in flags.items() if v)
    active = store.active_ids(build.brand_slug)
    # A reference not seen is only discontinued when the market that
    # provides it (home market, or an orphan's own market) succeeded: a
    # failed crawl is not a withdrawal. Unknown source = home market.
    home_key = crawls[0].key
    to_discontinue = sorted(
        doc_id for doc_id, source in active.items()
        if doc_id not in docs and (source or home_key) not in build.failed_markets
    )
    guard = len(to_discontinue) >= DISCONTINUE_GUARD_MIN and len(to_discontinue) > DISCONTINUE_GUARD_RATIO * len(active)
    if guard:
        logger.warning(
            "%s: %d of %d active references not seen — more than %.0f%%, looks like a truncated catalog: NONE discontinued this run",
            build.brand, len(to_discontinue), len(active), 100 * DISCONTINUE_GUARD_RATIO,
        )
    patches = {} if guard else {doc_id: {"status": "discontinued", "discontinued_at": now} for doc_id in to_discontinue}
    store.write(docs, patches)
    summary.update(
        created=counts["created"],
        prices_changed=counts["prices_changed"],
        revived=counts["revived"],
        discontinued=len(patches),
        discontinue_guard=guard,
        discontinue_blocked=len(to_discontinue) if guard else 0,
        with_color=sum(1 for d in docs.values() if d["color"]),
        with_family=sum(1 for d in docs.values() if d["color_family"]),
        with_reference_price=sum(1 for d in docs.values() if d["reference_price"]),
    )
    return BrandResult(build.brand, summary, docs)


def prepare_fx(store, run_date: str) -> fxmod.FxRates | None:
    """Rates for this run (fetched once), stored in fx_rates when fresh."""
    rates = fxmod.resolve_rates(run_date, fxmod.fetch_ecb_rates, store.latest_fx)
    if rates is not None and rates.source == "ecb":
        store.save_fx(rates)
    return rates


def crawl_shop(shop: dict, fetch=None) -> list[MarketCrawl]:
    """Crawl every market of a shop (live), keeping failures as such."""
    if fetch is None:
        from crawler.fetch import fetch_all_products as fetch
    crawls = []
    for i, base_url in enumerate(shop["markets"]):
        if i:
            time.sleep(MARKET_DELAY_SECONDS)
        try:
            products, currency = fetch(base_url)
            crawls.append(MarketCrawl(base_url, products, currency))
        except Exception:
            logger.exception("%s / %s: crawl failed", shop["brand"], base_url)
            crawls.append(MarketCrawl(base_url, None))
    return crawls


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _json_default(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TypeError(repr(value))


def _example_docs(docs: dict[str, dict], n: int, orphans: bool = False) -> list[dict]:
    """A few representative docs: most currencies first, distinct styles."""
    pool = [{"_doc_id": doc_id, **d} for doc_id, d in docs.items() if d["secondary_orphan"] == orphans]
    pool.sort(key=lambda d: (-len(d["current_prices"]), not any(c["on_sale"] for c in d["current_prices"].values()), d["style_id"], d["color_slug"]))
    out, styles = [], set()
    for doc in pool:
        if doc["style_id"] in styles and len(styles) < len({d["style_id"] for d in pool}):
            continue
        styles.add(doc["style_id"])
        shown = dict(doc)
        if len(shown["images"]) > 2:
            shown["images"] = shown["images"][:2] + [f"... (+{len(doc['images']) - 2})"]
        out.append(shown)
        if len(out) == n:
            break
    return out


def _print_brand(result: BrandResult, elapsed: float, examples: int) -> None:
    s = result.summary
    refs = s.get("refs", 0)
    pct = lambda n: f"{100 * n / refs:.1f}%" if refs else "-"  # noqa: E731
    print(f"\n=== {result.brand} ({elapsed:.0f}s)")
    if s.get("skipped"):
        print(f"  SKIPPED: {s['skipped']} (failed markets: {s['failed_markets']})")
        return
    print(
        f"  Shopify products (home): {s.get('shopify_products', 0)} | colored refs: {refs} | excluded: {s.get('excluded', 0)} {s.get('excluded_by_reason')}"
    )
    print(
        f"  secondary orphans ignored: {s.get('orphans_ignored', 0)} | included: {s.get('orphans_included', 0)} | unmatched secondary colors: {s.get('unmatched_secondary_colors', 0)}"
        f" | duplicate-currency markets: {s.get('duplicate_currency_markets', 0)} | failed markets: {s['failed_markets']}"
    )
    print(f"  color: {pct(s['with_color'])} | color_family: {pct(s['with_family'])} | reference_price: {pct(s['with_reference_price'])}")
    print(f"  currencies by market: {s['currencies']}")
    found = Counter(c for d in result.docs.values() for c in d["current_prices"])
    print(f"  refs per currency: {dict(found)}")
    print(f"  would write: created {s['created']}, prices changed {s['prices_changed']}, revived {s['revived']}, discontinued {s['discontinued']}")
    for doc in _example_docs(result.docs, examples):
        print(json.dumps(doc, default=_json_default, ensure_ascii=False, indent=1))
    if s.get("orphans_included"):
        print(f"  --- {min(examples, s['orphans_included'])} included secondary orphans:")
        for doc in _example_docs(result.docs, examples, orphans=True):
            print(json.dumps(doc, default=_json_default, ensure_ascii=False, indent=1))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="crawl live, build, print — write nothing")
    mode.add_argument("--write", action="store_true", help="really write products_v2 / fx_rates (humans only)")
    parser.add_argument("--brand", action="append", help="only this brand (repeatable), as in crawler/shops.py")
    parser.add_argument("--offline", action="store_true", help="dry-run without reading Firestore (existing docs = none)")
    parser.add_argument("--examples", type=int, default=3)
    args = parser.parse_args()

    from crawler.shops import SHOPS

    shops = [s for s in SHOPS if not args.brand or s["brand"] in args.brand]
    unknown = set(args.brand or []) - {s["brand"] for s in shops}
    if unknown:
        parser.error(f"unknown brand(s): {sorted(unknown)}")

    run_date = date.today().isoformat()
    reader = None
    if not args.offline:
        from crawler import firestore_store

        reader = FirestoreV2Store(firestore_store.get_client(os.environ.get("GOOGLE_CLOUD_PROJECT")))
    store = ReadOnlyStore(reader) if args.dry_run else reader
    if store is None:
        parser.error("--write needs Firestore (no --offline)")

    started = time.monotonic()
    fx = prepare_fx(store, run_date)
    print(f"FX: {fx.date if fx else None} ({fx.source if fx else 'none'}) {fx.rates if fx else ''}")
    categories = CategoryContext.load()
    totals = Counter()
    for shop in shops:
        t0 = time.monotonic()
        crawls = crawl_shop(shop)
        try:
            result = process_brand(shop, crawls, store, run_date, fx, categories)
        except Exception:
            logger.exception("%s: products_v2 failed", shop["brand"])
            continue
        _print_brand(result, time.monotonic() - t0, args.examples)
        totals.update({k: v for k, v in result.summary.items() if isinstance(v, int)})
    print(f"\n{'[DRY RUN] ' if args.dry_run else ''}total {time.monotonic() - started:.0f}s — {dict(totals)}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    main()
