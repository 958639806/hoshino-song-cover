"""Non-musical, local F0 probes for the bounded contour editor."""
from pathlib import Path
import sys
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"))
from vocal_polish.analysis import HOP, Track, analyze
from vocal_polish.detect import contour
from vocal_polish.media import FS
from vocal_polish.repair import repair


def probe(shift, frames, *, base=190.0):
    hz = np.full(510, float(base))
    hz[200:200 + frames] *= 2 ** (shift / 12)
    level = np.full_like(hz, -22.0)
    return Track(np.arange(len(hz)) * HOP, hz, np.full_like(hz, 0.94),
                 level, level - 2, level - 25, level - 6, 100)


@pytest.mark.parametrize("shift", (-9, -8, -6, 6, 8, 9))
@pytest.mark.parametrize("frames", (20, 36, 47))
@pytest.mark.parametrize("step", (-5, 0, 4))
def test_quick_notes_agree_with_guide(shift, frames, step):
    v = probe(shift, frames)
    r = probe(shift + .12, frames, base=190 * 2 ** (-step / 12))
    c = contour(v, r)
    assert c.key == step
    if abs(shift) >= 8 or frames == 20:
        assert not c.edits[200:200 + frames].any()
    i = 200 + frames // 2
    assert abs(1200 * np.log2(c.hz[i] / v.p[i])) < 10


@pytest.mark.parametrize("shift", (-12, -11, 11, 12))
def test_shared_octave_error_is_not_independent_confirmation(shift):
    v = probe(shift, 36)
    c = contour(v, probe(shift, 36))
    assert c.edits[217]
    assert abs(1200 * np.log2(c.hz[217] / 190.0)) < 110


@pytest.mark.parametrize("failure", (
    "missing", "different", "uncertain", "weak", "off_time", "noisy",
    "no_flanks", "sliding", "hidden_jump", "short", "mid_harmony",
))
def test_unconfirmed_spikes_remain_repairable(failure):
    n = 11 if failure == "short" else 36
    v = probe(8, n)
    r = probe(8, n)
    if failure == "missing":
        r = None
    elif failure == "different":
        r = probe(0, n)
    elif failure == "uncertain":
        r.conf[200:200+n] = .70
    elif failure == "weak":
        r.level[200:200+n] -= 17
    elif failure == "off_time":
        r.p = np.roll(r.p, 8)
    elif failure == "noisy":
        v.high[200:200+n] = -20
    elif failure == "no_flanks":
        r.conf[185:199] = .25
    elif failure == "sliding":
        r.p[200:200+n] *= 2 ** (np.linspace(-.6, .6, n) / 12)
    elif failure == "hidden_jump":
        v.p[216] *= 2
    elif failure == "mid_harmony":
        r.p[207:228] *= 2 ** (4 / 12)
    c = contour(v, r)
    i = 200 + n // 2
    if failure == "noisy":
        assert not c.voiced[i]
    else:
        assert c.edits[i]
        assert abs(1200 * np.log2(c.hz[i] / 190)) < 120


def test_octave_relative_to_local_pitch_near_another_register():
    v = probe(8, 32)
    r = probe(8, 32)
    for x in (r, v):
        x.p[170:200] *= 2 ** (-4 / 12)
        x.p[232:262] *= 2 ** (-4 / 12)
    assert contour(v, r).edits[216]


def wave(base, shift, phase):
    # A laboratory oscillator with a single frequency excursion.
    f = np.full(round(FS * 2.3), float(base))
    f[round(.94 * FS):round(1.115 * FS)] *= 2 ** (shift / 12)
    u = np.cumsum(2 * np.pi * f / FS) + phase
    return .115 * np.sin(u) + .027 * np.sin(2 * u + .3) + .018 * np.sin(3 * u + .1)


@pytest.mark.parametrize("shift", (-8, 8, 9))
def test_real_samples_survive_short_confirmed_step(shift):
    x, reference = wave(220, shift, 0), wave(220, shift, .43)
    out, _ = repair(x, reference)
    assert len(out) == len(x)
    assert np.isfinite(out).all() and np.max(abs(out)) < 1.
    p = np.median(analyze(out).p[195:215])
    assert abs(1200 * np.log2(p / 220) - 100 * shift) < 20


def test_real_samples_without_a_step_in_the_guide_still_repaired():
    out, _ = repair(wave(220, 8, 0), wave(220, 0, .43))
    p = np.median(analyze(out).p[195:215])
    assert abs(1200 * np.log2(p / 220)) < 60
