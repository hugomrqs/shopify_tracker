"""Split a raw Shopify product into colored references ("références colorées").

Business rule (docs/specs/products_v2.md): one product = one *colored*
reference. A Shopify product sold in 3 colors is 3 products; a Shopify
product that is already mono-color is 1.

`extract_color_refs(product, brand)` returns one dict per colored reference:

    {color, color_slug, color_family, color_source, variants, images, name}

Resolution order, per product:
  1. A variant option named couleur/color/colour (any case, e.g. "Color",
     "COULEUR") -> one reference per distinct value, carrying only the
     variants that have that value. This is the only way a single Shopify
     product yields several references (Rains, Dries Van Noten).
  2. Otherwise, the brand's rules in `taxonomy/colors/<brand-slug>.json`,
     tried in order, first hit wins: tag prefix ("color:black"), tag that is
     itself a color word, title separator ("GUS RELAXED JEAN | AMETHYST"),
     color words at the end of / anywhere in the title or handle, title text
     after a word the handle points at, handle tokens absent from the title,
     handle color code (see `_apply_rule`). All brand knowledge
     lives in those JSON files — this module only knows *kinds* of rules, so
     adding a brand or fixing one never needs a code change.
  3. Otherwise color None / color_slug "na", one reference.

`color` is the brand's raw value (not translated, original case, except
handle-derived values which only exist lowercased). `color_family` is the
normalized family *code* (ASCII, e.g. "ecru_beige"; label via
`family_label`) from `taxonomy/color_families.json` (see
`ColorVocabulary.resolve_family`), falling back to the brand's own family
tags when the raw value isn't in the vocabulary (Frankie Shop "Dark Plum" +
tag "color: purple").

Everything here is pure: no network, no Firestore. Taxonomy files are read
from disk once (cached) unless the caller injects its own config, which is
what the unit tests do.
"""

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from crawler.slugs import fold, slugify

TAXONOMY_DIR = Path(__file__).resolve().parent.parent / "taxonomy"
FAMILIES_PATH = TAXONOMY_DIR / "color_families.json"
BRAND_RULES_DIR = TAXONOMY_DIR / "colors"

NO_COLOR_SLUG = "na"
MULTICOLOR_FAMILY = "multicolore"

# Searched (not fullmatched) so "Color", "COLOUR", "Couleur", "Colors" and
# "Main color" all qualify, but "Colorblock pattern"-style names don't
# (word boundaries on both sides).
COLOR_OPTION_RE = re.compile(r"\b(?:couleur|colou?r)s?\b", re.IGNORECASE)

# Tokens: unicode words, plus the separators that can join two colors
# inside one value ("White/Black", "Gold & Black"). Words joined by an
# apostrophe stay one token ("Tiger's", "d'eau"):
# splitting them let a run end mid-word and left "'s Eye" in the name.
_TOKEN_RE = re.compile(r"[^\W_]+(?:['’][^\W_]+)*|[/&+]")

# Punctuation/words left dangling once the color is cut out of a title
# ("Lyle Skirt in Ivory Glow" -> "Lyle Skirt in" -> "Lyle Skirt"). Generic
# FR/EN grammar, not brand knowledge.
_NAME_EDGE_PUNCT = " \t-–—|/,:;·•_"
_NAME_DANGLING_WORDS = {"in", "en", "de", "du", "des", "a", "au", "aux", "of", "color", "colour", "couleur", "coloris", "and", "et", "with", "avec"}
# Explicit separators splitting a color value into several colors
# ("Brown/Creme", "Gold and Black") — used for multicolore detection.
_SEGMENT_SPLIT_RE = re.compile(r"\s*(?:/|&|\+|,|\s-\s|\band\b|\bet\b)\s*", re.IGNORECASE)

# Token kinds that make a run a color (modifiers/connectors alone don't).
_COLORISH = ("color", "phrase", "pattern")

