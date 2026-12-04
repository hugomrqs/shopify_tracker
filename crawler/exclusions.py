"""Non-products to keep out of products_v2 (see taxonomy/exclusions.json).

Data-driven like the color rules: this module only knows the three kinds of
criteria (product_type, title regex, missing product_type); which brand uses
which lives in the JSON file.
"""

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from crawler.slugs import slugify

EXCLUSIONS_PATH = Path(__file__).resolve().parent.parent / "taxonomy" / "exclusions.json"


@dataclass(frozen=True)
class ExclusionRules:
    product_types: frozenset[str] = frozenset()
    title_patterns: tuple[re.Pattern, ...] = ()
    empty_product_type: bool = False

    def reason(self, product: dict) -> str | None:
        """Why `product` is excluded ("product_type:Look", "title:...",
        "empty_product_type"), or None when it's a real product."""
        product_type = (product.get("product_type") or "").strip()
        if product_type and product_type.casefold() in self.product_types:
            return f"product_type:{product_type}"
        if not product_type and self.empty_product_type:
            return "empty_product_type"
        title = (product.get("title") or "").strip()
        for pattern in self.title_patterns:
            if pattern.search(title):
                return f"title:{pattern.pattern}"
        return None


def _merge(*parts: dict) -> ExclusionRules:
    types, patterns, empty = set(), [], False
    for part in parts:
        types |= {t.casefold() for t in part.get("product_types", [])}
        patterns += [re.compile(p) for p in part.get("title_patterns", [])]
        empty = empty or bool(part.get("empty_product_type"))
    return ExclusionRules(frozenset(types), tuple(patterns), empty)


def rules_from_dict(data: dict, brand: str) -> ExclusionRules:
    return _merge(data.get("all", {}), data.get("brands", {}).get(slugify(brand), {}))


@lru_cache(maxsize=None)
def load_exclusions(brand: str) -> ExclusionRules:
    with open(EXCLUSIONS_PATH, encoding="utf-8") as f:
        return rules_from_dict(json.load(f), brand)
