"""T6 — crawler.kpis: pure aggregation, no Firestore."""

from datetime import datetime, timezone

import numpy as np
import pytest

from crawler import kpis

NOW = datetime(2026, 9, 28, tzinfo=timezone.utc)


def _doc(style, color, fn4="ROB", fn5="LON", brand="rouje", full=100.0, amount=None, status="active", mapping="mapped", ref=True):
    return {
        "status": status,
        "brand_slug": brand,
        "style_id": f"{brand}_{style}",
        "category": {"fn4_code": fn4, "fn5_code": fn5} if fn4 else None,
        "category_mapping_status": mapping if fn4 else "unmapped",
        "reference_price": {"full_price_eur": full, "amount_eur": amount if amount is not None else full, "fx_date": "2026-09-25"} if ref else None,
    }


@pytest.mark.parametrize("values", [[10, 20, 30, 40], [5.5, 1, 99, 42, 7, 13, 250.25], list(range(1, 102)), [3, 3, 3, 3, 9]])
def test_quartiles_match_numpy_percentile(values):
    s = kpis.price_summary(values, [False] * len(values))
    q1, med, q3 = np.percentile(values, [25, 50, 75])
    assert (s["q1"], s["median"], s["q3"]) == (round(q1, 2), round(med, 2), round(q3, 2))
    assert (s["n"], s["min"], s["max"]) == (len(values), min(values), max(values))


@pytest.mark.parametrize("n", [1, 2, 3])
def test_fewer_than_four_values_have_no_quartiles(n):
    s = kpis.price_summary([10.0 * (i + 1) for i in range(n)], [False] * n)
    assert s["q1"] is None and s["median"] is None and s["q3"] is None
    assert s["n"] == n and s["min"] == 10.0 and s["max"] == 10.0 * n


def test_styles_vs_references():
    docs = [_doc(1, c) for c in ("noir", "blanc", "rouge")] + [_doc(2, "noir")]
    agg = kpis.aggregate(docs)
    assert agg["assortment"]["by_fn4"]["ROB"] == {"styles": 2, "references": 4, "brands": 1}
    assert agg["assortment"]["by_brand_fn4"]["rouje"]["ROB"] == {"styles": 2, "references": 4}
    assert agg["assortment"]["by_brand_fn5"]["rouje"]["LON"] == {"styles": 2, "references": 4}


def test_exclusions_are_counted_and_discontinued_ignored():
    docs = [
        _doc(1, "a"),
        _doc(2, "a", fn4=None),                      # no category
        _doc(3, "a", ref=False),                     # no reference price
        _doc(4, "a", mapping="low_confidence"),      # excluded by default
        _doc(5, "a", status="discontinued"),         # not active: not even counted
    ]
    agg = kpis.aggregate(docs)
    assert agg["scope"] == {
        "active_references": 4,
        "excluded_no_category": 1,
        "excluded_no_price": 1,
        "excluded_low_confidence": 1,
        "low_confidence": 1,
        "included_references": 1,
        "excluded_zero_price": 0,
        "excluded_no_category_by_status": {"unmapped": 1},
    }
    kpis.check_consistency(agg)


def test_include_low_confidence_flag():
    docs = [_doc(1, "a"), _doc(2, "a", mapping="low_confidence")]
    agg = kpis.aggregate(docs, include_low_confidence=True)
    assert agg["scope"]["included_references"] == 2
    assert agg["scope"]["excluded_low_confidence"] == 0 and agg["scope"]["low_confidence"] == 1
    kpis.check_consistency(agg)


def test_promo_share_and_full_price_basis():
    docs = [_doc(1, "a", full=100, amount=70), _doc(2, "a", full=200), _doc(3, "a", full=300), _doc(4, "a", full=400)]
    q = kpis.aggregate(docs)["quartiles"]["by_fn4"]["ROB"]
    assert q["promo_share"] == 0.25
    assert q["min"] == 100  # full price, not the 70 sale price


def test_missing_fn5_is_grouped_not_dropped():
    agg = kpis.aggregate([_doc(1, "a", fn5=None)])
    assert agg["assortment"]["by_brand_fn5"]["rouje"][kpis.NO_FN5]["references"] == 1


def test_consistency_check_detects_a_mismatch():
    agg = kpis.aggregate([_doc(1, "a"), _doc(2, "a")])
    agg["scope"]["included_references"] = 3
    with pytest.raises(AssertionError):
        kpis.check_consistency(agg)


