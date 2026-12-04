"""Slug / text-normalization helpers shared across the crawler.

Lives in its own dependency-free module (rather than in firestore_store.py,
where `_slugify` was first defined) so pure modules such as
crawler/colors.py can reuse it without importing the Firestore SDK.
"""

import re
import unicodedata


def slugify(value: str) -> str:
    """ASCII-lowercase slug, exactly as historically used for Firestore doc
    ids (`products/{brand-slug}_{id}`) and taxonomy file names.

    Deliberately does *not* fold accents ("Totême" -> "tot-me"): changing it
    would change every existing doc id and mapping file name. Use
    `slugify(fold(value))` for new identifiers where readability matters and
    there's no legacy id to stay compatible with.
    """
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def fold(value: str) -> str:
    """Casefold + strip accents ("Écru Crème" -> "ecru creme"), for
    accent/case-insensitive comparisons across FR/EN brand data."""
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))