SOURCE_BY_RULE_TYPE = {
    "tag_prefix": "tags",
    "tag_word": "tags",
    "title_separator": "title",
    "title_words": "title",
    "handle_words": "handle",
    "handle_minus_title": "handle",
    "handle_code": "handle",
    "title_after_handle_match": "title",
}

# Values Shopify puts in an option when there's really nothing to choose.
_PLACEHOLDER_VALUES = {"default title", "default", "title", "n/a", "na", "-", ".", "none", "no color", "no colour", "sans couleur", "tu"}


# --------------------------------------------------------------------------
# Vocabulary / family resolution
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Token:
    start: int
    end: int
    folded: str


def _tokens(text: str) -> list[_Token]:
    out = []
    for m in _TOKEN_RE.finditer(text):
        # The apostrophe is kept (normalized to ') so "tiger's" can never be
        # lemmatized into the pattern word "tiger".
        folded = re.sub(r"[^a-z0-9/&+']", "", fold(m.group()).replace("’", "'"))
        if folded:
            out.append(_Token(m.start(), m.end(), folded))
    return out


@dataclass(frozen=True)
class ColorVocabulary:
    """In-memory form of taxonomy/color_families.json (+ brand extra words)."""

    word_family: dict[str, str]
    base_words: frozenset[str]
    phrases: dict[tuple[str, ...], str]
    patterns: frozenset[str]
    modifiers: frozenset[str]
    connectors: frozenset[str]
    ambiguous: frozenset[str]
    max_phrase_len: int = 1

    @classmethod
    def from_dict(cls, data: dict, extra_words: dict[str, str] | None = None) -> "ColorVocabulary":
        word_family: dict[str, str] = {}
        for family, words in data.get("families", {}).items():
            for word in words:
                word_family[fold(word)] = family
        for word, family in (extra_words or {}).items():
            word_family[fold(word)] = family
        phrases = {
            tuple(t.folded for t in _tokens(phrase)): family
            for phrase, family in data.get("phrases", {}).items()
        }
        return cls(
            word_family=word_family,
            base_words=frozenset(fold(w) for w in data.get("base_words", [])),
            phrases=phrases,
            patterns=frozenset(fold(w) for w in data.get("patterns", [])),
            modifiers=frozenset(fold(w) for w in data.get("modifiers", [])),
            connectors=frozenset(fold(w) for w in data.get("connectors", [])),
            ambiguous=frozenset(fold(w) for w in data.get("ambiguous_words", [])),
            max_phrase_len=max((len(p) for p in phrases), default=1),
        )

    # ---- token classification ------------------------------------------

    def _phrase_at(self, folded: list[str], i: int) -> tuple[int, str] | None:
        """Longest phrase starting at token i -> (length, family)."""
        for n in range(min(self.max_phrase_len, len(folded) - i), 1, -1):
            family = self.phrases.get(tuple(folded[i : i + n]))
            if family:
                return n, family
        return None

    def _lemma(self, word: str) -> str:
        """French plural/feminine fallback: "vertes" -> "verte" -> "vert",
        "grises" -> "gris", "dorées" -> "dore". Only used when the word
        itself is unknown, so listed forms always win."""
        known = lambda w: w in self.word_family or w in self.patterns or w in self.modifiers  # noqa: E731
        if known(word):
            return word
        for candidate in (word[:-1] if word.endswith("s") else None, word[:-2] if word.endswith("es") else None, word[:-1] if word.endswith("e") else None):
            if candidate and len(candidate) >= 3 and known(candidate):
                return candidate
        return word

    def classify(self, tokens: list[_Token]) -> list[tuple[str, str | None]]:
        """Per token: (kind, family), kind in color/phrase/pattern/mod/conn/other.

        Phrase tokens are all tagged "phrase", with the phrase's family on
        the first token only (so a phrase counts once when resolving a
        family, and is never split when trimming a run).
        """
        folded = [t.folded for t in tokens]
        out: list[tuple[str, str | None]] = []
        i = 0
        while i < len(folded):
            phrase = self._phrase_at(folded, i)
            if phrase:
                n, family = phrase
                out.append(("phrase", family))
                out.extend(("phrase", None) for _ in range(n - 1))
                i += n
                continue
            word = self._lemma(folded[i])
            if word in self.word_family:
                out.append(("color", self.word_family[word]))
            elif word in self.patterns:
                out.append(("pattern", None))
            elif word in self.modifiers:
                out.append(("mod", None))
            elif word in self.connectors:
                out.append(("conn", None))
            else:
                out.append(("other", None))
            i += 1
        return out

    def color_runs(self, text: str, trim_ambiguous: bool = True) -> list[tuple[int, int, list[_Token]]]:
        """Maximal runs of color/pattern/modifier/connector tokens that
        contain at least one color or pattern word and neither start nor
        end with a connector. Returned as (char_start, char_end, tokens).

        With `trim_ambiguous`, an ambiguous word at the edge of a run that
        has other color words is dropped ("veste en denim indigo délavé" ->
        "indigo délavé"): mid-title it's more likely the fabric/motif than
        part of the color. At the end of a title it's part of the color
        ("VERT MILITAIRE", "MARRON/ROSE"), hence the switch.
        """
        tokens = _tokens(text)
        kinds = self.classify(tokens)
        runs = []
        i = 0
        while i < len(tokens):
            if kinds[i][0] == "other":
                i += 1
                continue
            j = i
            while j < len(tokens) and kinds[j][0] != "other":
                j += 1
            lo, hi = i, j
            while True:
                before = (lo, hi)
                while lo < hi and kinds[lo][0] == "conn":
                    lo += 1
                while hi > lo and kinds[hi - 1][0] == "conn":
                    hi -= 1
                strong = [k for k in range(lo, hi) if kinds[k][0] in _COLORISH and not self._is_ambiguous(tokens[k], kinds[k])]
                if trim_ambiguous and strong and lo < strong[0] and self._is_trimmable(tokens[lo], kinds[lo]):
                    lo += 1
                if trim_ambiguous and strong and hi - 1 > strong[-1] and self._is_trimmable(tokens[hi - 1], kinds[hi - 1]):
                    hi -= 1
                if (lo, hi) == before:
                    break
            if any(kinds[k][0] in _COLORISH for k in range(lo, hi)):
                runs.append((tokens[lo].start, tokens[hi - 1].end, tokens[lo:hi]))
            i = j
        return runs

    def _is_ambiguous(self, token: _Token, kind: tuple[str, str | None]) -> bool:
        return kind[0] != "phrase" and self._lemma(token.folded) in self.ambiguous

    def _is_trimmable(self, token: _Token, kind: tuple[str, str | None]) -> bool:
        """Ambiguous edge word that is a fabric/motif rather than a hue:
        "denim" in "denim indigo délavé" goes, "rose" in "rose framboise"
        (a base hue that happens to be ambiguous) stays."""
        return kind[0] == "color" and self._is_ambiguous(token, kind) and self._lemma(token.folded) not in self.base_words

    def is_ambiguous_run(self, run_tokens: list[_Token]) -> bool:
        """True when every color word of the run is an ambiguous one
        ("or", "rose", "denim"...), i.e. too weak to trust mid-title."""
        kinds = self.classify(run_tokens)
        color_words = [self._lemma(t.folded) for t, (kind, _) in zip(run_tokens, kinds) if kind in _COLORISH]
        # A phrase ("cavolo nero") or several color words together is strong.
        if len(color_words) != 1:
            return False
        return color_words[0] in self.ambiguous

    def is_pattern_only_run(self, run_tokens: list[_Token]) -> bool:
        """True when the run has a pattern word but no hue ("striped")."""
        return all(kind != "color" and kind != "phrase" for kind, _ in self.classify(run_tokens))

    # ---- family resolution ---------------------------------------------

    def _segment_family(self, segment: str) -> tuple[str | None, bool]:
        """Family of one color segment (no explicit separator inside), and
        whether it only had a pattern word."""
        tokens = _tokens(segment)
        kinds = self.classify(tokens)
        families: list[str] = []
        base_families: list[str] = []
        has_pattern = False
        for tok, (kind, family) in zip(tokens, kinds):
            if kind == "pattern":
                has_pattern = True
            if kind in ("color", "phrase") and family:
                if family not in families:
                    families.append(family)
                if self._lemma(tok.folded) in self.base_words and family not in base_families:
                    base_families.append(family)
        if not families:
            return (MULTICOLOR_FAMILY, True) if has_pattern else (None, False)
        if len(families) == 1:
            return families[0], False
        # "Pearl grey", "Moss green": a specific shade qualifying one generic
        # hue -> the hue. Two generic hues ("black cream") -> multicolore.
        if len(base_families) == 1:
            return base_families[0], False
        if not base_families:
            # Only specific shades ("Honey Mahogany"): English puts the head
            # noun last, and stacked shade names are an English habit.
            return families[-1], False
        return MULTICOLOR_FAMILY, False

    def resolve_family(self, color: str | None) -> str | None:
        """Normalized family of a raw color value, or None if unknown.

        Several explicitly separated colors ("Brown/Creme", "Gold and
        Black") of different families -> multicolore; a lone pattern word
        ("Leopard", "Stripe") -> multicolore; a pattern next to a hue
        ("Navy Pinstripe") -> the hue.
        """
        if not color or not color.strip():
            return None
        families: list[str] = []
        pattern_only: list[bool] = []
        for segment in _SEGMENT_SPLIT_RE.split(color):
            if not segment.strip():
                continue
            family, only_pattern = self._segment_family(segment)
            if family:
                families.append(family)
                pattern_only.append(only_pattern)
        hue_families = {f for f, p in zip(families, pattern_only) if not p}
        if len(hue_families) == 1:
            return hue_families.pop()
        if len(hue_families) > 1:
            return MULTICOLOR_FAMILY
        return MULTICOLOR_FAMILY if families else None


