# Deck Doctor

**The card-art Commander (EDH) deckbuilder at [simmander.app/deck-doctor](https://simmander.app/deck-doctor) — a deck
editor with a recommendation engine that finds synergies, combos, and card relationships
*before* you do.**

You pick a commander, drop cards into category lanes, and the app tells you: *which cards to add
next, which to cut, which combos you're one card away from completing, and how the whole deck hangs
together as a web of synergies.* The numbers for pairs of cards are worked out **offline, ahead of
time**; the live website reads them and scores the cards for your deck on every request.

This README explains the whole machine in plain language, with the exact math and diagrams behind
the recommendation engine, and shows how non-LLM acquisition tools feed real human decklists into
that engine so the advice keeps getting smarter on its own.

> **Data-source policy (2026-11-25).** We do not scrape any site without talking to them:
> Deck Doctor works with each data source **individually**, and the scraper only touches a site
> once permission from that site is recorded in `tools/scrape_decklists/permissions.json`
> (saved replies: `docs/permissions/`). Until a site is contacted and grants permission, the
> runner refuses its hosts. For the time being — **testing and development only** — we do not
> follow robots.txt; it **will be respected in the future**. See
> [`docs/robots-policy-2026-11-25.md`](docs/robots-policy-2026-11-25.md) and
> [`docs/plans/2026-11-24-edhrec-compliance.md`](docs/plans/2026-11-24-edhrec-compliance.md).
> The EDHREC ranking signal sits behind the `DECKDOCTOR_EDHREC_SIGNAL` switch (`on` by default
> until the owner flips it; `off` falls back to the co-occurrence / staple tiers). Sections below
> that describe EDHREC scraping are **history, not instructions**.
>
> **Credits.** Card data and images: [Scryfall](https://scryfall.com). Combo data:
> [Commander Spellbook](https://commanderspellbook.com).

---

## Table of contents

1. [The 60-second mental model](#1-the-60-second-mental-model)
2. [The big picture: how data flows](#2-the-big-picture-how-data-flows)
3. [The four signals (what the engine actually knows)](#3-the-four-signals)
4. [The recommendation formula, step by step](#4-the-recommendation-formula)
5. [Cold start: what happens for obscure commanders](#5-cold-start-tiers)
6. [The Deck Doctor: completion & cuts](#6-the-deck-doctor)
7. [Combos: the Commander Spellbook brain](#7-combos)
8. [The synergy graph](#8-the-synergy-graph)
9. [The scrapers: where the knowledge comes from](#9-the-scrapers)
10. [Seamless updates: how new data changes your recommendations](#10-seamless-updates)
11. [Does it actually work? (evaluation)](#11-does-it-actually-work)
12. [Architecture, repo layout & running it](#12-architecture--running-it)
13. [Feature history (SP1–SP11)](#13-feature-history)
14. [Simmander data API (`/v1/simmander`)](#14-simmander-data-api)

---

## 1. The 60-second mental model

Think of the app as a **library with a card-recommendation librarian**.

- The **library** is a set of databases: ~32,000 Magic cards, ~5,300 real human decklists, EDHREC's
  community statistics, and ~88,000 known card combos.
- The **librarian** (the *scoring pipeline*) reads the whole library **once, offline**, and writes
  index cards: "card A goes well with card B (here's a number)", "these two cards are basically
  interchangeable", "these three cards form a combo." This is slow (minutes) but happens in the
  background.
- The **website** never reads the library directly. It only reads the librarian's index cards,
  which are tiny and instant to look up. So when you add *Sol Ring* to your deck, the site answers
  "here are 24 cards that pair with what you have" in the blink of an eye — no AI is "thinking" at
  request time.

```
   SLOW & OFFLINE                         ONLINE (on every request)
   ┌───────────────────┐                  ┌────────────────────────┐
   │  read everything  │  ── writes ──▶   │  look up index cards   │
   │  compute synergy  │   index cards    │  blend a few numbers   │
   │  (the librarian)  │                  │  (the website)         │
   └───────────────────┘                  └────────────────────────┘
```

> **Why no live AI?** A full table of "how good is every card with every other card" is
> 32,000 × 32,000 ≈ **1 billion** pairs. You can't compute that per click. So we pre-compute the
> useful slices and store them in indexed tables, and a request reads only the rows about the
> cards in your deck. The site stays
> instant and cheap, and works without a GPU.

---

## 2. The big picture: how data flows

Everything is a one-way river from raw public data on the left to your screen on the right.

```
  PUBLIC SOURCES            ACQUISITION              CORPUS DBs            OFFLINE SCORING                 QUERY STORE             LIVE SITE
  (non-LLM scrapers)        (tools/)                 (data/*.sqlite)      (scoring/)                      (data/scores.sqlite)    (backend + frontend)

  ┌───────────┐            ┌──────────────────┐     ┌──────────────┐     ┌───────────────────────┐       ┌─────────────────┐     ┌──────────────┐
  │  EDHREC    │──┐         │ scrape_decklists │     │ decks.sqlite │     │ build_relationships.py│       │ cards (IER,     │     │ FastAPI      │
  │ (stats +   │  │         │   runner.py      │────▶│  5,288 decks │────▶│  → similarity,        │──┐    │   tags)         │     │  :8001       │
  │  decklists)│  ├────────▶│ (per-host        │     │              │     │    synergy, engines   │  │    │ card_relation-  │     │              │
  ├───────────┤  │ JSONL    │  throttled,      │     ├──────────────┤     ├───────────────────────┤  ├───▶│   ships 201,948 │────▶│ /deck/recom- │
  │ Archidekt  │──┤ append-  │  resumable,      │     │ edhrec.sqlite│     │ build_cooccurrence.py │  │    │ card_cooccur-   │     │   mend       │     ┌──────────┐
  │  (deck API)│  │ only     │  parallel        │────▶│ 355 cmdrs    │────▶│  → lift, jaccard,     │──┘    │   rence 116,713 │     │ /deck/combos │────▶│ Your     │
  ├───────────┤  │          │  workers)        │     │ 94,673 rows  │     │    fused synergy      │       │ engines 33,771  │     │ /deck/complete│    │ browser  │
  │  Moxfield  │──┘          └──────────────────┘     └──────────────┘     └───────────────────────┘       └─────────────────┘     │ /deck/graph  │     │ :3000    │
  └───────────┘                                                                                            ┌─────────────────┐     │ /deck/cuts   │     └──────────┘
  ┌───────────┐            ┌──────────────────┐     ┌──────────────┐                                       │ spellbook.sqlite│     │              │
  │ Commander  │───────────▶│ import_spellbook │────▶│ 88,144 combos│──────────────────────────────────────▶│ (loaded into   │────▶│ Suggestions, │
  │ Spellbook  │  REST/JSON │  runner+load     │     │              │                                       │  memory)        │     │ Combos, Graph│
  └───────────┘            └──────────────────┘     └──────────────┘                                       └─────────────────┘     └──────────────┘

  └──────────────────────────── deploy/refresh_corpus.sh runs this whole river daily, then POSTs /admin/reload ────────────────────────────────┘
```

Two steps are not drawn. `scoring/build_similar_decks.py` packs the real decks into one more table of the
query store, `similar_deck_index`, which the suggestions compare yours with (§4; optional). And
`tools/load_to_postgres.py` copies the `data/*.sqlite` files into Postgres, and that is what the FastAPI
server reads.

The key databases (all gitignored, rebuilt from the pipelines; sizes on the dev box, 2026-12-22):

| File | What's in it | Built by |
|---|---|---|
| `data/cards.json` | ~32,000 Magic cards (Scryfall fields) — *committed* | bundled |
| `data/decks.sqlite` | 5,288 real human decklists (which cards appear together) | `scrape_decklists` |
| `data/edhrec.sqlite` | EDHREC's per-commander card stats (354 commanders and one pair, Frodo with Sam; 94,673 rows) — **historical; no longer collected** (see the compliance note at the top) | `scrape_decklists` (disabled) |
| `data/spellbook.sqlite` | 88,144 curated two-to-six-card combos | `import_spellbook` |
| `data/scores.sqlite` | the **query store**: per-card power, card↔card relationships, co-occurrence, engines, the packed real decks | `scoring/build_*.py` |

---

## 3. The four signals

Suggestions are ranked on **co-occurrence, structural synergy, EDHREC and combos** (signals 2 to 4
and the combo bonus below). Signal 1, the efficiency score, is shown on the cards and used by
Tune-up; suggestions do not read it. Here's what each one is and how it's computed.

### Signal 1 — IER (Isolated Efficiency Rating): "is this card good *on its own*?"

A single number, roughly 1–20, for each card's raw power in a vacuum — derived from its mana cost,
the card advantage it generates, and its stats. It is **not** used to rank suggestions or cuts
(a powerful card isn't necessarily right for *your* deck). It shows on the card tiles, the commander
list can be sorted by it, and Tune-up and the Card Upgrade Finder use it to compare a card with its
replacement.

### Signal 2 — Co-occurrence lift: "do real decks actually run these together?"

This is the empirical heart of the system. We scraped 5,288 real decks. For any two cards A and B
we ask: **do they appear together more often than random chance would predict?** That's the
classic *market-basket "lift"* from association-rule mining:

```
              P(A and B in the same deck)            observed togetherness
   lift(A,B) = ───────────────────────────   =   ───────────────────────────
                   P(A) · P(B)                     expected if independent

   lift = 1.0  →  they co-occur exactly as often as chance  (no signal)
   lift > 1.0  →  played together MORE than chance          (positive synergy)
   lift = 4.0  →  4× more likely to be together than random (strong pairing)
```

Lift naturally filters out "staple" cards. *Sol Ring* is in almost every deck, so it co-occurs with
everything — but its **lift** with any specific card is near 1.0 (no special bond). Two niche
aristocrat cards that always travel together get a high lift. Raw lift is unbounded, so we squash
it into a tidy 0–1 "lift-norm" with a saturating curve:

```
   liftnorm(lift) = 1 − e^(−0.25 · (lift − 1))     for lift > 1,  else 0

   lift:      1.0   1.5   2.0   3.0   5.0   10.0   ∞
   liftnorm:  0.00  0.12  0.22  0.39  0.63  0.89  →1.0
              │                                    │
              └─ no association          strong ───┘   (diminishing returns; never quite 1)
```

### Signal 3 — Structural synergy: "do their mechanics *fit*, even if no one's tried it?"

Lift only knows what humans have already built. Structural synergy is computed from the cards'
**machine-read rules text** — a producer/consumer match. If card A *creates tokens* and card B
*triggers when a creature enters*, they synergize **mechanically** whether or not any human deck
has paired them yet. This catches brand-new cards and off-meta gems that lift can't see. Stored as
a directional `synergy_ab` / `synergy_ba` (A-enables-B may differ from B-enables-A).

### Signal 4 — EDHREC: "what do decks of this commander play?"

EDHREC publishes two numbers per commander and card, and the engine uses both:

- **inclusion**: the share of this commander's decks that play the card. Plain popularity.
- **synergy**: how much more often the card shows up in *this commander's* decks than in decks in
  general.

Together they are the **largest input** of the blended score (§4), so popular cards rank high.

> This signal is **pending permission from EDHREC** and is gated by `DECKDOCTOR_EDHREC_SIGNAL`
> (`off` ⇒ `Store.edhrec_for()` returns nothing, `w_edh` drops out, and every commander uses the
> §5 Tier 2/3 path). No new EDHREC data is being collected.

### Bonus signal — Combos: "is this the one card missing from a known combo?"

If your deck has every card of a known combo but one (Commander Spellbook, §7, and 96 rows of our own
`engines` table), the missing card gets a bonus, under the rules in §4. Loops and chains mined from
card texts, which nobody has checked, give a smaller one.

---

## 4. The recommendation formula

`POST /deck/recommend` (`backend/app/suggest.py`) scores every candidate card against your deck,
commander included, and returns **three lists**. Each is ranked for its own question:

| List | On screen | Ranked by |
|---|---|---|
| `core` | Core for this commander | EDHREC **inclusion alone**: what most decks of this commander play and yours lacks. Without an EDHREC page: what the 20 real decks most like yours play (`core_source: "similar_decks"`; decks of the same commander count double), topped up with staples. While no card but lands is chosen: what all the commander's own decks play (`"commander_decks"`, below). Without such decks: the most-played cards in your colors, labelled as generic staples (`"color_staple"`), and half as many. |
| `fits` | Fits your deck | Your deck: what the 10 real decks most like it play (0.6 of the score), then co-occurrence with your cards, EDHREC synergy, card texts, the combo bonus. **No EDHREC inclusion.** Never repeats a card shown in `core`. |
| `lands` | Lands | Non-basic lands (by the front face), kept out of the other two, on the blended score below. Topped up with the most-played lands in your colors. |

`core` gets half of the requested length (12 of the 24 on the page), or a quarter (6) when all
it has is generic staples; `fits` gets the rest. The response also still
has `suggestions`, one list on the blended score with lands mixed in. Older clients read it, and
"Complete my deck" (§6) picks from it.

### The blended score (`suggestions`, `lands`)

```
   blend(c) =   0.45 · EDHREC synergy(cmd, c)
              + 0.30 · mean liftnorm(c, your cards)
              + 0.15 · mean structural synergy(c, your cards)

   score(c) =   0.70 · blend(c)
              + 0.30 · EDHREC inclusion(cmd, c)
              + 0.10 · bonus(c)
```

EDHREC is the largest input: 0.30 for inclusion plus 0.70 × 0.45 for synergy makes **0.615**, against
0.21 for co-occurrence, 0.105 for card texts and 0.10 for the bonus. The 0.30 for inclusion was
measured (the note at `INCLUSION_WEIGHT`), the other weights are set by hand. For a commander without
EDHREC rows both EDHREC terms drop out, and the rest, bonus included, is divided by its own weights (0.55).

### The `fits` score

```
   fits(c) =   0.45 · mean liftnorm(c, your cards)
             + 0.27 · EDHREC synergy(cmd, c)
             + 0.18 · mean structural synergy(c, your cards)
             + 0.10 · bonus(c)
```

These weights were fitted with `tools/eval/fit_two_lists.py` on real decks with cards hidden; the note
at `FITS_WEIGHTS` has the numbers. Without EDHREC rows the synergy term drops out here too, and the
rest is divided by 0.73.

**Similar decks** (`backend/app/similar.py`) are then mixed in:

```
   score(c) =   0.4 · fits(c) / best fits
              + 0.6 · s(c)    / best s

   s(c) = share of the 10 decks most like yours that play c, each counted by its likeness,
          divided by (how often c is played overall) ^ 0.25
```

Likeness is the cosine of the two decks' non-land cards, each weighted by ln(decks / decks playing it):
sharing Sol Ring says little, sharing Goblin Lackey a lot. The ten come from decks of your commander,
and from every deck of a commander with the same colors when fewer than 100 of its own share a card with
yours. A deck of which you already have 80% is skipped: it is mostly your own published list. The reason
reads "7 of the 10 decks most like yours play it". (`score` is returned multiplied by the best `fits`, so
it stays on that scale.)

**An empty deck without an EDHREC page.** With no card chosen but lands, no deck is more like yours than
another. `core` and `fits` then ask every deck of the commander in the index, each counting the same: `core`
by the share of them that play the card, `fits` by that share in place of the ten decks' above. The reason
reads "3 of the 4 public decks we have for this commander play it". Of two commanders, only decks that play
both count; without one, the two are compared as if they were chosen cards. From the first other card on,
similar decks decide. A commander nobody published a complete deck of keeps the 6 staples.

The numbers were chosen with `tools/eval/similar_decks.py`. The decks are the table `similar_deck_index`
(`scoring/build_similar_decks.py`), which is **optional**: without it, or with
`DECKDOCTOR_SIMILAR_DECKS=off`, `fits` is the formula above, and `core` for a commander without an EDHREC
page is a few generic staples; nothing else changes. `/health` says which under `similar_decks`.

### The combo bonus

| `bonus(c)` | when `c` is the one missing card of |
|---|---|
| 1.2 | a Commander Spellbook combo |
| 1.0 | a combo of our own `engines` table that Spellbook does not have |
| 0.3 | a loop or chain mined from card texts (not a known combo) |

The rules for the first two:

- The combo must name every card it needs. One that also needs "any sacrifice outlet" (a template
  slot) gives no bonus, and a card that must be the commander has to be your commander.
- A card that would complete a **two-card combo** gets no bonus unless the deck already fits
  **Bracket 4 or higher**.
- At most **three cards per list** hold their place through the bonus alone. After that every card is
  ranked without it.

### The bracket label is a floor

An entry that would raise the deck's bracket floor carries `raises_floor_to` and `floor_reason`, shown
as a small label ("Bracket 4+"). It changes no rank. The floor (`backend/app/brackets.py`) is the
lowest bracket whose **card limits** the deck fits: Game Changers, permanent fast mana, two-card
combos. It does not check extra turns, mass land denial, a third combo piece that is easy to find, or
how fast the deck wins, so a deck may belong higher than its floor.

### What suggestions do not do

They do not look at roles: nothing here knows you are short on ramp or removal ("Complete my deck"
does, §6). They do not hold back a card because it does the same job as another one on the list. They
do not read the efficiency score.

### How it is computed

Pair numbers are read from tables built ahead of time; the score is computed on every request. Each
mean divides by the number of cards in the deck, and a pair without a number counts as 0.

- **Co-occurrence** is one query that adds up, for every card stored as a partner of any of your cards
  with lift above 1, its liftnorm over all of them.
- **Structural synergy** adds up over each of your cards' 30 strongest partners.
- Only cards that some signal names are scored, never the whole card file. Banned cards, basic lands
  and cards outside the command zone's colors are left out.

With two commanders the colors are both cards' together. The EDHREC rows are the pair's own page when
there is one, else the larger number of the two pages for each card.

### Reasons

With `?explain=true` every entry has its reasons, in the order of what they added to its place in that
list; the page shows them in that order and makes its sentence from the first. In `suggestions` the
reasons keep a fixed order.

---

## 5. Cold-start tiers

354 of the 3,457 cards that can lead a deck have EDHREC data; the others don't. The engine degrades
gracefully through three tiers so **every legal commander gets useful advice**:

```
   ┌─ Tier 1: EDHREC ─────────────┐   commander has EDHREC rows → the full blend (§4).
   │                              │
   ├─ Tier 2: CO-OCCURRENCE ──────┤   no EDHREC → both EDHREC terms drop out; candidates are the
   │                              │   partners of the commander and of your cards. Core goes by
   │                              │   real decks, or shows staples (§4).
   └─ Tier 3: COLOR STAPLES ──────┘   a list that comes out short is filled with the most-played
                                      cards in your colour identity. Labelled "staple" so you
                                      know the signal is generic. With no candidate at all this
                                      is the tier.
```

The active tier is returned with the response and shown as a badge (`EDHREC` / `CO-OCCURRENCE` /
`STAPLES`; in the workbench a "Source:" line) so you always know how strong the evidence behind your suggestions is.
It speaks of `suggestions`: when that has only staples but `core` comes from real decks, the page says `REAL DECKS`.

---

## 6. The Deck Doctor

Suggestions rank *next cards* but ignore deck **shape** — left alone they'd happily recommend 60
creatures. The Doctor fixes that with two tools.

### Complete my deck → 100 cards, deterministically

It greedily fills the deck toward a sane Commander template, but **boosts whatever category you're
short on** and **caps the categories you've already filled**:

```
   TEMPLATE (of 100):  37 lands · 10 ramp · 10 draw · 9 removal · 3 wipes · ~30 synergy/strategy

   repeat until the slots left beside the lands are full (62 non-land cards with one commander and
   37 lands; fewer with a partner, a bigger land quota, or more lands already in the deck):
       pool = the top 120 of `suggestions` (the blended score of §4)
       for each candidate, boosted = score × (1.5 if its category is under quota else 1.0)
       pick the highest boosted score   ← deficit categories jump the queue
       (skip a candidate whose quota is already full; "synergy" is uncapped overflow)
       every 10 picks, recompute the pool against the growing deck

   then build the mana base:
       • up to 12 non-basic "staple" lands that suit your colours (the rules: backend/app/land_fit.py)
       • the rest as basic lands, split by your deck's actual coloured-mana demand:
```

The basic-land split mirrors your real pip counts. If your non-land cards need
`{R}` twice as often as `{U}`, you get twice as many Mountains as Islands:

```
   pips counted from every non-land card's mana cost  →  R: 18, U: 9, G: 3   (total 30)
   25 basic slots × (18/30, 9/30, 3/30)               →  15 Mountain, 7.5 Island, 2.5 Forest
   round; hand out leftovers by largest fraction       →  15 Mountain, 8 Island, 2 Forest  (=25)
```

Everything is deterministic (ties broken by card id) — the same deck always completes the same way.

### Suggest cuts → what's weakest

The mirror image of §4: instead of scoring outside cards *against* your deck, it scores each card
already *in* your deck against the rest of it, and lists the **lowest contributors** first:

```
   contribution(c) = ( w_edh·max(synergy(cmd,c), inclusion(cmd,c), overall popularity(c))
                     + w_cooc·mean_liftnorm(c, deck∖c) + w_struct·mean_syn(c, deck∖c) )
                     / (w_edh + w_cooc + w_struct + w_engine)

   the two means are over the whole deck, but only c's 30 strongest partners can add to them.
   Cards that real decks rarely run alongside the rest of YOUR deck sink to the bottom.
   (Your commander and the cards of a complete combo are never listed. Lands are not in this
   list; the Cuts tab, which also weighs roles and the mana curve, can cut them, and rates a
   non-basic land on overall popularity alone.)
```

Each cut says why it is weak **in this deck**: its reasons start with the one of the three terms on
which it falls furthest below the average of the deck's nonland cards, and `reason` is that as a
sentence, with how many of your other nonland cards rate higher. Every copy counts.

The first term takes the strongest of *synergy*, *inclusion* and overall popularity. Synergy alone scores format
staples (*Sol Ring*, *Arcane Signet*) near zero because every deck plays them, which used to put
them at the top of the cut list; inclusion — how often players keep the card with this commander —
is the opposite of a cut. Since 2026-10-04 a deck's first cut candidates are its genuinely
off-plan cards (e.g. *Expedite*, *Crimson Wisps* in a Krenko list), not its staples.

**Tune-up** (`POST /deck/upgrade-sweep`) chains the two: the weakest cards from this list, each
paired with **Card Upgrade Finder** (`POST /deck/card-upgrade`) replacements in the commander's
colours. A Tune-up swap must beat the card it replaces — higher IER or stronger commander
synergy — so side-grades are not offered.

---

## 7. Combos

[Commander Spellbook](https://commanderspellbook.com) is the community's canonical database of
proven combos. We scrape all **88,144** commander-legal combos (each: the cards it needs and what
it produces — "Infinite mana", "Win the game", etc.) into `spellbook.sqlite`.

This powers the product's killer feature, the **Combos panel**, which classifies every combo
against your deck:

```
   ┌─ In your deck ──────────────────────────────────────────────────────┐
   │  Isochron Scepter + Dramatic Reversal → Infinite mana, Infinite      │
   │                                          storm count                 │
   ├─ One card away (the gold) ──────────────────────────────────────────┤
   │  add Hullbreaker Horror  (+ Sol Ring)   → Infinite colorless mana    │
   │  add Narset's Reversal   (+ Isochron…)  → Infinite turns             │
   └──────────────────────────────────────────────────────────────────────┘
```

Combos also feed suggestions: the one card missing from a known combo gets a bonus, with a reason
that names the combo. The rules (no unnamed pieces, two-card combos only from Bracket 4 up, at most
three cards per list) are in §4.

---

## 8. The synergy graph

The Suggestions and Combos panels show *lists*. The **graph** shows your deck as a *structure*:
every card is a node (coloured by role — green ramp, blue draw, red removal, gold commander…), and
every meaningful relationship is an edge:

```
   edge colour      meaning                         drawn when
   ─────────────    ─────────────────────────────   ────────────────────────────
   magenta (combo)  these cards combo together       part of a complete combo
   gold (synergy)   mechanics fit                     structural synergy ≥ 0.30
   blue (played)    real decks run them together      co-occurrence lift ≥ 2.0
```

A physics simulation (d3-force, drawn on a `<canvas>`) pulls related cards together, so **clusters**
(your token engine, your reanimator package) form visibly, **bridge** cards that tie strategies
together stand out, and **isolated** nodes float to the edge — instant cut candidates. Hover to
highlight a card's connections, drag to rearrange, click to dive into that card's relationships.
A real 99-card deck renders as ~80 nodes / ~300 edges and stays smooth.

---

## 9. The scrapers

The recommendation engine is only as smart as the data behind it, and that data comes from
**non-LLM, deterministic web scrapers** in `tools/`. They do exactly one job — fetch raw public
data and write it down — and compute **no** statistics themselves (all the math lives in
`scoring/`, deterministic and unit-tested). This separation means the scrapers can run cheaply and
continuously without ever touching the scoring logic.

### `tools/scrape_decklists/` — real human decklists

A resumable, **parallel** harness with a per-host rate limiter.

> **Permission gate (2026-11-25):** the scraper refuses any site we have not contacted and
> received permission from. Grants are recorded in `tools/scrape_decklists/permissions.json`
> (saved replies: `docs/permissions/`) and `runner.py` raises `SourceDisabled` for a host with
> no grant on file. We work with each site individually instead of relying on robots.txt:
> for testing and development only, robots.txt is ignored and **will be respected in the
> future** — see [`docs/robots-policy-2026-11-25.md`](docs/robots-policy-2026-11-25.md).
> Sites not yet contacted (Deckstats, AetherHub, ManaStack) stay paused until we have talked
> to them. See [`docs/plans/2026-11-24-edhrec-compliance.md`](docs/plans/2026-11-24-edhrec-compliance.md).

A **per-host rate limiter** lets independent hosts proceed *simultaneously* via a
worker pool, while never overloading any one site. Output is **append-only JSON-lines**, deduped by
deck id, so the corpus only ever grows and re-running is always safe.

```
   runner.py  ──writes──▶  data/decklists/*.jsonl  ──load_corpus.py──▶  decks.sqlite (+ historical edhrec.sqlite)
   (one deck = one line)    (durable, deduped)        (idempotent)        (query-ready)
```

### `tools/import_spellbook/` — the combo database

A resumable cursor-paginated crawler over the Commander Spellbook REST API (with exponential
back-off on rate limits), writing each combo as a JSON line, then `load_spellbook.py` folds the
commander-legal ones into `spellbook.sqlite`.

---

## 10. Seamless updates

The brief was: *recommendations should change seamlessly as new cards are added and new decks are
built.* This happens in **two distinct senses**, and the app handles both:

### Sense 1 — you add a card to YOUR deck → instant (no rebuild)

The recommendation endpoints recompute **from scratch on every request** against your current deck.
Add *Sol Ring*, and the very next suggestions/combos/graph call already accounts for it — there is
no cache to invalidate, no model to retrain. This is the whole point of the lookup design: the
deck is an *input*, not part of the precomputed store.

```
   you add a card  ──▶  React deck state changes  ──▶  panels refetch (react-query)
                   ──▶  engine re-blends the §4 formula over the new deck  ──▶  new advice, ~90 ms
```

### Sense 2 — the world builds new decks → the engine's *evidence base* grows

As more real decks are scraped, the co-occurrence/EDHREC tables get richer, so the *same* deck earns
better-grounded suggestions over time. A daily refresh job keeps this current **without restarting
the server**:

```
   deploy/refresh_corpus.sh  (deckdoctor-refresh.timer, daily 04:30)
   ┌──────────────────────────────────────────────────────────────────────────────┐
   │ 1. SCRAPE   more decks (permitted sources only*)     → data/decklists/*.jsonl  │
   │ 2. LOAD     fold JSONL into the corpus DB            → decks.sqlite            │
   │ 3. REBUILD  relationships, co-occurrence, similar decks → scores.sqlite        │
   │ 4. PUSH     tools/load_to_postgres.py                → Postgres                │
   │ 5. RELOAD   POST /admin/reload                       → backend swaps tables    │
   └──────────────────────────────────────────────────────────────────────────────┘
                                                              │
   The backend keeps the query store in memory for speed.    ▼
   /admin/reload drops that in-memory copy so the next request rebuilds it from the
   freshly loaded Postgres tables — new decks are now live, with ZERO downtime.
```

\* EDHREC, Archidekt and Moxfield are disabled for compliance (see the note at the top). A site is
walked only when its permission is on file in `tools/scrape_decklists/permissions.json` and the
nightly job names it; today `deploy/refresh_corpus.sh` names TappedOut alone.

This was demonstrated live during build: the combo database was hot-reloaded from 10,646 → 87,980
combos via a single `POST /admin/reload`, with the server never stopping. On the VPS the cycle is the
systemd unit `deckdoctor-refresh.service` (timer `deckdoctor-refresh.timer`); run one cycle by hand with:

```bash
sudo systemctl start deckdoctor-refresh.service     # one bounded cycle (see deploy/refresh_corpus.sh)
```

---

## 11. Does it actually work?

The measure to use is **`tools/eval/suggest_eval.py`** (how to run and read it:
`docs/plans/2026-12-22-suggest-fixes.md`, section 2). It trains on the decks in hand before a
date, tests on decks dated after it, rebuilds every deck-derived table from the training side
with the product's own code, and compares the engine with popularity and EDHREC inclusion,
with intervals. Its results are saved in `tools/eval/results/suggest_eval/`.

The table below is from the **old** harness, `scoring/eval_suggest.py`, kept for reference. Its
test: take 400 real decks, **hide 10 cards** from each, hand the engine the rest, and ask it
to reconstruct the missing cards. Its tables were built from those same decks (see the caveat
below), so its numbers are optimistic. It now refuses to run, and leaves its saved result
alone, when it cannot load its decks or its database.

```
                         the engine        popularity baseline       lift
   recall@25             0.276             0.086                     3.2× better
   MRR                   0.081             0.035                     2.3× better
   recall@10             0.179             —
   recall@50             0.343             —
```

*Recall@25* = "of the 10 hidden cards, what fraction appeared in the engine's top 25 guesses." The
engine recovers **3.2× more** real deck choices than simply suggesting the most popular cards in the
colours — strong evidence it's modelling genuine synergy, not just popularity.

> **Honest caveat (printed by the harness):** the co-occurrence/EDHREC tables were built from these
> same decks, so the absolute numbers are optimistic. They are valid for *relative* comparison
> (engine vs. baseline, weight set A vs. B), which is exactly what we use them for. The harness also
> includes a grid search (`--grid`) that re-tunes the four weights on a train split and reports the
> winner's score on a held-out test split.

---

## 12. Architecture & running it

```
   frontend/   Next.js 14 (App Router, TypeScript) — card-art builder, zones, drag-drop,
               Suggestions / Combos / Doctor / Graph / Decks panels. zustand + react-query + Tailwind.
   backend/    FastAPI (:8001 dev, :8002 prod) — reads go to the in-memory Store, loaded once
               from Postgres (DATABASE_URL), and to indexed Postgres tables for the links between
               cards. No model inference at request time.
   scoring/    Offline Python pipeline (stdlib, numpy for similar decks) — IER, relationships,
               co-occurrence, similar decks, eval harness.
   tools/      The scrapers, load_to_postgres.py (SQLite build artifacts → Postgres), backup_db.py.
   deploy/     deploy.sh / backup.sh / refresh_corpus.sh + systemd units (prod), Dockerfiles (alt).
   data/       cards.json (committed) + generated sqlite build artifacts (gitignored).
```

The backend is built around a single in-memory `Store` (`backend/app/store.py`) loaded once, on
the first request: cards, EDHREC stats, overall popularity, engines, the packed real decks, and the
spellbook. The links between cards (co-occurrence and text pairs) are too many to hold and are read from Postgres for the cards of
the deck in the request. Each engine —
`suggest.py` (recommendations), `doctor.py` (completion/cuts), `graph.py` (synergy graph) — is a
thin, pure function over that store.

### Run it locally

```bash
# 0. A Postgres `deckdoctor` database loaded with the analytical tables — restore a prod dump
#    (DEPLOY.md → Backups) or run tools/load_to_postgres.py over data/*.sqlite.
#    Set DATABASE_URL (default postgresql://deckdoctor:deckdoctor@localhost:5432/deckdoctor).

# 1. Backend (port 8001)
cd backend && pip install -r requirements.txt
python -m uvicorn app.main:app --port 8001

# 2. Frontend (http://localhost:3000/deck-doctor, proxies /api → :8001)
cd frontend && npm ci && npm run dev
```
Production runs on simtrack — see [`deploy/DEPLOY.md`](deploy/DEPLOY.md). The corpus is refreshed
there nightly by `deploy/refresh_corpus.sh` (`deckdoctor-refresh.timer`).

### Affiliate links

Every card in the app shows **ManaPool ↗** and **TCGplayer ↗** buy links. They work out of the
box — without config they point to bare product pages. To earn commissions, copy
`frontend/.env.local.example` to `frontend/.env.local` and fill in your codes:

| Variable | What it does |
|---|---|
| `NEXT_PUBLIC_MANAPOOL_REF` | ManaPool TapFiliate ref appended to every card URL and the deck-cart handoff |
| `NEXT_PUBLIC_MANAPOOL_PARTNER` | ManaPool partner tag for the `/add-deck` cart URL |
| `NEXT_PUBLIC_TCGPLAYER_IMPACT` | Impact path `ACCOUNT/CAMPAIGN/AD` — wraps TCGplayer links via `tcgplayer.pxf.io` |

### Rebuild the data from scratch

```bash
# (The old first step, `runner.py seeds …`, scraped EDHREC and is disabled — see the compliance
#  note at the top. Add decklists only from sources whose terms permit it.)
python tools/scrape_decklists/load_corpus.py                              # → decks.sqlite
python scoring/build_store.py --cards data/cards.json --out data/scores.sqlite  # → card scores, `synergies`
python scoring/build_relationships.py  --db data/scores.sqlite     --catalog ../simmander/data/combo_catalog.json     --catalog ../simmander/data/known_combos.json                         # → relationships, engines
python scoring/build_cooccurrence.py   --scores data/scores.sqlite ...    # → co-occurrence, synergy
python scoring/build_similar_decks.py                                     # → similar_deck_index (optional)
python tools/import_spellbook/runner.py && python tools/import_spellbook/load_spellbook.py  # combos
python tools/load_to_postgres.py                                          # → Postgres, which the backend reads
```

The backend answers 503, and `/health` names the table, until Postgres has `synergies` (build_store),
`card_relationships` (build_relationships) and `card_cooccurrence` (build_cooccurrence).

The two `--catalog` files are **shared data from the simmander repo** (`data/combo_catalog.json`,
`data/known_combos.json` — hand-verified combos from the rules engine; the hub will later own the
contract). Without them `build_relationships` produces 0 *asserted* combos, and the golden scoring
tests plus `test_engine_completion_surfaces_missing_piece` fail. Production keeps copies in
`/var/lib/deck-doctor/combo-catalogs/` ([`deploy/DEPLOY.md`](deploy/DEPLOY.md)).

### Tests

One command runs every suite and prints one line each (full logs kept only for failures):

```bash
DATABASE_URL=postgresql://deckdoctor@127.0.0.1:55433/<your>_test tools/test_all.sh          # Python + typecheck + mocked browser
DATABASE_URL=...                                                    tools/test_all.sh --live   # + browser tests on a real backend (:8001)
```

Everything passes with 0 failures, and no failing test is accepted as known: fix it or delete it.
(The browser suites run each spec on desktop and mobile and skip the half that does not apply to
that device.)

The backend tests read and **mutate** the database in `DATABASE_URL` (they truncate the userdecks
tables and swap the combo tables aside), so `backend/tests/conftest.py` only runs them against a
database whose name ends in **`_test`**, and always refuses one named `deckdoctor` (prod is on
localhost on simtrack). **Give every checkout or worktree its own `_test` database**: two runs
sharing one swap each other's tables and fail at random. On a dev box clone one from an existing
test copy, e.g. `docker exec simmander-dev-pg psql -U postgres -c "CREATE DATABASE <name>_test
TEMPLATE deckdoctor_test OWNER deckdoctor"`, or restore a dump with `pg_restore --no-owner`.
`DECKDOCTOR_ALLOW_DESTRUCTIVE_TESTS=1` overrides the guard; use it only on a dev box with no
production data.

Local data paths come from the repo's `data/` folder by default. If a stale `.env` points
`SIMMANDER_CARDS` / `SIMMANDER_SCORES` at another machine's paths, the store loads no cards and
most backend tests fail: delete those lines.

### Deploy

Production (simmander.app/deck-doctor on simtrack) is deployed by hand — pushing to `main` does
not deploy:

```bash
ssh trashdad@simtrack 'cd /tmp && sudo /opt/deck-doctor/deploy/deploy.sh'   # origin/main, auto-rollback
```

[`deploy/DEPLOY.md`](deploy/DEPLOY.md) has the layout, the verify checklist, the nightly refresh and
the backups (tower + chimera + jupiter off-site). A containerised alternative lives in
`deploy/compose.yaml` ([`deploy/README.md`](deploy/README.md)); production does not use it.

---

## 13. Feature history

The deckbuilder was built as a sequence of self-contained sub-projects, each with a
spec → plan → build cycle under `docs/superpowers/`:

| # | Sub-project | What it added |
|---|---|---|
| SP1 | Relationship measurement | card↔card similarity / synergy / anti-synergy / combo edges |
| SP2 | Card fingerprint | machine-read mechanical signature per card |
| SP3 | Decklist co-occurrence | lift/jaccard from real decks, fused with structural synergy |
| — | Semantic Finder | tag-based card search over machine-read abilities |
| SP4 | Relationship explorer UI | five-axis side panel: similar / synergizes / played-with / combos / tags |
| SP5 | Suggestion engine | the blended score (§4) with tiered cold-start; since 2026-12 three lists: core, fits, lands |
| SP6 | Deck persistence | save/load/import/export decks (export as text, Moxfield, Archidekt or Mana Pool) |
| SP7 | Commander Spellbook | its curated combos → completion bonus + Combos panel |
| SP8 | Deck Doctor | type-aware completion to 100 + cut suggestions |
| SP9 | Synergy graph | d3-force visualization of the deck as a relationship web |
| SP10 | Eval harness | objective recall@k / MRR measurement + weight grid search |
| SP11 | Deploy | containerised backend + frontend + compose stack |

The full design specs and implementation plans live in `docs/superpowers/`.

---

## 14. Simmander data API

A read-only, versioned JSON API for the sister project **Simmander** (rules engine, deck
optimizer, CPU/LLM players). Code: `backend/app/v1_simmander/` (routes `router.py`, payloads
`service.py`, formulas `stats.py`, bulk files `export.py`). Tests:
`backend/tests/test_v1_simmander*.py`.

**Pure serving.** Every route is `GET`. Routes read Postgres inside `SET TRANSACTION READ ONLY`
transactions (Postgres itself refuses any write), plus `cards.json`, `data/precons/precons.json`
and the pre-built export files. No route collects data, opens a network connection or writes
anything. The tests enforce this with an import scan and a socket guard. Data refresh is the
nightly pipeline's job (§10).

**Base URL.** `https://simmander.app/deck-doctor/api/v1/simmander/...` in production (nginx →
uvicorn `127.0.0.1:8002`); `http://localhost:8001/v1/simmander/...` in dev.

### Auth, limits, versioning

- `Authorization: Bearer <token>` on every request. Valid tokens are listed, comma-separated, in
  `DECKDOCTOR_API_TOKENS`, which lives in the root-only secrets env file and never in git.
  Without a token, or with a wrong one, the API answers **401**. If `DECKDOCTOR_API_TOKENS` is
  unset or empty, the whole surface answers **503 "disabled"** (fail closed). Mint a token with
  `cd backend && python -m app.v1_simmander.gen_token`, which prints only the token. Never put a
  token in a URL; access logs record URLs.
- Rate limits, all answering 429 with `Retry-After`:
  - `DECKDOCTOR_API_IP_RATE_PER_MIN` (default 1200) requests per client IP per minute, checked
    before any token work;
  - `DECKDOCTOR_API_AUTH_FAIL_PER_MIN` (default 30) failed authentications per IP per minute;
  - `DECKDOCTOR_API_RATE_PER_MIN` (default 600) requests per token per minute.

  The client IP is `request.client.host` as uvicorn sets it. Behind the prod nginx, uvicorn
  trusts `X-Forwarded-For` only from 127.0.0.1 and takes the address nginx appended
  (`$remote_addr`), so a client cannot spoof it. The API reads no forwarding header itself.
- Size cap: no JSON response exceeds **5 MB**. The cap is checked while the body is serialized,
  and above it you get 413, so paginate with `limit`/`offset`, or use the bulk exports. Each
  list endpoint caps its `limit` (see the table), and `offset` is capped at 1,000,000.
- At most 6 v1 requests do database or compute work at once. A request that waits more than
  10 s gets 503 with `Retry-After: 5`. A database error (a reload in progress, a statement
  timeout after `DECKDOCTOR_API_STATEMENT_TIMEOUT_MS`, an exhausted pool) gets 503 with
  `Retry-After: 30`, never a 500.
- Bad input returns 400 or 422. An unknown commander, card or deck returns 404, including as
  the `/decklists?commander=` filter. A pair whose two cards are known but which has no decks
  returns 200 with an empty list. A dataset that has not been built yet returns 503
  (`/similar`) or 404 (the export files).
- The v1 routes are left out of the app's public `/openapi.json`, `/docs` and `/redoc`
  (`include_in_schema=False`), so nothing about this surface is visible without a token. This
  section is the contract.
- **Versioning:** within `/v1`, changes are **additive only**: new fields and new endpoints,
  never a renamed, removed or re-typed field. Every body and every export header carries
  `schema_version` (currently `1`). A breaking change gets a new version and a new prefix.
- Every body carries `data_as_of` (an ISO date, or `null` when that dataset records no date;
  never estimated) and a short `sources` note.

### Conventions

- Card names are exact Scryfall oracle names, with the full `A // B` form for split, DFC and
  adventure cards. `oracle_id` is always present. When it is `null`, a sibling
  `oracle_id_reason` says why: a stored name that is not in `cards.json` is served as given,
  never dropped.
- **Commander key** = the commander's `oracle_id`. A **partner pair key** = the two oracle_ids
  sorted and joined by `+`. Names (any case, front face alone, or `a+b` names) are accepted for
  convenience. URL-encode keys: a `/` in a name becomes `%2F`, and a `+` in a pair key is
  literal in the path.
- Percentages are 0–100 floats named `*_pct`. Synergy runs from −1 to +1. Lists sort count
  descending, then name. `qty` is an integer or `null` (see the provenance notes below).

### Provenance: corpus vs EDHREC

Primary fields are computed from **our own corpus** (`corpus_decks` / `corpus_deck_cards`):

| field | definition |
|---|---|
| `deck_count` | corpus decks for the key (single: decks whose stored commander is that card; pair: see below) |
| `decks_with_card` | of those, decks whose list contains the card (each deck counts at most once) |
| `corpus_inclusion_pct` | `decks_with_card / deck_count × 100` |
| `corpus_baseline_pct` | decks in the whole corpus containing the card, as a share of all corpus decks × 100 |
| `corpus_synergy` | `decks_with_card/deck_count − baseline fraction`, clamped to [−1, 1]; `null` with `corpus_synergy_reason` when `deck_count < DECKDOCTOR_SYNERGY_MIN_DECKS` (default 10) |

The global baseline is computed once per process and recomputed after `POST /admin/reload`,
never per request. Values derived from **EDHREC** appear **only** inside an `edhrec`
sub-object, **only** when the request has `include=edhrec`, and **only** while
`DECKDOCTOR_SERVE_EDHREC` is not `off`. The same switch gates the commanders known only from
EDHREC and the salt endpoints, which answer 404 when it is off. Simmander does not request
`include=edhrec`.

**Partners: what the corpus can and cannot tell.** `corpus_decks` stores **one** commander name
per deck: the first commander the source site listed. The second commander of a partner,
background or friends-forever deck is in the card list, but its zone is not recorded. So:

- a single key counts the decks whose *stored* commander is that card;
- a pair key `a+b` counts the decks whose stored commander is one of the two and whose card list
  contains the other (it can include a rare deck that runs the "partner" in the 99);
- a decklist's `commanders` is the stored commander (or both, when you filtered by a pair).
  `partner_candidates` lists the cards in the deck whose rules text lets them share the command
  zone with it (partner, partner with, friends forever, background, doctor's companion). It is
  an inference and is labelled as one;
- companions are not recorded yet (`companion: null`, with `companion_reason`). An optional
  `deck_companion` column is used automatically once it exists;
- quantities are not recorded (the corpus stores presence). Singleton-rule cards get the exact
  `qty: 1`. Basics and multi-copy cards ("any number of cards named" Relentless Rats, "up to
  seven" Seven Dwarves, "up to nine" Nazgûl) get `qty: null` with `qty_reason`. A `qty` or
  `quantity` column on `corpus_deck_cards` is used automatically once it exists;
- a deck counts at most once per card even when its list holds two spellings of the card (a
  DFC's front face and full name, a case variant), in the baseline, in per-commander counts and
  in pair matching. Pair keys match the partner under any spelling the card lists use;
- a `deck_id` that is NULL is never served, and a duplicated `deck_id` row is served once.

### Endpoints (all under `/v1/simmander`)

| endpoint | params (default / cap) | body (besides `schema_version`, `data_as_of`, `sources`) |
|---|---|---|
| `GET /freshness` | — | `datasets{decklists, corpus, edhrec_commanders, edhrec_salt, combos, cards, precons, commander_similarity}` (ISO date or null), `details{…}` |
| `GET /commanders` | `min_decks` 0, `limit` 100/1000, `offset`, `include=edhrec` | `total, limit, offset, commanders[{key, name, oracle_id, color_identity, partner_kind, partner_with{name,oracle_id}\|null, partner_pair_key, deck_count, known_from[corpus\|edhrec], edhrec?{num_decks, rank, salt}}]` |
| `GET /commanders/{key}/cards` | `min_inclusion` 0 (pct), `limit` 100/2000, `offset`, `include=edhrec` | `key, commanders[{name,oracle_id}], deck_count, corpus_synergy_min_decks, corpus_synergy_reason, summary{…}, similar[…]\|null, similar_reason, total_cards, limit, offset, cards[{name, oracle_id, decks_with_card, corpus_inclusion_pct, corpus_baseline_pct, corpus_synergy, edhrec?{inclusion_pct, synergy, category, lift, num_decks, potential_decks, trend_zscore, salt}}]` |
| `GET /commanders/{key}/similar` | `limit` 10/25 | `key, commanders, formula, min_decks, similar[{key, name, oracle_id, score, deck_count}], similar_reason` |
| `GET /cards/popularity` | `color_identity` (e.g. `BG`, `C`), `limit` 100/2000, `offset` | `all_decks, color_identity, total, cards[{name, oracle_id, color_identity, decks_with_card, pct_of_all_decks, rank, identity_rank}]`. Ranks are competition ranks ("1224": 1 + the number of cards with a strictly larger count); `identity_rank` is the same rank within the card's own colour identity |
| `GET /salt` *(EDHREC)* | `limit` 50000/50000, `offset` | `total, limit, offset, count, salt{name: score}` (EDHREC's 0–4 scale, name order) |
| `GET /cards/{name}/salt` *(EDHREC)* | — | `name, oracle_id, salt, salt_rank` |
| `GET /decklists` | `commander` (key), `since` (YYYY-MM-DD, `deck_date >=`; undated decks never match), `limit` 20/100, `offset` | `total, limit, offset, decklists[deck]` |
| `GET /decklists/{id}` | — | one `deck` |
| `GET /precons` | `limit` 20/100, `offset` | `total, precons[{id, name, set_code, release_date, commanders[{name,oracle_id}], cards[{name, oracle_id, qty}]}]` (sorted by release date, then name) |
| `GET /combos` | `card` (required), `limit` 20/100, `offset` | `card{name,oracle_id}, total, combos[{combo_id, identity, popularity, bracket_tag, description, mana_needed, produces[], cards[{name,oracle_id}]}]` (popularity desc, nulls last) |
| `GET /export/commander-cards.jsonl` (`.jsonl.gz`) | `If-None-Match` / `If-Modified-Since`; `Range` + `If-Range` | pre-built file; `ETag`, `Last-Modified`, `X-Data-As-Of`, `Accept-Ranges: bytes`; 304 when unchanged; one byte range per request → 206 with `Content-Range` (416 if unsatisfiable; a multi-range or a stale `If-Range` gets the full 200), so downloads can resume |
| `GET /export/decklists.jsonl.gz` | same | pre-built file (gzip only) |

`deck` = `{id, source, commanders[{name,oracle_id}], partner_candidates[…], companion{name,oracle_id}|null, companion_reason?, size, size_kind (cards|distinct_names), qty_complete, date, date_kind (updated|created|estimated_id|estimated_card_release|null), fetched_at, cards[{name, oracle_id, qty, qty_reason?}]}`.

`summary` (from our decks plus the card data) = `{land_count_mean, land_count_stdev,
land_count_decks, land_count_excluded_decks, land_count_method, nonbasic_land_count_mean,
nonland_mana_value_mean, nonland_mana_value_stdev, cmc_histogram{"0".."6","7+"}, curve_decks,
curve_excluded_decks, reason}`. The shape is the same below the minimum deck count: the
values are `null`/0 and `reason` says why.

- **Land counts** are exact when quantities are recorded. Until then the basics are
  **inferred** as 100 minus the non-basic cards (commanders included), but only for lists that
  are plausibly a complete deck:
  - with a basic present, the inferred basics must lie between the number of distinct basic
    names and 40;
  - with no basic, the list must hold exactly 100 cards;
  - no multi-copy card may have an unknown quantity.

  Every other deck (partial lists, previews) is excluded and counted in
  `land_count_excluded_decks`. `land_count_method` is exact, inferred or mixed.
- **Mana values** cover every *copy* of every nonland card (front face not a land): the
  recorded qty, or 1 for a singleton-rule card. A deck with a multi-copy nonland card of
  unknown quantity is left out of the curve and counted in `curve_excluded_decks`. The stdev is
  the population stdev, and `cmc_histogram` is the mean number of nonland cards per deck at each
  mana value.

Per-commander results are cached per process (the 128 most recent keys, cleared by
`/admin/reload`), so paging through a large commander does not rescan it.

**Similarity** = the cosine between commanders' vectors, `v[card] = max(0, corpus_synergy)`
over each commander's 200 highest-synergy cards (commander cards excluded). Only commanders
with `deck_count ≥ DECKDOCTOR_SYNERGY_MIN_DECKS` take part; the top 25 neighbours are kept. The
weekly export job pre-computes it into `commander-similar.json`.

### Bulk exports

`python -m app.v1_simmander.export [--out-dir DIR] [--only commander-cards|decklists]` (run from
`backend/`; the unit is `deploy/systemd/deckdoctor-export.{service,timer}`, Sundays 06:45)
writes into `DECKDOCTOR_EXPORT_DIR` (default `/var/lib/deck-doctor/exports/`, dir 0750, files
0640). It reads Postgres only, and it publishes **one consistent generation**:

1. It refuses to start if the card catalog has fewer than 10,000 names (a missing or
   half-promoted `cards.json`). The unit also runs the api unit's `card_update recover
   --files-only` precondition first.
2. It writes every file into a private staging dir (temp file, fsync, rename).
3. It re-reads each staged file to check that its header `count` matches its lines, that
   `.jsonl` and `.jsonl.gz` match, and that the similarity index matches the commander file.
4. It checks that no table it read (`corpus_*`, `edhrec_*`) was recreated by
   `load_to_postgres` while it ran, using the tables' oids.
5. Only then does it rename the files into place.

A reload during the build triggers one full rebuild with a fresh context. Any failure leaves
the previous generation untouched and exits non-zero, which fires the OnFailure alert.
**Line 1** of each file is a header
`{"schema_version":1, "kind":"commander-cards"|"decklists", "data_as_of", "count", "built_at",
…}`, and `count` is the number of lines that follow. In `commander-cards`, each line is the
`/commanders/{key}/cards` payload for **all** cards (`limit: null`), with `summary` and the top
10 `similar`. Its `edhrec` objects appear only if the switch was on at build time
(`edhrec_included` in the header); a file built with them is not served while the switch is
off. In `decklists`, each line is one `deck` object, ordered by `id`.

Measured on legion against a synthetic corpus of 118,000 decks, 3,000 commanders and 9.57M card
rows: the global baseline takes 0.5 s, once per process. An uncached `/commanders/{key}/cards`
request takes 5 ms (17 decks), 28 ms (301 decks) or 0.43 s (5,668 decks, the largest); a
cached one takes under 1 ms. A decklists page takes about 10 ms. The full export build,
including verification, takes 132 s: commander-cards 49 s, 553 MB raw / 76 MB gz; decklists
75 s, 290 MB gz. The builder's peak working set is 310 MB.

### Example

```bash
T=…   # your token (never commit it, never put it in a URL)
B=https://simmander.app/deck-doctor/api/v1/simmander
curl -s -H "Authorization: Bearer $T" "$B/freshness"
curl -s -H "Authorization: Bearer $T" "$B/commanders?min_decks=10&limit=50"
curl -s -H "Authorization: Bearer $T" "$B/commanders/<oracle_id>/cards?min_inclusion=5&limit=200"
curl -s -H "Authorization: Bearer $T" "$B/commanders/<oracle_id_a>+<oracle_id_b>/cards"
curl -s -H "Authorization: Bearer $T" "$B/decklists?commander=<oracle_id>&since=2026-11-01"
curl -s -H "Authorization: Bearer $T" -H 'If-None-Match: "<etag from last pull>"' \
     -o commander-cards.jsonl.gz -w '%{http_code}\n' "$B/export/commander-cards.jsonl.gz"
```

Environment: `DECKDOCTOR_API_TOKENS` (secret), `DECKDOCTOR_SERVE_EDHREC` (on|off),
`DECKDOCTOR_API_RATE_PER_MIN`, `DECKDOCTOR_API_IP_RATE_PER_MIN`,
`DECKDOCTOR_API_AUTH_FAIL_PER_MIN`, `DECKDOCTOR_SYNERGY_MIN_DECKS`,
`DECKDOCTOR_API_STATEMENT_TIMEOUT_MS` (default 15000), `DECKDOCTOR_EXPORT_DIR`,
`DECKDOCTOR_PRECONS_PATH`, `CARD_UPDATE_STATE` (path to `card-data/state.json`; it supplies
`freshness.datasets.cards`, which is null while unset).
