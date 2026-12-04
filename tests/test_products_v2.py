"""T4 — crawler.products_v2 / crawler.fx, from Shopify JSON fixtures.

No network, no Firestore: stores are in-memory fakes.
"""

import copy
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from crawler import fx as fxmod
from crawler.products_v2 import (
    CategoryContext,
    MarketCrawl,
    ReadOnlyStore,
    build_brand,
    instance_prefix,
    merge_doc,
    process_brand,
    product_url,
)

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 9, 28, 6, 0, tzinfo=timezone.utc)
LATER = datetime(2026, 9, 29, 6, 0, tzinfo=timezone.utc)
FX = fxmod.FxRates("2026-09-25", {"USD": 1.1, "GBP": 0.85, "CHF": 0.95, "SEK": 11.0})


def _fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _repriced(product, factor, new_ids=False):
    """Same product as another market would serve it (converted prices)."""
    p = copy.deepcopy(product)
    for v in p["variants"]:
        v["price"] = f"{float(v['price']) * factor:.2f}"
        if v.get("compare_at_price"):
            v["compare_at_price"] = f"{float(v['compare_at_price']) * factor:.2f}"
    if new_ids:  # separate Shopify instance: same handle, different ids
        p["id"] += 10**9
        for v in p["variants"]:
            v["id"] += 10**9
            v["featured_image"] = None
        for im in p["images"]:
            im["variant_ids"] = []
    return p


def _simple(pid, handle, title, price, color=None, product_type="Robe", compare_at=None, available=True):
    options = [{"name": "Taille", "position": 1, "values": ["S", "M"]}]
    variants = [
        {"id": pid * 10 + i, "option1": size, "price": price, "compare_at_price": compare_at, "available": available}
        for i, size in enumerate(["S", "M"])
    ]
    if color:
        options.append({"name": "Couleur", "position": 2, "values": [color]})
        for v in variants:
            v["option2"] = color
    return {"id": pid, "handle": handle, "title": title, "product_type": product_type, "tags": [], "options": options, "variants": variants, "images": [{"id": pid, "position": 1, "src": f"{handle}.jpg", "variant_ids": []}]}


@pytest.fixture(scope="module")
def categories():
    return CategoryContext.load()


class FakeStore:
    def __init__(self, docs=None):
        self.docs = copy.deepcopy(docs or {})
        self.get_many_calls = []
        self.writes = []

    def get_many(self, ids):
        self.get_many_calls.append(list(ids))
        return {i: copy.deepcopy(self.docs[i]) for i in ids if i in self.docs}

    def active_ids(self, brand_slug):
        return {i: d.get("home_market") for i, d in self.docs.items() if d["brand_slug"] == brand_slug and d["status"] == "active"}

    def write(self, docs, patches):
        self.writes.append((docs, patches))
        self.docs.update(copy.deepcopy(docs))
        for i, patch in patches.items():
            self.docs[i].update(patch)


RAINS = {"brand": "Rains", "markets": ["https://rains.com", "https://uk.rains.com", "https://rains.com/de-ch"]}


def _rains_crawls():
    p = _fixture("rains_rain_pants_regular.json")
    return [
        MarketCrawl("https://rains.com", [p], "EUR"),
        MarketCrawl("https://uk.rains.com", [_repriced(p, 0.9)], "GBP"),
        MarketCrawl("https://rains.com/de-ch", [_repriced(p, 1.0)], "CHF"),
    ]


# ------------------------------------------------------------- building


def test_multicolor_multimarket_rains(categories):
    build = build_brand(RAINS, _rains_crawls(), categories)
    assert build.stats["shopify_products"] == 1
    assert len(build.refs) == 5
    product = _fixture("rains_rain_pants_regular.json")
    black = build.refs[f"rains_{product['id']}_black"]
    assert black.identity["style_id"] == f"rains_{product['id']}"
    assert black.identity["color"] == "Black" and black.identity["name"] == "Rain Pants Regular"
    assert set(black.observations) == {"EUR", "GBP", "CHF"}
    eur_min = min(float(v["price"]) for v in product["variants"] if v["option1"] == "Black")
    assert black.observations["EUR"].amount == eur_min
    assert black.observations["GBP"].amount == round(eur_min * 0.9, 2)
    assert black.identity["source_url"] == "https://rains.com/products/" + product["handle"]
    assert len(black.identity["images"]) == 5