# --------------------------------------------------------------------------
# Brand rules
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class BrandColorRules:
    """In-memory form of taxonomy/colors/<brand-slug>.json.

    - rules: ordered color-extraction rules, used when the product has no
      color option (see `_apply_rule` for the supported `type`s).
    - family_rules: rules whose result is only used as a *family* hint when
      the color value itself isn't in the vocabulary (brand family tags).
    - name_separators: title separators before which the name ends, used
      when the color value isn't literally in the title (Khaite " in ").
    - extra_words: brand-specific color words -> family (e.g. a house
      colorway name), merged over the shared vocabulary.
    - keep_title_as_name: the brand's titles never contain the color
      (colors live in the option only), so never cut anything out of them.
    - coverage_note: written justification printed by crawler.colors_report
      when the brand is under the coverage target.
    """

    rules: tuple[dict, ...] = ()
    family_rules: tuple[dict, ...] = ()
    name_separators: tuple[str, ...] = ()
    extra_words: dict[str, str] = field(default_factory=dict)
    keep_title_as_name: bool = False
    coverage_note: str | None = None

    @classmethod
    def from_dict(cls, data: dict) -> "BrandColorRules":
        return cls(
            rules=tuple(data.get("rules", [])),
            family_rules=tuple(data.get("family_rules", [])),
            name_separators=tuple(data.get("name_separators", [])),
            extra_words=dict(data.get("extra_words", {})),
            keep_title_as_name=bool(data.get("keep_title_as_name", False)),
            coverage_note=data.get("coverage_note"),
        )


