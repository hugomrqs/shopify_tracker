"""T7 — categorization: keywords, generic entries, tags, exclusions, fallback hardening."""

import json
import subprocess
from pathlib import Path

import pytest

import normalize_categories as nc
from crawler import category_matching as cm
from crawler.shops import SHOPS
from crawler.slugs import slugify
from crawler.taxonomy import load_fn4, load_fn5

ROOT = Path(__file__).parent.parent
FN4, FN5 = load_fn4(), load_fn5()


def _resolve(title, product_type="", mapping=None, tags=(), brand=None):
    doc = {"title": title, "product_type": product_type, "tags": list(tags)}
    if brand:
        doc["brand"] = brand
    update, status = nc.resolve(doc, mapping or {}, FN4, FN5)
    category = update["category"] or {}
    return category.get("fn4_code"), category.get("fn5_code"), status


# ------------------------------------------------------------- keywords


@pytest.mark.parametrize(
    "title, language, fn4, fn5",
    [
        ("Robe chemise Maria", None, "ROB", None),             # FR: first garment word
        ("Shirt dress", None, "ROB", None),                    # EN: last garment word
        ("Doyer Pleated Trousers - Black", None, "PAN", None),  # color tail cut
        ("Val Top in Black Cotton", "en", "TSH", "TOP"),       # "in ..." cut
        ("Darkpark Wide Leg Wool Pants With Leather Belt - Grey", "en", "PAN", None),  # "with ..." cut
        ("Polka-dot boxy cotton short-sleeve shirt", None, "CHE", None),  # "short sleeve" is not shorts
        ("Pull col rond", "fr", "PUL", None),                  # "col rond" is not a scarf
        ("Storm Cropped Bomber Jacket - Black", "en", "BLS", None),  # phrase beats "jacket"
        ("Lotus Ear Cuff in Gold", "en", "BIJ", "BOR"),
        ("Les Carrées - Lunettes de soleil", "fr", "AUT", "LUN"),    # type in the tail: 2nd pass
        ("KHAITE x Oliver Peoples 1963C in Black", "en", "AUT", "LUN"),
        ("Jasim - Lace polo shirt - Creme", "en", "TSH", None),
        ("SWEATERS", "en", "PUL", None),                       # plural tolerated
    ],
)
def test_keyword_matching(title, language, fn4, fn5):
    target, _ = cm.guess_category_from_keywords(title, language)
    assert (target.get("fn4"), target.get("fn5")) == (fn4, fn5)


def test_language_decides_ambiguous_words():
    assert cm.guess_category_from_keywords("Gilet nais", "fr")[0] == {"fn4": "CAR"}   # FR gilet = cardigan
    assert cm.guess_category_from_keywords("Sedon Gilet", "en")[0] == {"fn4": "VES"}  # EN gilet = sleeveless jacket
    # "slip" is French underwear, but an English title means slip-on pumps.
    assert cm.guess_category_from_keywords("Slip jersey pumps black", "en")[0]["fn4"] == "CHA"


@pytest.mark.parametrize("title", ["HAUT MAILLOT DE BAIN ALIX", "Tekla Sateen Pyjama Pants", "Soie & Amber Hand Cream", "Rains Water Carafe"])
def test_out_of_scope_keywords(title):
    assert _resolve(title)[2] == "out_of_scope"


def test_keyword_hit_is_mapped_from_name_with_full_confidence():
    update, status = nc.resolve({"title": "Robe Nadra", "product_type": "Women"}, {"Women": {"generic": True}}, FN4, FN5)
    assert status == "mapped_from_name"
    assert update["category"]["confidence"] == 1.0 and update["category"]["matched_keyword"] == "ROBE"


# ------------------------------------------------ dictionary / tags / order


def test_dictionary_entry_wins_over_title():
    assert _resolve("Robe X", "Pants", {"Pants": {"fn4": "PAN"}}) == ("PAN", None, "mapped")


def test_product_type_is_stripped():
    assert _resolve("The Full Pink Set", "Coffrets ", {"Coffrets": {"out_of_scope": True}})[2] == "out_of_scope"


def test_generic_entry_lets_title_decide_then_default():
    mapping = {"Knitwear": {"generic": True, "default": {"fn4": "PUL"}}}
    assert _resolve("Jackson Cardigan in Navy", "Knitwear", mapping) == ("CAR", None, "mapped_from_name")
    assert _resolve("Jackson in Navy", "Knitwear", mapping) == ("PUL", None, "mapped")


