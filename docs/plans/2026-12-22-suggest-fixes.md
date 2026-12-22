# Suggestion-engine fixes, December 2026

Branch `suggest-fixes-2026-12`. Source: the engine review of 2026-12-22 and an independent
cross-check of it by a second model family. This plan says what gets fixed, in what order,
how each fix is measured, and what "done" means. No push, no deploy, no production access.

## 1. Rules for every fix

1. **One fix, one commit.** Tests first (TDD): write the failing test, then the change.
2. **Measure it.** Run the offline eval before and after (section 2) and put the table rows
   that moved in the commit message. A fix that is not about ranking still reports the
   line "eval unchanged" with the engine row.
3. **All suites green before the commit:**
   `cd backend && DATABASE_URL=postgresql://deckdoctor@127.0.0.1:55433/deckdoctor_fixes_test ../.venv/bin/python -m pytest -q`,
   `cd scoring && ../.venv/bin/python -m pytest -q`,
   `.venv/bin/python -m pytest tools/eval -q`; for front-end changes also
   `cd frontend && npx tsc --noEmit && npm run build`.
   Only a database whose name ends in `_test`. The password comes from `~/.pgpass`; never
   print it or any env, config or unit file.
4. **Stage named paths only** (`git add <path>`). Never `git add -A`. Nothing under
   `data/workshop/` or `tools/workshop/` is committed. Do not write through the `data/*.sqlite`
   symlinks in this worktree: they point at shared build artifacts.
5. **Card facts come from data** (the card file, the rules file, Commander Spellbook rows),
   never from memory. Unknown is reported as unknown.
6. **Keep old data working.** Production's tables and card file predate these changes until
   the owner redeploys: every new column or field needs a fallback, and a test for it.
7. Every change is then reviewed by two other model families; confirmed findings are fixed
   in a follow-up commit.

## 2. The measure: `tools/eval/suggest_eval.py`

```
export DECKDOCTOR_EVAL_DATA_ROOT=<checkout that holds data/workshop/corpus, data/scores.sqlite, data/spellbook_raw.jsonl>
.venv/bin/python tools/eval/suggest_eval.py --label <name> --compare baseline
```

About two and a half minutes warm since the engine reads the whole co-occurrence table
(30 seconds before that; `--fold fit` or `--max-decks 1000` for a quicker look; the first
run after a miner or importer change also rebuilds its cache, one to two minutes). It trains on decks in hand before 2026-11-28 and tests on 3,220 decks
dated after, rebuilding every deck-derived table from the train side with the product's
own code, and runs the real `Store` and `recommend()` on top through a SQLite stand-in for
`app.db.query`. So:

- A change to `suggest.py`, `store.py`, the miner or the combo importer is measured with no
  extra work. Store SQL must stay within what `evaldb.translate` handles (`%s`,
  `= ANY(%s)`, `EXP`, `LN`, `LEAST`, `GREATEST`); anything else fails loudly.
- A new list (for example a second, deck-specific list) is added as one adapter in
  `METHODS`.
- `--compare` prints paired differences with intervals. Results live in
  `tools/eval/results/suggest_eval/` (not tracked).

Baseline at `15ddaef`: share of hidden cards found in the top 25 was popularity 0.106,
EDHREC inclusion alone 0.296, engine 0.302 (non-staples 0.000 / 0.241 / 0.291; staples
0.654 / 0.580 / 0.358). In the engine's lists 10.1% of slots completed a two-card combo and
5.6% raised the deck's bracket floor. The harder partial-deck scheme gave precision 0.207
for inclusion and 0.185 for the engine.

How to read it. The engine barely beats the commander's EDHREC page overall; it trades
staples for a deck's own cards. So judge a ranking change by the **non-staple** column and
by the lists table, with the baselines beside it, and never by the *All* column alone. One
leak cannot be removed locally: EDHREC's numbers include the test decks. Agreement with
what people play is not deck quality.

## 3. Plumbing already on the branch

- `backend/app/brackets.py` with `backend/data/bracket_rules.json` (limits of 2026-12-14,
  with source). `deck_facts(store, deck_ids, commander_ids)` gives Game Changers, Permanent
  Fast Mana, complete two-card combos, the bracket **floor**, and what was not checked.
  `add_effect(store, facts, card_id)` says what one added card does;
  `violations(effect, target_bracket)` says why it breaks a target.
  `combo_status(combo, deck_set, commander_ids)` returns `complete`, `needs_template`,
  `one_short`, `unavailable` or `far`; `is_two_card(combo)` is true only for two named
  cards and no template slot.
- The Store's combo records carry `templates`, `commander_only`, `extra_copies`;
  `store.spellbook_templates_known` is false on tables imported before this branch.
- `scoring/prep_cards.py` writes `game_changer` on every card. Until the card file is
  rebuilt, `brackets.py` uses a dated list and reports that it did.

## 4. Fixes, in order

