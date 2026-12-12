"""Exercise transposition without fetching Fish takes or downloading speech models."""
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np
import parselmouth as pm
import soundfile as sf

SCRIPTS = Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"
sys.path.insert(0, str(SCRIPTS))
import line_resume
import phrase_cover
import score_guide
import sung_japanese as singer


RATE = singer.RATE
PHONES = ["a", "i", "u", "e"]


def tone(hz):
    phase = (2 * np.pi * hz / RATE) * np.arange(RATE)
    return sum((.18 / k) * np.sin(k * phase) for k in range(1, 9))


class FixedTiming:
    """Replace the linguistic models, leaving acoustic analysis and PSOLA intact."""

    def sequence(self, text):
        return PHONES

    def posterior(self, wave, rate):
        return None

    def decoded(self, post, *args):
        return PHONES

    def align(self, post, phones, origin=0.):
        return np.c_[origin + .085 + np.arange(4) * .25, np.ones(4)]

    def verify_singing(self, wave, rate, phones):
        return {"edits": 0, "exact": 4}


class PitchShiftTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.take = self.base / "cache/fish-takes" / ("a" * 64) / "speech.wav"
        self.dest = self.base / "cache/jobs" / ("b" * 64) / "sung.pending.wav"
        self.guide = self.base / "guide.wav"
        self.dest.parent.mkdir(parents=True)
        self.take.parent.mkdir(parents=True)
        (self.dest.parent / ".lock").touch()
        sf.write(self.take, tone(185), RATE)
        sf.write(self.guide, np.r_[tone(300), tone(350)], RATE)
        self.lines = [(0., 1., "repeat"), (1., 2., "repeat")]
        self.enterContext(patch.object(singer, "aligner", return_value=FixedTiming()))
        self.enterContext(patch.object(singer, "line_readings", return_value=("repeat", ["repeat"])))
        self.enterContext(patch.object(singer, "phrase_windows", side_effect=lambda src, origin, lines, *_:
                                       ([(a, b) for a, b, _ in lines], {})))
        self.get_take = self.enterContext(patch.object(singer, "get_take", return_value=(self.take, False)))
        self.enterContext(patch.dict(sys.modules, {"mandarin": SimpleNamespace(
            pause_reading=lambda words, *_: words, fallback_readings=lambda *args, **kw: [])}))

    def sing(self, language="zh", **settings):
        result = singer.sing(self.base, self.guide, 0., self.lines, 0., self.lines[-1][1],
                             self.dest, language=language, **settings)
        wave, rate = sf.read(self.dest)
        self.assertEqual(rate, RATE)
        self.assertEqual(len(wave), len(self.lines) * RATE)
        return result, wave

    def check_hz(self, wave, expected):
        pitch = pm.Sound(wave, RATE).to_pitch_ac(time_step=.005, pitch_floor=65, pitch_ceiling=850)
        measured = pitch.selected_array["frequency"]
        middle = measured[(pitch.xs() > .1) & (pitch.xs() < .9)]
        self.assertGreater(np.mean(np.abs(middle / expected - 1.) < .025), .95)

    def test_invalid_shifts_do_not_load_a_model_or_get_a_take(self):
        with patch.object(singer, "aligner") as load:
            for value in (-19, 19, False, True, None, "1", float("nan"), 2.5):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    self.sing(transpose_semitones=value)
            load.assert_not_called()
            self.get_take.assert_not_called()

    def test_plan_runs_once_after_windows_before_resume_and_counts_only_fresh_requests(self):
        def choose():
            self.assertTrue(singer.phrase_windows.called)
            self.get_take.assert_not_called()
            return -12, 2

        planner = Mock(side_effect=choose)
        with patch.object(line_resume, "runtime_id", return_value="fixture"), \
                patch.object(line_resume, "DISK_RESERVE", 0):
            info, wave = self.sing(plan_key=planner, resume_source="d"*64)
            planner.assert_called_once_with()
            self.assertEqual(info["fish_requests"], 2)
            self.assertEqual(info["transpose_semitones"], -12)
            self.check_hz(wave[:RATE], 150)
            self.check_hz(wave[RATE:], 175)
            same, resumed = self.sing(transpose_semitones=-12, resume_source="d"*64)
            self.assertEqual(same["resumed_lines"], 2)
            self.assertEqual(same["fish_requests"], 0)
            np.testing.assert_array_equal(resumed, wave)
            changed, _ = self.sing(plan_key=lambda: (0, 0), resume_source="d"*64)
            self.assertEqual(changed["resumed_lines"], 0)

    def test_invalid_or_conflicting_plans_fail_before_a_render(self):
        chooser = Mock(return_value=(1, 1))
        with self.assertRaises(ValueError):
            self.sing(transpose_semitones=-1, plan_key=chooser)
        with patch.object(singer, "phrase_windows", side_effect=ValueError("invalid timing")):
            with self.assertRaisesRegex(ValueError, "timing"):
                self.sing(plan_key=chooser)
        chooser.assert_not_called()
        for invalid in [(19, 0), (1.25, 0), (True, 0), (0, True), (0, -1)]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.sing(plan_key=lambda: invalid)
        self.get_take.assert_not_called()

    def test_zero_is_a_no_op_and_the_measured_track_is_immutable(self):
        contour = np.array([0., .005, .010]), np.array([140., 230., 185.])
        self.assertIs(phrase_cover.transpose_pitch(contour, 0), contour)
        for amount in (-18, 18):
            t, hz = phrase_cover.transpose_pitch(contour, amount)
            self.assertIs(t, contour[0])
            np.testing.assert_allclose(hz, contour[1] * (2 ** (amount / 12)))
        np.testing.assert_array_equal(contour[1], [140., 230., 185.])
        _, baseline = self.sing()
        report, explicit_zero = self.sing(transpose_semitones=0)
        np.testing.assert_array_equal(explicit_zero, baseline)
        self.assertNotIn("transpose_semitones", report)

    def test_repeated_mandarin_takes_retain_each_melody_and_resume_only_in_the_same_key(self):
        with patch.object(line_resume, "runtime_id", return_value="fixture"), \
                patch.object(line_resume, "DISK_RESERVE", 0):
            for amount, hits in [(0, 0), (-12, 0), (-12, 2), (3, 0)]:
                with self.subTest(amount=amount):
                    info, wave = self.sing(transpose_semitones=amount, resume_source="d"*64)
                    self.assertEqual(info["resumed_lines"], hits)
                    self.assertEqual(info.get("transpose_semitones", 0), amount)
                    self.assertTrue(info["lines"][1]["reused_take"])
                    for segment, original in zip(np.split(wave, 2), (300., 350.)):
                        self.check_hz(segment, original * 2 ** (amount / 12))

    def test_japanese_high_register_recovery_precedes_the_shift(self):
        self.lines = self.lines[:1]
        hz = np.r_[np.full(50, 150.), np.full(150, 600.)]
        track = SimpleNamespace(selected_array={"frequency": hz}, xs=lambda: np.arange(len(hz)) * .005)
        fake_pm = SimpleNamespace(Sound=lambda *_: SimpleNamespace(to_pitch_ac=lambda **kw: track))
        contours = []

        def tune(rec, take, phones, marks, left, right, pitch, guide_per, **kw):
            contours.append(pitch[1])
            if not kw["stable_noise"]:
                raise ValueError("retry the high contour")
            return 0., tone(300.), dict(phones=4, matched=4, mean_error_ms=0, speech_per=0.,
                                        sung_per=0., sung_phone_exact=4)

        with patch.object(singer, "pm", fake_pm), patch.object(singer, "tune_line", side_effect=tune):
            info, _ = self.sing(language="ja", transpose_semitones=-12)
        self.assertEqual(len(contours), 2)
        np.testing.assert_array_equal(contours[0], hz / 2)
        np.testing.assert_array_equal(contours[1], np.full(150, 300.))
        self.assertEqual(info["lines"][0]["pitch_contour"], "sustained_high")

    def test_estimated_repeat_can_refit_the_same_take_without_another_key_or_order(self):
        timed = np.c_[[.14,.36,.57,.83], np.full(4,.18), np.ones(4)]
        jobs = []
        def tune(rec,take,phones,marks,left,right,pitch,guide_per,**kw):
            jobs.append((take, float(marks[0,0]), float(np.median(pitch[1]))))
            accepted = len(jobs) == 1 or marks[0,0] < 1.05
            errors = 0 if accepted else 3
            return 0.,tone(160.),dict(phones=4, matched=3, mean_error_ms=5, speech_per=0.,
                                      sung_per=0., blind_edits=errors, blind_exact=4-errors)
        with patch.object(FixedTiming, "align", side_effect=ValueError("no confident timing")), \
                patch.object(sys.modules["mandarin"],"estimated_landmarks",
                             side_effect=lambda *a:timed.copy(),create=True), \
                patch.object(singer,"tune_line",side_effect=tune):
            info,_ = self.sing(transpose_semitones=-12)
        self.assertEqual(len(jobs),3)
        self.assertEqual(len({row[0] for row in jobs}),1)
        np.testing.assert_allclose([row[2] for row in jobs], [150.,175.,175.], atol=1.)
        self.assertEqual(info["lines"][1]["guide_timing"],"expanded_repeated_rhythm")
        self.assertTrue(info["lines"][1]["reused_take"])
        self.assertEqual(self.get_take.call_count,2)
        self.assertTrue(self.get_take.call_args.kwargs["cache_only"])

    def test_mandarin_low_register_and_intonation_retries_share_the_selected_key(self):
        self.lines = self.lines[:1]
        attempts = []

        def tune(rec, take, phones, marks, left, right, pitch, guide_per, **kw):
            blend = kw.get("intonation_mix", 0.)
            attempts.append((blend, np.median(pitch[1])))
            misses = 0 if blend == .60 else 3
            return 0., tone(150.), dict(phones=4, matched=4, mean_error_ms=0, speech_per=0.,
                                        sung_per=0., blind_edits=misses, blind_exact=4-misses)

        with patch.object(singer, "tune_line", side_effect=tune):
            info, _ = self.sing(transpose_semitones=-12)
        self.assertEqual([blend for blend, hz in attempts], [0., 0., .30, .60])
        self.assertEqual(self.get_take.call_args.kwargs["direction"], singer.MANDARIN_LOW_REGISTER_DIRECTION)
        np.testing.assert_allclose([hz for blend, hz in attempts], 150., atol=1.)
        self.assertEqual(info["lines"][0]["intonation_mix"], .60)

    def test_scored_japanese_changes_the_melody_but_not_backcheck_pitches_or_slot_times(self):
        self.lines = self.lines[:1]
        cue = {"start": 0., "end": 1., "slots": [(25, phone) for phone in PHONES]}
        with patch.object(score_guide, "render_phrase", wraps=phrase_cover.render_phrase) as render:
            info, wave = self.sing(language="ja", score_cues={"repeat": cue}, transpose_semitones=-5)
        self.assertEqual(len(render.call_args_list), 3)
        pitches = [call.args[2][1] for call in render.call_args_list]
        self.check_hz(wave, 300 * 2 ** (-5 / 12))
        self.assertAlmostEqual(np.median(pitches[0]), 300 * 2 ** (-5 / 12), delta=1)
        for pitch, target in zip(pitches[1:], (220., 275.)):
            np.testing.assert_array_equal(pitch, np.full(len(pitch), target))
        self.assertEqual((info["lines"][0]["start"], info["lines"][0]["end"]), (0., 1.))


if __name__ == "__main__":
    unittest.main()