def test_firestore_size_rules():
    assert kpis.firestore_size("abc") == 4
    assert kpis.firestore_size({"a": 1, "bb": None, "c": True}) == (2 + 8) + (3 + 1) + (2 + 1)
    assert kpis.firestore_size([1.0, "x"]) == 8 + 2
    assert kpis.firestore_size(NOW) == 8


def test_split_only_when_too_big():
    docs = [_doc(i, "a", brand=f"brand-{i % 5}", fn4=f"F{i % 7}") for i in range(200)]
    doc = kpis.build_kpi_doc(kpis.aggregate(docs), NOW)
    main, subs = kpis.split_if_too_big("2026-09-28", doc)
    assert subs == {} and main is doc
    main, subs = kpis.split_if_too_big("2026-09-28", doc, max_bytes=1000)
    assert sorted(subs) == [f"brand-{i}" for i in range(5)]
    assert "by_brand_fn4" not in main["assortment"] and "by_brand_fn4" not in main["quartiles"]
    assert main["assortment"]["by_fn4"] == doc["assortment"]["by_fn4"]
    assert subs["brand-0"]["quartiles"]["by_brand_fn4"] == doc["quartiles"]["by_brand_fn4"]["brand-0"]
    assert main["brands_split"] == sorted(subs)


def test_write_is_idempotent_and_updates_latest():
    written = {}

    class Ref:
        def __init__(self, path): self.path = path
        def collection(self, name): return Col(f"{self.path}/{name}")

    class Col:
        def __init__(self, path): self.path = path
        def document(self, i): return Ref(f"{self.path}/{i}")

    class Batch:
        def set(self, ref, data): written[ref.path] = data
        def commit(self): pass

    class DB:
        def collection(self, name): return Col(name)
        def batch(self): return Batch()

    doc = kpis.build_kpi_doc(kpis.aggregate([_doc(1, "a")]), NOW)
    kpis.write_kpis(DB(), "2026-09-28", doc)
    first = dict(written)
    kpis.write_kpis(DB(), "2026-09-28", doc)
    assert written == first
    assert set(written) == {"kpis/2026-09-28", "kpis/latest"}
    assert written["kpis/latest"]["date"] == "2026-09-28"


def test_read_uses_projection_and_pagination():
    calls = {}

    class Snap:
        def __init__(self, i): self.i = i
        def to_dict(self): return {"i": self.i}

    class Query:
        def __init__(self, start=0): self.start = start
        def select(self, fields): calls["select"] = fields; return self
        def order_by(self, f): return self
        def limit(self, n): return self
        def start_after(self, snap): return Query(snap.i + 1)
        def stream(self): return [Snap(i) for i in range(self.start, min(self.start + kpis.PAGE_SIZE, 2500))]

    class DB:
        def collection(self, name): calls["collection"] = name; return Query()

    docs = list(kpis.iter_products_v2(DB()))
    assert len(docs) == 2500 and docs[-1] == {"i": 2499}
    assert calls["collection"] == "products_v2"
    assert set(calls["select"]) == {"status", "brand_slug", "style_id", "category", "category_mapping_status", "reference_price"}


def test_zero_full_price_is_in_assortment_but_not_in_quartiles():
    docs = [_doc(1, "a", full=0.0), _doc(2, "a", full=-5.0)] + [_doc(i, "a", full=100.0 * i) for i in range(3, 7)]
    agg = kpis.aggregate(docs)
    assert agg["scope"]["excluded_zero_price"] == 2
    assert agg["scope"]["included_references"] == 6
    assert agg["assortment"]["by_fn4"]["ROB"]["references"] == 6
    q = agg["quartiles"]["by_fn4"]["ROB"]
    assert q["n"] == 4 and q["min"] == 300.0
    kpis.check_consistency(agg)


def test_only_zero_prices_gives_empty_quartiles():
    q = kpis.aggregate([_doc(1, "a", full=0.0)])["quartiles"]["by_fn4"]["ROB"]
    assert q == {"n": 0, "min": None, "q1": None, "median": None, "q3": None, "max": None, "promo_share": None}


def test_cli_has_no_date_option():
    import subprocess, sys
    out = subprocess.run([sys.executable, "-m", "crawler.kpis", "--help"], capture_output=True, text=True).stdout
    assert "--date" not in out
