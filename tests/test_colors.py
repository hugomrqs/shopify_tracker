"""T2 — crawler.colors: split a raw Shopify product into colored references.

Fixtures in tests/fixtures/ are real /products.json payloads (trimmed to the
fields used) from rains.com and driesvannoten.com.
"""

import copy
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from crawler import colors
from crawler.colors import BrandColorRules, extract_color_refs, load_vocabulary
from crawler.colors_report import bronze_to_shopify, color_left_in_name
from crawler.shops import SHOPS
from crawler.slugs import slugify

FIXTURES = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).parent.parent
NO_RULES = BrandColorRules()


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _product(title="Robe Test", handle="robe-test", tags=(), options=None, variants=None, images=None):
    variants = variants if variants is not None else [{"id": 1, "option1": "S", "price": "10.00"}]
    return {
        "id": 42,
        "title": title,
        "handle": handle,
        "tags": list(tags),
        "options": options if options is not None else [{"name": "Size", "position": 1, "values": ["S"]}],
        "variants": variants,
        "images": images if images is not None else [{"id": 9, "position": 1, "src": "a.jpg", "variant_ids": []}],
    }


@pytest.fixture(scope="module")
def vocab():
    return load_vocabulary()


# ---------------------------------------------------------------- purity


def test_module_imports_neither_network_nor_firestore():
    code = (
        "import sys, crawler.colors; "
        "bad = [m for m in sys.modules if m.split('.')[0] in ('requests', 'urllib3', 'google')]; "
        "sys.exit(1 if bad else 0)"
    )
    assert subprocess.run([sys.executable, "-c", code], cwd=ROOT).returncode == 0


def test_input_product_is_not_mutated():
    product = _fixture("rains_rain_pants_regular.json")
    snapshot = copy.deepcopy(product)
    extract_color_refs(product, "Rains")
    assert product == snapshot


# ------------------------------------------------ multi-color (option)


def test_rains_one_shopify_product_with_five_colors_gives_five_refs():
    product = _fixture("rains_rain_pants_regular.json")
    refs = extract_color_refs(product, "Rains")
    assert [r["color"] for r in refs] == ["Black", "Navy", "Green", "Beige", "Blue Dusk"]
    assert [r["color_slug"] for r in refs] == ["black", "navy", "green", "beige", "blue-dusk"]
    assert [r["color_family"] for r in refs] == ["noir", "marine", "vert", "ecru_beige", "bleu"]
    assert {r["color_source"] for r in refs} == {"option"}
    assert {r["name"] for r in refs} == {"Rain Pants Regular"}


def test_rains_each_ref_carries_only_its_variants():
    product = _fixture("rains_rain_pants_regular.json")
    refs = extract_color_refs(product, "Rains")
    seen = []
    for ref in refs:
        assert ref["variants"], ref["color"]
        assert {v["option1"] for v in ref["variants"]} == {ref["color"]}
        seen += [v["id"] for v in ref["variants"]]
    # Partition: every variant in exactly one reference.
    assert sorted(seen) == sorted(v["id"] for v in product["variants"])


def test_rains_each_ref_gets_only_its_image_block():
    product = _fixture("rains_rain_pants_regular.json")
    by_position = {im["position"]: im["src"] for im in product["images"]}
    refs = {r["color"]: r for r in extract_color_refs(product, "Rains")}
    # Linked images are at positions 1/6/11/16/21 for Black/Beige/Green/Blue Dusk/Navy,
    # each followed by 4 unlinked shots of the same color.
    for color, first in {"Black": 1, "Beige": 6, "Green": 11, "Blue Dusk": 16, "Navy": 21}.items():
        assert refs[color]["images"] == [by_position[p] for p in range(first, first + 5)], color


