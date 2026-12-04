# Spec — `products_v2` : référence colorée + historique de prix par devise

## Contexte produit

SaaS de comparaison de produits mode **par marque et par catégorie**, avec pour
chaque produit un **historique de prix** mis à jour automatiquement à chaque
crawl.

KPIs cibles (≈ 20 utilisateurs) : **assortiment par catégorie** et
**quartiles de prix par catégorie**, par marque et tous marchés confondus
(voir T6).

**Définition métier : un produit = une référence colorée.** Un modèle
disponible en 2 couleurs = 2 produits distincts.

## État actuel (audit du 2026-09-28)

- `products` (bronze, 16 888 docs) : 1 doc par produit Shopify, map `markets`
  par marché, sous-collection `snapshots/{date}` écrite chaque jour pour chaque
  produit (depuis le 2026-09-15).
- `products_normalized` (silver, 11 298 docs) : copie de `products` + catégorie
  FN4/FN5. Figée à la première insertion (job quotidien en `new_only`).
- **Bug** : `_market_key()` ignore la query string → les marchés `?country=GB`
  / `?country=CH` écrasent le marché principal. 8 marques touchées (Frankie
  Shop, Staud, Cult Gaia, Nanushka, Officine Générale, Khaite, Musier, By Far).
- Couleur jamais extraite. Trois cas observés :
  - option Couleur/Color, 1 couleur par produit Shopify : Rouje, Isabel Marant,
    Roseanna, Staud, Cult Gaia, Khaite, Musier ;
  - option Couleur/Color, **N couleurs** par produit Shopify : Rains, Dries Van
    Noten ;
  - pas d'option couleur, produit Shopify déjà mono-couleur, couleur dans les
    tags / le titre / le handle : Soeur, A.P.C., Totême, Polène, Frankie Shop,
    Rejina Pyo, Nanushka, Officine Générale, Ami Paris, By Far.

Décisions prises :
- l'historique existant (snapshots, 2 semaines, partiellement faux) **n'est pas
  migré** : `products_v2` démarre à vide ;
- l'historique est trié **par date** (courbe d'évolution), avec `min_price` /
  `max_price` par devise pour le « plus bas / plus haut » ;
- `products` (bronze) reste la couche brute, inchangée hors T1.

## Modèle cible

```
products_v2/{brand-slug}_{home_shopify_id}_{color-slug}
  # orphelin de marché secondaire inclus (shops.py `secondary_orphans: "include"`) :
  # products_v2/{brand-slug}_{préfixe-instance}-{shopify_id}_{color-slug}, ex. the-frankie-shop_eu-148…_black
  brand:          "Rains"
  brand_slug:     "rains"
  name:           "Rolltop Rucksack"          # titre sans la couleur
  title:          "Rolltop Rucksack"          # titre Shopify brut (ajout T4)
  color:          "Black" | null              # libellé couleur tel qu'extrait (option, tags, titre ou handle)
  color_slug:     "black" | "na"
  color_family:   "noir" | null               # code ASCII stable, libellé dans taxonomy/color_families.json
  color_source:   "option" | "tags" | "title" | "handle" | null
  style_id:       "rains_1234567890"          # {brand-slug}_{home_shopify_id}, relie les couleurs d'un modèle
                                              # (orphelin : {brand-slug}_{préfixe-instance}-{shopify_id})
  home_market:    "rains-com"                 # clé du marché source : principal, ou marché d'origine d'un orphelin (ajout T4)
  secondary_orphan: false                     # true = produit présent seulement sur un marché secondaire (ajout T4)
  shopify_id, handle, product_type, source_url
  images:         [...]                       # images de la couleur si identifiables, sinon toutes
  category:       {fn4_code, fn4_label, fn5_code, fn5_label[, confidence]} | null
  category_mapping_status: mapped | mapped_from_name | low_confidence | unmapped | out_of_scope
  available:      bool                        # au moins une taille dispo (marché principal)
  sizes_available: [...]
  prices: {
    "EUR": [ {amount: 95.0, compare_at: 120.0 | null, date: "2026-09-28"}, ... ],   # trié par date croissante
    "GBP": [ ... ]
  }
  current_prices: { "EUR": {amount, compare_at, on_sale: bool,
                            last_seen: "2026-09-28",     # dernier run où la devise a été vue (ajout T4)
                            market: "rains-com"}, ... }  # marché qui fournit la devise (ajout T4)
                  # seulement les devises vues à ce run ; une devise dont le marché a échoué garde son état précédent
  price_stats:    { "EUR": {min_price, max_price}, ... }
  reference_price: {                          # prix comparable entre marques (T4), base des KPIs (T6)
    amount_eur:      95.0,                    # prix courant converti en EUR
    full_price_eur:  120.0,                   # prix plein converti : compare_at si promo, sinon amount
    source_currency: "SEK",                   # EUR si dispo nativement, sinon devise du marché principal
    fx_rate:         0.0871,                  # taux BCE utilisé (1 si EUR natif)
    fx_date:         "2026-09-28"
  } | null
  status:         "active" | "discontinued"
  first_seen_at, last_seen_at, last_crawl_date, discontinued_at?
```

