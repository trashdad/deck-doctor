# F1 in production, engine synergy, and SUBS — Design Spec

**Date:** 2026-10-16 · **Status:** draft for owner review (no plan or code until approved)
**Builds on:** the 2026-10-08 synergy scoring study (report: "Deck Doctor synergy scoring: full report";
files: simmander-hub `docs/research/2026-10-08-synergy-scoring-study/`) and the owner's answers to the
synergy design questions (simmander-hub `docs/research/2026-10-05-card-synergy-and-ai-pathways.md` §7).

## 1. What the owner asked for

**Said (2026-10-08 → 2026-10-14):**
- "I like the idea of going with F1." F1 is the study's pair-tuned blend (§3).
- "We should come up with our own proprietary non-combo synergy … for new cards such that it will
  automatically be recognized as a redundancy in other decks. Like a free 'sacrifice a creature' would go
  well with a 'if X happens, make a creature 1/1' and we should have a score for that as well."
- "Listing every substitute/redundancy for that card in that same color, with same cost, and same speed if
  possible. Then you can look at commander color, different mana cost, or slightly different effects."
- "It should be like a right-click menu that pops out 'SUBS' and then it opens a tooltip that stays put and
  gives like the top 10 candidates for a sub or add as additional card. They should have prices under them
  with manapool affiliate links."
- Engine score display: **both** blended into the ranking and shown as a visible reason.
- Engine score approach: **hybrid from the start** (typed role map plus a learned re-ranker in v1).
- SUBS prices: **ManaPool live, Scryfall fallback.** SUBS order: **ladder, best deck fit first.**
- Q2: "pairs well" means complements (outlet + fodder); substitutes are shown separately.
  Q3: staples get their own section. Q4: tutors are their own category.

**Assumed here (owner can override in review):**
- "Same color" means the candidate's color identity equals the target card's color identity.
- "Same speed" means instant-speed versus sorcery-speed use of the card's job (§5.3).
- On phones the card menu already opens on tap (`BoardCard.tsx` handles `onClick` and `onContextMenu`),
  so SUBS needs no long-press gesture; the popover becomes a bottom sheet under 640 px.

**Success, in one line:** better "pairs well" picks (F1 now, engine pairs on top), working on day one for
brand-new cards, plus a one-click way to find and price a replacement for any card in the deck.

## 2. Scope and order

Three sub-projects, built in this order. Each gets its own implementation plan; each ships behind its own
switch and only after its gate (§4.6, §5.9, §6.7) passes.

| # | Sub-project | Depends on | Ships |
|---|---|---|---|
| S0 | **F1 in production** + Staples section + Tutors category | — | new `/deck/recommend` ranking |
| S1 | **Engine synergy**: typed resource/role map, pair features, learned re-ranker, blended into F1 | S0 (blend), study gold labels | engine term + engine reason; better COMBOS & ENGINES |
| S2 | **SUBS**: card-menu item, pinned popover, 5-step ladder, prices + ManaPool links | S1 roles ("same job"), S0 scorer ("deck fit") | `/deck/subs`, `/cards/prices`, `SubsPopover` |

Out of scope: retraining F1's other weights beyond what the gates require; new deck scrapers; the
drop-bot extension; any price history or price alerts; per-user settings for SUBS.

## 3. Shared definitions

- **Corpus decks:** the scraped deck corpus (`decks.sqlite`), filtered as the study does: commander
  resolves, at least 30 cards and 10 nonlands. 83,404 valid decks on 2026-10-16.
- **Gold:** 983 primer decks (Moxfield/Archidekt, primer ≥ 800 chars) with LLM-extracted, validated author
  statements: `pairs_valid.jsonl` (relations combo, engine, outlet_fodder, enabler_payoff, protects,
  tutors_for, substitute, other) and `roles_valid.jsonl` (ramp, card_draw, removal, board_wipe, counterspell,
  tutor, protection, recursion, wincon, combo_piece, synergy_payoff, synergy_enabler, sac_outlet,
  token_maker, stax, land, other). They live with the study data, not in git.
