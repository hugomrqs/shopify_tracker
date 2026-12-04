"""Entry point: crawl every configured Shopify shop and store results in Firestore.

Per brand: every market is crawled once; each product is upserted into the
bronze `products` collection as it comes (unchanged behavior), and the
brand's markets are kept in memory so crawler/products_v2.py can build and
write the colored references in one pass afterwards. A failure on one brand
(crawl or products_v2) never stops the others.

Run locally:
    GOOGLE_CLOUD_PROJECT=<project-id> python -m crawler.main
(requires `gcloud auth application-default login` for local credentials)
"""

import logging
import os
import sys
import time
from datetime import date

import normalize_categories
from crawler import firestore_store, kpis, products_v2
from crawler.fetch import fetch_all_products
from crawler.shops import SHOPS

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

MARKET_DELAY_SECONDS = 2


def crawl_brand_bronze(
    db, shop: dict, run_date: str, fetch=fetch_all_products
) -> tuple[dict, list[products_v2.MarketCrawl], list[tuple[str, str, str]]]:
    """Crawl one brand's markets, upsert bronze, return (market results,
    in-memory crawls for products_v2, market-level failures).

    `failures` is `[(brand, base_url, "ExceptionType: message"), ...]` — fed
    back up to `run()`/`main()` so a fetch failure fails the whole job loudly
    (see `main()`) instead of silently producing an incomplete crawl.
    """
    brand = shop["brand"]
    market_results = {}
    crawls: list[products_v2.MarketCrawl] = []
    failures: list[tuple[str, str, str]] = []
    # Maps handle -> home market's product id, so a secondary market
    # (possibly a different Shopify instance with its own ids — see
    # Isabel Marant in crawler/shops.py) still merges into the right
    # Firestore doc instead of creating a duplicate.
    handle_to_home_id: dict[str, int] = {}

    for i, base_url in enumerate(shop["markets"]):
        is_home_market = i == 0
        try:
            products, currency = fetch(base_url)
        except Exception as exc:
            logger.exception("%s / %s: crawl failed", brand, base_url)
            market_results[base_url] = "FAILED"
            crawls.append(products_v2.MarketCrawl(base_url, None))
            failures.append((brand, base_url, f"{type(exc).__name__}: {exc}"))
            time.sleep(MARKET_DELAY_SECONDS)
            continue
        # Recorded before the bronze writes: a bronze write error must not
        # make products_v2 believe the market itself failed.
        crawls.append(products_v2.MarketCrawl(base_url, products, currency))
        try:
            for product in products:
                handle = product.get("handle")
                if is_home_market and handle:
                    handle_to_home_id[handle] = product["id"]
                doc_shopify_id = handle_to_home_id.get(handle, product.get("id"))

                firestore_store.upsert_product(
                    db,
                    brand,
                    base_url,
                    currency,
                    product,
                    run_date,
                    is_home_market=is_home_market,
                    doc_shopify_id=doc_shopify_id,
                )
            market_results[base_url] = f"{len(products)} products ({currency})"
            logger.info("%s / %s: stored %d products (%s)", brand, base_url, len(products), currency)
        except Exception:
            logger.exception("%s / %s: bronze upsert failed", brand, base_url)
            market_results[base_url] = "BRONZE WRITE FAILED"
        time.sleep(MARKET_DELAY_SECONDS)
    return market_results, crawls, failures


def run(
    db, shops, run_date: str, v2_store, fetch=fetch_all_products, categories=None
) -> tuple[dict, list[tuple[str, str, str]]]:
    """Crawl + bronze + products_v2 for every shop. Returns (v2 summary,
    market-level failures across every brand)."""
    try:
        fx = products_v2.prepare_fx(v2_store, run_date)
    except Exception:
        logger.exception("FX rates preparation failed: reference prices will be null")
        fx = None
    categories = categories or products_v2.CategoryContext.load()

    bronze_summary, v2_summary, failures = {}, {}, []
    for shop in shops:
        brand = shop["brand"]
        try:
            bronze_summary[brand], crawls, brand_failures = crawl_brand_bronze(db, shop, run_date, fetch)
            failures.extend(brand_failures)
        except Exception as exc:
            logger.exception("%s: crawl failed", brand)
            bronze_summary[brand] = "FAILED"
            v2_summary[brand] = {"error": "crawl failed"}
            failures.append((brand, "ALL", f"{type(exc).__name__}: {exc}"))
            continue
        try:
            result = products_v2.process_brand(shop, crawls, v2_store, run_date, fx, categories)
            v2_summary[brand] = result.summary
        except Exception as exc:
            logger.exception("%s: products_v2 failed", brand)
            v2_summary[brand] = {"error": "products_v2 failed"}
            failures.append((brand, "products_v2", f"{type(exc).__name__}: {exc}"))

    logger.info("Run %s bronze summary: %s", run_date, bronze_summary)
    logger.info("Run %s products_v2 summary (fx %s):", run_date, fx.date if fx else None)
    for brand, s in v2_summary.items():
        if "error" in s or "skipped" in s:
            logger.info("  %-20s %s", brand, s.get("error") or f"SKIPPED ({s['skipped']})")
            continue
        logger.info(
            "  %-20s refs %5d | created %5d | prices changed %5d | discontinued %4d | revived %3d | excluded %3d | orphans ignored %3d / included %3d",
            brand, s["refs"], s["created"], s["prices_changed"], s["discontinued"], s["revived"],
            s["excluded"], s["orphans_ignored"], s.get("orphans_included", 0),
        )
        if s.get("discontinue_guard"):
            logger.warning("  %-20s DISCONTINUE GUARD: %d references NOT discontinued (truncated catalog?)", brand, s["discontinue_blocked"])
    return v2_summary, failures


def main() -> None:
    project_id = os.environ.get("GOOGLE_CLOUD_PROJECT")
    db = firestore_store.get_client(project_id)
    run_date = date.today().isoformat()
    started = time.monotonic()

    _, failures = run(db, SHOPS, run_date, products_v2.FirestoreV2Store(db))

    # After products_v2 is written: one projected read, one KPI doc.
    try:
        kpi_doc = kpis.run(db, run_date)
        logger.info("KPIs %s written: %s", run_date, kpi_doc["scope"])
    except Exception as exc:
        logger.exception("KPI computation failed")
        failures.append(("_kpis", "ALL", f"{type(exc).__name__}: {exc}"))

    logger.info("Normalizing new products into products_normalized...")
    try:
        normalize_categories.run(db, new_only=True)
    except Exception as exc:
        logger.exception("Category normalization failed")
        failures.append(("_normalize_categories", "ALL", f"{type(exc).__name__}: {exc}"))

    logger.info("Job done in %.0fs", time.monotonic() - started)

    # Normalization/KPIs still ran above so whatever did crawl is published.
    # Exiting non-zero marks the Cloud Run execution as failed, and the log
    # line below is what the email alert matches on (see deploy/alerting.sh,
    # deploy/alert_policy.json — the filter looks for the literal substring
    # "market(s) failed", kept even though this now also covers a failed
    # kpis/normalize_categories step, not just a crawl market).
    if failures:
        details = "; ".join(f"{brand} / {url} -> {error}" for brand, url, error in failures)
        logger.error("Run %s: market(s) failed or pipeline step failed (%d): %s", run_date, len(failures), details)
        sys.exit(1)


if __name__ == "__main__":
    main()
