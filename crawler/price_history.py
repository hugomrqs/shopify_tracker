"""Per-currency price history of a colored reference (products_v2).

Pure functions, no Firestore: the products_v2 writer (T4) reads a doc's
`prices`, feeds each crawled (currency, amount, compare_at) through
`apply_price`, and only writes when something changed.

    prices = {
        "EUR": [{"amount": 120.0, "compare_at": None, "date": "2026-09-20"},
                {"amount": 90.0, "compare_at": 120.0, "date": "2026-09-28"}],
        "GBP": [...],
    }

History is a list of *changes*, not a daily log: a new entry is only added
when the price (amount or compare_at) differs from the one in force at that
date. That keeps each doc small (well under Firestore's 1 MiB limit even
after years of daily crawls) while still giving the evolution curve and the
min/max over the period.
"""

import math
from datetime import date as _date


def _to_price(value) -> float | None:
    """float rounded to 2 decimals, or None for absent/empty/non-numeric."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return round(number, 2)


def normalize_amount(amount) -> float:
    """Shopify sends prices as strings ("95.00"); stored as 2-decimal floats."""
    number = _to_price(amount)
    if number is None or number < 0:
        raise ValueError(f"invalid price amount: {amount!r}")
    return number


def normalize_compare_at(compare_at, amount: float) -> float | None:
    """compare_at is only meaningful as a *higher* "was" price: absent, empty,
    zero or <= amount (Shopify stores often leave compare_at == price, or
    "0.00") all mean "not on sale" -> None."""
    number = _to_price(compare_at)
    if number is None or number <= amount:
        return None
    return number


def _normalize_date(value) -> str:
    """ISO "YYYY-MM-DD" (strings sort chronologically in that format)."""
    if isinstance(value, _date):
        return value.isoformat()
    if isinstance(value, str):
        return _date.fromisoformat(value).isoformat()
    raise ValueError(f"invalid price date: {value!r}")


def _same_price(entry: dict, amount: float, compare_at: float | None) -> bool:
    return entry.get("amount") == amount and entry.get("compare_at") == compare_at


def apply_price(
    doc_prices: dict | None,
    currency: str,
    amount,
    compare_at,
    date,
) -> tuple[dict, bool]:
    """Record the price seen for `currency` on `date`.

    Returns (new_prices, changed). `doc_prices` is never mutated, so the
    caller can compare / skip the write when `changed` is False.

    - currency absent -> its list is created with this entry;
    - latest price identical on amount *and* compare_at -> nothing added,
      changed=False;
    - otherwise a new {amount, compare_at, date} entry;
    - an entry already dated `date` (re-run the same day) is replaced, not
      duplicated. If the replacement makes it identical to the previous
      entry (90 in the morning run, back to 120 in the evening re-run, 120
      the day before), the day's entry is dropped instead, so the history
      never holds two consecutive identical prices;
    - list kept sorted by date ascending: `date` must be >= the currency's
      latest entry, an older date raises ValueError. There is no backfill
      use case, and inserting in the past could leave two consecutive
      identical entries (new entry == the one after it).
    """
    amount = normalize_amount(amount)
    compare_at = normalize_compare_at(compare_at, amount)
    date = _normalize_date(date)

    prices = {cur: [dict(e) for e in entries] for cur, entries in (doc_prices or {}).items()}
    history = sorted(prices.get(currency, []), key=lambda e: e["date"])
    if history and date < history[-1]["date"]:
        raise ValueError(f"{currency}: price dated {date} is older than the latest entry ({history[-1]['date']})")
    new_entry = {"amount": amount, "compare_at": compare_at, "date": date}

    if history and history[-1]["date"] == date:
        # Re-run the same day: replace the day's entry (or drop it when it
        # would just repeat the previous day's price).
        if _same_price(history[-1], amount, compare_at):
            return prices, False
        before = history[:-1]
        history = before if before and _same_price(before[-1], amount, compare_at) else before + [new_entry]
    else:
        if history and _same_price(history[-1], amount, compare_at):
            return prices, False
        history = history + [new_entry]

    prices[currency] = history
    return prices, True


def compute_current_and_stats(prices: dict | None) -> tuple[dict, dict]:
    """(current_prices, price_stats) derived from the full history.

    current_prices[cur] = {amount, compare_at, on_sale} of the latest entry;
    price_stats[cur] = {min_price, max_price} over every recorded amount
    (the "lowest / highest ever" of the dashboard). Currencies with an
    empty history are left out of both.
    """
    current: dict = {}
    stats: dict = {}
    for currency, entries in (prices or {}).items():
        if not entries:
            continue
        ordered = sorted(entries, key=lambda e: e["date"])
        latest = ordered[-1]
        current[currency] = {
            "amount": latest["amount"],
            "compare_at": latest.get("compare_at"),
            "on_sale": latest.get("compare_at") is not None,
        }
        amounts = [e["amount"] for e in ordered]
        stats[currency] = {"min_price": min(amounts), "max_price": max(amounts)}
    return current, stats