def test_dvn_color_in_second_option_gives_two_refs():
    product = _fixture("dvn_embroidered_poplin_shirt.json")
    refs = extract_color_refs(product, "Dries Van Noten")
    assert [r["color"] for r in refs] == ["WHITE", "LIGHT BLUE"]
    assert [r["color_family"] for r in refs] == ["blanc", "bleu"]
    for ref in refs:
        assert len(ref["variants"]) == 6
        assert {v["option2"] for v in ref["variants"]} == {ref["color"]}
        assert len(ref["images"]) == 4
    assert set(refs[0]["images"]).isdisjoint(refs[1]["images"])


@pytest.mark.parametrize("option_name", ["Color", "COLOR", "Couleur", "colour", "Colors"])
def test_color_option_name_is_case_insensitive(option_name):
    product = _product(
        options=[{"name": option_name, "position": 1, "values": ["Noir"]}],
        variants=[{"id": 1, "option1": "Noir"}],
    )
    [ref] = extract_color_refs(product, "X", rules=NO_RULES)
    assert (ref["color"], ref["color_source"]) == ("Noir", "option")


def test_non_color_options_are_ignored():
    product = _product(options=[{"name": "Colorblock size", "position": 1, "values": ["S"]}])
    # "Colorblock" is not the word "color": no split, no color.
    [ref] = extract_color_refs(product, "X", rules=NO_RULES)
    assert ref["color"] is None


def test_placeholder_option_values_fall_through_to_rules():
    product = _product(
        options=[{"name": "Couleur", "position": 1, "values": ["Default Title"]}],
        variants=[{"id": 1, "option1": "Default Title"}],
    )
    [ref] = extract_color_refs(product, "X", rules=NO_RULES)
    assert ref["color"] is None and ref["color_slug"] == "na"


def test_values_with_the_same_slug_are_merged():
    product = _product(
        options=[{"name": "Color", "position": 1, "values": ["Noir", "NOIR"]}],
        variants=[{"id": 1, "option1": "Noir"}, {"id": 2, "option1": "NOIR"}],
    )
    [ref] = extract_color_refs(product, "X", rules=NO_RULES)
    assert ref["color_slug"] == "noir" and [v["id"] for v in ref["variants"]] == [1, 2]


def test_option_value_without_variant_is_skipped():
    product = _product(
        options=[{"name": "Color", "position": 1, "values": ["Black", "Ghost"]}],
        variants=[{"id": 1, "option1": "Black"}],
    )
    assert [r["color"] for r in extract_color_refs(product, "X", rules=NO_RULES)] == ["Black"]


def test_images_all_kept_when_nothing_is_linked():
    product = _product(
        options=[{"name": "Color", "position": 1, "values": ["Black", "White"]}],
        variants=[{"id": 1, "option1": "Black"}, {"id": 2, "option1": "White"}],
        images=[{"id": 9, "position": 1, "src": "a.jpg", "variant_ids": []}, {"id": 10, "position": 2, "src": "b.jpg", "variant_ids": []}],
    )
    for ref in extract_color_refs(product, "X", rules=NO_RULES):
        assert ref["images"] == ["a.jpg", "b.jpg"]


def test_images_linked_through_variant_featured_image_and_shared_leading_images():
    product = _product(
        options=[{"name": "Color", "position": 1, "values": ["Black", "White"]}],
        variants=[
            {"id": 1, "option1": "Black", "featured_image": {"id": 11}},
            {"id": 2, "option1": "White", "featured_image": {"id": 12}},
        ],
        images=[
            {"id": 10, "position": 1, "src": "shared.jpg", "variant_ids": []},
            {"id": 11, "position": 2, "src": "black-1.jpg", "variant_ids": []},
            {"id": 13, "position": 3, "src": "black-2.jpg", "variant_ids": []},
            {"id": 12, "position": 4, "src": "white-1.jpg", "variant_ids": []},
        ],
    )
    black, white = extract_color_refs(product, "X", rules=NO_RULES)
    assert black["images"] == ["shared.jpg", "black-1.jpg", "black-2.jpg"]
    assert white["images"] == ["shared.jpg", "white-1.jpg"]


