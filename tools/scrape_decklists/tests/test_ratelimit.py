"""THE cross-process per-site limiter (ratelimit.py) and its use in runner._throttle."""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

SCRAPER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRAPER))

import ratelimit  # noqa: E402
import runner  # noqa: E402


class _FixedRng:
    def __init__(self, *vals):
        self.vals = list(vals)

    def uniform(self, lo, hi):
        return self.vals.pop(0)


class _Clock:
    """Fake monotonic + wall clocks; sleep() advances both."""

    def __init__(self, t=1000.0, wall=1.7e9):
        self.t, self.w, self.slept = t, wall, []

    def mono(self):
        return self.t

    def wall(self):
        return self.w

    def sleep(self, s):
        self.slept.append(s)
        self.t += s
        self.w += s


def _acq(d, c, interval=6.0, boot="b1", **kw):
    return ratelimit.acquire("h", interval, d, clock=c.mono, wall=c.wall, sleep=c.sleep,
                             boot=boot, **kw)


def test_claims_are_spaced_by_the_interval(tmp_path):
    c = _Clock()
    assert _acq(tmp_path, c) == 0.0
    assert _acq(tmp_path, c) == pytest.approx(6.0)
    assert _acq(tmp_path, c) == pytest.approx(6.0)   # claimed at send time: no queue debt
    c.t += 30
    c.w += 30
    assert _acq(tmp_path, c) == 0.0
    assert ratelimit.acquire("other", 6.0, tmp_path, clock=c.mono, wall=c.wall,
                             sleep=c.sleep, boot="b1") == 0.0


def test_late_waker_rechecks_before_sending(tmp_path):
    """H6: a caller that slept past its slot while another process claimed the next
    one must wait again — it may not send on a stale reservation."""
    c = _Clock()
    _acq(tmp_path, c)                                    # A sends at t0; next allowed t0+6
    real_sleep = c.sleep

    shadow_done = []

    def oversleep(s):                                    # B wakes 0.5 s late ...
        real_sleep(s + 0.5)
        if not shadow_done:                              # ... and C claimed meanwhile
            shadow_done.append(_acq(tmp_path, _shadow))
    _shadow = _Clock(c.t + 6.2, c.w + 6.2)

    def _no_wait(s):
        raise AssertionError("C should claim without waiting")
    _shadow.sleep = _no_wait
    t_b = ratelimit.acquire("h", 6.0, tmp_path, clock=c.mono, wall=c.wall, sleep=oversleep,
                            boot="b1")
    # B's claim is >= 6 s after C's claim (at t0+6.2), never right after it
    assert c.t >= 1000.0 + 6.2 + 6.0 - 1e-9
    assert t_b > 6.0


@pytest.mark.parametrize("content", ["garbage", "nan", "-inf", '{"wall_next": "x"}',
                                     '{"v": 2, "boot": "b1", "mono_next": NaN, "wall_next": 1}',
                                     "[1, 2]"])
def test_corrupt_state_fails_closed_with_a_full_gap(tmp_path, content, caplog):
    """H5: unreadable / NaN / -inf state means wait one full gap, never 'send now'."""
    (tmp_path / "h.last").write_text(content, encoding="ascii")
    c = _Clock()
    waited = _acq(tmp_path, c)
    assert waited == pytest.approx(6.0)
    assert "corrupt" in caplog.text or "cannot read" in caplog.text
    # the file was repaired: the next caller sees a normal 6 s spacing
    assert _acq(tmp_path, c) == pytest.approx(6.0)


def test_far_future_state_fails_closed(tmp_path, caplog):
    c = _Clock()
    (tmp_path / "h.last").write_text(json.dumps(
        {"v": 2, "boot": "b1", "mono_next": c.t + 10 * 86400, "wall_next": c.w + 10 * 86400}),
        encoding="ascii")
    assert _acq(tmp_path, c) == pytest.approx(6.0)       # not 10 days, not 0
    assert "clock jump or corrupt" in caplog.text


def test_wall_clock_jump_does_not_shorten_the_gap_on_the_same_boot(tmp_path):
    """Same boot: the monotonic clock decides, so a forward wall step changes nothing."""
    c = _Clock()
    _acq(tmp_path, c)
    c.w += 3600                                          # wall clock jumps 1 h forward
    assert _acq(tmp_path, c) == pytest.approx(6.0)