@lru_cache(maxsize=None)
def _load_families_data() -> dict:
    with open(FAMILIES_PATH, encoding="utf-8") as f:
        return json.load(f)


def family_label(code: str | None) -> str | None:
    """Display label of a family code ("ecru_beige" -> "Écru / beige").
    Codes are what products_v2 stores; labels are only for display."""
    if code is None:
        return None
    return _load_families_data().get("labels", {}).get(code, code)


@lru_cache(maxsize=None)
def load_brand_rules(brand: str) -> BrandColorRules:
    """Rules for `brand`, or empty rules (-> option or nothing) when the
    brand has no file. File name uses the same slug as products doc ids."""
    path = BRAND_RULES_DIR / f"{slugify(brand)}.json"
    if not path.exists():
        return BrandColorRules()
    with open(path, encoding="utf-8") as f:
        return BrandColorRules.from_dict(json.load(f))


@lru_cache(maxsize=None)
def load_vocabulary(brand: str | None = None) -> ColorVocabulary:
    extra = load_brand_rules(brand).extra_words if brand else None
    return ColorVocabulary.from_dict(_load_families_data(), extra)


# --------------------------------------------------------------------------
# Rule application
# --------------------------------------------------------------------------


def _handle_tokens(handle: str) -> list[str]:
    """Handle split on "-", minus Shopify's dedupe suffix ("...-black-2")."""
    parts = [p for p in (handle or "").lower().split("-") if p]
    while parts and parts[-1].isdigit():
        parts.pop()
    return parts


