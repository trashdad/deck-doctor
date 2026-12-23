# Deploying Deck Doctor at simmander.app/deck-doctor

Deck Doctor is path-hosted **alongside** the price tracker on the tracker VPS (**simtrack**).
The tracker keeps serving `/`; Deck Doctor serves `/deck-doctor`.

```
simmander.app/                -> tracker            (not ours — don't touch)
simmander.app/deck-doctor      -> deckdoctor-web     Next.js standalone, 127.0.0.1:3001
simmander.app/deck-doctor/api  -> deckdoctor-api     FastAPI/uvicorn,     127.0.0.1:8002
```

**The nginx blocks live in the tracker repo** (`simmander-tracker/nginx/nginx.conf`, applied by
the tracker's auto-deploy). They already route the paths above and return **403 for
`/deck-doctor/api/admin/`**. `deploy/nginx-deckdoctor.conf` here is reference only.

## Production layout (simtrack, as of 2026-10-04)

| Thing | Where |
|---|---|
| SSH | `ssh trashdad@simtrack` (Tailscale SSH, passwordless `sudo -n`). Run remote commands from `cd /tmp`. |
| Checkout | `/opt/deck-doctor` (owner `simmander`, **detached HEAD** at the deployed sha). Run git as the owner: `sudo -u simmander git -C /opt/deck-doctor …` (as trashdad it fails with "dubious ownership"). |
| Python | `/opt/deck-doctor/.venv` (Python 3.10) |
| Web releases | `/opt/deck-doctor/releases/web-<sha>-<ts>/` (standalone server + `.next/static` + `public/`); `releases/current` → the live one |
| Database | Postgres 14 on the box, DB `deckdoctor` (role `deckdoctor`). ~85.6k corpus decks. |
| Units | `deckdoctor-api`, `deckdoctor-web`, `deckdoctor-refresh.timer` (04:30 UTC), `deckdoctor-backup.timer` (03:30 UTC) |
| Secrets | `/etc/deck-doctor/secrets.env` (root 0600: `DATABASE_URL`, `SIMMANDER_JWT_SECRET`) via `EnvironmentFile=` in api/refresh/backup; `/etc/deck-doctor/restic.env` (root 0400). Unit files hold **no** secrets. Never commit, cat or echo them. |
| Alerts | `OnFailure=simmander-alert@%n.service` on all four units → the tracker's pager (ntfy topic `simmander-watchdog`) |
| Combo catalogs | `/var/lib/deck-doctor/combo-catalogs/{combo_catalog.json,known_combos.json}` (root:simmander 0640), from the simmander repo |
| Unit backups | `/var/backups/deck-doctor/` (root 0700; copies of units before they were edited) |

## Deploy (the normal path)

Pushing to `main` does **not** deploy. On simtrack:

```bash
cd /tmp
sudo /opt/deck-doctor/deploy/deploy.sh            # deploy origin/main
sudo /opt/deck-doctor/deploy/deploy.sh <ref>      # a branch / tag / sha
sudo /opt/deck-doctor/deploy/deploy.sh --force    # rebuild + reinstall even if already there
```

What it does (`deploy/deploy.sh`):
1. refuses if another deploy holds the lock or **`deckdoctor-refresh` is running**;
2. `git fetch` + **detached checkout** of the ref (as `simmander`);
3. `pip install -r backend/requirements.txt` — only if it changed;
4. `npm ci` — only if `package*.json` changed; then `next build`;
5. assembles an **immutable release**: copies `.next/standalone`, `.next/static` and `public/`
   into `releases/web-<sha>-<ts>/` and flips `releases/current` (atomic `mv -T`). `next build`
   wipes `frontend/.next`, so the web unit must never serve from there;
6. restarts `deckdoctor-api` + `deckdoctor-web` and health-checks `http://127.0.0.1:8002/health`,
   `http://127.0.0.1:3001/deck-doctor`, one hashed `_next/static` chunk and `golden-axe.svg`;
7. **on any failure after the checkout, rolls back**: previous commit + previous release (no
   rebuild), restart, re-check, exit 1. Keeps the newest 3 releases (+ current and previous).

Typical run: ~45 s with `npm ci`, ~30 s without; the API is unavailable for ~5–10 s while it
reloads its in-memory store. Manual rollback to any earlier commit = `deploy.sh <old-sha>`.

Then verify from outside:
```bash
curl -s  https://simmander.app/deck-doctor/api/health        # 200, card/EDHREC/spellbook counts
curl -sI https://simmander.app/deck-doctor                    # 200
curl -sI https://simmander.app/deck-doctor/golden-axe.svg     # 200 (public/ is in the release)
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://simmander.app/deck-doctor/api/admin/reload  # 403
# on simtrack: the nightly refresh's reload path (loopback, no proxy headers) must still work
curl -s -X POST http://127.0.0.1:8002/admin/reload            # 200
```
Cloudflare blocks default script user-agents (`error code: 1010`); send a browser-like UA
when scripting against the public URL.

## Secrets

Since 2026-10-05 no unit file contains a secret. `deckdoctor-api`, `-refresh` and `-backup` read
`EnvironmentFile=/etc/deck-doctor/secrets.env` (systemd reads it as root before dropping to
`simmander`; the web unit needs no secrets). Format — single-quote values so systemd takes them
literally:

```
DATABASE_URL='postgresql://deckdoctor:<password>@127.0.0.1:5432/deckdoctor'
SIMMANDER_JWT_SECRET='<the tracker backend/config.ini [auth] secret_key>'
```

Check without revealing: `sudo test -s /etc/deck-doctor/secrets.env && sudo grep -c '^[A-Z_]*=' /etc/deck-doctor/secrets.env`
(→ 2) and `systemctl show deckdoctor-api -p Environment` (must not list either variable). After
editing: `sudo systemctl restart deckdoctor-api` (refresh/backup pick it up on their next run).

## Failure alerts

All four units carry `OnFailure=simmander-alert@%n.service` — the tracker's generic unit-failure
pager (`simmander-tracker/docs/systemd/simmander-alert@.service` → `backend.healing.notify`): ntfy
topic `simmander-watchdog` always, plus Discord/Telegram/email unless muted, throttled to one
page per unit per hour. Tested 2026-10-05 with a throwaway failing unit (`ntfy=ok`). The handler
runs as `simmander`, which cannot read other units' journals, so the page may say "(no output
captured)" — look with `sudo journalctl -u <unit>`. If the tracker ever drops that template,
systemd only logs a missing OnFailure= target; the units themselves are unaffected.

