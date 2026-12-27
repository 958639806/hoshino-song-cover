"""Non-musical tests for syllable verification, timing and expressive edits."""

import unittest
from pathlib import Path
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"))

import numpy as np
from vocal_polish.media import FS
from vocal_polish.analysis import Track, HOP, analyze
from vocal_polish.syllables import Mark, Post
from vocal_polish.performance import improve, verify_attack, check_words
from vocal_polish.phrasing import phrase_ends
from vocal_polish.sustain import expression
from vocal_polish.wordtiming import Pair, moves, clock, matching, wsola
from vocal_polish.onsets import Attack, fingerprint, highpass, templates, reuse


def steady(seconds=2.0, pitch=225.0, mod=0.0):
    t = np.arange(round(seconds * FS)) / FS
    f = pitch * 2 ** ((mod * np.sin(2 * np.pi * 5.21 * t)) / 1200.0)
    phase = 2 * np.pi * np.cumsum(f) / FS
    return 0.10 * np.sin(phase) + 0.033 * np.sin(2 * phase + 0.31)


def mock_post(entries, seconds=2.0):
    tokens = ("", "ka", "ta", "la", "tu", "ti")
    t = np.arange(0, seconds, 0.02)
    p = np.zeros((len(t), len(tokens)), dtype="f4")
    p[:, 0] = 1.0
    for tok, start, confidence in entries:
        i = round(start / 0.02)
        p[i, 0] = 1.0 - confidence
        p[i, tokens.index(tok)] = confidence
    return Post(t, p, tokens)


def fixture(seconds, stop):
    t = np.arange(0, seconds, HOP)
    pitch = np.full_like(t, 218.0)
    pitch[t > stop] = 0.0
    level = np.where(pitch > 0, -21.0, -78.0)
    return Track(t, pitch, np.where(pitch > 0, 0.94, 0.0), level, level.copy(), level - 25, level - 15, 105)


class OnsetTests(unittest.TestCase):
    def test_only_strong_same_reading_is_selected(self):
        clip = np.zeros(round(0.12 * FS))
        weak = Attack("kan", 0.1, 0.22, -14.0, 0.97, clip, 1)
        clean = Attack("kan", 0.9, 1.02, -2.0, 0.93, clip, 1)
        different = Attack("tan", 0.6, 0.72, 1.0, 0.99, clip, 1)
        self.assertEqual(list(templates([weak, different])), [])
        self.assertEqual(list(templates([weak, clean, different])), [(weak, clean)])
        clean.confidence = 0.58
        self.assertFalse(list(templates([weak, clean])))

    def test_prove_recording_not_just_same_phoneme(self):
        rng = np.random.default_rng(65)
        audio = rng.standard_normal(FS) * 0.03
        q = audio[10000:16000]
        take = Attack("ka", 0.0, len(q) / FS, -14.0, 0.95, q, 1)
        evidence = fingerprint(take, highpass(audio), 0)
        self.assertIsNotNone(evidence)
        self.assertGreaterEqual(evidence[0][0], 6)
        self.assertIsNone(fingerprint(take, highpass(rng.normal(size=FS)), 0))

    def test_different_recording_alone_is_not_a_donor(self):
        x = steady()
        clip = np.zeros(round(0.12 * FS))
        weak = Attack("kan", 0.02, 0.13, -10.0, 0.98, clip, 1)
        donor = Attack("kan", 0.22, 0.33, -1.0, 0.96, clip, 2)
        p = mock_post([])
        with patch("vocal_polish.onsets.find_matches", return_value=[]) as search:
            after, selected = reuse(x, analyze(x), p, [weak, donor])
        self.assertTrue(search.called)
        self.assertEqual(selected, [])
        np.testing.assert_array_equal(x, after)

    def test_weak_asr_index_requires_strict_source_evidence(self):
        from vocal_polish.onsets import find_matches

        p = mock_post([("ka", 0.66, 0.0005)])
        samples = np.zeros(FS)
        token = Attack("ka", 0, 0.12, -13.0, 0.97, np.zeros(5000), 1)
        with patch("vocal_polish.onsets.fingerprint", return_value=((5, 0.92), 0.66, 0.60, 0.71)):
            self.assertFalse(find_matches(token, samples, p))
        with patch("vocal_polish.onsets.fingerprint", return_value=((10, 0.89), 0.66, 0.60, 0.71)):
            self.assertEqual(len(find_matches(token, samples, p)), 1)

    def test_low_score_needs_both_window_checks(self):
        class Fake:
            def __init__(self, good):
                self.good = good
                self.calls = 0

            def infer(self, clip, volatile):
                self.calls += 1
                return mock_post(
                    [
                        (
                            "ka" if self.good or self.calls == 1 else "ti",
                            0.40 if self.calls == 1 else 1.04,
                            0.88,
                        )
                    ]
                )

        edit = dict(_phone="ka", _at=1.4)
        x = np.zeros(6 * FS)
        self.assertTrue(verify_attack(edit, mock_post([]), mock_post([]), x, Fake(True)))
        self.assertFalse(verify_attack(edit, mock_post([]), mock_post([]), x, Fake(False)))

    def test_correlation_cannot_make_a_vowel_donor(self):
        from vocal_polish.onsets import describe

        x = steady()
        self.assertIsNone(describe(x, analyze(x), Mark("ma", 0.23, 0.99), 1))


