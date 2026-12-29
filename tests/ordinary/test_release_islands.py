"""Synthetic tests for actual voiced islands between suppressed release tails."""
from pathlib import Path
from types import SimpleNamespace
import sys

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"))
from vocal_polish.analysis import HOP, Track
from vocal_polish.media import FS
from vocal_polish.repair import multiply, repair
from vocal_polish.timing import quiet_releases


def track(f0):
    hz = np.full(510, float(f0))
    level = np.full_like(hz, -22.0)
    return Track(np.arange(len(hz)) * HOP, hz, np.full_like(hz, 0.94),
                 level, level - 2, level - 25, level - 6, 100)


def island(frames=10, key=0):
    v = track(220)
    r = track(220 * 2 ** (-key / 12))
    c = SimpleNamespace(key=key, edits=np.zeros(len(v.p), dtype=bool))
    c.edits[185:198] = True
    for gap in (slice(180, 220), slice(220 + frames, 270)):
        r.p[gap] = r.conf[gap] = 0
        for data in (r.level, r.base, r.high, r.presence):
            data[gap] = -80
    return v, r, c


@pytest.mark.parametrize("step", (-12, -3, 0, 5))
@pytest.mark.parametrize("frames", (5, 6, 8, 10))
def test_only_short_coincident_voicing_survives(step, frames):
    v, r, c = island(frames, step)
    gain, cuts = quiet_releases(v, r, c)
    assert len(cuts) == 1
    assert np.max(gain) <= 0
    assert gain[220 + frames // 2] > -0.01
    assert gain[205] < -16.0 and gain[245] < -16.0
    r.conf[220:220 + frames] = 0.50
    baseline, _ = quiet_releases(v, r, c)
    assert baseline[220 + frames // 2] < -16.0
    np.testing.assert_array_equal(gain[:220], baseline[:220])
    np.testing.assert_array_equal(gain[220 + frames:], baseline[220 + frames:])


@pytest.mark.parametrize("mode", (
    "no_key", "singer_weak", "guide_weak", "air", "sibilant", "harmony",
    "unpitched", "repaired", "guide_octave", "barely_audible", "too_short",
))
def test_unverified_or_noisy_islands_stay_suppressed(mode):
    n = 4 if mode == "too_short" else 10
    v, r, c = island(n)
    patch = slice(220, 220 + n)
    if mode == "no_key":
        c.key = None
    elif mode == "singer_weak":
        v.conf[patch] = .70
    elif mode == "guide_weak":
        r.conf[patch] = .70
    elif mode == "air":
        r.p[patch] = r.conf[patch] = 0
    elif mode == "sibilant":
        v.high[patch] = -22
        v.base[patch] = -41
    elif mode == "harmony":
        v.p[patch] *= 1.5
    elif mode == "unpitched":
        v.p[patch] = 0
    elif mode == "repaired":
        c.edits[patch] = True
    elif mode == "guide_octave":
        r.p[patch] *= 2
    elif mode == "barely_audible":
        v.level[patch] -= 15
    gain, _ = quiet_releases(v, r, c)
    assert np.max(gain[patch]) < -16.0


def test_no_guide_or_no_repair_no_duck():
    v, r, c = island()
    assert not quiet_releases(v, None, c)[0].any()
    c.edits[:] = False
    assert not quiet_releases(v, r, c)[0].any()


def test_isolated_weak_repaired_sound_is_still_muted():
    v, r, c = island()
    v.level[205:244] = -70
    v.level[220:230] = -32
    c.edits[220:230] = True
    gain, _ = quiet_releases(v, r, c)
    assert gain[225] < -10


def test_interpolation_never_restores_the_breath_or_release():
    v, r, c = island()
    gain, _ = quiet_releases(v, r, c)
    r.conf[220:230] = 0.40
    baseline, _ = quiet_releases(v, r, c)
    noise = np.random.default_rng(31).normal(0, 0.011, round(510 * HOP * FS))
    old = multiply(noise, v.t, baseline)
    new = multiply(noise, v.t, gain)
    # At 44.1 kHz, odd 5 ms frames land halfway between two samples.
    times = np.arange(len(old)) / FS
    outside = (times <= v.t[220]) | (times >= v.t[229])
    np.testing.assert_array_equal(new[outside], old[outside])


def test_real_pitch_repair_leaves_audible_island_and_attenuated_tails():
    # A laboratory tone briefly jumps by eight semitones before a clear pulse.
    t = np.arange(round(FS * 2.4)) / FS
    track_hz = np.full(len(t), 220.)
    track_hz[(t > .91) & (t < 1.053)] *= 2 ** (8 / 12)

    def oscillator(hz):
        phase = np.cumsum(hz) * 2 * np.pi / FS
        return .14 * np.sin(phase) + .021 * np.sin(2 * phase + .2)

    vocal = oscillator(track_hz)
    guide = oscillator(np.full(len(t), 220.))
    guide[(t > .91) & (t < 1.37) & ((t < 1.12) | (t >= 1.17))] = 0
    out, report = repair(vocal, guide)
    assert report["releases"]
    assert len(out) == len(vocal) and np.isfinite(out).all()

    def level(a, b):
        return 20 * np.log10(np.sqrt(np.mean(out[round(a * FS):round(b * FS)] ** 2)))

    pulse = level(1.12, 1.17)
    tails = max(level(1.02, 1.08), level(1.21, 1.29))
    assert tails < -33
    assert pulse > tails + 4