---

## T1 — Clé de marché : prendre en compte la query string

**Action** : `_market_key()` (crawler/firestore_store.py) doit produire une clé
distincte pour `https://x.com`, `https://x.com/?country=GB`,
`https://x.com/?country=CH`.

**Critères d'acceptation**
- [ ] Les 3 URLs ci-dessus donnent 3 clés différentes et stables.
- [ ] Les clés des URLs **sans** query string sont **inchangées** par rapport à
      aujourd'hui (pas de rupture pour les 11 marques non concernées).
- [ ] L'ordre des paramètres n'influe pas sur la clé (`?country=GB&region=GB`
      == `?region=GB&country=GB`).
- [ ] Tests unitaires couvrant ces cas.

## T2 — Extraction de la couleur

**Action** : nouveau module `crawler/colors.py` qui, pour un produit Shopify
brut + sa marque, renvoie la liste des références colorées :
`[{color, color_slug, color_family, color_source, variants, images, name}]`.

Ordre de résolution :
1. option dont le nom matche couleur/color/colour (insensible à la casse) →
   1 référence par valeur distincte, variants filtrés par valeur ;
2. sinon règles par marque dans `taxonomy/colors/<brand-slug>.json`
   (préfixe de tag, séparateur de titre, suffixe de handle…) — data-driven,
   aucun code spécifique à une marque dans le module ;
3. sinon `color: null`, `color_slug: "na"`, 1 seule référence.

`name` = titre sans la couleur (ex. `"GUS RELAXED JEAN | AMETHYST"` →
`"GUS RELAXED JEAN"`, `"Numéro Dix - Camel Lisse"` → `"Numéro Dix"`). Casse
d'origine conservée.

`color_family` : via `taxonomy/color_families.json` (mots FR/EN → famille :
noir, blanc, ecru_beige, gris, bleu, marine, vert, rouge, rose, jaune,
orange, marron, violet, dore, argente, multicolore — codes ASCII, libellés
affichés dans le JSON). Inconnu → `null`.

Images : si l'API expose le lien variant → image (`variant_ids` des images /
`featured_image`), ne garder que les images de la couleur ; sinon toutes.

**Critères d'acceptation**
- [ ] Fonction pure, sans réseau ni Firestore, testée unitairement.
- [ ] Rains et Dries Van Noten : un produit Shopify à N couleurs donne N
      références, chacune avec seulement ses variants.
- [ ] Rapport de couverture (script `python -m crawler.colors_report`, lecture
      seule de `products`) : % de références avec `color` non null et % avec
      `color_family` non null, **par marque**.
- [ ] Couverture `color` ≥ 95 % pour chaque marque, **ou** justification
      écrite par marque dans le rapport (ex. cartes cadeaux, cosmétiques).
- [ ] Couverture `color_family` ≥ 85 % sur l'ensemble.
- [ ] `name` ne contient plus la couleur sur un échantillon de 20 produits par
      marque (vérif manuelle dans le rapport).

## T3 — Logique d'historique de prix

**Action** : module `crawler/price_history.py`, fonctions pures :
- `apply_price(doc_prices, currency, amount, compare_at, date) -> (prices, changed)`
- `compute_current_and_stats(prices) -> (current_prices, price_stats)`

Règles :
- devise absente → création du tableau avec ce prix ;
- dernier prix (par date) identique (`amount` **et** `compare_at`) → rien
  n'est ajouté, `changed=False` ;
- sinon ajout d'une entrée `{amount, compare_at, date}` ;
- même date déjà présente avec un prix différent (re-run le même jour) → on
  **remplace** l'entrée du jour, pas de doublon ;
- tableau toujours trié par date croissante ;
- `compare_at` normalisé à `null` s'il est absent, vide, ou ≤ `amount` ;
- montants en `float`, arrondis à 2 décimales ;
- `on_sale = compare_at is not None`.

**Critères d'acceptation**
- [ ] Tests unitaires : création, prix identique, hausse, baisse, retour à un
      ancien prix (120 → 90 → 120 = 3 entrées), re-run même jour, compare_at
      incohérent, plusieurs devises indépendantes.

