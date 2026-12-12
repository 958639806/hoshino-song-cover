from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np
import soundfile as sf

SCRIPTS = Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"
sys.path.insert(0, str(SCRIPTS))

from vocal_dynamics import _weighted_levels, apply_vocal_dynamics


class VocalDynamicsTest(unittest.TestCase):
    def test_keeps_phrase_contrast_without_short_gain_jumps(self):
        rate = 16000
        t = np.arange(4 * rate) / rate
        carrier = np.sin(2 * np.pi * 1000 * t)
        reference = np.where(t < 2., .07, .21)
        reference *= np.where((t * 10.).astype(int) % 2, 3., 1. / 3.)

        with tempfile.TemporaryDirectory() as folder:
            dry, guide, output = [Path(folder) / name for name in ("dry.wav", "guide.wav", "output.wav")]
            sf.write(dry, carrier * .12, rate, subtype="FLOAT")
            sf.write(guide, carrier * reference, rate, subtype="FLOAT")
            apply_vocal_dynamics(dry, guide, [], output)
            times, before, _ = _weighted_levels(dry)
            _, after, _ = _weighted_levels(output)

        gain = after - before
        self.assertLess(np.max(np.abs(gain[10:-10] - gain[:-20])), 5.2)
        first = np.median(gain[(times > .3) & (times < 1.7)])
        second = np.median(gain[(times > 2.3) & (times < 3.7)])
        self.assertGreater(second - first, 2.)

    def test_preserves_quiet_breaths_silence_channels_and_peak(self):
        rate = 16000
        t = np.arange(3 * rate) / rate
        carrier = np.sin(2 * np.pi * 1000 * t)
        envelope = np.select([t < .8, t < 1.4, t < 1.8, t < 2.4], [.05, .0004, 0., .5], default=.1)
        dry_wave = carrier * envelope
        dry_wave[int(.5 * rate)] = .999
        guide_wave = carrier * np.select([t < .8, t < 1.4, t < 1.8], [.6, .09, 0.], default=.17)

        with tempfile.TemporaryDirectory() as folder:
            dry, guide, output = [Path(folder) / name for name in ("dry.wav", "guide.wav", "output.wav")]
            sf.write(dry, np.column_stack((dry_wave, -dry_wave * .5)), rate, subtype="FLOAT")
            sf.write(guide, guide_wave, rate, subtype="FLOAT")
            report = apply_vocal_dynamics(dry, guide, [], output)
            waveform, actual_rate = sf.read(output, always_2d=True)

        self.assertEqual(waveform.shape, (len(t), 2))
        self.assertEqual(actual_rate, rate)
        self.assertTrue(np.isfinite(waveform).all())
        self.assertLess(report["peak_trim_db"], 0.)
        self.assertLessEqual(np.max(np.abs(waveform)), .985001)
        np.testing.assert_allclose(waveform[:, 1], -.5 * waveform[:, 0], atol=2e-7)
        self.assertEqual(np.max(np.abs(waveform[(t > 1.5) & (t < 1.7)])), 0.)
        self.assertLessEqual(np.max(np.abs(waveform[(t > .9) & (t < 1.3)])), .000401)
