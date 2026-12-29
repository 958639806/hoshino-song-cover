"""No lyrics, song downloads, account access or provider clients are used by these tests."""

from pathlib import Path
import unittest

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"))
import numpy as np

from vocal_polish.analysis import HOP, analyze, Track, runs, match_key
from vocal_polish.detect import contour, diction
from vocal_polish.media import FS
from vocal_polish.repair import repair, time_map, revert_new_breaks
from vocal_polish.timing import plan


def fixture(hz):
    hz = np.asarray(hz, dtype="f8")
    c = np.full_like(hz, 0.97)
    t = np.arange(len(hz)) * HOP
    e = np.where(hz > 0, -21.0, -83.0)
    return Track(t, hz, c, e, e.copy(), e - 25, e - 7, 100)


def probe(f, seconds=2.0, rate=FS):
    # Single laboratory tone, no song or tune.
    t = np.arange(round(seconds * rate)) / rate
    return 0.15 * np.sin(2 * np.pi * f * t)


def noise(track, start, stop):
    a, b = round(start / HOP), round(stop / HOP)
    track.high[a:b] = -24
    track.base[a:b] = -50
    track.level[a:b] = -24
    track.p[a:b] = 0
    track.conf[a:b] = 0


class DetectionTests(unittest.TestCase):
    def test_quiet_boundaries(self):
        self.assertEqual(runs([False, False]), [])
        self.assertEqual(runs([True, False, True], 1), [(0, 3)])

    def test_brief_octave_spikes(self):
        for base in (88, 112, 176, 280, 380):
            with self.subTest(base=base):
                f = np.full(800, float(base))
                f[180:208] *= 2
                c = contour(fixture(f), None)
                self.assertAlmostEqual(c.hz[195], base, delta=base * 0.025)
                self.assertTrue(c.edits[195])
                self.assertEqual(np.sum(c.edits[:145]), 0)

    def test_concordant_and_sustained_notes_protected(self):
        for base in (88, 112, 176, 280, 380):
            for frames, guide in ((84, True), (84, False), (200, False), (60, True)):
                with self.subTest(base=base, frames=frames, guide=guide):
                    f = np.full(800, float(base))
                    f[200 : 200 + frames] *= 2
                    c = contour(fixture(f), fixture(f.copy()) if guide else None)
                    self.assertFalse(c.edits[200 + frames // 2])
                    self.assertAlmostEqual(c.hz[200 + frames // 2], base * 2, delta=base * 0.04)

    def test_doubled_pitch_is_fixed_in_actual_audio(self):
        for base in (88.0, 113.0, 170.0, 270.0, 366.0):
            with self.subTest(base=base):
                f = np.full(int(FS * 1.5), base)
                f[round(0.469 * FS) : round(0.614 * FS)] *= 2
                x = np.sin(np.cumsum(f) * 2 * np.pi / FS) * 0.16
                y, log = repair(x)
                self.assertEqual(log["before"]["jumps"], 2)
                self.assertEqual(log["after"]["jumps"], 0)
                actual = analyze(y)
                self.assertAlmostEqual(np.median(actual.p[100:115]), base, delta=base * 0.038)
                self.assertEqual(len(y), len(x))

    def test_periodic_fallback_rejects_unrelated_sides(self):
        from vocal_polish.periodic import patch

        x = probe(220.0, 2.0)
        x[FS:] = probe(370.0, 1.0)
        self.assertIsNone(patch(x, round(0.93 * FS), round(1.08 * FS), 220))

    def test_detect_voice_key(self):
        t = np.arange(600)
        hz = 202 + 8 * np.sin(t * 0.07)
        self.assertEqual(match_key(fixture(hz), fixture(hz * 2))[0], -12)
        self.assertEqual(match_key(fixture(hz), fixture(hz / 2))[0], 12)
        self.assertIsNone(match_key(fixture(hz), fixture(np.linspace(95, 510, 600)))[0])

    def test_overlapping_key_bins_choose_nearest_guide(self):
        reference = 223 + 4 * np.sin(np.arange(500) * .06)
        for steps in (-12, -5, 0, 5, 12):
            for cents in (-35, -25, -5, 5, 25, 35):
                with self.subTest(steps=steps, cents=cents):
                    take = reference * 2 ** ((steps + cents / 100) / 12)
                    self.assertEqual(match_key(fixture(take), fixture(reference)), (steps, 1.0))
        self.assertIsNone(match_key(fixture(reference * 2 ** (.5/12)), fixture(reference))[0])

    def test_unreliable_reference_ignored(self):
        x = probe(232)
        a, _ = repair(x)
        b, info = repair(x, np.zeros_like(x))
        self.assertIsNone(info["guide_shift_semitones"])
        np.testing.assert_allclose(a, b, atol=1e-9)

    def test_no_timing_change_on_short_or_unsupported_hiss(self):
        v = fixture(np.full(410, 240.0))
        noise(v, 0.3, 0.43)
        noise(v, 1.31, 1.93)
        self.assertEqual(diction(v), [])

    def test_stretched_consonant_has_fixed_boundaries(self):
        v = fixture(np.full(550, 244.0))
        noise(v, 0.51, 1.12)
        ev = diction(v)
        self.assertEqual(len(ev), 1)
        s, d = time_map(round(len(v.t) * HOP * FS), ev, [])
        self.assertTrue(np.all(np.diff(s) > 0) and np.all(np.diff(d) > 0))
        self.assertEqual(s[0], d[0])
        self.assertEqual(s[-1], d[-1])
        self.assertLess(ev[0].new_stop - ev[0].new_start, 0.26)

    def test_group_needs_consecutive_evidence(self):
        def group(n):
            v = fixture(np.full(910, 244.0))
            r = fixture(v.p.copy())
            for a in [1.0, 1.55, 2.20][:n]:
                noise(v, a, a + 0.12)
                noise(r, a - 0.34, a - 0.24)
            return plan(v, r, [])

        self.assertEqual(group(2), [])
        got = group(3)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].kind, "consonant_group")
        self.assertFalse(np.any(np.diff(got[0].target) <= 0))

    def test_new_break_rollback_stays_local(self):
        v = fixture(np.full(800, 244.0))
        post = fixture(v.p.copy())
        post.p[310:349] *= 2.0
        x = np.zeros(4 * FS)
        y = np.ones_like(x) * 0.2
        restored = revert_new_breaks(x, y, v, post, [], [], [(262, 401)])
        self.assertTrue(restored)
        self.assertEqual(y[round(1.56 * FS)], 0)
        self.assertEqual(y[round(3 * FS)], 0.2)

    def test_preserve_silence_and_shape(self):
        x = np.zeros(FS)
        y, report = repair(x)
        self.assertTrue(np.array_equal(x, y))
        self.assertTrue(report["issues"])

    def test_low_register_preserved_in_pcm(self):
        x = probe(88)
        y, report = repair(x)
        v = analyze(y)
        self.assertAlmostEqual(np.median(v.p), 88, delta=1)
        self.assertFalse(report["edits"])
        self.assertEqual(len(x), len(y))

    def test_no_generated_audio_in_silence(self):
        reference = probe(164)
        y, _ = repair(np.zeros_like(reference), reference)
        self.assertEqual(abs(y).max(), 0.0)

    def test_negative_samples_and_wrong_reference_rejected(self):
        # Nonfinite samples must never reach the Praat C API.
        with self.assertRaises(ValueError):
            repair(np.full(FS, np.nan))
        with self.assertRaises(ValueError):
            repair(probe(150), probe(151, seconds=1.95))