## First-time setup on a new box

1. Node 20, Python 3.10+, Postgres. `git clone https://github.com/trashdad/deck-doctor /opt/deck-doctor`
   (owner `simmander`), `python3 -m venv /opt/deck-doctor/.venv`,
   `.venv/bin/pip install -r backend/requirements.txt`.
2. Database: `CREATE ROLE deckdoctor LOGIN PASSWORD '…'; CREATE DATABASE deckdoctor OWNER deckdoctor;`
   then either restore a dump (same PG major or newer target:
   `pg_restore --no-owner --clean --if-exists -d deckdoctor <dump>`) or rsync the SQLite build
   artifacts into `data/` and run `tools/load_to_postgres.py --database-url …`.
   ⚠️ `load_to_postgres.py` defaults to `postgresql://deckdoctor:deckdoctor@localhost/deckdoctor`
   when `DATABASE_URL` is unset — always pass the URL explicitly on a box that hosts prod.
3. Units: copy `deploy/systemd/*` to `/etc/systemd/system/`, create `/etc/deck-doctor/secrets.env`
   (see Secrets) and the combo catalogs (see below), then
   bootstrap `releases/current` once (build the frontend, then
   `cp -a frontend/.next/standalone releases/web-init && cp -a frontend/.next/static releases/web-init/.next/static && cp -a frontend/public releases/web-init/public && ln -s web-init releases/current`),
   `systemctl daemon-reload && systemctl enable --now deckdoctor-api deckdoctor-web deckdoctor-refresh.timer deckdoctor-backup.timer deckdoctor-cardupdate.timer`
   (run `card_update init` first — see "New card sets").
   After that, always use `deploy.sh`.
4. nginx: add the blocks from `deploy/nginx-deckdoctor.conf` to the tracker's server block **via
   the tracker repo** (`nginx/nginx.conf`).

## Nightly data refresh (`deckdoctor-refresh`, 04:30 UTC)

