"""Check the Fish source-pitch analysis independently of the original song."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, call, patch

import numpy as np
import parselmouth as pm
from parselmouth.praat import run

SCRIPTS = Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"
sys.path.insert(0, str(SCRIPTS))
import phrase_cover
from sung_japanese import _verified_pitch_trial, acceptable


RATE = 44100


def harmonic(hz):
    phase = 2 * np.pi * np.cumsum(np.broadcast_to(hz, (RATE,))) / RATE
    return sum(.16 / k * np.sin(k * phase) for k in range(1, 12))


def render(signal, blend=0.):
    time = np.arange(0., 1., .005)
    target = (time, np.full(len(time), 230.))
    run("random_initializeWithSeedUnsafelyButPredictably (1)")
    with patch.object(phrase_cover.sf, "read", return_value=(signal[:, None], RATE)):
        wave, rate = phrase_cover.render_phrase(
            Path("fixture.wav"), [(0., 0.), (1., 1.)], target, intonation_mix=blend)
    return wave, rate


class SpeechPitchTest(unittest.TestCase):
    @staticmethod
    def result(exact):
        return (0., None, {"phones": 4, "speech_per": 0., "matched": 1, "mean_error_ms": 2,
                           "blind_edits": 4-exact, "blind_exact": exact})

    def test_retry_only_after_a_low_register_diction_failure(self):
        good, rejected = self.result(4), self.result(2)
        for floor, trial1 in [(125, rejected), (125, good), (70, good)]:
            render_take = Mock(return_value=trial1)
            self.assertIs(_verified_pitch_trial(render_take, floor, 0.), trial1)
            render_take.assert_called_once_with(floor)
        for failure in (rejected, ValueError("no stable voiced region")):
            render_take = Mock(side_effect=[failure, good])
            best = _verified_pitch_trial(render_take, 70, 0.)
            self.assertEqual(render_take.call_args_list, [call(70), call(125)])
            self.assertTrue(best[2]["speech_pitch_fallback"])
            self.assertTrue(acceptable(best[2], 0.))

    def test_unverified_word_never_becomes_verified_just_because_of_retry(self):
        for second in (self.result(2), ValueError("no reliable anchors")):
            render_take = Mock(side_effect=[self.result(3), second])
            best = _verified_pitch_trial(render_take, 70, 0.)
            self.assertFalse(acceptable(best[2], 0.))
            self.assertEqual(render_take.call_count, 2)

    def assert_follows_guide(self, signal, start, end):
        self.assertEqual(phrase_cover.speech_pitch_floor(signal, RATE), 70)
        wave, rate = render(signal)
        self.assertEqual(rate, RATE)
        self.assertEqual(len(wave), len(signal))
        pitch = pm.Sound(wave, rate).to_pitch_ac(time_step=.005, pitch_floor=65, pitch_ceiling=850)
        hz = pitch.selected_array["frequency"][(pitch.xs() >= start) & (pitch.xs() <= end)]
        self.assertGreater(np.mean((hz > 205) & (hz < 258)), .90)

    def test_low_spoken_fundamental_tracks_target_without_transposing_song(self):
        for hz in (85., 110., 120.):
            with self.subTest(hz=hz):
                self.assert_follows_guide(harmonic(hz), .1, .9)

    def test_mid_phrase_dip_is_retuned_even_when_median_is_above_125(self):
        time = np.arange(RATE) / RATE
        speech = harmonic(np.where((time > .37) & (time < .63), 104., 165.))
        self.assert_follows_guide(speech, .41, .59)

    def test_high_voice_retains_the_existing_output_including_intonation(self):
        time = np.arange(RATE) / RATE
        speech = harmonic(285. + 35. * np.sin(4. * np.pi * time))
        self.assertEqual(phrase_cover.speech_pitch_floor(speech, RATE), 125)
        for blend in (0., .3):
            with self.subTest(blend=blend):
                actual, _ = render(speech, blend)
                with patch.object(phrase_cover, "speech_pitch_floor", return_value=125):
                    baseline, _ = render(speech, blend)
                np.testing.assert_array_equal(actual, baseline)

    def test_silence_short_spans_and_isolated_low_dips_keep_the_default(self):
        time = np.arange(RATE) / RATE
        short_dip = harmonic(np.where((time > .47) & (time < .53), 98., 165.))
        for speech in (short_dip, np.zeros(RATE), harmonic(99.)[:RATE // 20]):
            self.assertEqual(phrase_cover.speech_pitch_floor(speech, RATE), 125)


if __name__ == "__main__":
    unittest.main()
