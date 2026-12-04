# Spec — Historique catalogue, marché normalisé, KPIs catégorie enrichis

Suite de `docs/specs/products_v2.md` (T1-T7). Prépare le positionnement
produit façon LuxuryInsight (comparaison d'assortiment et de prix par
marque/catégorie/marché) avant d'écrire les tickets T8+. Ce document ne
contient volontairement **pas** de tickets complets avec critères
d'acceptation — seulement les décisions prises, l'état réel de la donnée, et
le delta de schéma à spécifier ensuite.

## 1. Besoins fonctionnels formalisés

### Granularité produit (référence colorée, `products_v2`)

| Besoin | État |
|---|---|
| Date de première publication | **Existe** : `first_seen_at`. |
| Historique des changements de prix, par devise | **Existe** : `prices.{devise}` (liste de changements, voir `crawler/price_history.py`). |
| Jours où le produit a été retiré du site | **N'existe pas** sous forme d'historique — voir §3.1. |

Décision prise : "retiré du site" = **disparition du catalogue**
(`status: discontinued`), pas la rupture de stock (`available: false`). Ce
sont deux signaux distincts pour du competitive intelligence (un best-seller
en rupture n'est pas un style arrêté) ; seul le premier est dans le
périmètre de cette spec. La rupture de stock reste un booléen non historisé
(`available`), hors périmètre pour l'instant — à reprendre séparément si
besoin.

### Granularité catégorie (FN4/FN5)

| Besoin | État |
|---|---|
| Assortiment par marché | **N'existe pas** comme dimension agrégée — voir §3.2. |
| Prix moyen affiché sur la période en cours | **N'existe pas** tel quel, mais le substrat existe (`kpis/{date}` conservé chaque jour) — voir §3.3. |
| Pyramide de prix (quartiles + nb de produits par quartile) | **Partiel** : les bornes de quartiles existent (`kpis.quartiles`), pas le comptage par tranche — voir §3.4. |

Décisions prises :
- Fenêtre de la "période en cours" : **glissante sur N jours** (30 par
  défaut, paramétrable), calculée en moyennant les `kpis/{date}` déjà
  conservés — pas de recalcul depuis l'historique brut de prix.
- Granularité de marché pour comparer les marques : **pays/devise
  normalisé** (FR, GB, CH…), pas la clé technique de marché actuelle
  (`home_market`, idiosyncratique par marque — voir §3.2).
- Pyramide de prix : **quartiles classiques** (4 tranches), pas de déciles —
  cohérent avec les quartiles déjà calculés aujourd'hui.

## 2. État des lieux — qualité de la donnée déjà scrappée

**Important : je n'ai pas pu interroger Firestore en direct pour ce
document** (l'action gcloud nécessaire pour matérialiser des credentials a
été bloquée par le sandbox). Tout ce qui suit s'appuie sur le code, les
specs et tests du repo, et le dernier audit écrit (`products_v2.md`,
**daté du 2026-09-28** — donc vieux de ~2,5 mois à la date de ce document,
2026-12-04). Il faut le rafraîchir avant de trancher quoi que ce soit (§4,
Phase 0).

**Chiffres du dernier audit écrit (à considérer comme périmés)** :
- `products` (bronze) : 16 888 docs.
- `products_normalized` (silver) : 11 298 docs (≈ 67 % du bronze catégorisé).
- Cibles de couverture définies mais pas re-mesurées depuis : couleur ≥ 95 %
  par marque, `color_family` ≥ 85 % global (`crawler/colors_report.py`,
  `COLOR_TARGET`/`FAMILY_TARGET`), catégorisation ≥ 90 %
  mapped/mapped_from_name par marque, low_confidence ≤ 5 %
  (`normalize_categories.py` / spec T7).

**Trois trouvailles concrètes en creusant le repo, qui n'étaient pas
documentées :**

1. **Le README est en retard sur le code.** `README.md` (dernier commit :
   2026-09-18) liste 6 marques suivies et affirme *"Aujourd'hui seul
   `rouje.json` existe"* pour les dictionnaires de catégorie. En réalité
   `crawler/shops.py` suit **19 marques**, et `taxonomy/mappings/` contient
   **18 fichiers** (un par marque sauf aucune manquante visible). Le T7
   (dictionnaires de catégorie par marque) semble donc déjà largement fait
   — mais ça ne peut être confirmé qu'en relançant
   `normalize_categories.py --dry-run` (voir Phase 0), pas en se fiant au
   README.
2. **Un dictionnaire de marque peut être vide par construction, pas par
   oubli.** `taxonomy/mappings/ami-paris.json` ne contient qu'un champ
   `_doc` explicatif ("Ami Paris publie 0 `product_type` sur 682 produits") —
   zéro règle réelle. Cette marque dépend à 100 % du fallback mots-clés sur
   le titre (`category_keywords.json`), donc d'une confiance structurellement
   plus basse que les autres. Pas un bug, mais un point à surveiller
   spécifiquement dans le rapport de couverture.
3. **La notion de "marché" n'existe aujourd'hui qu'en prose, pas en
   donnée.** `crawler/shops.py` documente en commentaire quel marché
   correspond à quel pays/devise (ex. "Rains : GBP via `uk.rains.com`, CHF
   via `/de-ch`"), mais le champ réellement stocké (`home_market`,
   `current_prices.{devise}.market`) est une clé technique dérivée de l'URL
   (`_market_key()`), différente par marque dans sa forme
   (`"rains-com"` vs `"rains-com_de-ch"` vs `"uk-rains-com"`). Impossible de
   comparer l'assortiment UK de Rouje et de Isabel Marant aujourd'hui sans
   relire manuellement les commentaires de `shops.py` pour chaque marque —
   voir §3.2.

## 3. Delta de schéma proposé

### 3.1 Historique de présence au catalogue (nouveau)

Nouvelle sous-collection, même philosophie que `prices` (changement loggé,
pas un pointage quotidien) :

```
products_v2/{doc}/catalog_events/{event_id}
  event: "published" | "removed"
  date: "YYYY-MM-DD"        # run_date du jour où le changement a été détecté
  detected_at: timestamp
```

- `"published"` : écrit au tout premier `first_seen_at`, et à chaque reprise
  après un `"removed"` (le `revived` déjà détecté par `merge_doc` dans
  `crawler/products_v2.py` déclenche cet événement au lieu d'être une info
  perdue).
- `"removed"` : écrit au moment où `process_brand` bascule la référence en
  `discontinued` (déjà calculé, juste pas loggé aujourd'hui).
- "Jours retiré du site" = somme des intervalles entre un `"removed"` et le
  `"published"` suivant (ou jusqu'à aujourd'hui si toujours
  `discontinued`) — calculable en relisant cette sous-collection, sans
  recalcul lourd côté lecture (peu d'événements par référence).
- Les champs actuels (`status`, `discontinued_at`, `first_seen_at`,
  `last_seen_at`) restent le cache "état courant", inchangés — ce log est
  additif.

**Point d'attention sur la roadmap existante** : `products_v2.md` prévoit en
"hors périmètre" la *suppression des `snapshots` quotidiens une fois
`products_v2` validé*. Je recommande de ne pas le faire avant d'avoir ce log
en place : `snapshots` (bronze, depuis le 2026-09-15) est aujourd'hui la
seule trace de ce qui s'est passé avant le lancement de cette fonctionnalité.
En pratique, backfiller depuis `snapshots` pour reconstituer l'historique
pré-lancement est probablement plus coûteux que ça ne vaut (clé par marché
brut, pas par référence colorée, ~2,5 mois seulement) — à trancher, mais par
défaut je partirais sur un log qui démarre "propre" à l'activation de la
fonctionnalité plutôt que sur un backfill.

### 3.2 Marché normalisé (nouveau champ structuré)

`crawler/shops.py` doit passer d'une liste de chaînes à une structure
explicite :

```python
"markets": [
    {"url": "https://rains.com", "country": "DK", "currency": "DKK"},  # exemple
    {"url": "https://uk.rains.com", "country": "GB", "currency": "GBP"},
    {"url": "https://rains.com/de-ch", "country": "CH", "currency": "CHF"},
],
```

C'est le changement le plus transverse de cette spec : tout ce qui lit
aujourd'hui `shop["markets"]` comme `list[str]` (`crawler/products_v2.py`
`crawl_shop`/`build_brand`, `crawler/main.py` `crawl_brand_bronze`) doit
plutôt extraire `url` et transporter `country` jusqu'au doc écrit. Ensuite :
- `products_v2` reference, pour chaque devise déjà présente dans
  `current_prices`, gagne un `country` (dérivé du marché qui l'a fournie,
  déjà trackée via `.market` → juste besoin de la résoudre vers son
  `country` via la config `shops.py`) ;
- `kpis.py` peut agréger par `(country, fn4)` et `(brand, country, fn4)` en
  plus des dimensions actuelles — c'est ce qui permet l'"assortiment par
  marché" et la comparaison de prix cross-marque par pays.

### 3.3 Prix moyen sur la période (catégorie)

Pas de nouveau calcul lourd : `kpis/{date}` existe déjà un doc par jour.
Ajouter :
- un **prix moyen** (pas seulement les quartiles) dans `price_summary()`
  (`crawler/kpis.py`), par `fn4`/`fn5`/`(country, fn4)` ;
- côté lecture (dashboard), une agrégation "moyenne glissante N jours" =
  moyenne des `kpis/{date}.quartiles.*.mean` sur les N derniers docs —
  aucun nouveau job d'écriture, juste une requête sur la collection `kpis`
  existante.

### 3.4 Pyramide de prix — comptage par quartile

Extension pure de `price_summary()` : à partir des bornes déjà calculées
(`q1`, `median`, `q3`), compter `n` dans chaque tranche
(`< q1`, `[q1, median)`, `[median, q3)`, `>= q3`) et les stocker à côté des
bornes — même passage d'agrégation, pas de requête supplémentaire.

### 3.5 Différence de prix par marché, à granularité produit

Pour comparer vraiment le prix d'une même référence entre marchés (pas
juste son `reference_price` unique, qui ne retient qu'une seule devise
source), convertir **chaque** entrée de `current_prices` en EUR (même
mécanique de conversion BCE que `reference_price`, juste appliquée à toutes
les devises vues, pas à une seule) :

```
current_prices_eur: { "FR": {amount_eur, full_price_eur}, "GB": {...}, "CH": {...} }
```

C'est la brique qui permet, à la fois à la granularité produit ("ce
manteau coûte 8% plus cher au UK qu'en FR") et agrégée par catégorie
("l'écart moyen FR/UK sur les robes"), sans dupliquer la logique de
conversion.

## 4. Méthodologie de travail proposée

Le format T1-T7 existant (action, critères d'acceptation testables,
dry-run avant écriture, validation humaine avant merge) a déjà fait ses
preuves sur ce repo — je propose de le garder tel quel pour la suite, avec
une étape 0 ajoutée : ne jamais écrire de ticket de schéma avant d'avoir
des chiffres frais.

**Phase 0 — Rafraîchir l'audit (avant tout le reste)**
Je n'ai pas pu lancer ces commandes (accès Firestore live bloqué dans mon
sandbox) — à toi de les lancer et de me coller la sortie, ou de m'autoriser
l'accès gcloud si tu préfères que je le fasse :
```
python3 normalize_categories.py --dry-run          # couverture catégorie par marque, à jour
python -m crawler.colors_report                     # couverture couleur/color_family par marque
python -m crawler.kpis --dry-run                    # scope actuel (exclusions, low_confidence...)
```
Objectif : remplacer les chiffres du 2026-09-28 par des chiffres d'aujourd'hui,
et vérifier concrètement si T7 est aussi avancé que le laisse penser
`taxonomy/mappings/`.

