#!/usr/bin/env bash
# One-time DEEP crawl to front-load the corpus toward ~50k decks.
#
# Scrape + load ONLY — no score rebuild and no Postgres push. The nightly
# deckdoctor-refresh job (or a manual trigger) does the heavy rebuild → push →
# reload once, after this has bulked up the corpus. Keeping the two separate is
# what makes a big crawl cheap: we pay the O(corpus^2) rebuild a single time.
#
# PERMISSION GATE (2026-11-25): the scraper refuses any host with no permission
# grant on file (tools/scrape_decklists/permissions.json). We work with each site
# individually instead of relying on robots.txt: for testing and development only,
# robots.txt is ignored and will be respected in the future
# (docs/robots-policy-2026-11-25.md). EDHREC, Archidekt and Moxfield are not walked
# here; their old steps were removed and runner.py refuses them without a grant.
# See docs/plans/2026-11-24-edhrec-compliance.md.
#
# Deckstats, AetherHub and ManaStack have NOT been contacted yet (paused) — do not
# run them until we have talked to them.
#
# Detached run (survives SSH/logout, journaled):
#   systemd-run --unit=ddr-frontload --uid=simmander -p WorkingDirectory=/opt/deck-doctor \
#     /opt/deck-doctor/deploy/frontload_scrape.sh
#   journalctl -u ddr-frontload -f
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
PY=.venv/bin/python

# TappedOut transport (nodriver + real Chrome). On datacenter IPs the challenge is
# the interactive "Verify you are human" checkbox; runner.py clicks the label inside
# the Turnstile iframe automatically. Verified 2026-11-28: the click is accepted only
# in a HEADED Chrome (headless Chrome's click is ignored), so run under xvfb-run.
# Use the persistent profile so a human-cleared cf_clearance cookie is reused.
export DECKDOCTOR_TAPPEDOUT_USER_DATA_DIR="${DECKDOCTOR_TAPPEDOUT_USER_DATA_DIR:-/var/lib/deck-doctor/tappedout-profile}"
export DECKDOCTOR_TAPPEDOUT_HEADLESS="${DECKDOCTOR_TAPPEDOUT_HEADLESS:-0}"
if [ "$DECKDOCTOR_TAPPEDOUT_HEADLESS" = "1" ]; then
    SCRAPE_XVFB=()
else
    SCRAPE_XVFB=(xvfb-run -a --auto-servernum)
fi
# Outbound-IP rotation fallback ladder (egress.py): ladder JSON + creds under
# /var/lib/deck-doctor/ (simmander 0600), sourced if present.
EGRESS_ENV=/var/lib/deck-doctor/egress.env
if [ -f "$EGRESS_ENV" ]; then
    set -a; . "$EGRESS_ENV"; set +a
fi
EGRESS_CFG=/var/lib/deck-doctor/egress.json
if [ -f "$EGRESS_CFG" ]; then
    export SCRAPE_EGRESS_CONFIG="$EGRESS_CFG"
fi
# Courtesy rates hold ACROSS processes too (a manual run cannot overlap the nightly timer):
# runner.py's per-site limiter (tools/scrape_decklists/ratelimit.py) is always on.

log() { echo "[frontload $(date -u +%H:%M:%S)] $*"; }
sqlite_decks() { "$PY" - <<'PY' 2>/dev/null || echo "?"
import sqlite3
try:
    print(sqlite3.connect("data/decks.sqlite").execute("SELECT count(*) FROM decks").fetchone()[0])
except Exception:
    print("?")
PY
}

log "START — corpus(sqlite) before: $(sqlite_decks)"

# 1. Deep recent walks (date-ordered; finite — they saturate and stop).
#    Only sites with a permission grant on file (docs/robots-policy-2026-11-25.md).
#    Deckstats/AetherHub/ManaStack are not contacted yet — stay paused.
for src in tappedout; do
  log "recent: $src (max 2000)"
  "${SCRAPE_XVFB[@]}" "$PY" tools/scrape_decklists/runner.py recent \
      --recent-source "$src" --max 2000 --saturate-pages 12 --batch frontload \
    || log "recent $src failed (continuing)"
done

# 2. (paused 2026-11-24) The EDHREC commander-breadth "seeds" pass is disabled — run it only
#    with a permission grant from EDHREC on file (we contact each site individually;
#    docs/robots-policy-2026-11-25.md).

# 3. Fold everything into the corpus DBs (idempotent). No rebuild/push here.
log "load_corpus"
"$PY" tools/scrape_decklists/load_corpus.py || log "load_corpus FAILED"

log "DONE — corpus(sqlite) after: $(sqlite_decks)  (run the nightly refresh, or trigger deckdoctor-refresh.service, to rebuild+push+reload)"