`deploy/refresh_corpus.sh`: scrape (newest-first per source + a commander-breadth pass) →
`load_corpus` → `build_relationships` → `build_cooccurrence` → `build_similar_decks` →
`load_to_postgres` → `POST localhost:8002/admin/reload` (allowed: loopback, no proxy headers); the
last five steps
are `deploy/rebuild_and_reload.sh`, shared with the card-update pipeline. Logs:
`journalctl -u deckdoctor-refresh`. It runs code from `/opt/deck-doctor`, which is why deploys
refuse to run while it is active; it waits (up to 2 h, then fails) for the shared data lock.

`build_similar_decks` writes `similar_deck_index`, the real decks "Fits your deck" compares with.
The table is optional: if the step fails the run logs a WARNING and goes on with the last one, and
without the table "Fits your deck", and Core for a commander without an EDHREC page, do without
(README §4). `/health` says which: `similar_decks.status` is
`on`, `no table`, `unreadable`, `numpy missing`, or `off`. To switch it off, set
`DECKDOCTOR_SIMILAR_DECKS=off` in the API's environment and restart it (default: on).

### EDHREC stats crawl + deck-date backfill (`deckdoctor-edhrec-crawl`, 22:30 UTC)

`deploy/systemd/deckdoctor-edhrec-crawl.{service,timer}` runs four bounded
`tools/scrape_decklists/runner.py` steps in order (any failure stops the run and pages):
`edhrec-salt` (Top-100 saltiest list, 1 request) → `edhrec-commanders --from-corpus 300
--max-minutes 20` (commander pages: extended card fields + per-commander stats) →
`edhrec-cards --max-minutes 140` (per-card num_decks / salt, most-played cards first, each
card refreshed after 30 days) → `backfill-dates --max-requests 10` (Archidekt `createdAt`
for undated decks we hold). It only **appends JSONL** to `data/decklists/`; the 04:30
refresh's `load_corpus` folds it into SQLite (new tables `edhrec_card_stats`,
`edhrec_commander_stats`, `edhrec_meta`, `corpus_meta`; new columns on `edhrec_metrics` and
`decks`) and pushes it to Postgres. Install: copy both files to `/etc/systemd/system/`,
`systemctl daemon-reload && systemctl enable --now deckdoctor-edhrec-crawl.timer`. Start one
now: `sudo systemctl start deckdoctor-edhrec-crawl`; logs: `journalctl -u deckdoctor-edhrec-crawl`.

- **Permission gate.** `runner.py` sends a request only to a host with a well-formed written
  grant in `permissions.json` (host, granted_by, date, evidence, finite `min_interval_s`;
  optional `allowed_path_prefixes` list, `user_agent`); a malformed grant is rejected with an
  error, i.e. no access. Redirects are never followed automatically: each hop must stay https
  on the same granted site and passes the same gate (grant, path scope, its own slot); at
  most 3 hops. Bodies are capped at 16 MB / 120 s.
- **Rate.** Written grants: EDHREC 1 request / 6 s, Archidekt 1 / 20 s. ONE per-site limiter,
  always on, shared by all scraper processes on the box (`data/.ratelimit/<site>.{lock,last}`,
  flock; override `DECKDOCTOR_RATELIMIT_DIR`; keyed by the granted site, so json.edhrec.com and
  edhrec.com share one budget). A slot is claimed under the lock right before the request is
  sent (a late-waking process re-checks), on the boot-id-tagged monotonic clock; a corrupt or
  impossible state waits a full gap (fail closed). The card crawl and the backfill wait a
  **random 6–60 s** between requests (owner rule 2026-11-28; Archidekt 20–60 s; never below the
  grant), mean ~33 s ≈ 110 requests/hour ≈ 255 cards a night; the salt list and commander pages
  use the plain 6 s. ~170 min in all, hard stop after 200 min (02:00 at the latest).
- **Overlap.** The timer has no `Persistent=` (a missed night is skipped, never started late
  beside the 02:30/03:30/04:30 jobs). Each step runs under `flock -w 900 data/.pipeline.lock`
  (the lock refresh, card update, backup and `deploy.sh` use): it waits up to 15 min for a
  running job, then fails and pages. `deploy.sh` refuses while any of deckdoctor-refresh /
  -cardupdate / -edhrec-crawl / -export is `activating|active|deactivating|reloading` (read
  from `systemctl show -p ActiveState`: `is-active` misses a running oneshot) or unreadable.
