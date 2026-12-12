"""Offline timing, pitch, stereo and failure checks for backing transposition."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import soundfile as sf

SCRIPTS = Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"
sys.path.insert(0, str(SCRIPTS))
import key_backing


class BackingShift(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.folder / "原伴奏.wav"
        self.target = self.folder / "移调.wav"
        sf.write(self.source, np.zeros(4410), 44100)

    def test_unison_is_byte_preserving_and_needs_no_encoder(self):
        before = self.source.read_bytes()
        with patch.object(key_backing, "_backend", side_effect=AssertionError):
            result = key_backing.transposed_backing(self.source, self.target, 0)
        self.assertEqual(result, self.source)
        self.assertEqual(self.source.read_bytes(), before)
        self.assertFalse(self.target.exists())

    def test_bad_requests_never_rewrite_the_source(self):
        before = self.source.read_bytes()
        for target, shift in [(self.source, 2), (self.folder/"wrong.mp3", -1),
                              (self.target, .5), (self.target, True), (self.target, 7)]:
            with self.subTest(shift=shift), self.assertRaises(ValueError):
                key_backing.transposed_backing(self.source, target, shift)
        self.assertEqual(self.source.read_bytes(), before)
        self.assertFalse(self.target.exists())

    def test_missing_filter_and_failed_encoder_do_not_publish_a_partial_file(self):
        self.target.write_bytes(b"previous")
        with patch.object(key_backing, "_backend", return_value=None):
            self.assertFalse(key_backing.backing_available())
            with self.assertRaises(ValueError):
                key_backing.transposed_backing(self.source, self.target, 3)
        for failure in (subprocess.CalledProcessError(1, "ffmpeg"), None):
            def stage(_binary, *args, **_kwargs):
                sf.write(args[-1], np.zeros(100), 44100)
                if failure:
                    raise failure
            with patch.object(key_backing, "_backend", return_value="ffmpeg"), \
                    patch.object(key_backing, "_latency", return_value=0), \
                    patch.object(key_backing, "_run", side_effect=stage), self.assertRaises(ValueError):
                key_backing.transposed_backing(self.source, self.target, 1)
            self.assertEqual(self.target.read_bytes(), b"previous")
            self.assertEqual(set(self.folder.iterdir()), {self.source, self.target})

    def test_working_system_binary_can_replace_an_incompatible_bundle(self):
        key_backing._backend.cache_clear()
        self.addCleanup(key_backing._backend.cache_clear)
        with patch.object(key_backing.imageio_ffmpeg, "get_ffmpeg_exe", return_value="bundled"), \
                patch.object(key_backing, "_latency", side_effect=[ValueError("no filter"), 0]), \
                patch.object(key_backing, "os") as platform, patch.object(Path, "is_file", return_value=True):
            platform.name = "posix"
            self.assertEqual(key_backing._backend(), "/usr/bin/ffmpeg")

    def test_tones_channels_and_beats_survive_together(self):
        if not key_backing.backing_available():
            self.skipTest("FFmpeg lacks a working Rubber Band filter")
        for rate, channels, shift in [(44100, 2, -6), (44100, 2, -2), (44100, 2, 1),
                                      (44100, 2, 4), (48000, 1, 3)]:
            with self.subTest(rate=rate, channels=channels, shift=shift):
                self.check_audio(rate, channels, shift)

    def check_audio(self, rate, channels, shift):
        frames = 3 * rate + 137  # Deliberately not a multiple of a codec block.
        samples = np.zeros((frames, channels))
        beats = [.004, .18, 1.19, 2.51, 2.991]
        rng = np.random.default_rng(77)
        for t in beats:
            at = round(t * rate)
            samples[at:at+120] = rng.uniform(-.9, .9, (120, 1))
        section = slice(round(.33 * rate), round(.95 * rate))
        times = np.arange(frames)[section] / rate
        tones = (330., 520.)
        for c, hz in enumerate(tones[:channels]):
            samples[section, c] = .24 * np.sin(2 * np.pi * hz * times)
        sf.write(self.source, samples, rate, subtype="PCM_24")
        path = key_backing.transposed_backing(self.source, self.target, shift)
        rendered, output_rate = sf.read(path, always_2d=True)
        self.assertEqual(output_rate, rate)
        self.assertEqual(rendered.shape, samples.shape)
        for t in beats:
            lo, hi = max(0, round((t-.04)*rate)), min(frames, round((t+.04)*rate))
            def arrival(wave):
                energy = np.cumsum(np.mean(wave[lo:hi]**2, axis=1))
                self.assertGreater(energy[-1], .01)
                return np.searchsorted(energy, energy[-1] / 2)
            self.assertLess(abs(arrival(rendered) - arrival(samples)) / rate, .007)
        ratio = 2 ** (shift / 12)
        notes = rendered[round(.4*rate):round(.9*rate)]
        for c, hz in enumerate(tones[:channels]):
            spec = np.abs(np.fft.rfft(notes[:, c] * np.hanning(len(notes)), n=rate * 4))
            observed = spec.argmax() / 4
            self.assertLess(abs(1200 * np.log2(observed/(hz*ratio))), 18)
            if channels == 2:
                self.assertGreater(spec.max(), 3 * spec[round(tones[1-c] * ratio * 4)])


if __name__ == "__main__":
    unittest.main()
