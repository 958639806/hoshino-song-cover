"""In-memory pitch and splice guard probes with an isolated synthetic vowel."""

from dataclasses import replace
from pathlib import Path
import sys

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"))

from vocal_polish.analysis import analyze
from vocal_polish.media import FS


def vowel(hz=215.0, drift_hz=0.0):
    t = np.arange(2 * FS) / FS
    cents = 55.0 * np.sin(2 * np.pi * drift_hz * t)
    phase = np.cumsum(2 * np.pi * hz / FS * 2 ** (cents / 1200))
    envelope = np.clip(np.minimum(t, 2 - t) / 0.04, 0, 1)
    return envelope * (0.16 * np.sin(phase) + 0.07 * np.sin(2 * phase) + 0.03 * np.sin(3 * phase))


def corrected(x, guide, key, keep=()):
    from vocal_polish.repair import fine_intonation

    original = x.copy()
    voice = analyze(x)
    y, details = fine_intonation(x, voice, guide, key, keep=keep)
    np.testing.assert_array_equal(x, original)
    assert isinstance(details, dict)
    assert y.shape == x.shape and np.isfinite(y).all()
    return y, voice


@pytest.mark.parametrize("key,rate", [(0.0, 1.25), (-12.0, 2.0), (3.0, 2.5)])
def test_fine_drift_converges_in_the_requested_register(key, rate):
    guide = analyze(vowel(215.0 * 2 ** (-key / 12)))
    y, before = corrected(vowel(drift_hz=rate), guide, key)
    after = analyze(y)
    active = (before.t > 0.15) & (before.t < 1.85) & before.voice() & guide.voice()
    valid = active & after.voice()
    assert valid.sum() > 0.95 * active.sum()
    target = guide.p[valid] * 2 ** (key / 12)

    def error(track):
        return np.mean(np.abs(1200 * np.log2(track.p[valid] / target)))

    assert 25 < error(before) < 45
    assert error(after) < 0.95 * error(before)


def test_untrusted_reference_is_an_exact_bypass():
    x = vowel(drift_hz=2)
    guide = analyze(vowel())
    unreliable = replace(guide, conf=np.zeros_like(guide.conf))
    shifted = replace(guide, t=guide.t + 0.10)
    for ref, key in ((None, 0.0), (guide, None), (guide, -12.0), (unreliable, 0.0), (shifted, 0.0)):
        y, _ = corrected(x, ref, key)
        np.testing.assert_array_equal(y, x)


def test_guide_never_fills_silence():
    x = np.zeros(2 * FS)
    y, _ = corrected(x, analyze(vowel()), 0.0)
    np.testing.assert_array_equal(y, x)


def test_protected_samples_are_exact_while_nearby_drift_is_corrected():
    x = vowel(drift_hz=2)
    keep = [(0, 5371), (FS - 4117, FS + 8103), (len(x) - 5219, len(x))]
    y, _ = corrected(x, analyze(vowel()), 0.0, keep)
    for start, stop in keep:
        np.testing.assert_array_equal(y[start:stop], x[start:stop])
    assert not np.array_equal(y, x)


def test_jump_matching_consumes_each_old_event_once():
    from vocal_polish.process import unmatched_jumps

    old = dict(at=0.0, semitones=9.0)
    extra = dict(at=0.08, semitones=9.0)
    assert unmatched_jumps([old], [old.copy(), extra]) == [extra]


@pytest.mark.parametrize("at,size,accepted", [(0.104, 11.5, True), (0.105, 9.0, False), (0.0, 11.51, False)])
def test_jump_matching_limits(at, size, accepted):
    from vocal_polish.process import unmatched_jumps

    new = dict(at=at, semitones=size)
    assert unmatched_jumps([dict(at=0.0, semitones=9.0)], [new]) == ([] if accepted else [new])