def _words_in(text: str, vocab: ColorVocabulary, position: str, patterns: bool = False) -> str | None:
    """Color words of `text`: the run ending the text ("suffix") or the
    first trustworthy run anywhere ("any").

    Mid-text, a lone pattern ("Chemisette rose à rayures", "striped wool
    trousers") is weaker evidence than a hue a later rule may still find,
    so "any" skips pattern-only runs unless `patterns` (a brand's last-resort
    rule: Ami Paris "Escarpins imprimés léopard").
    """
    if position == "suffix":
        runs = vocab.color_runs(text, trim_ambiguous=False)
        if not runs:
            return None
        start, end, _ = runs[-1]
        # Only a run that really ends the text (trailing punctuation aside).
        if text[end:].strip(_NAME_EDGE_PUNCT + ".)]"):
            return None
        return text[start:end]
    for start, end, run_tokens in vocab.color_runs(text):
        if vocab.is_ambiguous_run(run_tokens):
            continue
        if patterns or not vocab.is_pattern_only_run(run_tokens):
            return text[start:end]
    return None


def _apply_rule(rule: dict, product: dict, vocab: ColorVocabulary) -> str | None:
    """Return the raw color value found by one rule, or None."""
    kind = rule.get("type")
    title = _normalize_spaces(product.get("title") or "")
    handle = product.get("handle") or ""
    tags = product.get("tags") or []
    if isinstance(tags, str):  # Shopify sometimes serves tags as "a, b, c"
        tags = [t.strip() for t in tags.split(",")]

    if kind == "tag_prefix":
        prefix = rule["prefix"]
        for tag in tags:
            if tag.lower().startswith(prefix.lower()):
                value = tag[len(prefix) :].strip(" :_-")
                if value:
                    return value
        return None

    if kind == "tag_word":
        for tag in tags:
            if vocab.resolve_family(tag) and all(k != "other" for k, _ in vocab.classify(_tokens(tag))):
                return tag.strip()
        return None

    if kind == "title_separator":
        sep = rule["separator"]
        if sep not in title:
            return None
        value = title.rsplit(sep, 1)[1].strip()
        if not value:
            return None
        if rule.get("require_color_word") and not vocab.color_runs(value):
            return None
        return value

    if kind == "title_words":
        return _words_in(title, vocab, rule.get("position", "suffix"), rule.get("patterns", False))

    if kind == "handle_words":
        text = " ".join(_handle_tokens(handle))
        return _words_in(text, vocab, rule.get("position", "suffix"), rule.get("patterns", False))

    if kind == "title_after_handle_match":
        # The handle names a title word (e.g. the model name inside a SKU,
        # "...-cha0363thea25wmar88" -> "thea"): the color is whatever the
        # title says after that word ("ESCARPINS THEA MARRON CHAUD").
        m = re.search(rule["pattern"], handle or "")
        if not m:
            return None
        word = re.escape(fold(m.group("word")))
        folded_title, index = _folded_with_index(title)
        hits = list(re.finditer(rf"(?<![^\W_]){word}(?![^\W_])", folded_title))
        if not hits:
            return None
        value = title[index[hits[-1].end() - 1] + 1 :].strip(_NAME_EDGE_PUNCT)
        if not value or len(value.split()) > rule.get("max_words", 4):
            return None
        return value

    if kind == "handle_minus_title":
        title_words = {t.folded for t in _tokens(title)}
        ignore = {fold(w) for w in rule.get("ignore_words", [])}
        rest = [
            p
            for p in _handle_tokens(handle)
            if p not in title_words and p not in ignore and not any(c.isdigit() for c in p)
        ]
        while rest and rest[0] in vocab.connectors:
            rest.pop(0)
        while rest and rest[-1] in vocab.connectors:
            rest.pop()
        return " ".join(rest) or None

    if kind == "handle_code":
        m = re.search(rule["pattern"], handle or "")
        if not m:
            return None
        code = m.group("code").lower()
        return rule.get("codes", {}).get(code)

    raise ValueError(f"unknown color rule type: {kind!r}")


