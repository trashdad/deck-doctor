"""deploy/rebuild_and_reload.sh with stand-ins for Python and curl: which steps run, in what
order, and what a failing one stops. No database, no API, no real data."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "rebuild_and_reload.sh"
STEPS = ["scoring/build_relationships.py", "scoring/build_cooccurrence.py",
         "scoring/build_similar_decks.py", "tools/load_to_postgres.py", "reload"]

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _run(tmp_path, fail=""):
    calls = tmp_path / "calls"
    python = tmp_path / "python"
    python.write_text('#!/usr/bin/env bash\necho "$*" >> "$CALLS"\n[ "$1" != "$FAIL" ]\n')
    curl = tmp_path / "bin" / "curl"
    curl.parent.mkdir()
    curl.write_text('#!/usr/bin/env bash\necho reload >> "$CALLS"\nprintf 200\n')
    python.chmod(0o755)
    curl.chmod(0o755)
    done = subprocess.run(
        ["bash", str(SCRIPT)], capture_output=True, text=True, timeout=60,
        env={"PATH": f"{curl.parent}:{os.environ['PATH']}", "CALLS": str(calls), "FAIL": fail,
             "PY": str(python), "APP_DIR": str(tmp_path), "DD_DATA_LOCK_HELD": "1",
             "API": "http://localhost:1"})
    return done, calls.read_text().splitlines()


def test_the_steps_run_in_order(tmp_path):
    done, calls = _run(tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
    assert [c.split()[0] for c in calls] == STEPS
    assert calls[2] == ("scoring/build_similar_decks.py --scores data/scores.sqlite "
                        "--decks data/decks.sqlite")
    assert "WARNING" not in done.stdout


def test_without_similar_decks_the_refresh_goes_on_and_says_so(tmp_path):
    """The table is optional, and the step leaves the last good one in place."""
    done, calls = _run(tmp_path, fail=STEPS[2])
    assert done.returncode == 0
    assert [c.split()[0] for c in calls] == STEPS
    assert "WARNING: build_similar_decks FAILED" in done.stdout


@pytest.mark.parametrize("step", [STEPS[0], STEPS[1]])
def test_a_required_table_that_fails_stops_everything(tmp_path, step):
    done, calls = _run(tmp_path, fail=step)
    assert done.returncode == 1
    assert calls[-1].split()[0] == step
