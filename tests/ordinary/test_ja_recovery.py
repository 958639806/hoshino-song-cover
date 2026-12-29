"""Regression probes with synthetic posteriors, not recordings or service calls."""
from pathlib import Path
from unittest.mock import patch
import io
import sys
import unittest

import numpy as np
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"))
import sung_japanese as singer


RATE = 16000


def aligner():
    rec = object.__new__(singer.PhoneAligner)
    rec.vocab = {s: i for i, s in enumerate(("PAD", "a", "k", "e", "n", "u", "i", "s", "sil", "pau"))}
    return rec


def frames(rec, phones, centers, count=100):
    table = np.full((count, len(rec.vocab)), 1e-9)
    table[:, 0] = 1.
    for p, j in zip(phones, centers):
        if p:
            table[j, 0] = .04
            table[j, rec.vocab[p]] = .96
    return np.log(table)


def signal(hz, secs=2.5, rate=RATE):
    return .12 * np.sin(np.arange(round(secs * rate)) * (2 * np.pi * hz / rate))


def source(y):
    f = io.BytesIO()
    sf.write(f, y, RATE, format="WAV", subtype="FLOAT")
    f.seek(0)
    return sf.SoundFile(f)


class JapaneseRetryTests(unittest.TestCase):
    def setUp(self):
        self.rec = aligner()
        self.phones = ["k", "a", "s", "u"] * 2

    def test_short_high_uses_two_clocks(self):
        y = signal(410)
        q = ["k", "a", "k", "a"]
        begin = RATE // 2
        voice = y[begin:begin+RATE]
        p = frames(self.rec, q, [22, 37, 53, 67])
        p2 = frames(self.rec, q, [23, 38, 56, 70])
        with source(y) as src, patch.object(self.rec, "posterior", side_effect=[p, p2]) as infer:
            result = singer._short_ja_context(self.rec, src, begin, voice, q)
            self.assertEqual(infer.call_count, 2)
            marks, words = result
            self.assertEqual(words, q)
            self.assertTrue(np.all((marks[:, 0] >= 0) & (marks[:, 0] < 1.)))
            self.assertAlmostEqual(marks[-1, 0], .867, delta=.025)

    def test_short_rejects_disagreement_and_padding(self):
        high = signal(450)
        q = ["k", "a", "s", "i"]
        first = frames(self.rec, q, [22, 34, 48, 60])
        for second in (frames(self.rec, q, [30, 44, 56, 71]),
                       frames(self.rec, q, [10, 11, 12, 13]),
                       frames(self.rec, ["s"] * 4, [22, 34, 48, 60])):
            with source(high) as src, patch.object(self.rec, "posterior", side_effect=[first, second]):
                self.assertIsNone(singer._short_ja_context(self.rec, src, 4000, high[:RATE], q))

    def test_silence_low_and_truncated_source_not_eligible(self):
        for y, start in ((np.zeros(30000), 3000), (signal(183), 9000),
                         (signal(370), 10), (signal(400), 24000)):
            with source(y) as src, patch.object(self.rec, "posterior") as infer:
                self.assertIsNone(singer._short_ja_context(self.rec, src, start, y[:RATE], self.phones))
                infer.assert_not_called()

    def test_stereo_two_analyses_and_monotonicity(self):
        centers = np.arange(8) * 6 + 12
        p = frames(self.rec, self.phones, centers)
        # Scale physical centers (including the 12.5 ms frame offset), not
        # the index of the padded frame. The padding itself is not slowed.
        seconds = .0125 + (centers-10)*.02
        on_slow_clock = np.rint((seconds/.8 - .0125)/.02).astype(int) + 10
        q = frames(self.rec, self.phones, on_slow_clock)
        marks, heard = singer._ja_joint_marks(self.rec, [(1., p), (.8, q)], 1., self.phones)
        self.assertEqual(heard, self.phones)
        self.assertTrue(np.all(np.diff(marks[:, 0]) > 0))
        self.assertEqual(int(np.sum(marks[:, 1] > .12)), len(self.phones))

    def test_single_source_wrong_word_and_repeated_view_fail(self):
        p = frames(self.rec, self.phones, np.arange(8) * 6 + 12)
        empty = frames(self.rec, [], [])
        other = frames(self.rec, ["n", "e"] * 4, np.arange(8)*7+12)
        for views in ([(1., p), (.8, empty)], [(1., p), (1., p)],
                      [(1., other), (.9, other)]):
            self.assertIsNone(singer._ja_joint_marks(self.rec, views, 1., self.phones))

    def test_prior_take_is_not_a_substitute_for_current_evidence(self):
        stereo = np.column_stack((signal(350), signal(440)))
        n = len(self.phones)
        stamps = .09 + np.arange(n)*.11
        initial = np.column_stack((stamps, np.ones(n)))
        current = initial.copy()
        current[2:, 0] += .025
        prior = dict(phones=n, matched=n, speech_per=0., sung_per=.10, start=5., end=6.)
        with source(stereo) as src, patch.object(self.rec, "posterior") as infer:
            def run(old, marks=initial):
                return singer._repeat_ja_stereo(self.rec, src, 250, stereo[:RATE, 0],
                                                self.phones, marks, old)
            for history in ([], [prior | {"phones": n-1}], [prior | {"matched": 1}],
                            [prior | {"speech_per": .50}], [prior | {"sung_per": .50}],
                            [prior | {"end": 5.2}]):
                self.assertIsNone(run(history))
            infer.assert_not_called()
            infer.return_value = frames(self.rec, [], [])
            self.assertIsNone(run([prior]))
            def local(_audio, sr):
                times = current[:, 0] * RATE / sr
                return frames(self.rec, self.phones, np.rint((times-.0125)/.02).astype(int) + 10)
            infer.side_effect = local
            self.assertIsNone(run([prior], initial + [0., -1.]))
            self.assertIsNone(run([prior], initial + [.20, 0.]))
            marked, _ = run([prior])
            np.testing.assert_allclose(marked[:, 0], current[:, 0], atol=.011)

    def test_context_phones_outside_the_phrase_cannot_supply_support(self):
        raw = frames(self.rec, self.phones, 10 + np.arange(8)*6)
        slow = frames(self.rec, self.phones, 10 + np.rint(np.arange(8)*6/.80).astype(int))
        views = [(1., raw), (.8, slow)]
        result = singer._ja_joint_marks(self.rec, views, 1., self.phones, shift=-.08)
        if result is not None:
            found, decoded = result
            self.assertLess(len(decoded), len(self.phones))
            self.assertTrue(np.all(found[found[:, 0] < .08, 1] == 0))
        self.assertIsNone(singer._ja_joint_marks(self.rec, views, 1., self.phones, shift=.60))

    def test_repeated_word_witness_must_cover_both_halves(self):
        stereo = np.column_stack((signal(350), signal(380)))
        with source(stereo) as src:
            for parts, ok in (([0, 1, 2, 3, 4, 5, 6, 7], True), ([0, 1, 2, 3], False),
                              ([0, 2, 4, 6], False), ([0, 1, 6, 7], False)):
                seq = [self.phones[j] for j in parts]
                def fake(prefix):
                    return frames(self.rec, seq, [10+prefix+4+5*j for j in parts])
                with patch.object(self.rec, "posterior", side_effect=[fake(8), fake(8), fake(3), fake(3)]):
                    out = singer._ja_stereo_witness(self.rec, src, 0., .5, 1.5, self.phones)
                self.assertEqual(out is not None, ok)

    def test_stereo_no_shift_evidence_or_crossing_next_boundary(self):
        init = np.column_stack((np.arange(8) * .125 + .32, np.ones(8)))
        duo = np.column_stack((signal(410), signal(330)))
        for y, limits, start in ((duo, 1.51, .5), (duo, 1.9, .95),
                                 (duo[:, 0], 1.9, .5),
                                 (np.tile(duo[:, :1], (1, 2)), 1.9, .5)):
            with source(y) as src, patch.object(self.rec, "posterior") as infer:
                self.assertIsNone(singer._late_ja_stereo(self.rec, src, 0., self.phones, .5, 1.5,
                                                        start, 1.5, limits, init, .26))
                infer.assert_not_called()

    def test_pitch_probe_never_forces_a_low_singer_up_an_octave(self):
        for hz in (107, 175, 220):
            y = signal(hz) + .9 * signal(hz*2) + .22 * signal(hz*3)
            f0 = singer.pm.Sound(y, RATE).to_pitch_ac(time_step=.005, pitch_floor=75, pitch_ceiling=900)
            self.assertIsNone(singer._ja_upper_contour(y, RATE, f0))

    def test_detect_subharmonic_only_when_the_spectrum_supports_it(self):
        from types import SimpleNamespace
        clock = np.arange(.03, 1.9, .005)
        wrong = np.full(len(clock), 440.)
        wrong[80:150] = 110.
        track = SimpleNamespace(xs=lambda: clock, selected_array={"frequency": wrong})
        for y, expect in ((signal(440), True), (signal(110)+.2*signal(440), False)):
            result = singer._ja_upper_contour(y, RATE, track)
            self.assertEqual(result is not None, expect)
            if expect:
                (_, freq), n = result
                self.assertGreaterEqual(n, 68)
                self.assertLess(np.max(abs(freq-440)), 3)