def test_price_is_min_of_variants_with_its_compare_at(categories):
    p = _simple(1, "robe-a", "Robe A", "100.00", color="Noir")
    p["variants"][1]["price"], p["variants"][1]["compare_at_price"] = "80.00", "100.00"
    build = build_brand({"brand": "Rouje", "markets": ["https://www.rouje.com"]}, [MarketCrawl("https://www.rouje.com", [p], "EUR")], categories)
    [ref] = build.refs.values()
    assert (ref.observations["EUR"].amount, ref.observations["EUR"].compare_at) == (80.0, "100.00")


def test_secondary_matched_by_handle_on_separate_instance(categories):
    # Isabel Marant intl: same handle, different product and variant ids.
    shop = {"brand": "Isabel Marant", "markets": ["https://www.isabelmarant.com", "https://intl.isabelmarant.com/en-gb"]}
    home = _simple(1, "veste-ranya", "Veste Ranya", "500.00", color="noir")
    intl = _repriced(home, 0.87, new_ids=True)
    build = build_brand(shop, [MarketCrawl(shop["markets"][0], [home], "EUR"), MarketCrawl(shop["markets"][1], [intl], "GBP")], categories)
    [ref] = build.refs.values()
    assert ref.doc_id == "isabel-marant_1_noir"
    assert set(ref.observations) == {"EUR", "GBP"}
    assert build.stats["orphans_ignored"] == 0


def test_secondary_orphan_is_ignored_and_counted_by_default(categories):
    shop = {"brand": "Staud", "markets": ["https://staud.clothing", "https://staud.clothing/?country=GB"]}
    home = _simple(1, "a", "A | NAVY", "100", color="NAVY")
    orphan = _simple(2, "gb-only", "GB ONLY | RED", "90", color="RED")
    build = build_brand(shop, [MarketCrawl(shop["markets"][0], [home], "USD"), MarketCrawl(shop["markets"][1], [home, orphan], "GBP")], categories)
    assert list(build.refs) == ["staud_1_navy"]
    assert build.stats["orphans_ignored"] == 1
    assert set(build.refs["staud_1_navy"].observations) == {"USD", "GBP"}


def test_secondary_orphans_included_on_own_instance_id(categories):
    shop = {
        "brand": "The Frankie Shop",
        "markets": ["https://www.thefrankieshop.com", "https://eu.thefrankieshop.com/?country=GB&region=GB", "https://eu.thefrankieshop.com/?country=CH&region=CH"],
        "secondary_orphans": "include",
    }
    home = _simple(1, "kent-shirt-black", "Kent Shirt - Black", "200")
    eu_only = _simple(777, "eu-coat-grey", "Eu Coat - Grey", "300")
    crawls = [
        MarketCrawl(shop["markets"][0], [home], "USD"),
        MarketCrawl(shop["markets"][1], [eu_only], "GBP"),
        MarketCrawl(shop["markets"][2], [_repriced(eu_only, 1.1)], "CHF"),
    ]
    build = build_brand(shop, crawls, categories)
    orphan = build.refs["the-frankie-shop_eu-777_grey"]
    assert orphan.identity["secondary_orphan"] is True
    assert orphan.identity["style_id"] == "the-frankie-shop_eu-777"
    assert orphan.identity["source_url"] == "https://eu.thefrankieshop.com/products/eu-coat-grey?country=GB&region=GB"
    assert orphan.home_currency == "GBP"
    assert set(orphan.observations) == {"GBP", "CHF"}
    assert build.stats["orphans_included"] == 1 and build.stats["orphans_ignored"] == 0
    doc, _ = merge_doc(None, orphan, "2026-09-28", FX, set(), NOW)
    assert doc["reference_price"]["source_currency"] == "GBP"
    assert doc["reference_price"]["amount_eur"] == round(300 / 0.85, 2)


def test_duplicate_currency_first_market_wins(categories):
    shop = {"brand": "Musier Paris", "markets": ["https://musier.com", "https://musier.com/?country=CH"]}
    home = _simple(1, "a", "Pantalon Julia Taupe", "100", color="TAUPE")
    ch_in_eur = _repriced(home, 1.5)
    build = build_brand(shop, [MarketCrawl(shop["markets"][0], [home], "EUR"), MarketCrawl(shop["markets"][1], [ch_in_eur], "EUR")], categories)
    [ref] = build.refs.values()
    assert ref.observations["EUR"].amount == 100.0
    assert build.stats["duplicate_currency_markets"] == 1


