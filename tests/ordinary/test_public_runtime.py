"""Offline integration checks for the public ordinary-cover runtime."""
from contextlib import closing, redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
import os
import sys
import tempfile
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import soundfile as sf

SCRIPTS = Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"
sys.path.insert(0, str(SCRIPTS))

import cover
import cover_title
import cover_voices
import fish_lines
import freevc
import song_source
import song_catalog
import score_guide
import separation
import sung_japanese
import worker
if sys.platform == "win32":
    # These queue checks use SQLite and mock the Linux drainer.
    with patch.dict(sys.modules, fcntl=ModuleType("fcntl")):
        import cover_job
else:
    import cover_job


class PublicWorker(unittest.TestCase):
    def test_qq_queries_do_not_wake_drainers_or_restore_delivery_media(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(cover_job, "ROOT", Path(directory)):
            queued = "b" * 24
            finished = "c" * 24
            account, sender, session = "fixture", "a" * 32, "agent:main:main"
            scope = cover_job.hash_parts(session, account, sender)
            now = cover_job.now()
            route = dict(accountId=account, senderId=sender, sessionKey=session,
                         to="qqbot:c2c:" + sender, replyToId="original", sourceMessageId="original",
                         runId="original", receivedAt=now - 30000)
            route_key = cover_job.hash_parts(account, route["to"], route["replyToId"])
            with closing(cover_job.open_db()) as db:
                db.executemany("INSERT INTO jobs(id,scope,argv,state,created,updated) VALUES(?,?,?,?,?,?)",
                               [(queued, scope, '["--song=123"]', "queued", now, now),
                                (finished, scope, '["--song=456"]', "succeeded", now, now)])
                row = db.execute("SELECT * FROM jobs WHERE id=?", (finished,)).fetchone()
                self.assertTrue(cover_job.register_delivery(db, row, route))

            with patch.object(cover_job, "start_drainers") as start, patch.object(
                    cover_job, "ensure_delivery_media") as restore:
                self.assertEqual(cover_job.handle("queue-status", {"scope": scope})["activeCount"], 1)
                self.assertEqual(cover_job.handle("status", {"scope": scope, "jobId": queued})["state"], "queued")
                result = cover_job.handle("status", {"scope": scope, "jobId": finished})
                self.assertEqual(result["deliveryParts"], {"voice": "pending", "file": "pending"})
                start.assert_not_called()
                restore.assert_not_called()

                cover_job.handle("list-deliveries", {})
                start.assert_called_once()
                cover_job.handle("delivery-status", {"scope": scope, "jobId": finished, "routeKey": "0" * 64})
                restore.assert_not_called()
                cover_job.handle("delivery-status", {"scope": scope, "jobId": finished, "routeKey": route_key})
                restore.assert_called_once()

                collect = dict(route, replyToId="collection", sourceMessageId="collection", receivedAt=now)
                result = cover_job.handle("status", {"scope": scope, "jobId": finished,
                                                     "route": collect, "collect": True})
                self.assertTrue(result["deliveryRouteBound"])
                restore.assert_called_once()
                collect_key = cover_job.hash_parts(account, route["to"], collect["replyToId"])
                cover_job.handle("delivery-status", {"scope": scope, "jobId": finished, "routeKey": collect_key})
                self.assertEqual(restore.call_count, 2)
                self.assertEqual(start.call_count, 1)

    def test_recording_specific_lyrics_preserve_other_versions_and_request_attachments(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            media = base / "media"
            source = "1"*64
            recipe = base / "recipes" / source
            recipe.mkdir(parents=True)
            (recipe / "corrected.lrc").write_text("[00:01.00]校正版", encoding="utf-8")
            cached = base / "downloads" / "12"
            cached.mkdir(parents=True)
            (cached / "original.lrc").write_text("[00:02.00]原版", encoding="utf-8")
            inbound = media / "inbound"
            inbound.mkdir(parents=True)
            attachment = inbound / "request.lrc"
            attachment.write_text("[00:03.00]随单版", encoding="utf-8")
            self.assertEqual(worker.cover_lyrics(base, media, "12", None, 10., source),
                             [(1., 10., "校正版")])
            self.assertEqual(worker.cover_lyrics(base, media, "12", None, 10., "2"*64),
                             [(2., 10., "原版")])
            self.assertEqual(worker.cover_lyrics(base, media, "12", attachment, 10., source),
                             [(3., 10., "随单版")])

    def test_full_lyric_timing_rejects_displaced_lines_before_synthesis(self):
        rate = 1000
        vocal = np.zeros(40*rate)
        for begin, end in ((1, 8), (20, 38)):
            vocal[begin*rate:end*rate] = .1
        starts = [1, 3, 5, 7, 10, 12, 14, 16]
        mismatched = [(a, b, "测试") for a, b in zip(starts, starts[1:] + [40])]
        starts = [1, 3, 5, 7, 20, 23, 26, 29, 32, 35]
        matched = [(a, b, "测试") for a, b in zip(starts, starts[1:] + [38])]
        with tempfile.TemporaryDirectory() as temp:
            guide = Path(temp) / "guide.wav"
            sf.write(guide, vocal, rate)
            with self.assertRaisesRegex(ValueError, "歌词时间轴与这版录音不匹配"):
                sung_japanese.check_full_lyric_timing(guide, 0., mismatched, 40.)
            sung_japanese.check_full_lyric_timing(guide, 0., matched, 40.)
            sf.write(guide, np.r_[vocal[:20*rate], np.zeros(20*rate)], rate)
            sung_japanese.check_full_lyric_timing(guide, 0., mismatched, 40.)

    def test_phrase_boundary_rejects_a_late_pair_alignment(self):
        class Source:
            samplerate = 1000

            def __len__(self):
                return 20_000

            def seek(self, offset):
                self.offset = offset

            def read(self, frames, always_2d=True):
                return np.zeros((frames, 1), dtype=np.float32)

        class Recognizer:
            def posterior(self, wave, rate):
                return np.zeros((1, 1), dtype=np.float32)

            def align(self, post, phones, origin=0.):
                # A backing tail can pull both adjacent lines about one second
                # past their LRC onset. This alignment must not move the cut.
                return np.array([[14.58, .90], [14.63, .90]])

        lines = [
            (11.90, 13.60, "我真的特别爱你"),
            (13.60, 15.30, "答应我不再流泪"),
        ]
        cuts = sung_japanese.phrase_boundaries(
            Source(),
            0.,
            lines,
            Recognizer(),
            [["wo"], ["da"]],
        )
        self.assertEqual(len(cuts), 1)
        self.assertLessEqual(abs(cuts[0] - 13.60), .23)

    def test_mandarin_sensevoice_consensus_recovers_a_low_whisper_result(self):
        with patch.dict(sys.modules, {"onnxruntime": SimpleNamespace(
                SessionOptions=MagicMock, InferenceSession=MagicMock, CPUExecutionProvider="CPU")}):
            import mandarin
        phones = ["da", "ying", "wo", "bu", "zai", "liu", "lei"]

        class Whisper:
            def transcribe(self, *args, **kwargs):
                return [SimpleNamespace(text="哪人要住了")], None

        class SenseVoice:
            def __init__(self):
                self.stream = SimpleNamespace(
                    result=SimpleNamespace(text="答应我不再流泪"),
                    accept_waveform=lambda rate, wave: None,
                )

            def create_stream(self):
                return self.stream

            def decode_stream(self, stream):
                pass

        aligner = mandarin.MandarinAligner.__new__(mandarin.MandarinAligner)
        aligner.verify_folder = Path("models/zh-syllables")
        with patch.object(mandarin, "verifier", return_value=Whisper()), \
                patch.object(mandarin, "second_verifier", return_value=SenseVoice()):
            heard = aligner.verify_singing(np.zeros(16000, dtype=np.float32), 16000, phones)
        self.assertEqual(heard["edits"], 0)
        self.assertEqual(heard["verifier"], "sensevoice_consensus")
        self.assertGreater(heard["whisper_edits"], .25 * len(phones))

    def test_short_line_uses_sensevoice_after_one_whisper_error(self):
        with patch.dict(sys.modules, {"onnxruntime": SimpleNamespace(
                SessionOptions=MagicMock, InferenceSession=MagicMock, CPUExecutionProvider="CPU")}):
            import mandarin
        phones = ["zai", "zhe", "shi", "jie"]

        class Whisper:
            def transcribe(self, *args, **kwargs):
                return [SimpleNamespace(text="在这世界界")], None

        class SenseVoice:
            def __init__(self):
                self.stream = SimpleNamespace(
                    result=SimpleNamespace(text="在这世界"),
                    accept_waveform=lambda rate, wave: None,
                )

            def create_stream(self):
                return self.stream

            def decode_stream(self, stream):
                pass

        aligner = mandarin.MandarinAligner.__new__(mandarin.MandarinAligner)
        aligner.verify_folder = Path("models/zh-syllables")
        with patch.object(mandarin, "verifier", return_value=Whisper()), \
                patch.object(mandarin, "second_verifier", return_value=SenseVoice()):
            heard = aligner.verify_singing(np.zeros(16000, dtype=np.float32), 16000, phones)
        self.assertEqual(heard["edits"], 0)
        self.assertEqual(heard["verifier"], "sensevoice_consensus")

    def test_short_mandarin_line_can_use_a_perfect_blind_result(self):
        metrics = {
            "phones": 4,
            "speech_per": .50,
            "blind_edits": 0,
            "blind_exact": 4,
            "matched": 1,
            "mean_error_ms": 8,
        }
        self.assertTrue(sung_japanese.acceptable(metrics, 1.))
        self.assertFalse(sung_japanese.acceptable({**metrics, "blind_exact": 3}, 1.))
        self.assertFalse(sung_japanese.acceptable({**metrics, "matched": 0}, 1.))

    def test_high_register_check_requires_both_recognizers(self):
        from mandarin import MandarinAligner
        import mandarin

        phones = ["zai", "zhe", "shi", "jie"]
        wave = .1 * np.sin(2*np.pi*440*np.arange(16000)/16000)
        untouched = wave.copy()
        aligner = MandarinAligner.__new__(MandarinAligner)
        aligner.verify_folder = Path("models/zh-whisper-base")
        sense = MagicMock()
        whisper = MagicMock()
        whisper.transcribe.return_value = ([SimpleNamespace(text="在这世界")], None)

        def answers(*texts):
            return [SimpleNamespace(result=SimpleNamespace(text=text),
                                    accept_waveform=MagicMock()) for text in texts]

        with patch.object(mandarin, "second_verifier", return_value=sense), \
                patch.object(mandarin, "verifier", return_value=whisper):
            sense.create_stream.side_effect = answers("在这世界", "在这世界", "在这世界")
            self.assertTrue(aligner.verify_high_register(wave, 16000, phones))
            self.assertEqual(sense.decode_stream.call_count, 3)
            np.testing.assert_array_equal(wave, untouched)
            sense.create_stream.side_effect = answers("在这世界", "在这世界", "在这时间")
            self.assertFalse(aligner.verify_high_register(wave, 16000, phones))
            whisper.transcribe.assert_called_once()
            sense.create_stream.side_effect = answers("在这世界", "在这世界", "在这世界")
            whisper.transcribe.return_value = ([SimpleNamespace(text="在这时间")], None)
            self.assertFalse(aligner.verify_high_register(wave, 16000, phones))

    def test_wider_mandarin_context_recovers_a_boundary_clipped_line(self):
        with patch.dict(sys.modules, {"onnxruntime": SimpleNamespace(
                SessionOptions=MagicMock, InferenceSession=MagicMock, CPUExecutionProvider="CPU")}):
            from mandarin import MandarinAligner, partial_syllable_landmarks
        phones = ["wei", "shen", "me", "ni", "hui", "luo", "lei"]
        heard = ["wo", "zhen", "de", "te", "bie", "ai", "ni",
                 "wei", "shen", "me", "ni", "hui", "liu", "lei"]
        times = np.array([4.88,5.06,5.30,5.66,5.78,6.08,6.26,
                          6.86,7.16,7.34,7.58,7.88,8.18,8.36])
        part, selected = MandarinAligner.project_target(phones, heard, times, expected_start=6.9)
        self.assertEqual(part, phones[:5]+["liu","lei"])
        self.assertAlmostEqual(selected[0], 6.86, places=3)

        views = [
            (part, np.array([6.86,7.16,7.34,7.58,7.88,8.18,8.36])),
            (part, np.array([6.86,7.16,7.34,7.58,7.88,8.18,8.36])),
            (part, np.array([6.89,7.12,7.41,7.58,7.87,8.21,8.39])),
        ]
        original = np.column_stack((np.zeros(len(phones)), np.zeros(len(phones))))
        marks = partial_syllable_landmarks(phones, original, views, duration=9.5,
                                           ctc_peaks=np.array([]))
        self.assertIsNotNone(marks)
        self.assertEqual(int((marks[:,1] > .12).sum()), 6)
        self.assertTrue(np.all(np.diff(marks[:,0]) > 0))

    def test_mandarin_lrc_fallback_keeps_estimated_syllables_distinct(self):
        with patch.dict(sys.modules, {"onnxruntime": SimpleNamespace(
                SessionOptions=MagicMock, InferenceSession=MagicMock, CPUExecutionProvider="CPU")}):
            from mandarin import estimated_landmarks
        rate = 1000
        wave = np.zeros(rate*4, dtype=np.float32)
        for at in (1.12, 1.58, 2.03):
            wave[round(at*rate):round(at*rate)+10] = 1.
        phones = ["wo", "ai", "ni"]
        marks = estimated_landmarks(wave, rate, phones, 1.0, 2.5, 0.)
        self.assertIsNotNone(marks)
        self.assertEqual(marks.shape, (3, 3))
        self.assertTrue(np.all(np.diff(marks[:,0]) > 0))
        self.assertTrue(np.all((marks[:,0] > 1.0) & (marks[:,0] < 2.5)))
        np.testing.assert_allclose(marks[:,1], .18)
        np.testing.assert_allclose(marks[:,2], 1.)

        repeated = estimated_landmarks(
            wave,
            rate,
            phones,
            1.0,
            2.5,
            0.,
            template=np.array([5.0, 5.25, 5.6]),
        )
        self.assertIsNotNone(repeated)
        np.testing.assert_allclose(repeated[[0,-1],0], marks[[0,-1],0])
        self.assertAlmostEqual((repeated[1,0]-repeated[0,0])/(repeated[-1,0]-repeated[0,0]), .25/.6)
        self.assertTrue(np.all(np.diff(repeated[:,0]) > 0))
        for bad in [[1,1.001,2], [2,1,3], [0,float("nan"),1], [0,1], [0,.85,1]]:
            local = estimated_landmarks(wave,rate,phones,1.,2.5,0.,template=bad)
            np.testing.assert_allclose(local,marks)
        for short in (phones[:1], phones[:2]):
            earlier = np.arange(len(short), dtype=float)
            local = estimated_landmarks(wave,rate,short,1.,2.5,0.)
            np.testing.assert_allclose(estimated_landmarks(wave,rate,short,1.,2.5,0.,earlier),local)

    def set_legacy_source(self, base, requested, *, embedded_id=None):
        folder = base / "downloads" / requested
        folder.mkdir(parents=True)
        source = folder / "source.mp3"
        source.write_bytes(b"example recording")
        meta = dict(song_id=embedded_id or requested, quality="standard", provider="netease",
                    trial=False, format="mp3", bytes=source.stat().st_size, sha256=cover.file_key(source))
        (folder / "source.json").write_text(json.dumps(meta), encoding="utf-8")
        (folder / "title.txt").write_text("另一首歌", encoding="utf-8")
        return source

    def test_legacy_source_title_is_confirmed_and_saved_only_for_the_matching_id(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.set_legacy_source(base, "123")
            wrong = self.set_legacy_source(base, "234", embedded_id="456")
            with patch.object(song_source, "catalog_title", return_value="示例曲") as catalog:
                self.assertIsNone(song_source.cached_recording(wrong.parent, "234"))
                catalog.assert_not_called()
                self.assertEqual(song_source.get_recording(base, "123"), source)
                self.assertEqual(song_source.get_recording(base, "123"), source)
                catalog.assert_called_once_with("123")
            self.assertEqual(cover_title.recording_title(base, "123", source), "示例曲")
            self.assertEqual(cover_title.cover_file_name(["--song=123"], "a" * 24, base=base, include_voice=False),
                             "示例曲.mp3")

            manifest = source.parent / "source.json"
            meta = json.loads(manifest.read_text(encoding="utf-8"))
            meta["title"] = "标题不对应"
            manifest.write_text(json.dumps(meta), encoding="utf-8")
            self.assertIsNone(song_source.cached_recording(source.parent, "123"))
            self.assertEqual(song_source.cached_song_title(base, "123"), "")

    def test_legacy_source_remains_available_offline_without_using_unverified_titles(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = self.set_legacy_source(base, "123")
            job_id = "b" * 24
            old_job_title = base / "background" / "titles" / (job_id + ".txt")
            old_job_title.parent.mkdir(parents=True)
            old_job_title.write_text("不可信旧文件名", encoding="utf-8")
            with patch.object(song_source, "catalog_title", return_value=""), \
                    patch.object(song_source.requests, "post") as post:
                self.assertEqual(song_source.get_recording(base, "123"), source)
                post.assert_not_called()
            with patch.object(cover_title, "tagged_title") as tags:
                self.assertEqual(cover_title.recording_title(base, "123", source), "网易云歌曲 123")
                tags.assert_not_called()
            self.assertEqual(cover_title.cover_file_name(["--song=123"], job_id, base=base, include_voice=False),
                             "网易云歌曲 123.mp3")

    def test_search_ignores_detached_legacy_title_and_catalog_rejects_wrong_id(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            self.set_legacy_source(base, "123")
            result = {"code": 200, "result": {"songCount": 1, "songs": [{"id": 456, "name": "另一首歌"}]}}
            reply = SimpleNamespace(raise_for_status=lambda: None, status_code=200, json=lambda: result)
            with patch.object(song_catalog.requests, "get", return_value=reply):
                self.assertEqual(song_catalog.choose_song(base / "downloads", "另一首歌"), "456")
            reply.json = lambda: {"songs": [{"id": 456, "name": "不是目标 ID"}]}
            with patch.object(song_catalog.requests, "get", return_value=reply):
                self.assertEqual(song_catalog.catalog_title("123"), "")

    def test_song_title_with_colons_resolves_through_catalog_without_treating_it_as_a_url(self):
        queries = ("Re:Re:", "Re: Stacks", "光:", "Re：Re：", "Alles klar:")
        for title in queries:
            with self.subTest(title=title), patch.object(song_source, "choose_song", return_value="456") as choose:
                self.assertEqual(song_source.song_id(title, Path("downloads"), "Artist"), "456")
                choose.assert_called_once_with(Path("downloads"), title, "Artist")
        for value in ("https://example.com/Re:Re:", "example://Re:Re:", r"C:\Music\song.wav", "/Music/song.wav"):
            with self.subTest(value=value), patch.object(song_source, "choose_song") as choose:
                with self.assertRaises(ValueError):
                    song_source.song_id(value, Path("downloads"))
                choose.assert_not_called()
        self.assertEqual(song_catalog.search_title("https://music.163.com/#/search/m/?s=Re%3ARe%3A&type=1"), "Re:Re:")

    def test_download_rejects_a_response_for_another_song_before_fetching(self):
        meta = dict(id=456, provider="netease", trial=False, format="mp3",
                    bytes=17, url="https://m1.music.126.net/test")
        reply = SimpleNamespace(status_code=200, json=lambda: meta)
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"HOSHINO_SONG_SOURCE_URL": "https://fixture.example/v1/source"}), \
                patch.object(song_source.requests, "post", return_value=reply), \
                patch.object(song_source.requests, "get") as get:
            with self.assertRaisesRegex(ValueError, "ID 不一致"):
                song_source.get_recording(Path(tmp), "123")
            get.assert_not_called()

    def test_netease_search_filters_artist_and_lists_numbered_versions(self):
        rows = [
            {"id": 11001, "name": "星湾", "artists": [{"name": "另一位歌手"}]},
            {"id": 11002, "name": "星湾", "artists": [{"name": "DJ海浪声"}],
             "album": {"name": "单曲版"}, "duration": 181000},
            {"id": 11003, "name": "星湾", "artists": [{"name": "DJ海浪声"}],
             "album": {"name": "加长版"}, "duration": 246000},
        ]
        result = {"code": 200, "result": {"songCount": len(rows), "songs": rows}}
        reply = SimpleNamespace(raise_for_status=lambda: None, json=lambda: result)
        with patch.object(song_catalog.requests, "get", return_value=reply) as get:
            with self.assertRaises(song_catalog.SongChoicesRequired) as exc:
                song_catalog.choose_song(Path("."), "星湾", "DJ 海浪声")
            self.assertEqual(exc.exception.song_ids, ["11002", "11003"])
            self.assertIn("1. 《星湾》 · DJ海浪声 · 单曲版 · 3:01", str(exc.exception))
            self.assertIn("2. 《星湾》 · DJ海浪声 · 加长版 · 4:06", str(exc.exception))
            self.assertEqual(get.call_args.kwargs["params"]["s"], "星湾 DJ 海浪声")

    def test_netease_spoken_homophone_requires_a_choice_and_keeps_artist_filter(self):
        rows = [
            {"id": 11001, "name": "星湾", "artists": [{"name": "其他歌手"}]},
            {"id": 11002, "name": "星湾", "artists": [{"name": "DJ海浪声"}]},
            {"id": 11003, "name": "杏湾", "artists": [{"name": "DJ海浪声"}]},
        ]
        result = {"code": 200, "result": {"songCount": len(rows), "songs": rows}}
        reply = SimpleNamespace(raise_for_status=lambda: None, json=lambda: result)
        with patch.object(song_catalog.requests, "get", return_value=reply):
            self.assertEqual(song_catalog.lookup_songs(Path("."), "星彎", artist="DJ 海浪声"), [])
            matches = song_catalog.lookup_songs(Path("."), "星彎", artist="DJ 海浪声",
                                               spoken_candidates=True)
            self.assertEqual([item["id"] for item in matches if item.get("spokenCandidate") is True], ["11002"])
            with self.assertRaises(song_catalog.SongChoicesRequired) as exc:
                song_catalog.choose_song(Path("."), "星彎", "DJ 海浪声", spoken_candidates=True)
            self.assertTrue(exc.exception.spoken_candidates)
            self.assertEqual(exc.exception.song_ids, ["11002"])
            self.assertIn("1. 《星湾》 · DJ海浪声", str(exc.exception))

    def test_netease_exact_spoken_title_on_later_page_beats_earlier_suggestion(self):
        rows = [{"id": 11001, "name": "星湾"}, {"id": 11002, "name": "星彎"}]

        def page(_url, *, params, **_kwargs):
            result = {"code": 200, "result": {"songCount": 2, "songs": [rows[params["offset"]]]}}
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: result)

        with patch.object(song_catalog.requests, "get", side_effect=page) as get:
            matches = song_catalog.lookup_songs(Path("."), "星彎", spoken_candidates=True)
        self.assertEqual(get.call_count, 2)
        self.assertEqual([item["id"] for item in matches], ["11002"])
        self.assertNotIn("spokenCandidate", matches[0])

    def test_netease_spoken_latin_title_can_suggest_a_track_without_selecting_it(self):
        rows = [
            {"id": 12001, "name": "Le Vent en Bleu", "artists": [{"name": "Nora Pine"}]},
            {"id": 12002, "name": "Le Vent en Bleu", "artists": [{"name": "Zoé Mire"}]},
            {"id": 12003, "name": "Le bois en bleu", "artists": [{"name": "Nora Pine"}]},
            {"id": 12004, "name": "Le vent dans Bois", "artists": [{"name": "Nora Pine"}]},
        ]
        result = {"code": 200, "result": {"songCount": len(rows), "songs": rows}}
        reply = SimpleNamespace(raise_for_status=lambda: None, json=lambda: result)
        for query in ("Le Ventan Bleu", "Le vent dans bleu"):
            with self.subTest(query=query), patch.object(song_catalog.requests, "get", return_value=reply) as get:
                self.assertEqual(song_catalog.lookup_songs(Path("."), query, artist="Nora Pine"), [])
                with self.assertRaises(song_catalog.SongChoicesRequired) as exc:
                    song_catalog.choose_song(Path("."), query, "Nora Pine", spoken_candidates=True)
                self.assertEqual(exc.exception.song_ids, ["12001"])
                self.assertTrue(exc.exception.spoken_candidates)
                self.assertEqual(get.call_count, 2)

    def test_netease_spoken_latin_suggestions_skip_short_and_unrelated_titles(self):
        for query, title in (("Dans un coin", "Dans un soin"), ("Le Ventan Bleu", "Le Vent en Bleus"),
                             ("Love me 2", "Love me too"), ("Yoru no kami hikouki", "夜の紙飛行機")):
            with self.subTest(query=query, title=title):
                rows = [{"id": 12001, "name": title}]
                result = {"code": 200, "result": {"songCount": len(rows), "songs": rows}}
                reply = SimpleNamespace(raise_for_status=lambda: None, json=lambda: result)
                with patch.object(song_catalog.requests, "get", return_value=reply):
                    self.assertEqual(song_catalog.lookup_songs(Path("."), query, spoken_candidates=True), [])

    def test_netease_kana_variants_are_ranked_and_capped_for_spoken_titles(self):
        rows = [{"id": index, "name": "カゼ ノ ウタ"} for index in range(11001, 11007)]
        result = {"code": 200, "result": {"songCount": len(rows), "songs": rows}}
        reply = SimpleNamespace(raise_for_status=lambda: None, json=lambda: result)
        with patch.object(song_catalog.requests, "get", return_value=reply):
            matches = song_catalog.lookup_songs(Path("."), "かぜのうた", spoken_candidates=True)
        self.assertEqual([item["id"] for item in matches], ["11001", "11002", "11003", "11004"])
        self.assertTrue(all(item.get("spokenCandidate") is True for item in matches))

    def test_relay_response_without_id_is_still_accepted_and_bound_to_request(self):
        body = b"example recording"
        meta = dict(provider="netease", trial=False, format="mp3",
                    bytes=len(body), url="https://m1.music.126.net/test")
        reply = SimpleNamespace(status_code=200, json=lambda: meta)
        content = SimpleNamespace(status_code=200, iter_content=lambda _: iter([body]))
        stream = MagicMock()
        stream.__enter__.return_value = content
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"HOSHINO_SONG_SOURCE_URL": "https://fixture.example/v1/source"}), \
                patch.object(song_source.requests, "post", return_value=reply) as post, \
                patch.object(song_source.requests, "get", return_value=stream), \
                patch.object(song_source, "catalog_title", return_value="示例曲"):
            base = Path(tmp)
            source = song_source.get_recording(base, "123")
            self.assertEqual(source.read_bytes(), body)
            self.assertEqual(post.call_args.kwargs["params"]["id"], "123")
            manifest = json.loads((source.parent / "source.json").read_text(encoding="utf-8"))
            self.assertEqual((manifest["version"], manifest["song_id"], manifest["title"]), (2, "123", "示例曲"))
            self.assertEqual(song_source.get_recording(base, "123"), source)
            post.assert_called_once()
            meta["sha256"] = "a" * 64
            with self.assertRaisesRegex(ValueError, "文件校验值不一致"):
                song_source.get_recording(base, "456")
            self.assertFalse((base / "downloads/456/source.mp3").exists())

    def test_explicit_model_voice_and_cached_take(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            raw = BytesIO()
            sf.write(raw, np.zeros(8000), 16000, format="WAV")
            voice = "b" * 32
            reply = SimpleNamespace(status_code=200, content=raw.getvalue())
            with patch.dict(os.environ, {"FISH_API_KEY": "example-only"}), \
                    patch.dict(os.environ, {"HOSHINO_FISH_MODEL": "s3-pro"}), \
                    patch.object(fish_lines.requests, "post", return_value=reply) as post:
                path, generated = fish_lines.get_take(base, "示例", "zh", voice_id=voice)
                self.assertTrue(generated)
                self.assertGreater(cover.duration(path), 0.4)
                self.assertEqual(fish_lines.get_take(base, "示例", "zh", voice_id=voice), (path, False))
                post.assert_called_once()
                self.assertEqual(post.call_args.args[0], "https://api.fish.audio/v1/tts")
                self.assertEqual(post.call_args.kwargs["json"]["reference_id"], voice)
                self.assertEqual(post.call_args.kwargs["headers"]["model"], "s3-pro-free")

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
                with patch.object(worker, "delivery_media_lock", wraps=worker.delivery_media_lock) as publication:
                    worker.make_cover(args)
                    worker.make_cover(args)
                    publication.assert_called_once()
                    target = publication.call_args.args[0]
                    expected = target.read_bytes()
                    target.write_bytes(b"damaged")
                    worker.make_cover(args)
                    self.assertEqual(publication.call_count, 2)
                    self.assertEqual(target.read_bytes(), expected)
                results = [json.loads(line) for line in reports.getvalue().splitlines() if line.startswith("{")]
                self.assertEqual([r["finished_cache_hit"] for r in results], [False, True, True])
                split_mock.assert_called_once()
                convert_mock.assert_called_once()
            mp3, = (media / "outbound/song-cover").glob("*.mp3")
            self.assertAlmostEqual(cover.duration(mp3), 2.0, delta=0.12)

            # Equal audio bytes still get separate catalog identities and archive names.
            with patch.object(worker, "BASE", base), patch.object(worker, "MEDIA", media), \
                    patch.object(worker, "get_input_recording", side_effect=[("123", source), ("456", source)]), \
                    patch.object(cover_title, "cached_song_title", side_effect=["示例曲甲", "示例曲乙"]), \
                    patch.object(separation, "separate") as split_again, \
                    patch.object(freevc, "convert_on_cpu") as convert_again, \
                    redirect_stdout(StringIO()):
                worker.make_cover(args)
                worker.make_cover(args)
                split_again.assert_not_called()
                convert_again.assert_not_called()
            archive = base / "library" / "普通翻唱"
            files = sorted(path.name for path in archive.glob("*/*/*.mp3"))
            self.assertEqual(files, ["Example - FreeVC翻唱.mp3", "示例曲乙 - FreeVC翻唱.mp3", "示例曲甲 - FreeVC翻唱.mp3"])
            self.assertEqual(len(list((media / "outbound/song-cover").glob("*.mp3"))), 3)


if __name__ == "__main__":
    unittest.main()