**Phase 1 — Décisions déjà tranchées dans ce document** (§1) : à ne pas
rouvrir sans raison — elles cadrent tout le reste.

**Phase 2 — Delta de schéma** (§3), un ticket par item, format T1-T7.

**Phase 3 — Bascule dashboard** : le dashboard lit encore
`products_normalized` (ancien modèle), déjà noté "hors périmètre" dans
`products_v2.md`. Ça devient un prérequis explicite ici : aucune des
fonctionnalités de ce document (historique, marché, période) n'est
exploitable tant que le dashboard ne lit pas `products_v2` + `kpis`.

## 5. Roadmap de tickets proposée (titres seulement — pas encore spécifiés)

- **T8** — Rafraîchir l'audit qualité (Phase 0) + corriger la dérive
  README (19 marques, pas 6 ; vérifier l'état réel de T7).
- **T9** — Marché normalisé : `shops.py` structuré `{url, country, currency}`
  + propagation jusqu'à `products_v2`/`kpis` (le plus transverse).
- **T10** — Historique de présence catalogue (`catalog_events`) +
  décision sur le sort des `snapshots` quotidiens.
- **T11** — `kpis.py` : dimension marché, moyenne (pas que quartiles),
  comptage par tranche de quartile.
- **T12** — `current_prices_eur` par devise (écart de prix cross-marché à
  granularité produit et catégorie).
- **T13** — Bascule du dashboard sur `products_v2` + `kpis` (remplace
  `products_normalized`), prérequis à l'exploitation de tout ce qui précède.

Dis-moi si tu veux que je détaille un de ces tickets au format T1-T7
complet (action + critères d'acceptation), ou qu'on attaque d'abord la
Phase 0 avec les chiffres que tu me colles.
