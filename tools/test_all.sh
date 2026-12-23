#!/usr/bin/env bash
# Run every Deck Doctor test suite and print one line per suite.
#
#   DATABASE_URL=postgresql://deckdoctor@127.0.0.1:55433/deckdoctor_main_test tools/test_all.sh
#   ... tools/test_all.sh --live        # also the browser tests against a real backend on :8001
#   ... tools/test_all.sh --no-browser  # Python suites + typecheck only
#
# DATABASE_URL must name a *_test database (backend/tests/conftest.py refuses anything else).
# Give every checkout/worktree its OWN test database: the backend tests rename the combo
# tables aside and back, so two runs sharing one database fail each other at random.
# Clone one with:  docker exec simmander-dev-pg psql -U postgres \
#                    -c "CREATE DATABASE <name>_test TEMPLATE deckdoctor_test OWNER deckdoctor"
#
# Suites that share nothing run side by side; backend and scoring both read the test
# database, so they run one after the other.
#
# Full logs are kept only for suites that fail (paths printed at the end). Exit 1 if any failed.
set -u
cd "$(dirname "$0")/.."
ROOT=$PWD
PY=${PY:-$ROOT/.venv/bin/python}
LIVE=0; BROWSER=1
for a in "$@"; do
  case $a in
    --live) LIVE=1 ;;
    --no-browser) BROWSER=0 ;;
    *) echo "unknown option $a" >&2; exit 2 ;;
  esac
done
: "${DATABASE_URL:?set DATABASE_URL to a *_test database (see the header of this script)}"
export DATABASE_URL
[ -x "$PY" ] || { echo "no Python at $PY: python3 -m venv .venv && .venv/bin/pip install -r backend/requirements.txt -r scoring/requirements.txt -r tools/scrape_decklists/requirements.txt pytest" >&2; exit 2; }

FAILED=$(mktemp "${TMPDIR:-/tmp}/deckdoctor-test-failed.XXXX")
API_PID=""
trap 'rm -f "$FAILED"; [ -n "$API_PID" ] && kill "$API_PID" 2>/dev/null' EXIT
trap 'kill $(jobs -p) 2>/dev/null; exit 130' INT TERM
run() {  # run <name> <dir> <command...>
  local name=$1 dir=$2; shift 2
  local log; log=$(mktemp "${TMPDIR:-/tmp}/deckdoctor-test-${name// /_}.XXXX.log")
  local status=PASS
  (cd "$dir" && "$@") >"$log" 2>&1 || status=FAIL
  local summary; summary=$(grep -aE "[0-9]+ (passed|failed)|error" "$log" | sed -E 's/\x1b\[[0-9;]*[A-Za-z]//g; s/^ +//' | tail -1)
  printf '%-18s %s  %s\n' "$name" "$status" "${summary:-$( [ $status = PASS ] && echo ok || echo "(see log)")}"
  if [ $status = FAIL ]; then echo "  $name: $log" >>"$FAILED"; else rm -f "$log"; fi
}

# The scraper tests wait out real pauses between requests, so they run as two halves.
mapfile -t SCRAPE < <(find tools/scrape_decklists/tests -name 'test_*.py' -o -name '*_test.py' | sort)
[ ${#SCRAPE[@]} -ge 2 ] || { echo "fewer than 2 scraper test files found" >&2; exit 2; }
HALF=$(( (${#SCRAPE[@]} + 1) / 2 ))        # never all of them: pytest without a path runs everything
PYT=(-m pytest -q -p no:cacheprovider)
{ run backend        backend  "$PY" "${PYT[@]}"
  run scoring        scoring  "$PY" "${PYT[@]}"; } &
run card_update      .        "$PY" "${PYT[@]}" tools/card_update/tests &
run "scrape 1 of 2"  .        "$PY" "${PYT[@]}" "${SCRAPE[@]:0:HALF}" &
run "scrape 2 of 2"  .        "$PY" "${PYT[@]}" "${SCRAPE[@]:HALF}" &
run eval             .        "$PY" "${PYT[@]}" tools/eval &
# The browser tests may start a dev server, which writes the types that tsc reads: tsc first.
{ run typecheck      frontend npx tsc --noEmit
  [ $BROWSER = 0 ] || run browser-mocked . npx playwright test --reporter=line --fully-parallel --workers=7 \
    --project=ui-kit-desktop --project=ui-kit-laptop --project=ui-kit-mobile \
    --project=live-mock-desktop --project=live-mock-mobile; } &
wait

if [ $LIVE = 1 ]; then
  if ! curl -sf localhost:8001/health >/dev/null; then
    (cd backend && exec "$PY" -m uvicorn app.main:app --port 8001) >/dev/null 2>&1 &
    API_PID=$!
    for _ in $(seq 1 90); do curl -sf localhost:8001/health >/dev/null && break; sleep 2; done
  fi
  run browser-live . npx playwright test --reporter=line \
    --project=chromium --project=live-real-desktop \
    --project=live-real-tabs-desktop --project=live-real-tabs-mobile
fi

if [ -s "$FAILED" ]; then
  echo; echo "Failed suites (full logs):"; cat "$FAILED"; exit 1
fi
echo; echo "All suites passed."
