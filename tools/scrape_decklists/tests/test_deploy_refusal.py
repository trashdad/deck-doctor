"""deploy.sh refuses while a data job runs — including a Type=oneshot unit that is
'activating' (running), which `systemctl is-active --quiet` did not detect."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[3] / "deploy" / "deploy.sh"
BASH = shutil.which("bash")


def _snippet() -> str:
    text = DEPLOY.read_text(encoding="utf-8")
    start = text.index("# >>> unit-busy")
    end = text.index("# <<< unit-busy")
    return text[start:end]


def test_no_is_active_checks_left():
    code = [ln for ln in DEPLOY.read_text(encoding="utf-8").splitlines()
            if not ln.lstrip().startswith("#")]
    assert not [ln for ln in code if "is-active" in ln]


@pytest.mark.skipif(BASH is None, reason="bash not available")
@pytest.mark.parametrize("states,refused", [
    ({}, None),                                                     # all inactive
    ({"deckdoctor-refresh": "activating"}, "deckdoctor-refresh"),   # running oneshot
    ({"deckdoctor-cardupdate": "active"}, "deckdoctor-cardupdate"),
    ({"deckdoctor-edhrec-crawl": "deactivating"}, "deckdoctor-edhrec-crawl"),
    ({"deckdoctor-export": "reloading"}, "deckdoctor-export"),
    ({"deckdoctor-refresh": "failed"}, None),
    ({"deckdoctor-refresh": ""}, "deckdoctor-refresh"),             # unreadable: fail closed
    ({"deckdoctor-refresh": "ERROR"}, "deckdoctor-refresh"),        # systemctl itself failed
])
def test_unit_busy_refusal(tmp_path, states, refused):
    fake = tmp_path / "bin" / "systemctl"
    fake.parent.mkdir()
    cases = "".join(
        f'  {u}.service) {"exit 1" if s == "ERROR" else f"echo {s!r}"} ;;\n'
        for u, s in states.items())
    fake.write_text("#!/usr/bin/env bash\n"
                    "# fake: systemctl show -p ActiveState --value <unit>\n"
                    'case "$5" in\n' + cases + "  *) echo inactive ;;\nesac\n",
                    encoding="utf-8", newline="\n")
    fake.chmod(0o755)
    script = tmp_path / "run.sh"
    script.write_text('die() { echo "DIE: $*"; exit 1; }\nAPP_DIR=/opt/deck-doctor\n'
                      + _snippet() + 'echo "PASS"\n', encoding="utf-8", newline="\n")
    env = {**os.environ, "PATH": f"{fake.parent.as_posix()}{os.pathsep}{os.environ['PATH']}"}
    out = subprocess.run([BASH, str(script)], capture_output=True, text=True, env=env,
                         timeout=60)
    if refused is None:
        assert out.returncode == 0 and "PASS" in out.stdout, out.stdout + out.stderr
    else:
        assert out.returncode == 1 and f"DIE: {refused} is running" in out.stdout, \
            out.stdout + out.stderr