- **State** (resumable, per item; one run per mode, lock `.crawl_<mode>.lock`):
  `data/decklists/.edhrec_cards_state.json`, `.edhrec_commanders_state.json`,
  `.backfill_dates_state.json`. A missing page (HTTP 404, or json.edhrec.com's exact S3
  `AccessDenied` answer on a card/commander page) is remembered for the refresh window (also
  for the backfill). Any other 403, any 429, a refused redirect, 25 "missing" in a row, or 5
  consecutive errors (incl. a 200 answer without the expected data) stop the step, exit 1.
- **Deck dates** (`decks.deck_date` / `deck_date_kind` / `deck_fetched_at`): real dates from
  Archidekt (`updatedAt` → 'updated', `createdAt` → 'created') and EDHREC deckpreview
  `savedate` ('updated'); for the rest `load_corpus` computes estimates on every load —
  Archidekt by deck id ('estimated_id', only with ≥ 20 known `createdAt` anchors) and other
  sources by the newest FIRST-printing date among their cards ('estimated_card_release', from
  cards.json `first_released_at`, written by `scoring/prep_cards.py`): a LOWER bound, biased
  early (a 2026 deck of old cards dates to its newest card's debut). A cards.json built before
  that field falls back to the kept print's `released_at` (a staple's latest reprint), which
  can land later than the real date. Estimates never replace a real date.
- `load_corpus.py --cards` defaults to `$SIMMANDER_CARDS` (set to the live
  `card-data/current/cards.json` in the refresh and crawl units) or `data/cards.json`; it exits
  2 if that file is missing. EDHREC names are matched onto its oracle names, unmatched ones
  kept and counted.

### TappedOut scraping (nodriver + Chrome)

The TappedOut source fetches through a real Chrome driven by `nodriver`
(`tools/scrape_decklists/runner.py`). Its Cloudflare challenge is interactive on
simtrack's datacenter IP — the "Verify you are human" checkbox — and the runner
**clicks the label inside the Turnstile iframe automatically** (trusted CDP mouse
events via frame traversal). Verified 2026-11-28 on simtrack: the click is
accepted **only in a headed Chrome** (headless Chrome's click is ignored by
Turnstile), so `refresh_corpus.sh` runs the TappedOut walk under
`xvfb-run -a --auto-servernum`. The refresh unit needs:

- Chrome installed (nodriver finds it), `xvfb` + `xvfb-run` installed, and the scraper
  requirements installed in the venv: `pip install -r tools/scrape_decklists/requirements.txt`
  (pins `websockets>=14,<16`).
- `DECKDOCTOR_TAPPEDOUT_USER_DATA_DIR=/var/lib/deck-doctor/tappedout-profile`
  (simmander-owned; set by default in `refresh_corpus.sh`) — a persistent Chrome profile.
  If the challenge ever escalates to an image puzzle, open the profile once by hand
  (xvfb + VNC) and solve it: the `cf_clearance` cookie is then reused by every later run.
- `DECKDOCTOR_TAPPEDOUT_HEADLESS=0` (default) — the headed-under-xvfb mode the click works in;
  set it to `1` only if the challenge behaviour ever changes.

One TappedOut request per 30 s (`permissions.json` grant) — the walk is slow on purpose.
The courtesy rate holds even when a manual run overlaps the timer: the shared per-site
limiter above is always on (the earlier `DECKDOCTOR_SCRAPE_CROSS_PROCESS_THROTTLE` switch and
its `data/decklists/.throttle_*` files are gone). The cap is applied per page navigation;
Chrome loads that page's own subresources (scripts, images, the Cloudflare challenge) as part
of the one page view without separate gating — whether TappedOut's grant counts pages or
individual HTTP requests is not settled in the evidence on file.

#### Keeping TappedOut working (2026-12-01)

Measured on simtrack 2026-12-01: every lane (VPS IP, Mullvad, callisto, tower) gets the
"Verify you are human" checkbox on every new session — the stored `cf_clearance` cookie did
not skip it, even on the same lane a minute later — and a single attempt sometimes never
clears (callisto: pass, then a 60 s timeout a minute later, then tower passed). So the
runner does not rely on any one lane or on the cookie:

- **Retry on another IP:** a page whose load fails at the transport level (Chrome network
  error, Cloudflare not cleared, blank page) is retried up to `_TAPPEDOUT_ATTEMPTS` (3)
  times, each in a fresh Chrome session on a different credential-free egress. Each
  attempt claims its own 30 s courtesy slot. A page that loaded but lacks what we asked
  for (e.g. a deleted deck) is NOT retried and does not count against the egress.
- **One Chrome at a time:** a restart marks the old session as closing (queued jobs fail
  at once and are retried on the new session) and waits up to 90 s for the page in
  flight before a new Chrome starts.
- **Fail loud:** Chrome's error page, a challenge page from the cloudscraper fallback, a
  listing page that never shows a deck link, and a page on which every deck fetch failed
  all make the walk fail (`recent` exits 1) instead of reading as "0 decks, exhausted".
- **Alert:** `refresh_corpus.sh` counts consecutive failures per source in
  `data/.source_health/<source>`. After `ALERT_AFTER` (2) failed runs in a row the
  refresh finishes the whole cycle (load, rebuild, reload) and then exits 2, so
  `OnFailure=simmander-alert@` fires. One success resets the count.

### Outbound IP rotation (Mullvad/Tailscale + IPRoyal — fallback ladder)

`tools/scrape_decklists/egress.py` rotates which outbound IP carries each scheduled
scraper request, so an IP ban shows up in the logs as "this egress 403s / errors"
instead of a mystery. **Rotation never adds requests or raises the granted rate** —
the per-host limiter above still gates every request; rotation only picks the path.

Owner's priority ladder (lowest `priority` wins; a tier serves traffic only while it
has a healthy, non-cooling entry — deeper tiers are fallbacks):

| Tier | Priority | Egress | Status |
|---|---|---|---|
| primary | 1 | Mullvad CHI / LAX / MIA / DAL — `socks5h://127.0.0.1:1058` … `:1061` | ✅ live since 2026-12-01. These are **simmander-tracker's** `ts-proxy@us-{chi-wg-301,lax-wg-001,mia-wg-002,dal-wg-001}.service` units (one userspace `tailscaled` per Mullvad exit node; `simmander-tracker/deploy/proxy-pool/`). Deck Doctor only uses them — if the tracker removes a lane, that entry goes unhealthy and the ladder drops a tier. |
| secondary | 2 | internal tailnet endpoints — callisto (home IP) and tower | ✅ live via `deploy/systemd/deckdoctor-egress-{callisto,tower}.service` (`ssh -D` dynamic SOCKS on 127.0.0.1:1056/1057; tailscaled's own socks is tailnet-only, so `-L` doesn't work) |
| tertiary | 3 | IPRoyal Mobile, sticky, via chimera — `http://100.100.2.7:8804` | ✅ live (fallback) since 2026-12-01. The `chimera-egress-mobile-sticky` gost container (`simmander-hub/infra/chimera-scrape/`) holds the IPRoyal login, so this lane needs no credentials here; it keeps one exit IP for 30 min. |
| quaternary | 4 | IPRoyal Residential, sticky, via chimera — `http://100.100.2.7:8803` | ✅ live (fallback), `chimera-egress-residential-sticky` gost container, one exit IP for 30 min. |
| — | ∞ | direct (host's own IP) | built-in last resort when every tier is down |

- Roster: `/var/lib/deck-doctor/egress.json` (simmander 0600; exported as
  `SCRAPE_EGRESS_CONFIG` by the refresh scripts). Previous ladders kept as
  `egress.json.bak-20261201` and `egress.json.bak-pre-sticky-20261201` (rotating
  chimera lanes). Template: `tools/scrape_decklists/egress.example.json`.
  Without the file, IPRoyal env credentials (if present) build tiers 3+4; with neither,
  only `direct`.
- `127.0.0.1:1055` (`ts-proxy@tower`) has **no egress** (measured 2026-11-27 and
  2026-12-01) — it is not in the ladder; tower is reached through 1057 instead.
- **TappedOut (Chrome) gets only credential-free lanes** (`egress.pick(no_auth=True)`):
  Chrome's `--proxy-server` cannot send a username/password, and anything on Chrome's
  command line is readable by every user via `ps`. The runner also rewrites
  `socks5h://` to `socks5://` for Chrome (Chrome rejects `socks5h` with
  `ERR_NO_SUPPORTED_PROXIES`; its `socks5` already resolves DNS on the proxy).
  Verified 2026-12-01: Mullvad CHI and DAL each cleared the Cloudflare check and
  returned a 20-deck listing. Chimera's original IPRoyal lanes (`:8801` residential,
  `:8802` mobile) give a new IP per connection and did **not** clear the check in
  Chrome (Cloudflare binds a passed check to the IP that passed it), so they are no
  longer in this ladder; they stay on chimera for the tracker. The sticky lanes
  (`:8803`/`:8804`, IPRoyal `_session-<id>_lifetime-30m`) held one IP over 4 requests
  each and both cleared the check and returned decks in Chrome on 2026-12-01. When a
  sticky session's 30 min run out mid-walk the IP changes; the next page then fails
  and the retry starts a fresh Chrome that passes the check again. The residential
  lane can change IP sooner (seen once 2026-12-01: new IP after ~25 min, presumably
  the home peer went offline); the mobile lane held one IP over the same window.