## T4 — Écriture de `products_v2`

**Action** : module `crawler/products_v2.py`.

- Le crawl d'une marque **accumule tous ses marchés en mémoire**, puis
  construit les références colorées et écrit une fois par référence (plus de
  read-modify-write par marché).
- Rapprochement entre marchés : par `shopify_id` puis par `handle` (même
  logique que `handle_to_home_id` dans main.py) ; côté variants, rapprochement
  par valeur de couleur. Un produit d'un marché secondaire sans correspondance
  dans le marché principal est **ignoré** (compté et loggé).
- Prix d'une référence dans une devise = **min** des `price` de ses variants
  sur ce marché ; `compare_at` = celui du variant retenu.
- Deux marchés avec la même devise : le premier dans l'ordre de `shops.py`
  gagne, warning loggé.
- Lecture des docs existants par lots (`get_all`, ≤ 300 refs), écriture en
  `batch` (≤ 500 ops). Pas de `get()` unitaire par produit.
- Catégorie : réutiliser `normalize_categories.resolve()` (pas de copie de la
  logique), recalculée à chaque crawl.
- **Prix de référence EUR** (`reference_price`) :
  - taux de change BCE du jour (flux public
    `https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml`, couvre
    GBP/CHF/USD/SEK), récupéré **une fois par run** et stocké dans
    `fx_rates/{date}` ;
  - devise source = EUR si la référence a un prix EUR natif, sinon la devise
    du marché principal (stable d'un jour à l'autre, pas de saut de devise) ;
  - `full_price_eur` = `compare_at` converti si promo, sinon `amount` converti ;
  - BCE indisponible → réutiliser le dernier `fx_rates` connu (≤ 7 jours,
    warning) ; au-delà → `reference_price: null` plutôt qu'un taux faux.
- **Discontinued** : après un crawl de marque dont le marché principal a
  **réussi**, toute référence `active` de cette marque non vue dans ce run
  passe `status: discontinued` + `discontinued_at`. Si le marché principal a
  échoué : aucun passage en discontinued. Une référence revue repasse
  `active`.
- Mode `--dry-run` : `python -m crawler.products_v2 --dry-run [--brand X]`
  crawle en live, n'écrit **rien**, affiche par marque : nb produits Shopify,
  nb références colorées, nb ignorés, couverture couleur, devises trouvées,
  et 3 docs d'exemple en JSON.

**Critères d'acceptation**
- [ ] Tests unitaires de la construction des docs à partir de fixtures JSON
      Shopify (sans Firestore) : multi-couleur, multi-marché, marché
      secondaire orphelin, devise dupliquée.
- [ ] Dry-run sur Rains, Staud, Isabel Marant et Soeur : docs cohérents,
      toutes les devises attendues présentes (EUR/GBP/CHF selon shops.py).
- [ ] Un second run sans changement de prix ne modifie pas `prices`.
- [ ] `reference_price` : tests unitaires EUR natif, conversion SEK/USD/GBP,
      promo (full_price = compare_at), taux manquant → `null` ; dry-run
      Totême et Frankie Shop avec montants EUR plausibles.
- [ ] Aucune écriture Firestore pendant le développement (dry-run / tests
      uniquement) — la première écriture réelle est lancée par un humain.

## T5 — Intégration au job quotidien

**Action** : `crawler/main.py` appelle l'écriture `products_v2` pour chaque
marque, en plus de l'upsert bronze existant.

**Critères d'acceptation**
- [ ] Un échec sur une marque n'interrompt pas les autres (comme aujourd'hui).
- [ ] Résumé de fin de run : par marque, références créées / prix modifiés /
      passées discontinued.
- [ ] README mis à jour (modèle de données + commandes).
- [ ] Temps total du job compatible avec `--task-timeout=3600`.

## T6 — KPIs précalculés (assortiment + quartiles)

**Pourquoi** : Firestore n'a ni group-by ni percentiles. Les données ne
changent qu'une fois par jour, donc on calcule les KPIs à la fin du job et le
dashboard lit un seul document, au lieu de charger des milliers de produits.

**Action** : module `crawler/kpis.py`, appelé en fin de `main.py` après
l'écriture de `products_v2`, et lançable seul
(`python -m crawler.kpis [--dry-run] [--date YYYY-MM-DD]`).