# --------------------------------------------------------------------------
# Name derivation
# --------------------------------------------------------------------------


def _normalize_spaces(text: str) -> str:
    """Non-breaking/odd spaces -> plain spaces ("Tonca -\xa0Duo Camel"), so
    separators written with a normal space still match."""
    return re.sub(r"[^\S\n]", " ", text)


# A color value never starts with a quote: that's a quoted work title
# ("LIVRE 'THE OTHER SIDE'"), not a color.
_IMPLAUSIBLE_COLOR_RE = re.compile(r"^[\"'‘’“”«]")


def _plausible_color(value: str | None) -> bool:
    return bool(value and value.strip() and not _IMPLAUSIBLE_COLOR_RE.match(value.strip()))


def _folded_with_index(text: str) -> tuple[str, list[int]]:
    """Folded text plus, for each folded char, the index of its source char
    — so a match found accent/case-insensitively can be cut out of the
    original string without losing its casing."""
    chars: list[str] = []
    index: list[int] = []
    for i, ch in enumerate(text):
        for fc in fold(ch):
            chars.append(fc)
            index.append(i)
    return "".join(chars), index


def _clean_name(name: str) -> str:
    name = re.sub(r"\s+", " ", name)
    # Separators left doubled in the middle ("A - - B").
    name = re.sub(r"\s[-–—|/](?:\s+[-–—|/])+\s", " - ", name)
    while True:
        before = name
        name = name.strip(_NAME_EDGE_PUNCT)
        words = name.split(" ")
        if len(words) > 1 and fold(words[-1]) in _NAME_DANGLING_WORDS:
            name = " ".join(words[:-1])
        if name == before:
            return name


def _cut(title: str, start: int, end: int) -> str:
    return _clean_name(title[:start] + " " + title[end:])


def _literal_span(title: str, color: str) -> tuple[int, int] | None:
    """Span of the last whole-word, accent/case-insensitive occurrence of
    `color` in `title` ("-" and spaces interchangeable, so a handle-derived
    "off white" matches "Off-White"). An occurrence glued to an elided
    article ("L'Huile") is part of the product's name, not its color."""
    folded_title, index = _folded_with_index(title)
    pattern = re.escape(fold(color).strip()).replace(r"\ ", r"[\s\-]+")
    matches = list(re.finditer(rf"(?<![^\W_])(?<!['’]){pattern}(?![^\W_])", folded_title))
    if not matches:
        return None
    m = matches[-1]
    return index[m.start()], index[m.end() - 1] + 1


