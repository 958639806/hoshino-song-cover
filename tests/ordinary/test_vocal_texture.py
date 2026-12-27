"""Small acoustic probes. All tests are offline and independent of the demo."""

from pathlib import Path
import tempfile
import unittest

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"))
import numpy as np
import soundfile as sf
from vocal_polish.analysis import HOP, Track, analyze
from vocal_polish.media import FS, stereo
from vocal_polish.texture import finish, reflections, soften_glides, soften_voice
from vocal_polish.texture_attacks import trace, dry_sections


def tone(hz=315.0, seconds=0.82):
    return 0.1 * np.sin(2 * np.pi * hz * np.arange(round(seconds * FS)) / FS)


def track(f):
    t = HOP * np.arange(len(f))
    level = np.where(f > 0, -21.0, -96.0)
    return Track(t, f, np.where(f > 0, 0.99, 0.0), level, level.copy(), level - 20.0, level - 9.0, 95)


class FinishTests(unittest.TestCase):
    def test_off_is_identity_and_input_is_immutable(self):
        x = tone()
        old = x.copy()
        y, report = finish(x, amount=0)
        self.assertFalse(report["applied"])
        self.assertTrue(np.array_equal(stereo(x), y))
        self.assertTrue(np.array_equal(x, old))

    def test_no_new_excitation(self):
        x = np.zeros(FS)
        y, _ = finish(x)
        self.assertFalse(np.any(y))
        self.assertFalse(np.any(reflections(x, 1.0)))

    def test_unpitched_noise_is_not_a_vowel(self):
        x = np.random.default_rng(19).normal(0, 0.014, FS // 2)
        y, report = finish(x)
        self.assertFalse(report["applied"])
        self.assertTrue(np.array_equal(y, stereo(x)))

    def test_invalid_inputs(self):
        x = tone()
        for opts in [dict(reference=x[1:]), dict(original=x[:-2]), dict(amount=1.1), dict(amount=np.nan)]:
            with self.assertRaises(ValueError):
                finish(x, **opts)
        with self.assertRaises(ValueError):
            finish(stereo(x))
        x[0] = np.nan
        with self.assertRaises(ValueError):
            finish(x)

    def test_repeatable_room_and_dry(self):
        x = tone()
        a = reflections(x, 0.8)
        self.assertTrue(np.array_equal(a, reflections(x, 0.8)))
        self.assertTrue(np.array_equal(stereo(x), reflections(x, 0)))
        self.assertTrue(np.any(a[:, 0] != a[:, 1]))
        self.assertTrue(
            np.array_equal(stereo(x)[:700], a[:700]) or np.max(abs(stereo(x)[:700] - a[:700])) < 1e-12
        )

    def test_block_seam_and_pitch(self):
        x = tone(427, 2.401)
        v = analyze(x)
        y = soften_voice(x, v, 0.97, block_seconds=1.2)
        self.assertEqual(len(x), len(y))
        self.assertTrue(np.isfinite(y).all())
        self.assertLess(np.max(abs(np.diff(y))), 0.019)
        w = analyze(y)
        self.assertAlmostEqual(np.median(w.p[w.voice()]), 427.0, delta=1.0)

    def test_grain_control_leaves_silence_intact(self):
        x = tone(306, 1.1)
        x[10000:22000] = 0.0
        y, log = finish(x, space=False)
        self.assertTrue(log["applied"])
        self.assertTrue(np.array_equal(y[:, 0], y[:, 1]))
        self.assertEqual(len(x), len(y))
        self.assertLess(np.max(abs(y)), 1.0)
        self.assertFalse(np.any(y[10000:22000]))

    def test_supported_rise_and_absent_guide_are_protected(self):
        f = np.r_[np.full(93, 310.0), np.linspace(310.0, 458.0, 11), np.zeros(32)]
        v = track(f)
        x = tone()
        for guide, k in [(None, 0.0), (v, 0.0), (v, None), (track(f / 2), 12.0)]:
            y, edits = soften_glides(x, v, guide, k, 0.9)
            self.assertFalse(edits)
            self.assertTrue(np.array_equal(x, y))

    def test_only_unsupported_release_is_shortened_in_pitch(self):
        f = np.r_[np.full(93, 310.0), np.linspace(310.0, 458.0, 11), np.zeros(32)]
        v = track(f)
        g = track(np.minimum(f, 310.0))
        x = tone()
        y, edits = soften_glides(x, v, g, 0.0, 0.94)
        self.assertEqual(len(edits), 1)
        self.assertEqual(len(x), len(y))
        self.assertTrue(np.array_equal(x[: round(0.4 * FS)], y[: round(0.4 * FS)]))
        self.assertTrue(np.array_equal(x[round(0.54 * FS) :], y[round(0.54 * FS) :]))
        self.assertGreater(np.max(abs(x - y)), 0.05)

    def test_not_a_sustained_note(self):
        f = np.r_[np.full(77, 310.0), np.full(42, 458.0), np.zeros(32)]
        v = track(f)
        _, edits = soften_glides(tone(), v, track(np.minimum(f, 310.0)), 0.0, 0.94)
        self.assertFalse(edits)

    def test_unrelated_or_reversed_dry_sound_not_reused(self):
        rng = np.random.default_rng(31)
        sample = rng.normal(0, 0.08, round(FS * 0.13))
        other = rng.normal(0, 0.08, len(sample) * 3)
        self.assertIsNone(trace(other, sample))
        self.assertIsNone(trace(sample[::-1], sample))
        self.assertIsNone(trace(sample, sample[:120]))

    def test_repeated_sections_are_traceable(self):
        rng = np.random.default_rng(35)
        pieces = rng.normal(0, 0.06, (7, round(0.031 * FS)))
        original = pieces.ravel()
        repeated = np.repeat(pieces, 2, axis=0).ravel()
        found = trace(repeated, original)
        self.assertIsNotNone(found)
        self.assertGreaterEqual(found[0], 5)
        self.assertGreater(found[1], 0.9)

    def test_dry_sections_skip_broken_files(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "x.wav").write_bytes(b"broken")
            sf.write(Path(folder) / "y.wav", np.zeros(128), FS)
            self.assertEqual(list(dry_sections(list(Path(folder).iterdir()))), [])
