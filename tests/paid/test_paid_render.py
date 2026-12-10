from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import wave

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages" / "song-cover-paid" / "scripts"))
import paid_render as runner


class PaidRenderTest(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.media = self.root / "media"
        inbound = self.media / "inbound"
        inbound.mkdir(parents=True)
        self.source = inbound / "样例曲.wav"
        self.model = "a" * 32
        self.write_wave(self.source, 1)
        self.calls = []
        self.actions = []
        self.resolve_source = Mock(return_value=(None, self.source))
        self.recording_title = Mock(side_effect=lambda base, song, source: source.stem)
        self.voice_api = SimpleNamespace(DEFAULT_VOICE=self.model,
                                         resolve_voice=lambda voice: voice or self.model,
                                         voice_catalog=lambda: [])
        self.enterContext(patch.object(runner, "PAID_ROOT", self.root / "paid"))
        self.enterContext(patch.object(runner, "FREE_ROOT", self.root / "free"))
        self.enterContext(patch.object(runner, "MEDIA", self.media))
        self.enterContext(patch.dict(sys.modules, {
            "cover": SimpleNamespace(duration=self.duration),
            "song_source": SimpleNamespace(get_input_recording=self.resolve_source),
            "cover_voices": self.voice_api,
            "cover_title": SimpleNamespace(recording_title=self.recording_title),
            "fish_web": SimpleNamespace(run_web=self.web, MAX_MB={"split":32})}))

    @staticmethod
    def write_wave(path, seconds):
        samples = np.sin(np.arange(round(seconds * 48000)) * 2 * np.pi * 440 / 48000) * 4000
        with wave.open(str(path), "wb") as out:
            out.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
            out.writeframes(samples.astype("<i2").tobytes())

    @staticmethod
    def duration(path):
        with wave.open(str(path), "rb") as f:
            return f.getnframes() / f.getframerate()

    def web(self, stage, folder, source, voice, profile, **kwargs):
        self.calls.append((stage, source, kwargs["allow_charge"]))
        return self.actions.pop(0)

    def render(self, **kwargs):
        return runner.render("1" * 24, dict(audio=str(self.source), **kwargs), self.root / "jobs", lambda _: None)

    def test_reuse_matches_source_slice_and_voice(self):
        runner.seed(runner.digest_file(self.source), 0, 1, self.source, self.source, self.source, self.model)
        ready = self.render(full=True)
        self.resolve_source.assert_called_once_with(runner.FREE_ROOT, self.media, None, str(self.source))
        parts = ready["parts"]
        self.assertEqual(set(parts), {"voice", "file", "vocals", "backing", "converted"})
        self.assertEqual(parts["voice"], parts["file"])
        self.assertEqual(parts["file"]["fileName"], "样例曲.mp3")
        for part in parts.values():
            target = Path(part["path"])
            self.assertEqual(target.parent, self.media / "outbound/song-cover")
            self.assertEqual(target.name, part["sha256"][:24] + ".mp3")
            self.assertEqual(runner.digest_file(target), part["sha256"])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.render(full=True, louder=True)["state"], "succeeded")
        self.actions = [{"state": "uncertain", "detail": "检查 Fish 历史"},
                        {"state": "waiting_login", "detail": "请登录"}]
        self.assertEqual(self.render(full=True, voice="b" * 32, allow_charge=True)["state"], "uncertain_charge")
        self.assertEqual(self.render(start=.25, full=True)["state"], "waiting_login")
        self.assertEqual([(s, charge) for s, _, charge in self.calls], [("convert", True), ("split", False)])
        self.assertEqual(self.duration(self.calls[-1][1]), .75)
        self.write_wave(self.source, 1.25)
        self.actions = [{"state": "submitted", "detail": "已提交"}]
        self.assertEqual(self.render(seconds=1)["state"], "running")
        self.assertEqual(self.calls[-1][0], "split")

    def test_resume_and_reuse_on_another_job(self):
        self.actions = [{"state": "ready", "files": {"vocals": self.source, "backing": self.source}},
                        {"state": "running", "detail": "转换中"},
                        {"state": "ready", "files": {"converted": self.source}}]
        self.assertEqual(self.render(full=True, allow_charge=True)["state"], "running")
        self.assertEqual(self.render(full=True, allow_charge=True)["state"], "succeeded")
        again = runner.render("2" * 24, {"audio": str(self.source)}, self.root / "jobs2", lambda _: None)
        self.assertEqual(again["state"], "succeeded")
        self.assertTrue(again["cached"])
        self.assertEqual(again["parts"]["file"]["fileName"], "样例曲.mp3")
        self.assertEqual(again["usage"], {s:{"kind":"cached","credits":0} for s in ("split","convert")})
        self.assertFalse((self.root / "jobs2/mixes").exists())
        self.assertEqual([s for s, _, _ in self.calls], ["split", "convert", "convert"])

    def test_same_recording_bytes_keep_different_titles_and_catalog_ids(self):
        from cover_library import lookup

        runner.seed(runner.digest_file(self.source), 0, 1, self.source, self.source, self.source, self.model)
        self.resolve_source.side_effect = [("123", self.source), ("456", self.source), ("789", self.source)]
        self.recording_title.side_effect = ["歌名甲", "歌名乙", "歌名甲"]
        results = [runner.render(song.zfill(24), {"song": song, "full": True}, self.root / song, lambda _: None)
                   for song in ("123", "456", "789")]
        self.assertEqual([row["parts"]["file"]["fileName"] for row in results],
                         ["歌名甲.mp3", "歌名乙.mp3", "歌名甲.mp3"])
        self.assertEqual([row["parts"]["backing"]["fileName"] for row in results],
                         ["歌名甲-原曲伴奏.mp3", "歌名乙-原曲伴奏.mp3", "歌名甲-原曲伴奏.mp3"])
        self.assertEqual(self.calls, [])
        recipes = [dict(version=runner.MIX_VERSION, sourceSha256=runner.digest_file(self.source),
                        startFrames=0, frames=runner.INPUT_RATE, sampleRate=runner.INPUT_RATE,
                        voiceId=self.model, louder=False, songId=song, title=title)
                   for song, title in (("123", "歌名甲"), ("456", "歌名乙"), ("789", "歌名甲"))]
        archives = [lookup(runner.FREE_ROOT, "paid", recipe)["mix"] for recipe in recipes]
        self.assertEqual(len({path.parent for path in archives}), 3)

    def test_legacy_paid_mix_is_migrated_with_current_names_and_without_new_charges(self):
        from cover_library import ROLES, archive

        old_mix = self.root / "旧标题.mp3"
        old_mix.write_bytes(b"fixture mp3")
        legacy = dict(version=runner.MIX_VERSION, sourceSha256=runner.digest_file(self.source),
                      startFrames=0, frames=runner.INPUT_RATE, sampleRate=runner.INPUT_RATE,
                      voiceId=self.model, louder=False)
        archive(runner.FREE_ROOT, "paid", legacy, "旧标题", "Fish", 0, 1,
                {role: (old_mix, "旧标题-" + role + ".mp3") for role in ROLES["paid"]})
        self.resolve_source.return_value = ("123", self.source)
        self.recording_title.side_effect = ["曲库标题"]
        result = runner.render("2" * 24, {"song": "123", "full": True}, self.root / "migrated", lambda _: None)
        self.assertTrue(result["cached"])
        self.assertEqual(result["parts"]["file"]["fileName"], "曲库标题.mp3")
        self.assertEqual(result["parts"]["backing"]["fileName"], "曲库标题-原曲伴奏.mp3")
        self.assertEqual(self.calls, [])
        self.assertEqual(result["usage"], {s:{"kind":"cached","credits":0} for s in ("split", "convert")})

    def test_transient_convert_can_retry_the_same_job_with_its_split_cache(self):
        self.actions = [{"state":"ready","files":{"vocals":self.source,"backing":self.source}},
                        {"state":"retryable","detail":"网页连接超时。"},
                        {"state":"ready","files":{"converted":self.source}}]
        waiting = self.render(full=True,allow_charge=True)
        self.assertEqual((waiting["state"],waiting["web_stage"],waiting["detail"]),
                         ("retryable","convert","网页连接超时。"))
        self.assertEqual(self.render(full=True,allow_charge=True)["state"],"succeeded")
        self.assertEqual([stage for stage, _, _ in self.calls],["split","convert","convert"])

    def test_charge_ownership_survives_partial_stage_reuse_and_retries(self):
        owner, other = "1"*24, "2"*24
        first, second, shared = self.root/"first", self.root/"second", self.root/"cache"
        for f in (first,second,shared):
            f.mkdir()
        self.assertIsNone(runner.read_job_usage(owner,first))
        item = {"charge_job_id":owner,"attempted":True,"quote_credits":400}
        checkpoint=shared/".fish-web-split.json"
        runner.persist(checkpoint,item)
        self.assertEqual(runner.record_stage(owner,first,"split",shared)["split"],{"kind":"quote","credits":400})
        runner.persist(checkpoint,dict(item,actual_credits=375))
        usage=runner.record_stage(owner,first,"split",shared,reused=True)
        self.assertEqual(usage["split"],{"kind":"actual","credits":375})
        self.assertEqual(usage["convert"],{"kind":"unknown"})
        self.assertEqual(runner.record_stage(other,second,"split",shared)["split"],{"kind":"cached","credits":0})
        self.assertEqual(runner.record_stage(owner,first,"split",reused=True)["split"],usage["split"])
        self.assertEqual(runner.record_stage(owner,first,"convert",shared,reused=True)["convert"],{"kind":"cached","credits":0})
        with self.assertRaises(ValueError):
            runner.read_job_usage(other,first)

    def test_read_usage_recovers_task_receipt_after_interrupted_worker(self):
        job="b"*24
        folder=runner.cache_dir("split","recovery")
        folder.mkdir(parents=True)
        job_dir=self.root/"recovery-job"
        job_dir.mkdir()
        self.assertEqual(runner.record_stage(job,job_dir,"split",folder)["split"],{"kind":"unknown"})
        runner.persist(folder/".fish-web-split.json",{"attempted":True,"charge_job_id":job,"actual_credits":123})
        self.assertEqual(runner.read_job_usage(job,job_dir)["split"],{"kind":"actual","credits":123})

    def test_pcm_over_upload_limit_uses_full_length_mp3(self):
        import soundfile as sf
        folder = self.root / "split"
        folder.mkdir()
        sys.modules["cover"].duration = lambda p: sf.info(p).duration
        count = runner.INPUT_RATE
        clip = runner.prepare_clip(folder, self.source, 0, count, count, 131072)
        self.assertEqual(clip.suffix, ".mp3")
        self.assertLess(clip.stat().st_size, 131072)
        self.assertAlmostEqual(sf.info(clip).duration, 1, places=2)

    def test_preview_defaults_to_45_seconds_and_full_length_reaches_the_end(self):
        self.write_wave(self.source,64)
        self.actions=[{"state":"waiting_login"} for _ in range(2)]
        self.assertEqual(self.render()["state"],"waiting_login")
        self.assertEqual(self.duration(self.calls[-1][1]),45)
        self.assertEqual(self.render(full=True)["state"],"waiting_login")
        self.assertEqual(self.duration(self.calls[-1][1]),64)


if __name__ == "__main__":
    unittest.main()