def derive_name(
    title: str,
    color: str | None,
    rules: BrandColorRules,
    vocab: ColorVocabulary,
    separator: str | None = None,
) -> str:
    """Title without its color, original case kept.

    In order:
      1. the part before the separator the color was read from
         ("GUS RELAXED JEAN | AMETHYST");
      2. the part before a brand name separator whose tail holds the color
         ("Val Top in Black Cotton" -> "Val Top", not "Val Top in Cotton");
      3. the title with the color value cut out (last whole-word,
         accent/case-insensitive occurrence: "PULL JULIE GRIS ANTHRACITE");
      4. the part before a brand name separator even without the literal
         color ("Hamett Jacket in Gold Ochre Leather", option "GOLDEN OCHRE");
      5. the title minus a (non-ambiguous) color run of the same family
         (option "ROSE" vs title "... Baby Pink", handle "black" vs French
         title "... noir ...").
    Otherwise — or when the brand sets `keep_title_as_name` because its
    titles never carry the color (Rains: "Stainless Steel 2-Pack Bowls" in
    color "Steel") — the title is returned unchanged.
    """
    title = _normalize_spaces(title or "").strip()
    if not color or rules.keep_title_as_name:
        return title
    if separator and separator in title:
        return _clean_name(title.rsplit(separator, 1)[0]) or title

    span = _literal_span(title, color)
    for sep in rules.name_separators:
        if sep in title:
            head, tail = title.rsplit(sep, 1)
            if span and span[0] >= len(head) and _clean_name(head):
                return _clean_name(head)
    if span:
        return _cut(title, *span) or title

    for sep in rules.name_separators:
        if sep in title:
            name = _clean_name(title.rsplit(sep, 1)[0])
            if name:
                return name

    family = vocab.resolve_family(color)
    if family:
        for start, end, run_tokens in reversed(vocab.color_runs(title)):
            if vocab.is_ambiguous_run(run_tokens):
                continue
            if vocab.resolve_family(title[start:end]) == family:
                name = _cut(title, start, end)
                if name:
                    return name
    return title


# --------------------------------------------------------------------------
# Images
# --------------------------------------------------------------------------


def _image_src(image) -> str | None:
    return image.get("src") if isinstance(image, dict) else image


def _images_per_ref(product: dict, refs_variant_ids: list[set]) -> list[list[str]]:
    """Images of each reference.

    Shopify links an image to variants (`images[].variant_ids`, mirrored by
    `variants[].featured_image`) typically only for the *first* image of
    each color block; the following unlinked images are that color's other
    shots (checked on Rains and Dries Van Noten). So images are walked in
    order and an unlinked image belongs to the colors of the last linked
    one; unlinked images before any linked one are shared by every color.
    When nothing is linked (or a color ends up with no image), every image
    is kept for that reference — better than none.
    """
    images = sorted(
        product.get("images") or [],
        key=lambda im: im.get("position", 0) if isinstance(im, dict) else 0,
    )
    all_srcs = [s for s in (_image_src(im) for im in images) if s]
    if len(refs_variant_ids) <= 1:
        return [all_srcs for _ in refs_variant_ids]

    linked_by_image: dict = {}
    for variant in product.get("variants") or []:
        featured = variant.get("featured_image") or {}
        image_id = featured.get("id") or variant.get("image_id")
        if image_id is not None:
            linked_by_image.setdefault(image_id, set()).add(variant.get("id"))

    per_ref: list[list[str]] = [[] for _ in refs_variant_ids]
    owners: set[int] | None = None  # None = shared by every reference
    any_linked = False
    for image in images:
        src = _image_src(image)
        if not src:
            continue
        linked: set = set()
        if isinstance(image, dict):
            linked |= set(image.get("variant_ids") or [])
            linked |= linked_by_image.get(image.get("id"), set())
        image_owners = {i for i, vids in enumerate(refs_variant_ids) if linked & vids}
        if image_owners:
            owners = image_owners
            any_linked = True
        for i in range(len(refs_variant_ids)) if owners is None else owners:
            per_ref[i].append(src)
    if not any_linked:
        return [all_srcs for _ in refs_variant_ids]
    return [imgs or all_srcs for imgs in per_ref]


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------