def test_non_products_are_excluded_and_counted(categories):
    shop = {"brand": "Isabel Marant", "markets": ["https://www.isabelmarant.com", "https://intl.isabelmarant.com/en-gb"]}
    look = _simple(1, "look-8-f26-men", "Look 8 [F26 men]", "0", product_type="Look")
    gift = _simple(2, "gift-card", "Gift Card", "50", product_type="Gift Card")
    real = _simple(3, "pull-antea", "Pull Antea", "300", color="noir")
    intl = [_repriced(look, 1, new_ids=True), _repriced(real, 0.9, new_ids=True)]
    build = build_brand(shop, [MarketCrawl(shop["markets"][0], [look, gift, real], "EUR"), MarketCrawl(shop["markets"][1], intl, "GBP")], categories)
    assert list(build.refs) == ["isabel-marant_3_noir"]
    assert build.stats["excluded"] == 2
    assert build.excluded == {"product_type:Look": 1, "product_type:Gift Card": 1}
    assert build.stats["orphans_ignored"] == 0  # the intl Look copy is not an orphan


def test_home_market_failure_builds_nothing(categories):
    crawls = _rains_crawls()
    crawls[0] = MarketCrawl(crawls[0].base_url, None)
    build = build_brand(RAINS, crawls, categories)
    assert not build.home_ok and not build.refs


def test_category_and_sizes(categories):
    shop = {"brand": "Rouje", "markets": ["https://www.rouje.com"]}
    p = _simple(1, "robe-gabin", "Robe GABIN", "150", color="Noir", product_type="Dresses")
    p["variants"][1]["available"] = False
    [ref] = build_brand(shop, [MarketCrawl(shop["markets"][0], [p], "EUR")], categories).refs.values()
    assert ref.identity["sizes_available"] == ["S"]
    assert ref.identity["available"] is True
    assert "category" in ref.identity and "category_mapping_status" in ref.identity


def test_helpers():
    assert product_url("https://staud.clothing/?country=GB", "a") == "https://staud.clothing/products/a?country=GB"
    assert product_url("https://www.rouje.com/en-gb", "a") == "https://www.rouje.com/en-gb/products/a"
    assert instance_prefix("https://eu.thefrankieshop.com/?country=GB&region=GB") == "eu"


# --------------------------------------------------------------- merging


def test_second_run_without_price_change_does_not_touch_prices(categories):
    store = FakeStore()
    process_brand(RAINS, _rains_crawls(), store, "2026-09-28", FX, categories, now=NOW)
    first = copy.deepcopy(store.docs)
    result = process_brand(RAINS, _rains_crawls(), store, "2026-09-29", FX, categories, now=LATER)
    assert result.summary["created"] == 0 and result.summary["prices_changed"] == 0
    for doc_id, doc in store.docs.items():
        assert doc["prices"] == first[doc_id]["prices"]
        assert doc["first_seen_at"] == NOW and doc["last_seen_at"] == LATER
        assert all(c["last_seen"] == "2026-09-29" for c in doc["current_prices"].values())


def test_price_change_is_recorded(categories):
    store = FakeStore()
    process_brand(RAINS, _rains_crawls(), store, "2026-09-28", FX, categories, now=NOW)
    crawls = _rains_crawls()
    crawls[1] = MarketCrawl(crawls[1].base_url, [_repriced(crawls[0].products[0], 0.8)], "GBP")
    result = process_brand(RAINS, crawls, store, "2026-09-29", FX, categories, now=LATER)
    assert result.summary["prices_changed"] == 5
    doc = next(iter(store.docs.values()))
    assert len(doc["prices"]["GBP"]) == 2 and len(doc["prices"]["EUR"]) == 1


def test_currency_leaves_current_prices_when_product_removed_from_market(categories):
    store = FakeStore()
    process_brand(RAINS, _rains_crawls(), store, "2026-09-28", FX, categories, now=NOW)
    crawls = _rains_crawls()
    crawls[1] = MarketCrawl(crawls[1].base_url, [], "GBP")  # market OK, product gone
    process_brand(RAINS, crawls, store, "2026-09-29", FX, categories, now=LATER)
    for doc in store.docs.values():
        assert set(doc["current_prices"]) == {"EUR", "CHF"}
        assert "GBP" in doc["prices"] and "GBP" in doc["price_stats"]  # history kept