def test_bronze_string_images_are_supported():
    product = _product(images=["a.jpg", "b.jpg"])
    [ref] = extract_color_refs(product, "X", rules=NO_RULES)
    assert ref["images"] == ["a.jpg", "b.jpg"]


# ------------------------------------------------------------ no color


def test_no_option_no_rule_gives_one_uncolored_ref():
    product = _product(title="GUS RELAXED JEAN | AMETHYST")
    [ref] = extract_color_refs(product, "X", rules=NO_RULES)
    assert ref == {
        "color": None,
        "color_slug": "na",
        "color_family": None,
        "color_source": None,
        "variants": product["variants"],
        "images": ["a.jpg"],
        "name": "GUS RELAXED JEAN | AMETHYST",
    }


def test_brand_without_rules_file_loads_empty_rules():
    assert colors.load_brand_rules("Brand That Does Not Exist") == BrandColorRules()


# ------------------------------------------------------- brand rules


def _one(product, rules):
    [ref] = extract_color_refs(product, "X", rules=BrandColorRules.from_dict(rules))
    return ref


def test_title_separator_spec_examples():
    rules = {"rules": [{"type": "title_separator", "separator": " | "}, {"type": "title_separator", "separator": " - "}]}
    ref = _one(_product(title="GUS RELAXED JEAN | AMETHYST"), rules)
    assert (ref["name"], ref["color"], ref["color_source"], ref["color_family"]) == ("GUS RELAXED JEAN", "AMETHYST", "title", "violet")
    ref = _one(_product(title="Numéro Dix - Camel Lisse"), rules)
    assert (ref["name"], ref["color"], ref["color_slug"], ref["color_family"]) == ("Numéro Dix", "Camel Lisse", "camel-lisse", "marron")


def test_title_separator_uses_last_separator_and_nbsp():
    rules = {"rules": [{"type": "title_separator", "separator": " - "}]}
    ref = _one(_product(title="Jasim - Lace polo shirt - Creme"), rules)
    assert (ref["name"], ref["color"]) == ("Jasim - Lace polo shirt", "Creme")
    ref = _one(_product(title="Tonca -\xa0Duo Camel"), rules)
    assert (ref["name"], ref["color"]) == ("Tonca", "Duo Camel")


def test_tag_prefix_and_name_cut_in_the_middle():
    rules = {"rules": [{"type": "tag_prefix", "prefix": "color:"}]}
    ref = _one(_product(title="Tailored blazer black petite", tags=["collection:x", "color:black"]), rules)
    assert (ref["color"], ref["color_source"], ref["name"]) == ("black", "tags", "Tailored blazer petite")


def test_tag_word():
    rules = {"rules": [{"type": "tag_word"}]}
    ref = _one(_product(title="Sac Drummer Small", tags=["new_arrivals_bags", "marron", "prefall_26"]), rules)
    assert (ref["color"], ref["color_family"], ref["name"]) == ("marron", "marron", "Sac Drummer Small")


def test_title_words_suffix_keeps_accents_and_case():
    rules = {"rules": [{"type": "title_words", "position": "suffix"}]}
    ref = _one(_product(title="PULL JULIE GRIS ANTHRACITE"), rules)
    assert (ref["name"], ref["color"], ref["color_family"]) == ("PULL JULIE", "GRIS ANTHRACITE", "gris")
    ref = _one(_product(title="VESTE LYS ÉCRU"), rules)
    assert (ref["name"], ref["color"], ref["color_slug"], ref["color_family"]) == ("VESTE LYS", "ÉCRU", "ecru", "ecru_beige")


def test_title_words_suffix_requires_the_color_to_end_the_title():
    rules = {"rules": [{"type": "title_words", "position": "suffix"}]}
    assert _one(_product(title="Robe noire courte"), rules)["color"] is None


