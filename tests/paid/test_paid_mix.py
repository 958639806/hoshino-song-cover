from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import tempfile
import unittest
import wave

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages" / "song-cover-paid" / "scripts"))
from paid_mix import HOP, RATE, apply_envelope, limit_vocal_peaks, mix_stems, onset_lag, vocal_gain, voice_levels


class PaidMixTest(unittest.TestCase):
    def test_neighbouring_syllables_recover_without_chasing_a_brief_gap(self):
        reference = np.full(800, -20.)
        take = reference.copy()
        for start in range(100, 700, 100):
            take[start:start+50] -= 8
        # A short consonant in a different voice can peak at a different time.
        take[310:312] -= 35
        gain_db = 20 * np.log10(vocal_gain(reference, take))
        output = take + gain_db
        self.assertLess(abs(np.median(output[320:337]) - np.median(output[370:387])), 2)
        self.assertLess(np.max(np.abs(np.diff(gain_db[305:318]))), .6)

    def test_single_peak_only_changes_nearby_audio(self):
        audio = np.full(RATE * 2, .2, dtype=np.float32)
        audio[RATE] = 3.0
        limit_vocal_peaks(audio)
        self.assertLessEqual(float(np.max(np.abs(audio))), .921)
        np.testing.assert_allclose(audio[:RATE//2], .2)
        np.testing.assert_allclose(audio[-RATE//2:], .2)

    def test_sub_window_silence_has_exact_duration(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, result = root / "silence.f32", root / "result.f32"
            np.zeros(300, dtype="<f4").tofile(source)
            apply_envelope(source, source, result)
            np.testing.assert_array_equal(np.fromfile(result, dtype="<f4"), np.zeros(300))

    def test_different_voice_keeps_origin_and_only_corrects_confirmed_delays(self):
        rng = np.random.default_rng(2)
        times = np.arange(8 * RATE) / RATE
        accents = np.zeros(len(times))
        onset = 0.12
        while onset < 7.85:
            width = rng.uniform(0.09, 0.22)
            section = (times >= onset) & (times < onset + width)
            phase = (times[section] - onset) / width
            accents[section] = (rng.uniform(0.4, 1) * np.minimum(1, phase * 7)
                                * np.exp(-phase * 1.8) * np.minimum(1, (1 - phase) * 12))
            onset += width + rng.uniform(0.015, 0.16)
        ref_voice = np.sin(2 * np.pi * 270 * times) + 0.2 * np.sin(2 * np.pi * 655 * times)
        new_voice = np.sin(2 * np.pi * 419 * times + 0.4) + 0.3 * np.sin(2 * np.pi * 997 * times)
        ref = (accents * ref_voice * 0.3).astype("<f4")
        take = (accents * new_voice * 0.3).astype("<f4")
        ref_levels = voice_levels(ref)
        self.assertEqual(onset_lag(ref_levels, voice_levels(take)), 0)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            original, converted, result = [root / filename for filename in ("ref", "take", "out")]
            ref.tofile(original)
            for steps in (8, -7):
                shift = steps * HOP
                shifted = np.zeros_like(take)
                if shift > 0:
                    shifted[shift:] = take[:-shift]
                else:
                    shifted[:shift] = take[-shift:]
                self.assertEqual(onset_lag(ref_levels, voice_levels(shifted)), steps)
                shifted.tofile(converted)
                apply_envelope(original, converted, result)
                audio = np.fromfile(result, dtype="<f4")
                self.assertEqual(len(audio), len(ref))
                # A positive gain changes emphasis, never the phase or pitch
                # of aligned voiced samples; in particular never cut the intro.
                np.testing.assert_array_equal(np.sign(audio[RATE:-RATE]), np.sign(take[RATE:-RATE]))
            take[:RATE].tofile(converted)
            apply_envelope(original, converted, result)
            audio = np.fromfile(result, dtype="<f4")
            self.assertEqual(len(audio), len(ref))
            self.assertTrue(np.all(audio[RATE:] == 0))

    def test_concurrent_exports_publish_one_complete_result(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source.wav"
            samples = 4800 * np.sin(2 * np.pi * 320 * np.arange(RATE // 5) / RATE)
            with wave.open(str(source), "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(RATE)
                out.writeframes(samples.astype("<i2").tobytes())
            def render():
                return mix_stems(source, source, source, root / "out", song_title="样/例")
            with ThreadPoolExecutor(2) as pool:
                first, second = [future.result() for future in [pool.submit(render), pool.submit(render)]]
            self.assertEqual(first, second)
            self.assertEqual(first["mix"].name, "样_例-Fish混合.mp3")
            self.assertEqual(len(list((root / "out").iterdir())), 1)
            for path in first.values():
                self.assertTrue(path.stat().st_size > 0)


if __name__ == "__main__":
    unittest.main()
