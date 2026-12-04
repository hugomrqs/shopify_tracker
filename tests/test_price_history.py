"""T3 — crawler.price_history: per-currency history of changes."""

import copy

import pytest

from crawler.price_history import apply_price, compute_current_and_stats


def _amounts(prices, currency="EUR"):
    return [(e["amount"], e["compare_at"], e["date"]) for e in prices[currency]]


def test_creation_when_currency_absent():
    prices, changed = apply_price({}, "EUR", "95.00", None, "2026-09-28")
    assert changed is True
    assert prices == {"EUR": [{"amount": 95.0, "compare_at": None, "date": "2026-09-28"}]}


def test_creation_from_none_doc_prices():
    prices, changed = apply_price(None, "EUR", 95, None, "2026-09-28")
    assert changed and _amounts(prices) == [(95.0, None, "2026-09-28")]


def test_identical_price_adds_nothing():
    prices, _ = apply_price({}, "EUR", "95.00", None, "2026-09-27")
    again, changed = apply_price(prices, "EUR", "95.0", "", "2026-09-28")
    assert changed is False
    assert again == prices


def test_compare_at_change_alone_is_a_change():
    prices, _ = apply_price({}, "EUR", 95, None, "2026-09-27")
    prices, changed = apply_price(prices, "EUR", 95, 120, "2026-09-28")
    assert changed
    assert _amounts(prices) == [(95.0, None, "2026-09-27"), (95.0, 120.0, "2026-09-28")]


def test_increase():
    prices, _ = apply_price({}, "EUR", 95, None, "2026-09-27")
    prices, changed = apply_price(prices, "EUR", 110, None, "2026-09-28")
    assert changed
    assert _amounts(prices) == [(95.0, None, "2026-09-27"), (110.0, None, "2026-09-28")]


def test_decrease_with_sale():
    prices, _ = apply_price({}, "EUR", 120, None, "2026-09-27")
    prices, changed = apply_price(prices, "EUR", 90, 120, "2026-09-28")
    assert changed
    assert _amounts(prices) == [(120.0, None, "2026-09-27"), (90.0, 120.0, "2026-09-28")]


def test_back_to_an_old_price_is_three_entries():
    prices, _ = apply_price({}, "EUR", 120, None, "2026-09-01")
    prices, _ = apply_price(prices, "EUR", 90, None, "2026-09-10")
    prices, changed = apply_price(prices, "EUR", 120, None, "2026-09-20")
    assert changed
    assert [e["amount"] for e in prices["EUR"]] == [120.0, 90.0, 120.0]


def test_rerun_same_day_replaces_the_day_entry():
    prices, _ = apply_price({}, "EUR", 120, None, "2026-09-27")
    prices, _ = apply_price(prices, "EUR", 90, None, "2026-09-28")
    prices, changed = apply_price(prices, "EUR", 85, None, "2026-09-28")
    assert changed
    assert _amounts(prices) == [(120.0, None, "2026-09-27"), (85.0, None, "2026-09-28")]


def test_rerun_same_day_with_same_price_is_a_noop():
    prices, _ = apply_price({}, "EUR", 90, None, "2026-09-28")
    again, changed = apply_price(prices, "EUR", "90.00", None, "2026-09-28")
    assert changed is False and again == prices


def test_rerun_same_day_back_to_previous_price_drops_the_day_entry():
    # Morning run saw 90, evening re-run sees 120 again = no change that day.
    prices, _ = apply_price({}, "EUR", 120, None, "2026-09-27")
    prices, _ = apply_price(prices, "EUR", 90, None, "2026-09-28")
    prices, changed = apply_price(prices, "EUR", 120, None, "2026-09-28")
    assert changed
    assert _amounts(prices) == [(120.0, None, "2026-09-27")]


def test_first_entry_rerun_same_day_is_replaced():
    prices, _ = apply_price({}, "EUR", 90, None, "2026-09-28")
    prices, changed = apply_price(prices, "EUR", 95, None, "2026-09-28")
    assert changed and _amounts(prices) == [(95.0, None, "2026-09-28")]