Each names the behaviour, the acceptance test, and the expected movement in the eval.

**F1. Combo bonus (review Q1).** In `suggest.py`: give the Spellbook bonus only when
`combo_status` is `one_short` with no template slot, and, for a two-card combo, only when
the deck already fits Bracket 4 or higher by `deck_facts` (it already holds a two-card
combo or the fast mana that puts it there). Cap bonus-only entries (cards that would not
make the list without the bonus) at 3 per list. Fix the no-page case: when the commander
has no EDHREC rows the blend is still multiplied by 0.7 while the bonus is not, which makes
the bonus 1.43 times too strong; with no page the blend takes full weight. *Accept:* unit
tests for each rule; the existing test that expects a two-card bonus is rewritten to state
the new rule. *Eval:* "completes a two-card combo" falls from 0.101 to near 0 for decks
below Bracket 4; `page none` rises above the popularity baseline (0.092).

**F2. Honest combo lists (Q2).** `Store.deck_spellbook` and `/deck/combos` use
`combo_status`: a combo with an unfilled template slot or a must-be-commander card in the
99 is never listed as complete or one short without saying what else it needs; the API
returns `templates` and a `two_card` flag; the Combos tab shows the slot and a "Bracket 4
and above" label on two-card combos; mined engines stop being worded as combos
(`reasonText.ts`). *Accept:* tests on a fixture with a template combo and a commander-only
combo; old-schema tables still load and are labelled "template slots unknown".

**F3. Ban list (Q4): not on this branch.** Owner decision of 2026-12-22: the typed list
is simply updated, on the main line (the five names that are legal again are removed).
Do not delete, restructure or edit `BANLIST` or its lines here, to avoid a merge conflict.

**F4. Commanders (Q11).** One `is_commander` used everywhere (`Store.commanders` has a
copy): front face only; Legendary Creature; Legendary Vehicle or Spacecraft with printed
power and toughness; any card whose text says it can be your commander; not other
planeswalkers, not back faces. Then partners: every suggestion endpoint takes the full
command zone, uses the union of color identities, keeps partners out of suggestions and
cuts, and reads both EDHREC pages (the pair's own page if stored, else the larger value).
*Accept:* named cards from the card file on both sides of each rule; a partner-pair request
returns cards in the second partner's colors.

**F5. Bracket floor (Q5).** `analysis.py` returns `brackets.deck_facts(...).as_dict()`
in place of the keyword heuristic; the UI says "fits Bracket N or higher" and lists what
was not checked. `models.Card` gains `game_changer`. *Accept:* the review's table of ten
decks as tests (Sol Ring alone triggers nothing; ten Game Changers give 5; Thassa's Oracle
with Demonic Consultation gives 4; Chrome Mox with Mox Diamond gives 4).

**F6. Full co-occurrence in one query (Q6).** Replace about 400 small reads per request
with one aggregate query over every stored partner of the deck's cards (sum of the
normalised lift per candidate, `GROUP BY`, top N), plus the composite indexes it needs.
*Accept:* equals the Python accumulation within 1e-6 on a fixture; a latency check on a
100-card deck against the test database, before and after. *Eval:* non-staples up about
two points, all of it for small and no-page commanders; staples down (F7 answers that).

**F7. Two lists (Q7 and L1).** `recommend` returns a Core list (cards most decks of this
commander play that this deck lacks: inclusion) and a Fits-your-deck list (co-occurrence
with this deck and commander-specific synergy, no inclusion term), with lands in their own
section. Weights are fitted on a validation half of the test decks and reported on the
other half, never set by hand. *Eval:* add both lists to `METHODS`; Core is judged on the
staple column against inclusion, Fits on the non-staple column against today's 0.291.

**F8. Similar decks (L2): benchmark first.** Add an offline method to the eval that scores
candidates by their share among the k most similar train decks (IDF-weighted cosine, near
copies dropped symmetrically). Pass rule, fixed now: it must add at least 0.02 to
non-staple recall over F7's Fits list on the date split, hold for commanders with 50 to
499 decks, and fit in memory and time budgets that are measured and written down. Build
the index and the Store wiring only if it passes.

**F9 and after, by rank:** lead reason is the largest contributing term and cut reasons
stop arguing to keep the card (Q8); How-We-Calc and README say what the code does (Q9);
land tools count basics by quantity and add instead of overwrite (Q10); the miner resolves
double-faced cards by front face (Q12, measured by the eval through
`corpus.name_map_from_rows`); a database error is an error, not an empty list; the old
`scoring/eval_suggest.py` refuses to run without its database. Refresh scheduling for
combos (Q3) and EDHREC pages (Q13) touch deploy and the scrapers and wait for the owner.

## 5. Deploy notes (for the owner, nothing here is deployed)

Re-import Commander Spellbook and reload it to Postgres, or every combo keeps "template
slots unknown"; rebuild the card file so `game_changer` is on the cards; add the new
indexes with `tools/load_to_postgres.py`.