def test_other_boot_falls_back_to_the_wall_clock(tmp_path):
    c = _Clock()
    _acq(tmp_path, c, boot="boot-1")
    c2 = _Clock(t=5.0, wall=c.w + 2.0)                   # rebooted: monotonic restarted
    assert _acq(tmp_path, c2, boot="boot-2") == pytest.approx(4.0)


def test_v1_float_file_is_read(tmp_path):
    c = _Clock()
    (tmp_path / "h.last").write_text(repr(c.w + 3.0), encoding="ascii")
    assert _acq(tmp_path, c) == pytest.approx(3.0)


@pytest.mark.parametrize("jitter", [(6, float("nan")), (float("nan"), 60), (6, float("inf")),
                                    (60, 6), (-1, 6), (6, 99999)])
def test_invalid_jitter_is_rejected(tmp_path, jitter):
    with pytest.raises(ValueError):
        ratelimit.acquire("h", 6.0, tmp_path, jitter=jitter)


@pytest.mark.parametrize("argv", [["--max-delay", "nan"], ["--max-delay", "inf"],
                                  ["--min-delay", "70", "--max-delay", "60"],
                                  ["--max-minutes", "nan"]])
def test_cli_rejects_non_finite_delays(argv, monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "CORPUS_DIR", tmp_path / "dl")
    assert runner.main(["edhrec-cards", *argv]) == 2
    assert not (tmp_path / "dl").exists()


def test_gap_bounds_never_below_interval():
    assert ratelimit.gap_bounds(6.0, None) == (6.0, 6.0)
    assert ratelimit.gap_bounds(6.0, (6.0, 60.0)) == (6.0, 60.0)
    assert ratelimit.gap_bounds(30.0, (6.0, 60.0)) == (30.0, 60.0)   # grant 30 s wins
    assert ratelimit.gap_bounds(20.0, (6.0, 60.0)) == (20.0, 60.0)   # Archidekt 20-60
    assert ratelimit.gap_bounds(90.0, (6.0, 60.0)) == (90.0, 90.0)   # grant above range


def test_jitter_records_random_next_allowed(tmp_path):
    c = _Clock()
    rng = _FixedRng(41.5, 7.25)
    assert _acq(tmp_path, c, jitter=(6, 60), rng=rng) == 0.0
    st = json.loads((tmp_path / "h.last").read_text())
    assert st["mono_next"] - c.t == pytest.approx(41.5)
    assert _acq(tmp_path, c, jitter=(6, 60), rng=rng) == pytest.approx(41.5)
    # a plain (non-jittered) caller also honours the random gap
    assert _acq(tmp_path, c) == pytest.approx(7.25)


def test_jitter_distribution_within_bounds(tmp_path):
    """SystemRandom gaps stay in [lo, hi], span the range, and average near the middle."""
    c = _Clock()
    gaps = []
    _acq(tmp_path, c, jitter=(6, 60))
    for _ in range(400):
        gaps.append(_acq(tmp_path, c, jitter=(6, 60)))
    assert min(gaps) >= 6.0 and max(gaps) <= 60.0
    assert min(gaps) < 12 and max(gaps) > 54            # covers the range
    assert 28 < sum(gaps) / len(gaps) < 38              # uniform mean is 33
    assert isinstance(ratelimit._RNG, random.SystemRandom)


def test_jitter_floor_with_30s_grant(tmp_path, monkeypatch):
    """A grant of 30 s lifts the random range to [30, 60] inside _throttle."""
    monkeypatch.setattr(runner, "_GRANTS", {"example.org": {
        "host": "example.org", "granted_by": "x", "date": "2026-11-28", "evidence": "x",
        "min_interval_s": 30}})
    monkeypatch.setattr(runner, "_host_last", {})
    seen = []
    real = ratelimit.acquire

    def spy(key, interval, directory, **kw):
        seen.append((key, interval, kw.get("jitter")))
        return real(key, interval, directory, rng=_FixedRng(0.0), **kw)  # rng asks for 0

    monkeypatch.setattr(ratelimit, "acquire", spy)
    runner._throttle("api.example.org", "/x", jitter=(6, 60))
    assert seen == [("example.org", 30.0, (6, 60))]      # keyed by the grant's base host
    st = json.loads((runner._RATELIMIT_DIR / "example.org.last").read_text())
    assert st["wall_next"] - time.time() > 29.0          # clamped up to the 30 s floor