def test_failed_market_keeps_previous_currency_state(categories):
    store = FakeStore()
    process_brand(RAINS, _rains_crawls(), store, "2026-09-28", FX, categories, now=NOW)
    crawls = _rains_crawls()
    crawls[1] = MarketCrawl(crawls[1].base_url, None)  # uk.rains.com down
    process_brand(RAINS, crawls, store, "2026-09-29", FX, categories, now=LATER)
    for doc in store.docs.values():
        assert set(doc["current_prices"]) == {"EUR", "GBP", "CHF"}
        assert doc["current_prices"]["GBP"]["last_seen"] == "2026-09-28"
        assert doc["current_prices"]["EUR"]["last_seen"] == "2026-09-29"


def test_discontinued_then_revived(categories):
    store = FakeStore()
    process_brand(RAINS, _rains_crawls(), store, "2026-09-28", FX, categories, now=NOW)
    crawls = _rains_crawls()
    product = crawls[0].products[0]
    for c in crawls:  # Blue Dusk disappears everywhere
        for p in c.products:
            p["variants"] = [v for v in p["variants"] if v["option1"] != "Blue Dusk"]
            p["options"][0]["values"] = [x for x in p["options"][0]["values"] if x != "Blue Dusk"]
    result = process_brand(RAINS, crawls, store, "2026-09-29", FX, categories, now=LATER)
    gone = f"rains_{product['id']}_blue-dusk"
    assert result.summary["discontinued"] == 1
    assert store.docs[gone]["status"] == "discontinued" and store.docs[gone]["discontinued_at"] == LATER
    result = process_brand(RAINS, _rains_crawls(), store, "2026-09-30", FX, categories, now=LATER)
    assert result.summary["revived"] == 1
    assert store.docs[gone]["status"] == "active" and "discontinued_at" not in store.docs[gone]


def test_home_failure_discontinues_nothing_and_writes_nothing(categories):
    store = FakeStore()
    process_brand(RAINS, _rains_crawls(), store, "2026-09-28", FX, categories, now=NOW)
    before = copy.deepcopy(store.docs)
    crawls = _rains_crawls()
    crawls[0] = MarketCrawl(crawls[0].base_url, None)
    result = process_brand(RAINS, crawls, store, "2026-09-29", FX, categories, now=LATER)
    assert result.summary["skipped"] == "home market failed"
    assert store.docs == before and len(store.writes) == 1


def test_existing_docs_are_read_in_batches_of_300(categories):
    shop = {"brand": "Rouje", "markets": ["https://www.rouje.com"]}
    products = [_simple(i, f"p{i}", f"Robe P{i}", "10", color="Noir") for i in range(1, 651)]
    store = FakeStore()
    process_brand(shop, [MarketCrawl(shop["markets"][0], products, "EUR")], store, "2026-09-28", FX, categories, now=NOW)
    assert [len(c) for c in store.get_many_calls] == [650]  # one logical call...


def test_firestore_store_chunks_get_all_and_batches():
    from crawler.products_v2 import FirestoreV2Store

    class Snap:
        def __init__(self, i): self.id, self.exists = i, False

    class Ref:
        def __init__(self, i): self.id = i

    class Batch:
        def __init__(self, db): self.db, self.n = db, 0
        def set(self, ref, data): self.n += 1
        def update(self, ref, data): self.n += 1
        def commit(self): self.db.batches.append(self.n)

    class Col:
        def document(self, i): return Ref(i)

    class DB:
        def __init__(self): self.calls, self.batches = [], []
        def collection(self, name): return Col()
        def get_all(self, refs): self.calls.append(len(refs)); return [Snap(r.id) for r in refs]
        def batch(self): return Batch(self)

    db = DB()
    store = FirestoreV2Store(db)
    store.get_many([str(i) for i in range(650)])
    assert db.calls == [300, 300, 50]  # ...chunked into get_all calls of <= 300
    store.write({str(i): {} for i in range(1000)}, {"x": {}, "y": {}})
    assert db.batches == [500, 500, 2]


def test_dry_run_store_never_writes():
    class Reader:
        def get_many(self, ids): return {}
        def active_ids(self, slug): return {}
        def latest_fx(self): return None
        def write(self, *a): raise AssertionError("dry-run wrote to Firestore")
        def save_fx(self, *a): raise AssertionError("dry-run wrote fx_rates")

    store = ReadOnlyStore(Reader())
    store.write({"a": {}}, {"b": {}})
    store.save_fx(FX)
    assert store.written == {"a": {}} and store.patched == {"b": {}}


# -------------------------------------------------------- reference price


def _current(**by_currency):
    return {cur: {"amount": a, "compare_at": c, "on_sale": c is not None} for cur, (a, c) in by_currency.items()}