- `socks5h` resolves DNS at the far end. Needs `PySocks`
  (in `tools/scrape_decklists/requirements.txt`).
- Health: 3 consecutive transport errors bench an egress for 60 s (the ladder drops to
  the next tier); a 403/429 cools it for that site for 600 s; if every egress is down,
  `direct` is the last resort. Each run ends with a `[egress] rotation summary` tally.
- Credentials: none are needed by the current ladder. `/var/lib/deck-doctor/egress.env`
  (simmander:simmander 0600, the hub's `IPROYAL_EGRESS_*` / `IPROYAL_MOBILE_*` values) is
  still sourced by `refresh_corpus.sh` / `frontload_scrape.sh` if present, but only
  `"type": "iproyal"` entries would use it. Never commit credentials.

### Combo catalogs

`build_relationships` only produces *asserted* combos (`engines.asserted_combo`, the
`card_relationships.combo` axis) when the refresh unit's `COMBO_CATALOG` / `KNOWN_COMBOS` point at
the catalogs. They are **shared data owned by the simmander repo** (`data/combo_catalog.json`,
`data/known_combos.json`; the hub will later own the contract) and are copied to
`/var/lib/deck-doctor/combo-catalogs/` (root:simmander 0640). Refresh them by hand when the
simmander repo changes them:

```bash
scp C:/simmander/simmander/data/{combo_catalog.json,known_combos.json} trashdad@simtrack:/tmp/
ssh trashdad@simtrack 'cd /tmp && for f in combo_catalog.json known_combos.json; do sudo install -m 640 -o root -g simmander /tmp/$f /var/lib/deck-doctor/combo-catalogs/$f; rm /tmp/$f; done'
```

From June to 2026-10-05 the VPS had none, so prod had 0 asserted combos (Commander Spellbook's
88k combos were unaffected). A missing configured catalog is now logged as a WARNING by
`refresh_corpus.sh`.

## New card sets (automated: `deckdoctor-cardupdate`, 02:30 UTC)

`tools/card_update` (details: `tools/card_update/README.md`) runs daily on simtrack with no
human step: check Scryfall bulk data + the MTGish HEAD commit → download → `prep_cards
--keep-ids-from` live → land enrichment → candidate `scores.sqlite` (build_store,
build_semantics, build_fingerprints) → quality gates → promote (backup snapshot, then atomic
replace) → `deploy/rebuild_and_reload.sh` → `/health` card count. Gate violations keep the
old data; promotion is a transaction (marker in `card-data/state.json`) that is reverted
automatically if anything fails before rebuild + health pass. Both exit 1 and page via
`OnFailure`. Live card files are untracked in `/opt/deck-doctor/card-data/current/`
(`SIMMANDER_CARDS`, `SIMMANDER_LAND_META`); the tracked `data/cards.json` and
`backend/data/land_meta.json` are only the seed. One lock (`data/.pipeline.lock`) serialises
it with `deckdoctor-refresh` and `deckdoctor-backup` (both wait, bounded, then fail);
`deploy.sh` takes the lock (refusing if a job holds it) and holds it for the whole deploy.
`deckdoctor-api` runs `card_update recover --files-only` as `ExecStartPre`, so after a crash
it never starts on a half-promoted card layer.

One-time install (as `simmander` in `/opt/deck-doctor`, before installing the new api unit):
```bash
PYTHONPATH=tools .venv/bin/python -m card_update init --mtgish-sha 153451e44d88baabfeb9902092032c328f4d5416 --baseline-from-store
sudo cp deploy/systemd/deckdoctor-{api,cardupdate}.service deploy/systemd/deckdoctor-cardupdate.timer /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl restart deckdoctor-api && sudo systemctl enable --now deckdoctor-cardupdate.timer
```

Manual override (as `simmander`, `cd /opt/deck-doctor`, prefix `PYTHONPATH=tools .venv/bin/python -m card_update`):
`status` · `check` · `run --dry-run` · `run --no-promote` · `run --resume <run-id>` ·
`recover` · `rollback [--to <release-id>]` · `gc`. (`--baseline-from-store` above: the prod
store's scoring code is not recorded, so the first run reports IER drift as a warning instead
of blocking; see tools/card_update/README.md.) Start a run now: `sudo systemctl start deckdoctor-cardupdate`.

Logs: `journalctl -u deckdoctor-cardupdate`, per run `card-data/logs/<run-id>.log`, per-stage
record `card-data/runs/<run-id>/manifest.json`; state in `card-data/state.json`.

## Backups (`deckdoctor-backup`, 03:30 UTC)

`deploy/backup.sh` (runs as root) writes independent copies; the unit fails if any fails:

| Copy | How | Retention |
|---|---|---|
| **tower** (on-site NAS) `root@tower:/mnt/user/backups/deck-doctor/` | `tools/backup_db.py` as `simmander` (its SSH key is authorized on tower): `pg_dump -Fc` → scp, host-tagged file names | newest 14 per host (pruned by the script) |
| **chimera** and **jupiter** (off-site, one per env file in `RESTIC_ENV`) restic repo `rest:http://<host>:8000/simmander/deck-doctor` | `pg_dump -Fc -Z0` as `postgres` (peer auth) streamed by `restic backup --stdin-from-command` (a failed dump never becomes a snapshot); tags `pg nightly`, host `simtrack` | append-only rest-servers: **no forget/prune from simtrack** — each server prunes itself (simmander-hub `infra/rest-server`) |

`/etc/deck-doctor/restic-chimera.env` and `restic-jupiter.env` (root 0400) reuse the tracker's
rest-server login and repo password file (`/etc/restic/repo-password`) with their own repo path, so
the one password the owner already keeps for the tracker also opens Deck Doctor's repos.
callisto (the previous off-site copy) was retired on 2026-11-24 when its drive died.

Run one now / inspect:
```bash
sudo systemctl start deckdoctor-backup && journalctl -u deckdoctor-backup -n 30
sudo bash -c 'set -a; . /etc/deck-doctor/restic-chimera.env; set +a; restic snapshots'
sudo -u simmander ssh root@tower ls -la /mnt/user/backups/deck-doctor/
```
Restore:
```bash
# from tower
pg_restore --no-owner --clean --if-exists -d deckdoctor deckdoctor-<host>-<ts>.dump
# from chimera (or restic-jupiter.env)
sudo bash -c 'set -a; . /etc/deck-doctor/restic-chimera.env; set +a; restic dump latest /deckdoctor.dump' > deckdoctor.dump
pg_restore --no-owner --clean --if-exists -d deckdoctor deckdoctor.dump
```
History: the job failed on Postgres password auth from June until 2026-10-04, so tower only holds
two June dumps plus the October ones.

## Staging (how 2026-10-04's release was verified)

Copy prod data into a throwaway DB and run the candidate on spare loopback ports:
`pg_dump -Fc deckdoctor` → `createdb deckdoctor_verify` (own temp role) → `pg_restore`; check out
the candidate in `/opt/deck-doctor-staging` with a `.env` pointing `DATABASE_URL` at
`deckdoctor_verify`; run uvicorn on 127.0.0.1:8012 and the web release on :3011. For pytest use a
DB whose name ends in **`_test`** (e.g. `deckdoctor_test`, restored from the same dump): the
conftest guard refuses anything else, and always refuses `deckdoctor` (prod is local on simtrack)
unless `DECKDOCTOR_ALLOW_DESTRUCTIVE_TESTS=1` — never set that on simtrack. Drop the DBs, role and
directory afterwards.

## Alternative: containers

`deploy/compose.yaml` + the Dockerfiles run the full stack (see `deploy/README.md`). Production
does not use them.

