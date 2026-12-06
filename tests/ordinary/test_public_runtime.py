"""Offline integration checks for the public ordinary-cover runtime."""
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import soundfile as sf

SCRIPTS = Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"
sys.path.insert(0, str(SCRIPTS))

import cover
import cover_voices
import fish_lines
import freevc
import song_source
import score_guide
import separation
import worker


class PublicWorker(unittest.TestCase):
    def test_explicit_model_voice_and_cached_take(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            raw = BytesIO()
            sf.write(raw, np.zeros(8000), 16000, format="WAV")
            voice = "b" * 32
            reply = SimpleNamespace(status_code=200, content=raw.getvalue())
            with patch.dict(os.environ, {"FISH_API_KEY": "example-only"}), \
                    patch.object(fish_lines, "MODEL", "example-model"), \
                    patch.object(fish_lines.requests, "post", return_value=reply) as post:
                path, generated = fish_lines.get_take(base, "示例", "zh", voice_id=voice)
                self.assertTrue(generated)
                self.assertGreater(cover.duration(path), 0.4)
                self.assertEqual(fish_lines.get_take(base, "示例", "zh", voice_id=voice), (path, False))
                post.assert_called_once()
                self.assertEqual(post.call_args.args[0], "https://api.fish.audio/v1/tts")
                self.assertEqual(post.call_args.kwargs["json"]["reference_id"], voice)
                self.assertEqual(post.call_args.kwargs["headers"]["model"], "example-model")

    def test_clean_install_requires_an_explicit_source_and_voice(self):
        with patch.object(cover_voices, "DEFAULT_VOICE", ""):
            with self.assertRaisesRegex(ValueError, "HOSHINO_DEFAULT_VOICE_ID"):
                cover_voices.resolve_voice(None)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"HOSHINO_SONG_SOURCE_URL": ""}), \
                patch.object(song_source.requests, "post") as post:
            with self.assertRaisesRegex(ValueError, "HOSHINO_SONG_SOURCE_URL"):
                song_source.get_recording(Path(tmp), "1")
            post.assert_not_called()
        self.assertIsNone(score_guide.find_cue("a" * 64, "サンプル"))

    def test_mocked_cloud_full_mix_and_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            base, media = root / "data", root / "media"
            (media / "inbound").mkdir(parents=True)
            base.mkdir()
            source = media / "inbound" / "Example.wav"
            time = np.arange(44100 * 2) / 44100
            wave = np.sin(2 * np.pi * 330 * time) * 0.18
            sf.write(source, wave, 44100)
            sf.write(base / "voice.wav", wave, 44100)

            def split(_source, vocal, backing):
                sf.write(vocal, wave, 44100)
                sf.write(backing, wave * 0.35, 44100)

            def convert(vocal, _, out):
                out.write_bytes(vocal.read_bytes())

            args = SimpleNamespace(song=None, audio=source, method="freevc", full=True,
                                   lyrics=None, start=None, seconds=None, voice=None,
                                   backing_db=-2.0, backing_trim_db=0)
            with patch.object(worker, "BASE", base), patch.object(worker, "MEDIA", media), \
                    patch.object(separation, "separate", side_effect=split) as split_mock, \
                    patch.object(freevc, "convert_on_cpu", side_effect=convert) as convert_mock, \
                    redirect_stdout(StringIO()) as reports:
                worker.make_cover(args)
                worker.make_cover(args)
                results = [json.loads(line) for line in reports.getvalue().splitlines() if line.startswith("{")]
                self.assertEqual([r["finished_cache_hit"] for r in results], [False, True])
                split_mock.assert_called_once()
                convert_mock.assert_called_once()
            mp3, = (media / "outbound/song-cover").glob("*.mp3")
            self.assertAlmostEqual(cover.duration(mp3), 2.0, delta=0.12)


if __name__ == "__main__":
    unittest.main()