class AlignerTests(unittest.TestCase):
    def test_repeated_token_may_not_consume_one_anchor_twice(self):
        a = mock_post([("ta", 0.44, 0.95), ("ta", 0.58, 0.9), ("la", 0.88, 0.93)])
        b = mock_post([("ta", 0.46, 0.86), ("la", 0.88, 0.93)])
        pairs = matching(a, b)
        self.assertEqual(len({x.dst for x in pairs}), 2)
        self.assertEqual(len(pairs), 2)
        self.assertAlmostEqual(pairs[0].src, 0.44)

    def test_locked_region_preserved_and_no_change_to_total_length(self):
        pairs = [
            Pair(0.35, 0.39, 0.97),
            Pair(0.60, 0.65, 0.88),
            Pair(0.85, 0.91, 0.9),
            Pair(1.25, 1.22, 0.85),
        ]
        protected = [(0.48, 0.68)]
        shifts = moves(pairs, 2.0, protected)
        self.assertNotIn(0.6, dict(shifts))
        s, t = clock(2.0, pairs, shifts, protected)
        self.assertTrue(np.all(np.diff(t) > 0))
        self.assertEqual((s[0], t[0], s[-1], t[-1]), (0.0, 0.0, 2.0, 2.0))
        x = steady()
        y = wsola(x, s, t)
        self.assertEqual(len(x), len(y))
        np.testing.assert_allclose(
            y[int(FS * 0.51) : int(FS * 0.65)], x[int(FS * 0.51) : int(FS * 0.65)], atol=1.0e-9
        )
        self.assertAlmostEqual(np.median(analyze(y).p), 225.0, delta=1.0)

    def test_missing_or_degraded_word_rejects_warp(self):
        pairs = [Pair(0.6, 0.66, 0.98)]
        self.assertTrue(check_words(pairs, [(0.6, 0.04)], mock_post([]), mock_post([("la", 0.66, 0.97)])))

    def test_single_unmatched_peer_is_not_a_shift(self):
        self.assertEqual(moves([Pair(0.52, 0.62, 0.93)], 1.0), [])

    def test_shorten_only_corroborated_tail(self):
        old = fixture(2.0, 1.64)
        ref = fixture(2.0, 1.03)
        for a in (ref, old):
            a.p[360:] = 218
            a.level[360:] = -21.0
            a.base[360:] = -21.0
            a.conf[360:] = 0.93
        x = steady()
        after, edits = phrase_ends(x, old, ref, 0.0)
        self.assertTrue(any(e["kind"] == "release" for e in edits))
        self.assertLess(np.max(abs(after[round(1.3 * FS) : round(1.5 * FS)])), 0.003)
        np.testing.assert_allclose(after[round(1.8 * FS) :], x[round(1.8 * FS) :], atol=1.0e-9)
        unchanged, blocked = phrase_ends(x, old, ref, 0.0, [Pair(1.21, 1.22, 0.98)])
        np.testing.assert_array_equal(unchanged, x)
        self.assertEqual(blocked, [])

    def test_continuous_tail_and_clip_end_untouched(self):
        t = fixture(2.0, 2.0)
        x = steady()
        y, items = phrase_ends(x, t, t, 0.0)
        self.assertFalse(items)
        np.testing.assert_array_equal(x, y)


class ExpressTests(unittest.TestCase):
    def test_motion_on_flat_vowel_is_small_and_edge_safe(self):
        x = steady()
        out, items = expression(x, analyze(x))
        self.assertTrue(items)
        self.assertGreater(items[0]["added_cents"], 5.0)
        self.assertLessEqual(items[0]["added_cents"], 19.0)
        f = analyze(out)
        self.assertLess(abs(np.median(f.p) - 225), 1.2)
        self.assertLess(np.percentile(abs(1200 * np.log2(f.p[f.p > 0] / 225)), 97), 25)
        np.testing.assert_allclose(out[:100], x[:100], atol=1.0e-10)
        np.testing.assert_allclose(out[-30:], x[-30:], atol=1.0e-10)

    def test_existing_vibrato_not_doubled(self):
        x = steady(mod=39.0)
        y, items = expression(x, analyze(x))
        self.assertFalse(any(it["added_cents"] > 0 for it in items))

    def test_unvoiced_and_short_sound_are_not_modulated(self):
        for x in [np.zeros(FS), steady(0.25)]:
            y, items = expression(x, analyze(x))
            self.assertFalse(items)
            np.testing.assert_array_equal(x, y)

    def test_no_asr_preserves_offline_path(self):
        x = steady(1.1)
        y, r = improve(x, x.copy(), reader=None)
        self.assertFalse(r["asr"])
        self.assertEqual(len(y), len(x))
        self.assertTrue(np.isfinite(y).all())

    def test_reader_failure_during_verification_excludes_unverified_edits(self):
        x = steady()

        class Failing:
            calls = 0
            hit_count = 0
            run_count = 0

            def infer(self, clip, volatile=False):
                self.calls += 1
                if self.calls >= 3:
                    raise RuntimeError("reader interrupted")
                offset = 0.06 if self.calls == 2 else 0.0
                return mock_post([(p, s + offset, 0.94) for p, s in [("ta", 0.4), ("tu", 0.65), ("la", 1.2)]])

        limited = Failing()
        with self.assertRaisesRegex(RuntimeError, "reader interrupted"):
            improve(x, x.copy(), reader=limited)
        self.assertEqual(limited.calls, 3)

    def test_disabling_expression(self):
        x = steady()
        out, items = expression(x, analyze(x), amount=0.0)
        self.assertFalse(items)
        np.testing.assert_array_equal(x, out)