def test_reference_price_eur_native():
    ref = fxmod.reference_price(_current(EUR=(95.0, None), GBP=(85.0, None)), "EUR", FX)
    assert ref == {"amount_eur": 95.0, "full_price_eur": 95.0, "source_currency": "EUR", "fx_rate": 1.0, "fx_date": "2026-09-25"}


def test_reference_price_prefers_native_eur_over_home_currency():
    ref = fxmod.reference_price(_current(USD=(110.0, None), EUR=(100.0, None)), "USD", FX)
    assert ref["source_currency"] == "EUR"


@pytest.mark.parametrize("currency, amount, expected", [("SEK", 1100.0, 100.0), ("USD", 110.0, 100.0), ("GBP", 85.0, 100.0)])
def test_reference_price_conversion(currency, amount, expected):
    ref = fxmod.reference_price(_current(**{currency: (amount, None)}), currency, FX)
    assert ref["source_currency"] == currency
    assert ref["amount_eur"] == expected
    assert ref["fx_rate"] == round(1 / FX.rates[currency], 6)


def test_reference_price_on_sale_full_price_is_compare_at():
    ref = fxmod.reference_price(_current(SEK=(880.0, 1100.0)), "SEK", FX)
    assert (ref["amount_eur"], ref["full_price_eur"]) == (80.0, 100.0)


def test_reference_price_missing_rate_is_null():
    assert fxmod.reference_price(_current(NOK=(100.0, None)), "NOK", FX) is None
    assert fxmod.reference_price(_current(SEK=(100.0, None)), "SEK", None) is None
    assert fxmod.reference_price({}, "SEK", FX) is None


def test_reference_price_eur_needs_no_rate():
    assert fxmod.reference_price(_current(EUR=(50.0, None)), "EUR", None)["amount_eur"] == 50.0


ECB_XML = """<?xml version="1.0" encoding="UTF-8"?>
<gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01" xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref">
 <gesmes:subject>Reference rates</gesmes:subject>
 <Cube><Cube time='2026-09-25'><Cube currency='USD' rate='1.1712'/><Cube currency='SEK' rate='11.0425'/><Cube currency='GBP' rate='0.8731'/><Cube currency='CHF' rate='0.9371'/></Cube></Cube>
</gesmes:Envelope>"""


def test_parse_ecb_xml():
    rates = fxmod.parse_ecb_xml(ECB_XML)
    assert rates.date == "2026-09-25"
    assert rates.rates == {"USD": 1.1712, "SEK": 11.0425, "GBP": 0.8731, "CHF": 0.9371}


def _boom():
    raise OSError("ECB down")


def test_resolve_rates_fresh_then_fallbacks():
    fresh = fxmod.FxRates("2026-09-28", {"USD": 1.1})
    assert fxmod.resolve_rates("2026-09-28", lambda: fresh, lambda: None) is fresh
    cached = fxmod.FxRates("2026-09-22", {"USD": 1.1}, source="cache")
    assert fxmod.resolve_rates("2026-09-28", _boom, lambda: cached) is cached  # 6 days: OK
    too_old = fxmod.FxRates("2026-09-20", {"USD": 1.1}, source="cache")
    assert fxmod.resolve_rates("2026-09-28", _boom, lambda: too_old) is None  # 8 days: refused
    assert fxmod.resolve_rates("2026-09-28", _boom, lambda: None) is None


def test_prepare_fx_stores_only_fresh_rates(monkeypatch):
    from crawler import products_v2

    saved = []

    class Store:
        def latest_fx(self): return fxmod.FxRates("2026-09-27", {"USD": 1.1}, source="cache")
        def save_fx(self, rates): saved.append(rates)

    monkeypatch.setattr(fxmod, "fetch_ecb_rates", lambda: fxmod.FxRates("2026-09-28", {"USD": 1.2}))
    assert products_v2.prepare_fx(Store(), "2026-09-28").rates == {"USD": 1.2} and len(saved) == 1
    monkeypatch.setattr(fxmod, "fetch_ecb_rates", _boom)
    assert products_v2.prepare_fx(Store(), "2026-09-28").source == "cache" and len(saved) == 1


# ------------------------------------------- discontinued: source market + guard

FRANKIE = {
    "brand": "The Frankie Shop",
    "markets": ["https://www.thefrankieshop.com", "https://eu.thefrankieshop.com/?country=GB&region=GB", "https://eu.thefrankieshop.com/?country=CH&region=CH"],
    "secondary_orphans": "include",
}