def test_title_words_any_skips_ambiguous_words_and_trims_fabric():
    rules = {"rules": [{"type": "title_words", "position": "any"}]}
    ref = _one(_product(title="Veste workwear en denim indigo délavé"), rules)
    assert (ref["color"], ref["name"]) == ("indigo délavé", "Veste workwear en denim")
    assert _one(_product(title="Cabas Jardin"), rules)["color"] is None  # model name, not a color
    ref = _one(_product(title="Chaussettes vertes en laine"), rules)  # FR plural/feminine
    assert (ref["color"], ref["color_family"], ref["name"]) == ("vertes", "vert", "Chaussettes en laine")


def test_title_after_handle_match():
    rules = {"rules": [{"type": "title_after_handle_match", "pattern": r"-[a-z]{3}\d{4}(?P<word>[a-z]+?)\d*[a-z]?[a-z]{3}\d{2}$"}]}
    ref = _one(_product(title="ESCARPINS THEA MARRON CHAUD", handle="escarpins-thea-marron-cha0363thea25wmar88"), rules)
    assert (ref["name"], ref["color"], ref["color_source"]) == ("ESCARPINS THEA", "MARRON CHAUD", "title")


def test_handle_words_suffix_ignores_shopify_dedupe_suffix():
    rules = {"rules": [{"type": "handle_words", "position": "suffix"}]}
    ref = _one(_product(title="Chemise aedan", handle="aedan-shirt-stripe-cotton-100-org-co-cream-blue-2"), rules)
    assert (ref["color"], ref["color_source"], ref["name"]) == ("cream blue", "handle", "Chemise aedan")


def test_handle_minus_title():
    rules = {"rules": [{"type": "handle_minus_title", "ignore_words": ["leather", "calf"]}]}
    ref = _one(_product(title="Amber Folio Leather Shoulder Bag", handle="amber-folio-grape-calf-leather"), rules)
    assert (ref["color"], ref["color_family"]) == ("grape", "violet")


def test_handle_code():
    rules = {"rules": [{"type": "handle_code", "pattern": r"-(?P<code>[a-z]{3})-[a-z0-9]{5}-[a-z]\d{5}$", "codes": {"lzz": "noir"}}]}
    ref = _one(_product(title="sac ninon", handle="sac-ninon-lzz-puaat-f61583"), rules)
    assert (ref["color"], ref["color_source"]) == ("noir", "handle")
    assert _one(_product(title="sac ninon", handle="sac-ninon-xyz-puaat-f61583"), rules)["color"] is None


def test_rules_are_tried_in_order_first_hit_wins():
    rules = {"rules": [{"type": "tag_prefix", "prefix": "color:"}, {"type": "title_words", "position": "suffix"}]}
    assert _one(_product(title="Car coat taupe", tags=["color:camel"]), rules)["color"] == "camel"
    assert _one(_product(title="Car coat taupe"), rules)["color"] == "taupe"


def test_option_wins_over_brand_rules():
    rules = {"rules": [{"type": "title_separator", "separator": " | "}]}
    product = _product(
        title="MINI WELLS DRESS | NAVY",
        options=[{"name": "Color", "position": 1, "values": ["MIDNIGHT"]}],
        variants=[{"id": 1, "option1": "MIDNIGHT"}],
    )
    assert _one(product, rules)["color_source"] == "option"


def test_quoted_title_tail_is_not_a_color():
    rules = {"rules": [{"type": "title_after_handle_match", "pattern": r"-[a-z]{3}\d{4}(?P<word>[a-z]+?)\d*[a-z]?[a-z]{3}\d{2}$"}]}
    ref = _one(_product(title="LIVRE 'THE OTHER SIDE'", handle="livre-other-side-obj1649livre26mul01"), rules)
    assert ref["color"] is None


def test_family_rules_are_a_fallback_for_unknown_color_words():
    rules = {"rules": [{"type": "title_separator", "separator": " - "}], "family_rules": [{"type": "tag_prefix", "prefix": "color:"}]}
    ref = _one(_product(title="Harry Blazer - Mystery", tags=["color: purple"]), rules)
    assert (ref["color"], ref["color_family"]) == ("Mystery", "violet")
    # The color's own family wins when known.
    ref = _one(_product(title="Harry Blazer - Dark Plum", tags=["color: red"]), rules)
    assert ref["color_family"] == "violet"