@pytest.mark.parametrize("compare_at", [None, "", "  ", "0.00", 0, "95.00", 95, 80, "abc"])
def test_incoherent_compare_at_is_normalized_to_none(compare_at):
    prices, _ = apply_price({}, "EUR", "95.00", compare_at, "2026-09-28")
    assert prices["EUR"][0]["compare_at"] is None


def test_incoherent_compare_at_does_not_create_a_change():
    prices, _ = apply_price({}, "EUR", 95, None, "2026-09-27")
    _, changed = apply_price(prices, "EUR", 95, "95.00", "2026-09-28")
    assert changed is False


def test_several_currencies_are_independent():
    prices, _ = apply_price({}, "EUR", 95, None, "2026-09-27")
    prices, _ = apply_price(prices, "GBP", 85, None, "2026-09-27")
    prices, changed_eur = apply_price(prices, "EUR", 95, None, "2026-09-28")
    prices, changed_gbp = apply_price(prices, "GBP", 80, None, "2026-09-28")
    assert changed_eur is False and changed_gbp is True
    assert _amounts(prices, "EUR") == [(95.0, None, "2026-09-27")]
    assert _amounts(prices, "GBP") == [(85.0, None, "2026-09-27"), (80.0, None, "2026-09-28")]


def test_date_older_than_latest_entry_is_rejected():
    prices, _ = apply_price({}, "EUR", 100, None, "2026-09-20")
    prices, _ = apply_price(prices, "EUR", 90, None, "2026-09-25")
    with pytest.raises(ValueError):
        apply_price(prices, "EUR", 110, None, "2026-09-22")
    # Other currencies have their own latest date.
    prices, changed = apply_price(prices, "GBP", 80, None, "2026-09-22")
    assert changed


def test_unsorted_stored_history_is_resorted():
    stored = {"EUR": [{"amount": 90.0, "compare_at": None, "date": "2026-09-25"},
                      {"amount": 100.0, "compare_at": None, "date": "2026-09-20"}]}
    prices, changed = apply_price(stored, "EUR", 90, None, "2026-09-28")
    assert changed is False  # latest (by date) is 90
    prices, changed = apply_price(stored, "EUR", 80, None, "2026-09-28")
    assert [e["date"] for e in prices["EUR"]] == ["2026-09-20", "2026-09-25", "2026-09-28"]


def test_amounts_are_floats_rounded_to_two_decimals():
    prices, _ = apply_price({}, "EUR", "95.456", "120.129", "2026-09-28")
    entry = prices["EUR"][0]
    assert isinstance(entry["amount"], float) and isinstance(entry["compare_at"], float)
    assert entry["compare_at"] == 120.13
    assert entry["amount"] == 95.46


def test_input_is_not_mutated():
    stored = {"EUR": [{"amount": 120.0, "compare_at": None, "date": "2026-09-27"}]}
    snapshot = copy.deepcopy(stored)
    apply_price(stored, "EUR", 90, 120, "2026-09-28")
    apply_price(stored, "GBP", 80, None, "2026-09-28")
    assert stored == snapshot


@pytest.mark.parametrize("amount", [None, "", "abc", -1, float("nan")])
def test_invalid_amount_is_rejected(amount):
    with pytest.raises(ValueError):
        apply_price({}, "EUR", amount, None, "2026-09-28")


def test_invalid_date_is_rejected():
    with pytest.raises(ValueError):
        apply_price({}, "EUR", 10, None, "28/09/2026")


def test_current_prices_and_stats():
    prices, _ = apply_price({}, "EUR", 120, None, "2026-09-01")
    prices, _ = apply_price(prices, "EUR", 90, 120, "2026-09-10")
    prices, _ = apply_price(prices, "GBP", 100, None, "2026-09-10")
    current, stats = compute_current_and_stats(prices)
    assert current == {
        "EUR": {"amount": 90.0, "compare_at": 120.0, "on_sale": True},
        "GBP": {"amount": 100.0, "compare_at": None, "on_sale": False},
    }
    assert stats == {
        "EUR": {"min_price": 90.0, "max_price": 120.0},
        "GBP": {"min_price": 100.0, "max_price": 100.0},
    }


def test_stats_skip_empty_currencies_and_empty_input():
    assert compute_current_and_stats({"EUR": []}) == ({}, {})
    assert compute_current_and_stats(None) == ({}, {})
