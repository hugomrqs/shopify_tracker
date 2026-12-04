"""ECB reference exchange rates, for products_v2 `reference_price`.

The ECB publishes one set of euro reference rates per business day
(https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml), covering
every currency we crawl (GBP, CHF, USD, SEK). Rates are "units of currency
per 1 EUR", so converting to EUR is `amount / rate`.

Fetched once per run; the daily job stores it in `fx_rates/{date}` so a later
run can fall back on it when the ECB is unreachable (see `resolve_rates`).
Parsing and fallback logic are pure; only `fetch_ecb_rates` does I/O.
"""

import logging
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date as _date

import requests

logger = logging.getLogger(__name__)

ECB_DAILY_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
MAX_FALLBACK_AGE_DAYS = 7
TIMEOUT_SECONDS = 20


@dataclass(frozen=True)
class FxRates:
    """Rates of one ECB publication day. `rates[cur]` = units of cur per EUR."""

    date: str
    rates: dict[str, float] = field(default_factory=dict)
    source: str = "ecb"  # "ecb" (fetched this run) or "cache" (fx_rates fallback)

    def eur_per_unit(self, currency: str) -> float | None:
        """EUR value of 1 unit of `currency` (1.0 for EUR), None if unknown."""
        if currency == "EUR":
            return 1.0
        rate = self.rates.get(currency)
        if not rate:
            return None
        return 1.0 / rate

    def to_doc(self) -> dict:
        return {"date": self.date, "rates": dict(self.rates), "base": "EUR", "source_url": ECB_DAILY_URL}

    @classmethod
    def from_doc(cls, doc: dict) -> "FxRates":
        return cls(date=doc["date"], rates={k: float(v) for k, v in doc.get("rates", {}).items()}, source="cache")


def parse_ecb_xml(xml_text: str) -> FxRates:
    """Parse the ECB daily feed (`<Cube time="..."><Cube currency= rate=/>`)."""
    root = ET.fromstring(xml_text)
    for cube in root.iter():
        if cube.tag.endswith("Cube") and "time" in cube.attrib:
            rates = {
                child.attrib["currency"]: float(child.attrib["rate"])
                for child in cube
                if "currency" in child.attrib and "rate" in child.attrib
            }
            if not rates:
                break
            return FxRates(date=cube.attrib["time"], rates=rates)
    raise ValueError("no dated rate Cube found in ECB feed")


def fetch_ecb_rates(session: requests.Session | None = None) -> FxRates:
    session = session or requests.Session()
    resp = session.get(ECB_DAILY_URL, timeout=TIMEOUT_SECONDS)
    resp.raise_for_status()
    return parse_ecb_xml(resp.text)


def resolve_rates(run_date: str, fetch, load_latest) -> FxRates | None:
    """Today's rates, or the last stored ones if the ECB is down.

    - `fetch()` -> FxRates (may raise);
    - `load_latest()` -> FxRates | None, the most recent stored `fx_rates`.
    A stored set older than MAX_FALLBACK_AGE_DAYS is refused (None): a
    missing reference price is better than one converted at a wrong rate.
    """
    try:
        return fetch()
    except Exception as exc:  # network, HTTP, XML: all mean "no fresh rates"
        logger.warning("ECB rates unavailable (%s), falling back to stored fx_rates", exc)
    cached = load_latest()
    if cached is None:
        logger.warning("no stored fx_rates: reference prices will be null")
        return None
    age = (_date.fromisoformat(run_date) - _date.fromisoformat(cached.date)).days
    if age > MAX_FALLBACK_AGE_DAYS:
        logger.warning("latest stored fx_rates is %d days old (%s): reference prices will be null", age, cached.date)
        return None
    logger.warning("using stored fx_rates from %s (%d days old)", cached.date, age)
    return cached


def reference_price(current_prices: dict, home_currency: str | None, fx: FxRates | None) -> dict | None:
    """Cross-brand comparable EUR price of a reference.

    Source currency = EUR when the reference has a native EUR price (no
    conversion error), otherwise the home market's currency — fixed per
    brand, so the reference price doesn't jump between currencies from one
    day to the next. `full_price_eur` = compare_at when on sale, else amount.
    Returns None when the source currency has no current price or no rate.
    An EUR-native price needs no rate, so it's kept even without `fx`.
    """
    source = "EUR" if "EUR" in current_prices else home_currency
    current = current_prices.get(source) if source else None
    if not current:
        return None
    if source == "EUR":
        rate, fx_date = 1.0, fx.date if fx else None
    else:
        rate = fx.eur_per_unit(source) if fx else None
        if rate is None:
            return None
        fx_date = fx.date
    full = current["compare_at"] if current.get("on_sale") and current.get("compare_at") is not None else current["amount"]
    return {
        "amount_eur": round(current["amount"] * rate, 2),
        "full_price_eur": round(full * rate, 2),
        "source_currency": source,
        "fx_rate": round(rate, 6),
        "fx_date": fx_date,
    }