def test_brand_extra_words_extend_the_vocabulary():
    rules = BrandColorRules.from_dict({"extra_words": {"dessin": "multicolore"}})
    vocab = colors.ColorVocabulary.from_dict(colors._load_families_data(), rules.extra_words)
    product = _product(options=[{"name": "Color", "position": 1, "values": ["DESSIN A"]}], variants=[{"id": 1, "option1": "DESSIN A"}])
    [ref] = extract_color_refs(product, "X", rules=rules, vocab=vocab)
    assert ref["color_family"] == "multicolore"


# ---------------------------------------------------------------- names


@pytest.mark.parametrize(
    "title, color, separators, expected",
    [
        ("Val Top in Black Cotton", "BLACK", [" in "], "Val Top"),
        ("Lyle Skirt in Ivory Glow", "IVORY GLOW", [" in "], "Lyle Skirt"),
        ("Hamett Jacket in Gold Ochre Leather", "GOLDEN OCHRE", [" in "], "Hamett Jacket"),
        ("FIORE BELT - BLACK GOLD", "BLACK", [" - "], "FIORE BELT"),
        ("Débardeur Spaghetti Baby Pink", "ROSE", [], "Débardeur Spaghetti"),
        ("Sac porté épaule Paris noir en cuir", "black", [], "Sac porté épaule Paris en cuir"),
        ("TRENCH YOKO EN COTON CHARBON EFFET STONE-WASHED", "CHARBON", [], "TRENCH YOKO EN COTON EFFET STONE-WASHED"),
        ("L'Huile Visage", "Huile", [], "L'Huile Visage"),
        ("Tanga TULLY", "Dentelle Rose", [], "Tanga TULLY"),
        ("Cotton and linen shirt", "beige", [], "Cotton and linen shirt"),
    ],
)
def test_derive_name(vocab, title, color, separators, expected):
    rules = BrandColorRules(name_separators=tuple(separators))
    assert colors.derive_name(title, color, rules, vocab) == expected


def test_keep_title_as_name(vocab):
    rules = BrandColorRules(keep_title_as_name=True)
    assert colors.derive_name("Stainless Steel 2-Pack Bowls", "Steel", rules, vocab) == "Stainless Steel 2-Pack Bowls"


# -------------------------------------------------------------- families


@pytest.mark.parametrize(
    "color, family",
    [
        ("Black", "noir"),
        ("BLEU MARINE", "marine"),
        ("Navy Blue", "marine"),
        ("Off-White", "blanc"),
        ("Pearl grey", "gris"),
        ("Moss Green", "vert"),
        ("Honey Mahogany", "marron"),
        ("Brown/Creme", "multicolore"),
        ("Gold and Black", "multicolore"),
        ("ochre - grey", "multicolore"),
        ("Leopard", "multicolore"),
        ("Navy Pinstripe", "marine"),
        ("Rose Gold", "dore"),
        ("Écru", "ecru_beige"),
        ("dorées", "dore"),
        ("Wren", None),
        ("", None),
        (None, None),
    ],
)
def test_resolve_family(vocab, color, family):
    assert vocab.resolve_family(color) == family


def test_families_are_exactly_the_spec_list():
    data = json.loads((ROOT / "taxonomy" / "color_families.json").read_text(encoding="utf-8"))
    assert set(data["families"]) == {
        "noir", "blanc", "ecru_beige", "gris", "bleu", "marine", "vert", "rouge", "rose",
        "jaune", "orange", "marron", "violet", "dore", "argente", "multicolore",
    }
    assert all(re.fullmatch(r"[a-z_]+", code) for code in data["families"])
    assert set(data["phrases"].values()) <= set(data["families"])
    assert set(data["labels"]) == set(data["families"])
    assert colors.family_label("ecru_beige") == "Écru / beige"
    assert colors.family_label(None) is None