def test_throttle_shares_one_budget_across_edhrec_subdomains(monkeypatch):
    monkeypatch.setattr(runner, "_GRANTS", {"edhrec.com": {
        "host": "edhrec.com", "granted_by": "x", "date": "2026-11-24", "evidence": "x",
        "min_interval_s": 6}})
    assert runner._limiter_key("json.edhrec.com") == "edhrec.com"
    assert runner._limiter_key("edhrec.com") == "edhrec.com"


_CHILD = textwrap.dedent("""
    import json, random, sys, time
    sys.path.insert(0, sys.argv[1])
    import ratelimit
    d, n, interval = sys.argv[2], int(sys.argv[3]), float(sys.argv[4])
    jitter = json.loads(sys.argv[5])
    late = float(sys.argv[6])
    rnd = random.Random()
    sleep = (lambda s: time.sleep(s + rnd.uniform(0, late))) if late else time.sleep
    out = []
    for _ in range(n):
        ratelimit.acquire("shared", interval, d, jitter=tuple(jitter) if jitter else None,
                          sleep=sleep)
        out.append(time.time())   # the request would be sent now
    print(json.dumps(out))
""")


def _run_children(tmp_path, n_proc, n_req, interval, jitter=None, late=0.0):
    script = tmp_path / "child.py"
    script.write_text(_CHILD, encoding="utf-8")
    procs = [subprocess.Popen(
        [sys.executable, str(script), str(SCRAPER), str(tmp_path / "rl"), str(n_req),
         str(interval), json.dumps(jitter), str(late)], stdout=subprocess.PIPE, text=True)
        for _ in range(n_proc)]
    stamps = []
    for p in procs:
        out, _ = p.communicate(timeout=120)
        assert p.returncode == 0
        stamps += json.loads(out)
    return sorted(stamps)


def test_two_processes_jointly_respect_interval(tmp_path):
    stamps = _run_children(tmp_path, n_proc=2, n_req=4, interval=0.4)
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert len(stamps) == 8
    assert min(gaps) >= 0.4 - 0.05, gaps   # timer granularity slack
    assert stamps[-1] - stamps[0] >= 7 * 0.4 - 0.1


def test_three_processes_with_late_wakers_keep_the_interval(tmp_path):
    """H6 across processes: every sleep oversleeps by up to 0.3 s; claims still never
    come closer than the interval."""
    stamps = _run_children(tmp_path, n_proc=3, n_req=3, interval=0.4, late=0.3)
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert min(gaps) >= 0.4 - 0.05, gaps


def test_two_processes_jointly_respect_random_gaps(tmp_path):
    stamps = _run_children(tmp_path, n_proc=2, n_req=3, interval=0.2, jitter=[0.3, 0.6])
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert min(gaps) >= 0.3 - 0.05, gaps
    assert max(gaps) <= 0.6 + 0.5, gaps   # scheduler slack on a busy box


def test_two_processes_through_throttle_keep_6s_floor(tmp_path):
    """End to end through runner._throttle: two processes, one request each, to a host
    granted at 1 s (no network involved) — the second waits out the 6 s floor."""
    perms = tmp_path / "permissions.json"
    perms.write_text(json.dumps({"grants": [{
        "host": "limiter-test.invalid", "granted_by": "test", "date": "2026-11-28",
        "evidence": "test", "min_interval_s": 1}]}), encoding="utf-8")
    child = tmp_path / "throttle_child.py"
    child.write_text(textwrap.dedent("""
        import sys, time
        sys.path.insert(0, sys.argv[1])
        import runner
        runner._throttle("limiter-test.invalid", "/x")
        print(time.time())
    """), encoding="utf-8")
    env = {**os.environ, "DECKDOCTOR_RATELIMIT_DIR": str(tmp_path / "rl"),
           "DECKDOCTOR_SCRAPE_PERMISSIONS": str(perms)}
    procs = [subprocess.Popen([sys.executable, str(child), str(SCRAPER)],
                              stdout=subprocess.PIPE, text=True, env=env) for _ in range(2)]
    stamps = sorted(float(p.communicate(timeout=60)[0]) for p in procs)
    assert all(p.returncode == 0 for p in procs)
    assert stamps[1] - stamps[0] >= runner.MIN_REQUEST_INTERVAL_S - 0.1