- **Split:** `crc32(gold_id) % 10 < 3` → **PVAL** (tune here), else **PTEST** (gate here, never tuned on).
- **Headline metric:** primer-pair **Hit@25** on the pairs-well list (study §"pairs"): hide one card of an
  author-stated complement pair, rank suggestions for the rest of the deck, hit if it is in the top 25.
- **Engine subset:** PTEST pairs with relation in {engine, outlet_fodder, enabler_payoff} on decks whose
  maximum Jaccard to any corpus deck is < 0.5 — **1,744 tests over 291 decks**. Today: F7 (production) 0.291,
  F1 0.311, F2 0.330. This is the subset the engine score exists to move.
- **Paired bootstrap:** every gate comparison is paired over the same tests, 10,000 resamples, 95% CI.

## 4. S0 — F1 in production

### 4.1 The blend
`F1(c | deck) = 0.479·knn + 0.219·syn + 0.207·combo + 0.085·cooc + 0.010·struct`
(weights from the study's `results/weights_pairs.json`). Term definitions are the study's `ddcore.py`
definitions, ported **verbatim**, including their normalisation:
- `knn` — Σ_k sim_k·[c ∈ deck_k] / Σ_k sim_k over the K = 10 most similar corpus decks; similarity is
  IDF-weighted cosine over binary card sets including the commander (IDF = log((N+1)/(df+1)), rows L2-normed).
- `syn` — EDHREC synergy(commander, c), clamped to [0, 1].
- `combo` — 1.2 if c is the only missing piece of a Commander Spellbook combo, else 1.0 for a mined
  asserted engine, 0.3 for a mined candidate engine, else 0; take the max.
- `cooc` — mean over deck members of `lift_to_norm(lift(c, d))` over each member's top-30 lift neighbours.
- `struct` — fused structural synergy max(ab, ba), averaged over members' top-30.

A **parity test** pins the port: on a fixed sample of 200 VAL decks and the same tables, every per-term value
and the final F1 score from the backend equal `ddcore` within 1e-6.

### 4.2 The kNN index
- Built **nightly on simtrack** by a new step in `deploy/refresh_corpus.sh`, right after `load_corpus`:
  `scoring/build_knn_index.py` writes `data/knn/xw.npz` (float32 CSC, L2-normed IDF-weighted rows),
  `data/knn/xb.npz` (binary), `data/knn/cols.npy` (column → card id) and `data/knn/meta.json`
  (deck count, card count, nnz, `decks.sqlite` mtime, build time).
- Measured 2026-10-16 on the full corpus: 83,404 decks × 31,946 cards, 7.17 M non-zeros; matrix build 0.78 s
  after a 12 s load; peak RSS 1.19 GB during the build (load-dominated); `xw` 57 MB; load 0.02 s;
  query p95 1.05 ms (matvec 0.80 ms + top-10 aggregation 0.29 ms). float32 changes 0 of 1,000 top-10 sets.
- The build runs as its own process; the API only ever loads the finished files. It writes to a temp dir
  and renames into place, so a crash leaves yesterday's index.
- The backend loads the index at startup and on `POST /admin/reload`. Backend gains `numpy` and `scipy`.
- **Self-match guard:** neighbours with similarity ≥ 0.98 are skipped (the user's own deck, scraped into the
  corpus, would otherwise take a slot while contributing only cards already in the deck).

### 4.3 Sections (owner Q2–Q4)
`/deck/recommend` returns three ranked lists instead of one:
1. **Pairs well** — F1 order, excluding staples and tutors. This is the "complements" list.
2. **Staples** — cards that are strong everywhere rather than here: corpus frequency among decks that share
   the commander's color identity ≥ 0.20 **and** lift-to-commander < 1.5. Ordered by that frequency.
3. **Tutors** — cards whose role is `tutor` (MTGish `SearchLibrary`/`SeekACard` effect; S1 roles replace this
   rule when they land). Ordered by F1.

Substitutes are not in this response; they are SUBS (S2). The response keeps `tier` and each suggestion keeps
`{card, score, reasons}`; reasons gain `knn` ("in 7 of 10 decks most like yours") and `combo`.

### 4.4 Switch and rollback
`SUGGEST_MODEL=f1|legacy` (env, default `legacy` until the gate passes). Flipping back is a restart; the
legacy `recommend()` stays untouched until S1 ships.

### 4.5 Failure handling
- Index files missing or unreadable → `knn = 0` for that process, logged once, `/healthz` reports
  `knn_index: missing`; F1 still ranks on the other four terms.
- Commander with no EDHREC rows → `syn = 0` (as the study did); tier stays `cooccurrence`.
- Empty deck (commander only) → kNN still works: decks of the same commander dominate.

### 4.6 S0 gate
1. Parity test passes (§4.1).
2. Re-running the study's PTEST pairs evaluation through the **production code path** reproduces F1's
   headline Hit@25 = 0.598 within ±0.005, and the Staples/Tutors split does not lower the Pairs-well
   Hit@25 (pairs whose hidden card is a staple or tutor are scored against the list it now lands in).
3. `/deck/recommend` p95 at a 100-card deck on simtrack ≤ 150 ms (today's p95 is measured first and recorded).

## 5. S1 — Engine synergy

### 5.1 Idea
Two cards form an engine when one **produces** a resource the other **consumes**, cheaply, at compatible
speed, often enough to matter, ideally in a loop. Everything is read from each card's typed MTGish rules
(the `raw` rule stored in every fingerprint `AbilityRecord`), so a brand-new card gets roles and partners the
moment its MTGish entry exists — no deck data needed. A small learned re-ranker turns those readable
features into one score, trained on what primer authors say actually works.

### 5.2 Resources (replaces `scoring/relationships/resources.py`)
About 30 resources, each produced and/or consumed by typed effects, triggers and costs:

| Group | Resources |
|---|---|
| Bodies | `creature_token`, `artifact_token` (Treasure/Clue/Food/Blood also produce their own resource), `creature_etb` (event), `blink` (exile-and-return) |
| Death | `sac_fodder` (a creature/permanent to sacrifice), `sacrifice_event`, `death_event` (creature dies) |
| Graveyard | `graveyard_fill` (self-mill, discard), `discard_event`, `reanimate`, `cast_from_graveyard` |
| Cards | `card_draw`, `draw_event` (per-draw triggers), `tutor` |
| Mana | `mana`, `treasure`, `untap`, `landfall` (land ETB event), `extra_land_drop` |
| Life | `lifegain_event`, `opponent_life_loss` (drain), `life_payment` |
| Counters | `plus1_counter`, `minus1_counter`, `counter_any`, `proliferate` |
| Spells | `spell_cast` (instant/sorcery), `noncreature_cast`, `spell_copy` |
| Combat | `attack_event`, `combat_damage_player`, `extra_combat` |
| Permanents | `artifact_etb`, `enchantment_etb` |

Every match keeps its **qualifier** where the rules give one (creature type, token type, "nontoken",
"another"), so "sacrifice a Goblin" matches Goblin token makers better than any token maker.

### 5.3 Edge attributes
Each produce/consume edge carries:
- **cost class** — `free` (no mana, no tap; e.g. "Sacrifice a creature:"), `mana` (with its mana value),
  `tap`, `sacrifice`, `life`, `discard`, `exile_from_graveyard`. Read from the activated ability's MTGish cost
  nodes; triggered abilities are `free` unless they say "you may pay".
- **speed** — `instant` (activated without a sorcery restriction, triggered, instants, flash) or `sorcery`.
  The card-level speed used by SUBS is the speed of the card's primary job.
- **rate** — `once` (spell, ETB), `per_turn` (upkeep/end-step, "once each turn", tap abilities) or
  `repeatable` (untapped activations, "whenever" triggers on recurring events).
- **specificity** — IDF of the resource across the card pool (generic `card_draw` is low; `minus1_counter`
  is high), so rare, specific matches outrank generic ones.

`AbilityRecord` gains `cost_mv` and `speed`; `project.py` fills them from the stored MTGish rule. No
oracle-text regex anywhere.

### 5.4 Roles ("jobs")
Roles are named patterns over edges. Engine roles: `free_sac_outlet`, `paid_sac_outlet`,
`repeatable_token_maker`, `token_maker`, `death_payoff`, `etb_payoff`, `blink_enabler`, `self_mill`,
`reanimator`, `graveyard_payoff`, `spellslinger_payoff`, `landfall_payoff`, `extra_land`, `counters_payoff`,
`proliferator`, `lifegain_payoff`, `treasure_maker`, `untapper`, `draw_engine`. Generic jobs, mapped to the
primer role vocabulary: `ramp`, `card_draw`, `removal`, `board_wipe`, `counterspell`, `tutor`, `protection`,
`recursion`, `stax`, `land`. Example: `free_sac_outlet` = consumes `sac_fodder`, cost `free`, speed
`instant`, rate `repeatable`.

A card's **primary job** is its most specific role (highest specificity, ties broken by rate). Roles are
stored per card (`card_roles(card_id, role, primary, edge_ids)`) and power three things: the engine reason
sentence, SUBS "same job", and the "redundancy" the owner asked for — two cards with the same primary job
are interchangeable pieces of the same engine.

### 5.5 Pair features
For candidate pairs (a, b): for each card a and each resource it produces or consumes, take partners by a
prior (specificity × rate × cost), keeping the top 60 per card (about 1.8 M pairs). Features per pair:
- matched edges a→b and b→a (count, best resource group, qualifier match exact/partial/none);
- producer and consumer rate, cost class of both sides, speed compatibility (both instant);
- **loop**: a→b and b→a both hold (2-card loop), or the pair sits in a mined 3-card cycle;
- specificity of the best match; the existing structural `synergy_ab/ba`;
- whether either card is a land, and the pair's combined mana value.

### 5.6 Re-ranker
- **Labels:** positives = PVAL primer pairs with relation in {engine, outlet_fodder, enabler_payoff, combo};
  hard negatives = other candidate pairs inside the same primer decks that the author did not connect;
  weak positives = pairs with corpus lift ≥ 3 and support ≥ 50, at sample weight 0.2.
- **Model:** L2 logistic regression by default. A gradient-boosted tree model is tried too and adopted only if
  it improves PVAL engine-subset Hit@25 by ≥ 0.01; either way the model is serialised to JSON
  (coefficients, or tree arrays with a ~40-line pure-Python evaluator), so applying it needs no ML library.
- **Training** runs offline where the gold lives (the study data host), on demand when the gold changes.
  The JSON model is committed (`scoring/engine/model.json`; it holds numbers only, no primer text).
- **Output:** `engine_pairs(a, b, score, edge)` — score in [0, 1], keeping the top 30 partners per card
  (about 0.9 M rows), plus `edge`: the best matched edge as data
  (`{resource, a_role, b_role, rate, cost, loop}`), from which the UI renders the sentence, e.g.
  "Viscera Seer (free sac outlet) feeds on Bitterblossom (1/1 every turn)".
- Built with the card data (fingerprints → roles → pairs), i.e. whenever MTGish or cards change, and shipped
  in `scores.sqlite` → Postgres like `card_relationships` today. No nightly cost.

### 5.7 Into the suggestions
`engine(c | deck) = 1 − Π (1 − s(c, d))` over the 3 best partners d already in the deck (noisy-OR: one
strong partner counts, several add up, never above 1). F1 gains a sixth term, `w_e·engine`; `w_e` is fitted
on PVAL by the study's coordinate ascent with the other five weights held fixed, then all six are re-fitted
once together and the better of the two fits on PVAL is kept. The suggestion's reasons gain
`{signal: "engine", value, detail: <sentence>}`.

### 5.8 COMBOS & ENGINES
`relationships/engines.py` switches to the new resources and edges, so mined engines carry real
`resources` (today the column is always `[]`) and the existing COMBOS & ENGINES explorer shows the edge
sentence. `card_relationships.synergy_*` keeps its definition (it is F1's `struct` term).

### 5.9 S1 gate
1. **Engine subset (PTEST, 1,744 tests):** F1+engine beats F1 (0.311) with the paired-bootstrap CI's lower
   bound > 0, and reaches at least F2's 0.330.
2. **Headline (PTEST):** F1+engine Hit@25 ≥ F1's 0.598 − 0.005.
3. **Roles:** recall ≥ 0.80 against primer roles `sac_outlet`, `token_maker`, `ramp`, `card_draw`,
   `removal`, `board_wipe`, `counterspell`, `tutor` (cards the authors labelled); and a precision audit of
   200 random role assignments ≥ 0.90, judged by two model families (Opus + Grok) with the owner
   spot-checking 20.
4. **Day one:** for the newest set's cards that appear in no corpus deck, ≥ 90% of cards with non-empty
   MTGish rules get at least one role, and the 20 highest-scoring new pairs are spot-checked in the report.

## 6. S2 — SUBS

### 6.1 What the user sees
Right-click a card (tap on phones) → the existing card menu gains **SUBS** next to SIMILAR CARDS and UPGRADE.
SUBS opens a popover anchored at the click point (clamped to the viewport) that **stays put** until the user
closes it (× or Esc); it does not close on mouse-out, and opening another card's SUBS replaces it. Under
640 px it is a bottom sheet.

Header: the target card and its job ("Viscera Seer — free sac outlet"). Up to 10 rows, each:
- art thumbnail, name, mana cost; a tier chip (e.g. "Same job · same cost · same speed");
- one or two reason chips (engine sentence, "in 6 of 10 decks like yours");
- **price under the name** — "$0.25 · ManaPool" linking to the card on ManaPool with our affiliate ref
  (`manapoolCardUrl`), or "$0.31 · Scryfall price" when ManaPool has none, or "—";
- **Swap** (replace the target, `useDeck().swap`) and **Add** (as an additional card).
An "↑ upgrade" mark appears when the candidate is a real upgrade by the existing IER rule (`is_real_upgrade`).

### 6.2 Ladder
Given target t with primary job J, color identity C, mana value m and speed s, candidates are cards that are
legal under the commander's color identity (the existing `_suggestable` gate), not already in the deck and not
t. Tiers, filled top-down until 10:
1. same job, color identity = C, mana value = m, speed = s;
2. same job, any colors in the commander's identity, mana value = m, speed = s;
3. same job, mana value m ± 1, speed = s;
4. same job, slower speed or mana value differing by 2 or more;
5. near job: shares any role with t, or functional similarity ≥ 0.35 by the existing Upgrade Finder measure.

Inside a tier, order by **deck fit** = the S0/S1 scorer's value for this deck (F1 + engine). A target with no
roles (no MTGish rules) skips to tier 5, labelled "similar cards".

### 6.3 API
- `POST /deck/subs?target_id=<id>&limit=10` (limit ≤ 20), body `DeckRequest` →
  `SubsResponse{target: Card, job: {role, label} | null, options: [SubOption{card, tier, tier_label, score,
  reasons, upgrade}]}`. Built on `upgrade.py`'s candidate and gate code, not a parallel system.
- `POST /cards/prices`, body `{ids: [card_id, …]}` (≤ 40) → `{prices: {id: {usd, source: "manapool" |
  "scryfall", url, as_of} | null}}`. The popover renders the list first and fills prices when this returns,
  so a slow price source never delays the list.

### 6.4 Prices
- **ManaPool live first:** the card-browse API the tracker already uses (`manapool_cards.py`), batched by
  name (one request per popover), cheapest `from_price` across printings. Its key is read from backend env
  `MANAPOOL_ANON_KEY`, never committed (this repo is public); unset → straight to the fallback.
- **Scryfall fallback:** `/cards/collection` (≤ 75 ids per request) `prices.usd`, labelled "Scryfall price".
- **Cache:** Postgres `card_prices(card_id, source, usd_cents, url, fetched_at)`; ManaPool rows live 6 h,
  Scryfall rows 24 h. A request waits at most 2.5 s for sources; whatever is missing returns `null` and is
  fetched in the background for next time. Outbound calls are rate-limited to 2/s per source.

### 6.5 Frontend
`CardMenu.tsx` gains the SUBS item; a new `useSubsStore` (zustand, like `useUpgradeStore`) holds
`{isOpen, target, anchor}`; a new `SubsPopover.tsx` fetches with react-query (key
`["subs", target.id, commanderId, deckHash]`) and then `["prices", ids]`. It reuses `ReasonChips` and the
upgrade panel's swap action.

### 6.6 Failure handling
- `/deck/subs` with an unknown or illegal target → 404 / 400 with a message; the popover shows it.
- No candidates → "No substitutes in your colors"; fewer than 10 → show what there is.
- Price sources down → rows show "—"; a small "prices unavailable" note; the list still works.
- `SUBS_ENABLED=0` hides the menu item and returns 404 from the endpoint.

### 6.7 S2 gate
1. **Primer substitutes (PTEST):** for author-stated `substitute` pairs (a, b) where b is legal for that
   deck, b appears in SUBS(a)'s top 10 at least 5 points more often than in the existing Card Upgrade
   Finder's top 10 (baseline measured first, paired bootstrap CI lower bound > 0).
2. `/deck/subs` p95 ≤ 300 ms; `/cards/prices` p95 ≤ 1.5 s cold and ≤ 50 ms warm, on simtrack.
3. Playwright on the live site: right-click → SUBS → 10 rows with prices and working ManaPool links carrying
   the ref; Swap replaces the card; Add adds it; the popover stays open until closed; phone-width bottom sheet.

## 7. Testing

- **Real data only:** unit tests use real MTGish records of named cards (Viscera Seer, Ashnod's Altar,
  Bitterblossom, Blood Artist, Skullclamp, Phyrexian Altar, Pitiless Plunderer, Ephemerate …) loaded from
  `data/mtgish.merged.json`, never hand-written card stubs.
- `scoring/tests/test_engine_*.py`: resource and edge extraction per named card (cost class, speed, rate,
  qualifier); role rules; pair features; the JSON model evaluator equals sklearn's predictions on a fixture.
- `scoring/tests/test_knn_index.py`: build on a small real corpus slice; atomic replace; meta file.
- `backend/tests/test_f1_parity.py` (the §4.1 parity test), `test_sections.py`, `test_subs.py` (ladder
  order, legality gate, not-in-deck, limit, no-roles fallback), `test_prices.py` (cache TTLs, fallback,
  2.5 s budget, null on failure; HTTP mocked at the transport, payloads captured from the real APIs once).
- Evaluation scripts for every gate live in `scoring/eval/` and print the numbers the gates name, with CIs.
- All backend tests keep the existing `*_test` database guard.

## 8. Rollout

Each sub-project: build and test on legion → gate numbers in a short report → owner go-ahead → deploy with
`deploy/deploy.sh` (switch off) → flip the switch → watch `/healthz`, latency and errors for a day.
S0 adds the nightly index step; S1 ships new tables in `scores.sqlite`; S2 adds the `card_prices` table and
the `MANAPOOL_ANON_KEY` env var on simtrack.

## 9. Decisions recorded here (owner can override)

1. F1's term definitions are ported verbatim from the study rather than re-derived from today's backend.
2. Staples = color-identity frequency ≥ 0.20 and lift-to-commander < 1.5; tutors = `tutor` role.
3. The engine score is precomputed per pair offline; the backend only reads it.
4. Logistic regression first; trees only if they earn ≥ 0.01 on PVAL.
5. The SUBS ladder uses the card's own color identity for "same color".
6. Prices are fetched separately from the SUBS list, and never block it.
7. The ManaPool key lives in server env only; the public repo never contains it.