```
kpis/{YYYY-MM-DD}
  computed_at, fx_date
  scope: { active_references, excluded_no_category, excluded_no_price }
  assortment: {
    by_fn4:       { <fn4>: {styles, references, brands} }
    by_brand_fn4: { <brand-slug>: { <fn4>: {styles, references} } }
    by_brand_fn5: { <brand-slug>: { <fn5>: {styles, references} } }
  }
  quartiles: {                                  # sur reference_price.full_price_eur
    by_fn4:       { <fn4>: {n, min, q1, median, q3, max, promo_share} }
    by_fn5:       { <fn5>: {...} }
    by_brand_fn4: { <brand-slug>: { <fn4>: {...} } }
  }
kpis/latest  → copie du dernier kpis/{date} (lecture directe par le dashboard)
```

Règles :
- périmètre : références `status == active`, avec catégorie **et**
  `reference_price` non null ; les exclus sont comptés dans `scope`, jamais
  ignorés silencieusement ;
- assortiment compté en **modèles** (`style_id` distincts) **et** en
  **références colorées** ;
- quartiles sur le **prix plein EUR** ; méthode d'interpolation linéaire
  (équivalent `numpy.percentile` par défaut / `PERCENTILE_CONT`), documentée ;
- `n < 4` → `q1/median/q3: null` (seuls `n`, `min`, `max` renseignés) ;
- `promo_share` = part des références en promo dans le groupe ;
- calcul par une lecture paginée unique de `products_v2` (projection
  `select()` sur les seuls champs utiles), agrégation en mémoire ;
- idempotent : relancer le même jour écrase `kpis/{date}` ;
- garde-fou taille : si le doc dépasse 900 Ko, découper `by_brand_*` en
  sous-documents `kpis/{date}/brands/{brand-slug}`.

**Critères d'acceptation**
- [ ] Fonctions d'agrégation pures, testées unitairement : quartiles sur un jeu
      connu (comparés à `numpy.percentile`), `n < 4`, exclusions comptées,
      styles vs références (1 modèle en 3 couleurs = 1 style / 3 références),
      références discontinued exclues.
- [ ] Dry-run sur les données réelles : affiche le tableau assortiment
      marque × FN4 et les quartiles FN4, taille du document, durée.
- [ ] Contrôle de cohérence : somme des `references` de `by_brand_fn4` ==
      `scope.active_references - exclusions`.
- [ ] Calcul complet < 5 min sur la volumétrie actuelle.
- [ ] Aucune écriture Firestore pendant le développement (dry-run / tests).

## T7 — Dictionnaires de catégories pour toutes les marques

**Pourquoi** : les KPIs par catégorie ne valent que ce que vaut la
catégorisation. Aujourd'hui seule Rouje a un dictionnaire ; ~1/3 des produits
bruts ne sont pas catégorisés (11 298 / 16 888) et les autres reposent en
partie sur le fallback flou sur le titre.

**Action** : un fichier `taxonomy/mappings/<brand-slug>.json` par marque
(format existant, aucun changement de code attendu), construit à partir des
`product_type` distincts de chaque marque. Là où `product_type` est vide ou
trop générique, étendre les règles existantes de `crawler/category_matching.py`
plutôt que de forcer un mapping.

Livraison en deux temps :
1. l'agent **propose** les dictionnaires + un rapport par marque
   (`product_type` → FN4/FN5 proposé, nb produits, exemples de titres) ;
2. **validation métier par un humain** avant merge — un mauvais mapping
   fausse silencieusement les KPIs.

**Critères d'acceptation**
- [ ] Un dictionnaire par marque de `shops.py`.
- [ ] Rapport `python3 normalize_categories.py --dry-run` avant/après, par
      marque.
- [ ] Par marque : ≥ 90 % des produits dans le périmètre (hors
      `out_of_scope`) en `mapped` ou `mapped_from_name` ; `low_confidence`
      ≤ 5 % ; toute marque sous ces seuils est justifiée par écrit.
- [ ] Le hors-périmètre (cosmétique, cartes cadeaux, déco…) est explicite
      (`out_of_scope: true`), jamais laissé en `unmapped`.
- [ ] Échantillon de contrôle : 20 produits tirés au hasard par marque, avec
      catégorie attribuée, joints au rapport pour la validation métier.

## Hors périmètre (tickets suivants)

- Suppression des `snapshots` quotidiens (une fois `products_v2` validé).
- A.P.C. : ~98 produits mode sans couleur exploitable (codes handle inconnus
  `tiq`, `gae`, `saa`, `gau`…) — référentiel de codes couleur A.P.C. à obtenir.
- Bascule du dashboard sur `products_v2` + `kpis/latest`, abandon de
  `products_normalized`.
- Filtres libres côté dashboard (sélection de marques arbitraire, période) :
  si besoin, export vers BigQuery plutôt que de multiplier les KPIs
  précalculés.