def color_slug(color: str | None) -> str:
    """Accent-folded slug of a color ("Écru" -> "ecru"), "na" when absent.

    Folded, unlike brand slugs: color slugs are new (products_v2 doc ids),
    so there's no legacy id to stay compatible with.
    """
    if not color:
        return NO_COLOR_SLUG
    return slugify(fold(color)) or NO_COLOR_SLUG


def find_color_option(product: dict) -> tuple[str, list[str]] | None:
    """(variant field name e.g. "option2", ordered values) of the product's
    color option, or None."""
    for i, option in enumerate(product.get("options") or []):
        if isinstance(option, dict) and COLOR_OPTION_RE.search(option.get("name") or ""):
            position = option.get("position") or i + 1
            return f"option{position}", [v for v in option.get("values") or [] if v]
    return None


def _family(color, product, rules, vocab) -> str | None:
    family = vocab.resolve_family(color)
    if family or color is None:
        return family
    for rule in rules.family_rules:
        hint = _apply_rule(rule, product, vocab)
        if hint:
            family = vocab.resolve_family(hint)
            if family:
                return family
    return None


def extract_color_refs(
    product: dict,
    brand: str,
    *,
    rules: BrandColorRules | None = None,
    vocab: ColorVocabulary | None = None,
) -> list[dict]:
    """Colored references of one raw Shopify product (see module docstring).

    `rules`/`vocab` default to the brand's taxonomy files; pass them
    explicitly to test without touching disk. Never returns an empty list:
    a product always yields at least one reference.
    """
    rules = rules if rules is not None else load_brand_rules(brand)
    vocab = vocab if vocab is not None else load_vocabulary(brand)
    title = product.get("title") or ""
    variants = product.get("variants") or []

    # (color, source, variants, separator-used-for-name)
    groups: list[tuple[str | None, str | None, list[dict], str | None]] = []

    option = find_color_option(product)
    if option:
        field_name, values = option
        by_slug: dict[str, tuple[str, list[dict]]] = {}
        # Declared values first (their order is the brand's), then any value
        # only found on variants; deduplicated so no variant is counted twice.
        order = list(dict.fromkeys(list(values) + [v.get(field_name) for v in variants]))
        for value in order:
            if not value or not str(value).strip():
                continue
            value = str(value).strip()
            if fold(value) in _PLACEHOLDER_VALUES:
                continue
            matching = [v for v in variants if (v.get(field_name) or "").strip() == value]
            if not matching:
                continue
            # Two raw values with the same slug ("Noir"/"NOIR") would be
            # two references with the same products_v2 doc id: merge them.
            slug = color_slug(value)
            if slug in by_slug:
                by_slug[slug][1].extend(matching)
            else:
                by_slug[slug] = (value, matching)
        groups = [(value, "option", vs, None) for value, vs in by_slug.values()]

    if not groups:
        for rule in rules.rules:
            value = _apply_rule(rule, product, vocab)
            if _plausible_color(value):
                value = value.strip()
                separator = rule.get("separator") if rule.get("type") == "title_separator" else None
                groups = [(value, SOURCE_BY_RULE_TYPE[rule["type"]], list(variants), separator)]
                break

    if not groups:
        groups = [(None, None, list(variants), None)]

    images = _images_per_ref(product, [{v.get("id") for v in vs} for _, _, vs, _ in groups])
    refs = []
    for (color, source, vs, separator), imgs in zip(groups, images):
        refs.append(
            {
                "color": color,
                "color_slug": color_slug(color),
                "color_family": _family(color, product, rules, vocab),
                "color_source": source,
                "variants": vs,
                "images": imgs,
                "name": derive_name(title, color, rules, vocab, separator),
            }
        )
    return refs
