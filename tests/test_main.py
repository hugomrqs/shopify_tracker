"""T5 — crawler.main: one brand failing never stops the others."""

import logging

import pytest

from crawler import firestore_store, fx as fxmod, main, products_v2
from tests.test_products_v2 import FakeStore, _simple


@pytest.fixture(autouse=True)
def no_io(monkeypatch):
    monkeypatch.setattr(main.time, "sleep", lambda s: None)
    monkeypatch.setattr(products_v2.time, "sleep", lambda s: None)
    monkeypatch.setattr(firestore_store, "upsert_product", lambda *a, **k: None)
    monkeypatch.setattr(fxmod, "fetch_ecb_rates", lambda: fxmod.FxRates("2026-09-25", {"USD": 1.1}))


SHOPS = [
    {"brand": "Rouje", "markets": ["https://www.rouje.com"]},
    {"brand": "Staud", "markets": ["https://staud.clothing"]},
    {"brand": "Rains", "markets": ["https://rains.com"]},
]


def _fetch(failing=()):
    def fetch(base_url):
        if base_url in failing:
            raise ConnectionError("boom")
        pid = abs(hash(base_url)) % 10**6
        return [_simple(pid, f"p{pid}", "Robe A", "100", color="Noir")], "EUR"

    return fetch


def test_crawl_failure_of_one_brand_does_not_stop_the_others():
    store = FakeStore()
    summary, failures = main.run(None, SHOPS, "2026-09-28", store, fetch=_fetch(failing={"https://staud.clothing"}))
    assert summary["Staud"]["skipped"] == "home market failed"
    assert summary["Rouje"]["created"] == 1 and summary["Rains"]["created"] == 1
    # The failed market is reported back so main() can fail the run loudly
    # (see crawler/main.py:main — exits non-zero, matched by the email alert).
    assert [f[:2] for f in failures] == [("Staud", "https://staud.clothing")]


def test_products_v2_failure_of_one_brand_does_not_stop_the_others(monkeypatch):
    real = products_v2.process_brand

    def flaky(shop, *args, **kwargs):
        if shop["brand"] == "Rouje":
            raise RuntimeError("bug")
        return real(shop, *args, **kwargs)

    monkeypatch.setattr(products_v2, "process_brand", flaky)
    summary, failures = main.run(None, SHOPS, "2026-09-28", FakeStore(), fetch=_fetch())
    assert summary["Rouje"] == {"error": "products_v2 failed"}
    assert summary["Staud"]["created"] == 1 and summary["Rains"]["created"] == 1
    # A products_v2 failure is just as much a reason to alert as a crawl failure.
    assert [f[:2] for f in failures] == [("Rouje", "products_v2")]


def test_bronze_write_failure_does_not_mark_the_market_failed(monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("firestore down")

    monkeypatch.setattr(firestore_store, "upsert_product", broken)
    summary, failures = main.run(None, SHOPS[:1], "2026-09-28", FakeStore(), fetch=_fetch())
    assert summary["Rouje"]["created"] == 1
    # A write-layer failure is distinct from a crawl failure: the market did
    # respond, so it must not trigger the "market(s) failed" alert.
    assert failures == []


def test_run_summary_is_logged(caplog):
    with caplog.at_level(logging.INFO):
        main.run(None, SHOPS, "2026-09-28", FakeStore(), fetch=_fetch())
    text = caplog.text
    assert "products_v2 summary" in text
    assert "Rouje" in text and "created" in text and "discontinued" in text and "prices changed" in text