def test_color_slug():
    assert colors.color_slug("Écru Crème") == "ecru-creme"
    assert colors.color_slug(None) == "na"
    assert colors.color_slug("!!") == "na"


# ------------------------------------------------------ taxonomy files


def test_every_brand_rules_file_is_valid_and_matches_a_shop():
    brand_slugs = {slugify(shop["brand"]) for shop in SHOPS}
    families = set(json.loads((ROOT / "taxonomy" / "color_families.json").read_text(encoding="utf-8"))["families"])
    files = sorted((ROOT / "taxonomy" / "colors").glob("*.json"))
    assert files
    for path in files:
        assert path.stem in brand_slugs, f"{path.name} matches no brand in crawler/shops.py"
        data = json.loads(path.read_text(encoding="utf-8"))
        for rule in data.get("rules", []) + data.get("family_rules", []):
            assert rule["type"] in colors.SOURCE_BY_RULE_TYPE, (path.name, rule)
        assert set(data.get("extra_words", {}).values()) <= families, path.name


def test_real_brand_rules_run_on_every_brand():
    # Smoke test with the shipped taxonomy: must never raise, always >= 1 ref.
    for shop in SHOPS:
        assert extract_color_refs(_product(title="Test Noir"), shop["brand"])


# --------------------------------------------------------- report helpers


def test_bronze_to_shopify_skips_secondary_market_orphans():
    assert bronze_to_shopify({"brand": "X", "markets": {}}) is None
    product = bronze_to_shopify({"brand": "X", "title": "T", "handle": "t", "variants": [], "images": ["a.jpg"], "shopify_id": 1})
    assert product["title"] == "T" and product["images"] == ["a.jpg"]


def test_color_left_in_name():
    assert color_left_in_name("Val Top in Black Cotton", "BLACK")
    assert not color_left_in_name("Val Top", "BLACK")
    assert not color_left_in_name("Blackwell Coat", "Black")
    assert not color_left_in_name("Anything", None)


def test_ambiguous_base_hue_is_not_trimmed_from_a_run():
    rules = {"rules": [{"type": "title_words", "position": "any"}]}
    ref = _one(_product(title="T-shirt rose framboise à logo"), rules)
    assert (ref["color"], ref["color_family"], ref["name"]) == ("rose framboise", "rose", "T-shirt à logo")


def test_dangling_french_preposition_is_removed_from_name():
    rules = {"rules": [{"type": "title_words", "position": "suffix"}]}
    ref = _one(_product(title="Short en laine à carreaux marron"), rules)
    assert (ref["name"], ref["color"], ref["color_family"]) == ("Short en laine", "carreaux marron", "marron")


def test_values_missing_from_option_declaration_are_kept_once():
    product = _product(
        options=[{"name": "Color", "position": 1, "values": ["Black"]}],
        variants=[{"id": 1, "option1": "Black"}, {"id": 2, "option1": "Sand"}, {"id": 3, "option1": "Sand"}],
    )
    refs = extract_color_refs(product, "X", rules=NO_RULES)
    assert [(r["color"], [v["id"] for v in r["variants"]]) for r in refs] == [("Black", [1]), ("Sand", [2, 3])]


def test_apostrophe_words_stay_whole_in_runs_and_names():
    # Regression: "Tiger's" was split, the run ended on "Tiger" (a pattern
    # word) and the name kept a dangling "'s Eye".
    rules = {"rules": [{"type": "title_words", "position": "suffix"}, {"type": "title_words", "position": "any"}]}
    ref = _one(_product(title="Petite Beaded Swirl Necklace Gold Plated with Tiger's Eye"), rules)
    assert (ref["color"], ref["color_family"]) == ("Gold Plated", "dore")
    assert ref["name"] == "Petite Beaded Swirl Necklace with Tiger's Eye"


def test_elided_phrase_still_matches(vocab):
    assert vocab.resolve_family("VERT D'EAU") == "vert"
