"""Provider-free regression checks for the late Japanese recovery paths."""
import io
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"))
import sung_japanese as jp

RATE = jp.RATE
REP = ["s", "a", "a"] * 4


def tone(length=1.25, hz=220):
    return .12 * np.sin(2*np.pi*hz*np.arange(round(length*RATE))/RATE)


def anchors():
    clock = np.concatenate([np.array([.05, .09, .22]) + .29*i for i in range(4)])
    return np.column_stack((clock, np.full(len(clock), .87)))


class RepeatGuardTests(unittest.TestCase):
    def test_shape_rejects_missing_vowel_or_different_syllable(self):
        self.assertTrue(jp._repeat_core(REP))
        self.assertFalse(jp._repeat_core(REP[1:]))
        self.assertFalse(jp._repeat_core(REP[:6]))
        self.assertFalse(jp._repeat_core(["a"] * 12))
        self.assertFalse(jp._repeat_core(REP[:-1]+["i"]))

    def test_trailing_context_cannot_supply_the_last_onset(self):
        for length in (.35, .555, 1.0, 1.534):
            speaker = tone(length)
            ctx = np.full(RATE, -.28)
            def recognize(x, sr):
                self.assertEqual(sr, RATE)
                np.testing.assert_array_equal(x[:len(speaker)], speaker)
                self.assertFalse(x[len(speaker):-len(ctx)].any())
                np.testing.assert_array_equal(x[-len(ctx):], ctx)
                return -.1875 + np.arange(300)*.02
            listener = jp._JaContextListener(SimpleNamespace(posterior=recognize, vocab={},
                                                align=None, decoded=None), ctx, RATE)
            result = listener.posterior(speaker, RATE)
            self.assertLess(np.max(result), len(speaker)/RATE)
            self.assertLessEqual(len(speaker)/RATE-.02, result[-1])
        with self.assertRaises(ValueError):
            listener.posterior(np.zeros(RATE), RATE)

    def test_sustained_voicing_includes_last_word(self):
        original = tone()
        marks = anchors()[:, 0]
        starts, vowels = marks[::3], marks[1::3]
        self.assertEqual(len(jp._ja_hold_lengths(original, starts, vowels)), 4)
        for i in range(4):
            missing = original.copy()
            missing[round((vowels[i]+.045)*RATE):round((vowels[i]+.26)*RATE)] = 0.
            self.assertIsNone(jp._ja_hold_lengths(missing, starts, vowels))

    def test_different_file_identical_context_cannot_vote_twice(self):
        entries = [dict(speech_per=0., sung_per=.07, phones=10, matched=8,
                        fish_take_sha256=n, fish_text=n) for n in ("a", "b", "c")]
        def pick(base, text, language, *, voice_id, cache_only):
            self.assertTrue(cache_only)
            self.assertEqual((language, voice_id), ("ja", "v1"))
            return text, False
        class File:
            samplerate, channels = RATE, 1
            def __init__(self, name): self.name = name
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def read(self, n): return tone(1., 250 if self.name == "c" else 200)
        rec = SimpleNamespace(sequence=lambda _: ["k", "i"], align=None, decoded=None, vocab={})
        with patch.object(jp.sf, "SoundFile", File), patch.object(jp, "file_key", side_effect=lambda p: p):
            contexts = list(jp._ja_contexts(rec, Path("."), pick, "v1", entries, REP))
            self.assertEqual(len(contexts), 2)
            entries[2].update(fish_take_sha256="wrong")
            self.assertEqual(len(list(jp._ja_contexts(rec, Path("."), pick, "v1", entries, REP))), 1)

    def test_complete_onsets_do_not_excuse_truncated_vowel(self):
        listener = [Mock(), Mock()]
        a = anchors()
        heard = (a, {"edits": 0, "exact": 12}, True)
        original = tone()
        def check(audio):
            with patch.object(jp, "_ja_repeat_observation", return_value=heard):
                return jp._verify_repeat_pair(*listener, REP, a, 0., 1.25, original, audio)
        result = check(original)
        self.assertEqual(result["verified_repeats"], 4)
        self.assertEqual(result["matched"], 8)
        self.assertGreaterEqual(result["shortest_voiced_hold_ms"], 100)
        erased = original.copy()
        erased[round((a[-2, 0]+.04)*RATE):] = 0
        self.assertIsNone(check(erased))

    def test_reference_time_conflicts_and_missing_decodes(self):
        a = anchors()
        observation = (a, {"edits": 0, "exact": 12}, True)
        take = tone()
        for fault in ((a + [.085, 0.], observation[1], True),
                      (a, {"edits": 7, "exact": 5}, False),
                      (a * [1., .04], observation[1], True)):
            with patch.object(jp, "_ja_repeat_observation", side_effect=[observation, observation, observation, fault]):
                self.assertIsNone(jp._verify_repeat_pair(Mock(), Mock(), REP, a, 0., 1.25, take, take))

    def test_no_paid_fallback_for_unrelated_text(self):
        with patch.object(jp, "tune_line", side_effect=AssertionError("unreachable")), \
                patch.object(jp.sf, "read", side_effect=AssertionError("unreachable")):
            self.assertIsNone(jp._ja_retry_repeats(None, None, None, None, [], "a", REP[1:],
                                                   None, 0., 1., None, .3))
        loaded = Mock(side_effect=AssertionError("no re-synthesis"))
        with patch.object(jp.sf, "read", return_value=(tone(), RATE)):
            self.assertIsNone(jp._ja_retry_repeats(None, None, loaded, "voice", [], "a", REP,
                                                   None, 0., 1., None, .3))
        loaded.assert_not_called()

    def test_next_phrase_never_borrowed_on_weak_evidence(self):
        buf = io.BytesIO()
        sf.write(buf, tone(3.), RATE, format="WAV", subtype="FLOAT")
        buf.seek(0)
        rec = Mock()
        fetch = Mock(side_effect=AssertionError("clipped release unproven"))
        with sf.SoundFile(buf) as source:
            for first, confidence in [(.08, .99), (.45, .03)]:
                marks = anchors()
                marks[:, 0] += first
                marks[:2, 1] = confidence
                rec.align.return_value = marks
                initial = anchors()
                initial[-4:, 1] = .01
                self.assertIsNone(jp._ja_extend_repeat(
                    rec, source, 0., [(0., 1.), (1., 2.8)], [REP, REP], 0,
                    [(0., 1., "a"), (1., 2.8, "b")], 0., initial, [{"phones": 12}],
                    Path("."), fetch, "voice", 0))
        fetch.assert_not_called()