def _frankie_crawls(eu_ok=True, us_products=None):
    us = us_products if us_products is not None else [_simple(1, "kent-shirt-black", "Kent Shirt - Black", "200")]
    eu = [_simple(777, "eu-coat-grey", "Eu Coat - Grey", "300")]
    return [
        MarketCrawl(FRANKIE["markets"][0], us, "USD"),
        MarketCrawl(FRANKIE["markets"][1], copy.deepcopy(eu) if eu_ok else None, "GBP" if eu_ok else None),
        MarketCrawl(FRANKIE["markets"][2], copy.deepcopy(eu) if eu_ok else None, "CHF" if eu_ok else None),
    ]


def test_orphans_not_discontinued_when_their_market_failed(categories):
    store = FakeStore()
    process_brand(FRANKIE, _frankie_crawls(), store, "2026-09-28", FX, categories, now=NOW)
    orphan_id = "the-frankie-shop_eu-777_grey"
    assert store.docs[orphan_id]["status"] == "active"
    # US home OK, both EU markets down: the orphan was just not crawled.
    result = process_brand(FRANKIE, _frankie_crawls(eu_ok=False), store, "2026-09-29", FX, categories, now=LATER)
    assert result.summary["discontinued"] == 0
    assert store.docs[orphan_id]["status"] == "active"


def test_orphans_discontinued_when_their_market_succeeded_without_them(categories):
    store = FakeStore()
    process_brand(FRANKIE, _frankie_crawls(), store, "2026-09-28", FX, categories, now=NOW)
    crawls = _frankie_crawls()
    crawls[1].products, crawls[2].products = [], []  # EU markets OK, product withdrawn
    result = process_brand(FRANKIE, crawls, store, "2026-09-29", FX, categories, now=LATER)
    assert result.summary["discontinued"] == 1
    assert store.docs["the-frankie-shop_eu-777_grey"]["status"] == "discontinued"


def _many(n, start=1):
    return [_simple(i, f"p{i}", f"Robe P{i}", "10", color="Noir") for i in range(start, start + n)]


ROUJE = {"brand": "Rouje", "markets": ["https://www.rouje.com"]}


def test_mass_discontinue_guard_blocks_everything(categories):
    store = FakeStore()
    process_brand(ROUJE, [MarketCrawl(ROUJE["markets"][0], _many(300), "EUR")], store, "2026-09-28", FX, categories, now=NOW)
    # Home answers 200 but with a truncated catalog: 100 of 300 products.
    result = process_brand(ROUJE, [MarketCrawl(ROUJE["markets"][0], _many(100), "EUR")], store, "2026-09-29", FX, categories, now=LATER)
    assert result.summary["discontinue_guard"] is True
    assert result.summary["discontinued"] == 0
    assert result.summary["discontinue_blocked"] == 200
    assert all(d["status"] == "active" for d in store.docs.values())
    assert all(store.docs[f"rouje_{i}_noir"]["last_crawl_date"] == "2026-09-29" for i in range(1, 101))  # seen ones written


def test_guard_needs_at_least_the_minimum_count(categories):
    store = FakeStore()
    process_brand(ROUJE, [MarketCrawl(ROUJE["markets"][0], _many(100), "EUR")], store, "2026-09-28", FX, categories, now=NOW)
    # 40 of 100 disappear: > 20 % but < 50 references -> applied.
    result = process_brand(ROUJE, [MarketCrawl(ROUJE["markets"][0], _many(60), "EUR")], store, "2026-09-29", FX, categories, now=LATER)
    assert result.summary["discontinue_guard"] is False
    assert result.summary["discontinued"] == 40


def test_guard_under_ratio_applies_normally(categories):
    store = FakeStore()
    process_brand(ROUJE, [MarketCrawl(ROUJE["markets"][0], _many(1000), "EUR")], store, "2026-09-28", FX, categories, now=NOW)
    # 150 of 1000 (15 %) disappear: >= 50 but <= 20 % -> applied.
    result = process_brand(ROUJE, [MarketCrawl(ROUJE["markets"][0], _many(850), "EUR")], store, "2026-09-29", FX, categories, now=LATER)
    assert result.summary["discontinue_guard"] is False
    assert result.summary["discontinued"] == 150


def test_guard_thresholds_are_constants():
    from crawler import products_v2

    assert products_v2.DISCONTINUE_GUARD_RATIO == 0.20
    assert products_v2.DISCONTINUE_GUARD_MIN == 50