def test_tag_rules_most_specific_first():
    mapping = {
        "Women": {"generic": True},
        "_tags": {"cat_necklacebracelet:Necklace & Bracelet": {"fn4": "BIJ"}, "cat_accessories:Accessories": {"generic": True}},
    }
    tags = ["cat_accessories:Accessories", "CAT_NECKLACEBRACELET:Necklace & Bracelet"]
    assert _resolve("Oskan Moon", "Women", mapping, tags) == ("BIJ", None, "mapped")
    # A generic tag defers to the title.
    assert _resolve("Sac Oskan", "Women", mapping, ["cat_accessories:Accessories"]) == ("SEM", None, "mapped_from_name")


def test_excluded_non_products_are_out_of_scope_not_unmapped():
    assert _resolve("Look 15 [F26 men]", "Look", brand="Isabel Marant")[2] == "out_of_scope"
    assert _resolve("E-Carte Cadeau Soeur N°6", "Cartes-cadeaux", brand="Soeur")[2] == "out_of_scope"


# ------------------------------------------------------ fuzzy hardening


@pytest.mark.parametrize("title", ["Soie & Amber", "Soie Malaquais Rose", "Carte Postale Paris", "Training Book"])
def test_fuzzy_fallback_never_proposes_non_fashion_codes(title):
    fn4, _, _ = cm.guess_category_from_name(title)
    excluded, _ = cm._fallback_excluded()
    assert fn4 not in excluded


def test_excluded_codes_are_real_codes():
    data = json.loads((ROOT / "taxonomy" / "category_keywords.json").read_text(encoding="utf-8"))
    assert set(data["fallback_excluded_fn4"]) <= set(FN4)
    for entry in data["keywords"]:
        if not entry.get("out_of_scope"):
            assert entry["fn4"] in FN4, entry
            assert entry.get("fn5") is None or entry["fn5"] in FN5, entry


# ---------------------------------------------------------- mapping files


def _rules(mapping):
    for key, rule in mapping.items():
        if key == "_tags":
            yield from rule.values()
        elif not key.startswith("_"):
            yield rule


def test_every_shop_has_a_valid_mapping_file():
    for shop in SHOPS:
        path = ROOT / "taxonomy" / "mappings" / f"{slugify(shop['brand'])}.json"
        assert path.exists(), path.name
        mapping = json.loads(path.read_text(encoding="utf-8"))
        assert mapping.get("_title_language", "fr") in ("fr", "en")
        for rule in _rules(mapping):
            for r in (rule, rule.get("default") or {}):
                if r.get("fn4"):
                    assert r["fn4"] in FN4, (path.name, r)
                    assert r.get("fn5") is None or r["fn5"] in FN5, (path.name, r)


def test_rouje_existing_entries_are_unchanged():
    head = json.loads(subprocess.run(["git", "show", "HEAD:taxonomy/mappings/rouje.json"], cwd=ROOT, capture_output=True, text=True, check=True).stdout)
    current = json.loads((ROOT / "taxonomy" / "mappings" / "rouje.json").read_text(encoding="utf-8"))
    assert {k: current[k] for k in head} == head


# ------------------------------------------- dictionary vs title compatibility


def test_precise_title_keyword_refines_a_compatible_broad_dictionary_entry():
    mapping = {"Pants": {"fn4": "PAN"}, "Jackets": {"fn4": "VES"}, "Tops": {"fn4": "TSH", "fn5": "TOP"}}
    assert _resolve("Auggie Short in Dark Olive", "Pants", mapping) == ("SHO", None, "mapped_from_name")
    assert _resolve("Manston Coat in Charcoal", "Jackets", mapping) == ("MAN", None, "mapped_from_name")
    assert _resolve("Leta Sweater in Ice Blue", "Tops", mapping) == ("PUL", None, "mapped_from_name")


def test_incompatible_title_keyword_does_not_override_the_dictionary():
    assert _resolve("Serena Scarf Mule", "Shoes", {"Shoes": {"fn4": "CHA"}}) == ("CHA", None, "mapped")
    # Same FN4: the dictionary entry (and its FN5) stays as is.
    assert _resolve("Karo Jean in Lykens", "Denim", {"Denim": {"fn4": "JEA"}}) == ("JEA", None, "mapped")


def test_compatibility_groups_are_data_and_real_codes():
    data = json.loads((ROOT / "taxonomy" / "category_keywords.json").read_text(encoding="utf-8"))
    groups = data["compatible_fn4_groups"]
    assert ["PAN", "SHO", "JEA", "JUP"] in groups
    for group in groups:
        assert set(group) <= set(FN4)
    flat = [c for g in groups for c in g]
    assert len(flat) == len(set(flat))  # a code belongs to one family only


def test_denim_is_a_material_not_a_garment_on_its_own():
    assert _resolve("Hayla Contrast Denim Pants - Beige", "Jeans", {"Jeans": {"fn4": "JEA"}}) == ("JEA", None, "mapped")
    assert _resolve("Darkpark Brad Jogger Fit Shorts Denim - Medium", "Shorts", {"Shorts": {"fn4": "SHO"}}) == ("SHO", None, "mapped")
