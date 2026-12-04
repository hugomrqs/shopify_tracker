"""T1 — crawler.firestore_store._market_key must tell query-param markets
apart while keeping every query-less key exactly as it was."""

import re
from urllib.parse import urlparse

import pytest

from crawler.firestore_store import _market_key
from crawler.shops import SHOPS
from crawler.slugs import slugify


def _legacy_market_key(base_url: str) -> str:
    """Verbatim copy of the pre-T1 implementation (netloc + path only)."""
    parsed = urlparse(base_url)
    return slugify(f"{parsed.netloc}{parsed.path}")


def test_query_markets_get_three_distinct_keys():
    urls = ["https://x.com", "https://x.com/?country=GB", "https://x.com/?country=CH"]
    keys = [_market_key(u) for u in urls]
    assert len(set(keys)) == 3
    assert keys == ["x-com", "x-com_country-gb", "x-com_country-ch"]


def test_keys_are_stable_across_calls():
    for url in ["https://x.com", "https://x.com/?country=GB", "https://eu.thefrankieshop.com/?country=CH&region=CH"]:
        assert _market_key(url) == _market_key(url)


def test_parameter_order_does_not_matter():
    assert _market_key("https://x.com/?country=GB&region=GB") == _market_key("https://x.com/?region=GB&country=GB")


def test_trailing_slash_before_query_does_not_matter():
    assert _market_key("https://x.com?country=GB") == _market_key("https://x.com/?country=GB")


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://www.rouje.com", "www-rouje-com"),
        ("https://www.rouje.com/en-gb", "www-rouje-com-en-gb"),
        ("https://ch.soeur.fr", "ch-soeur-fr"),
        ("https://toteme.com/en-se", "toteme-com-en-se"),
        ("https://intl.isabelmarant.com/en-ch", "intl-isabelmarant-com-en-ch"),
    ],
)
def test_query_less_keys_are_unchanged_literals(url, expected):
    # Literal values = keys already stored in Firestore `products.markets`.
    assert _market_key(url) == expected


def test_every_query_less_market_in_shops_keeps_its_legacy_key():
    query_less = [u for shop in SHOPS for u in shop["markets"] if not urlparse(u).query]
    assert len(query_less) > 20  # sanity: the check really covers the catalog
    for url in query_less:
        assert _market_key(url) == _legacy_market_key(url), url


def test_every_brand_now_has_one_key_per_market():
    # The bug: 8 brands had 2-3 markets collapsing onto one key.
    for shop in SHOPS:
        keys = [_market_key(u) for u in shop["markets"]]
        assert len(set(keys)) == len(keys), (shop["brand"], keys)


def test_query_key_cannot_collide_with_a_path_key():
    assert _market_key("https://x.com/country-gb") != _market_key("https://x.com/?country=GB")


def test_keys_are_safe_firestore_map_keys():
    for shop in SHOPS:
        for url in shop["markets"]:
            assert re.fullmatch(r"[a-z0-9_-]+", _market_key(url)), url
