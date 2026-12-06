from pathlib import Path
import sys
import tempfile
import unittest
import wave

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages" / "song-cover-paid" / "scripts"))
from paid_mix import RATE, export_stereo_mix


def write_wav(path, audio):
    with wave.open(str(path), "wb") as output:
        output.setnchannels(audio.shape[1])
        output.setsampwidth(2)
        output.setframerate(RATE)
        output.writeframes(np.rint(audio * 32767).astype("<i2").tobytes())


class StereoMixTest(unittest.TestCase):
    def test_stereo_image_centre_gain_duration_and_peak(self):
        times = np.arange(RATE) / RATE
        side = 0.2 * np.sin(2 * np.pi * 600 * times)
        vocal = 0.2 * np.sin(2 * np.pi * 320 * times[:3 * RATE // 4])
        backing = np.column_stack((side, -side))
        # The quiet tones expose gain, phase and delay. A separate loud event
        # exceeds the bus headroom so we can also measure its linked peak limit.
        accent = slice(RATE // 2, RATE // 2 + RATE // 30)
        backing[accent] = 0.99
        vocal[accent] = 0.99
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bed, voice, mixed = (root / name for name in ("bed.wav", "voice.wav", "mix.wav"))
            write_wav(bed, backing)
            write_wav(voice, vocal[:, None])
            export_stereo_mix(bed, voice, mixed, ["-c:a", "pcm_s16le"])
            with wave.open(str(mixed), "rb") as audio:
                self.assertEqual((audio.getnchannels(), audio.getnframes()), (2, len(side)))
                stereo = np.frombuffer(audio.readframes(len(side)), "<i2").reshape(-1, 2) / 32767
        mid = (stereo[:, 0] + stereo[:, 1]) / 2
        difference = (stereo[:, 0] - stereo[:, 1]) / 2
        before = slice(RATE // 10, RATE // 3)
        master = 10 ** (-2 / 20)
        np.testing.assert_allclose(mid[before], vocal[before] * master / np.sqrt(2), atol=6e-5)
        np.testing.assert_allclose(difference[before], side[before] * master * 10 ** (-4.5 / 20), atol=6e-5)
        self.assertAlmostEqual(float(np.max(np.abs(stereo))), 0.86, places=3)
        tail = slice(9 * RATE // 10, -RATE // 100)
        np.testing.assert_allclose(mid[tail], 0, atol=6e-5)
        np.testing.assert_allclose(difference[tail], side[tail] * master * 10 ** (-4.5 / 20), atol=6e-5)


if __name__ == "__main__":
    unittest.main()
