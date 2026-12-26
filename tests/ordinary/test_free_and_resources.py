"""No Fish or QQ network requests. Verify model selection and Linux admission."""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

SCRIPTS = Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"
sys.path.insert(0, str(SCRIPTS))
import fish_lines
import render_resources as resources


class FishFreeTier(unittest.TestCase):
    def test_explicit_free_model_survives_inherited_configuration(self):
        # Setting a variable after importing the module does not test a startup override.
        with patch.dict(os.environ, {"HOSHINO_FISH_MODEL": "s3-pro", "FISH_API_KEY": "fixture"}):
            spec = importlib.util.spec_from_file_location("fresh_fish", SCRIPTS / "fish_lines.py")
            fresh = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(fresh)
            self.assertEqual(fresh.MODEL, "s3-pro-free")
            with tempfile.TemporaryDirectory() as folder, patch.object(fresh.requests, "post") as post:
                for code, expected in [(401, "凭据"), (402, "未切换"), (403, "权限"), (404, "权限"),
                                       (429, "限流"), (302, "HTTP 302"), (500, "HTTP 500")]:
                    with self.subTest(code=code):
                        post.reset_mock()
                        post.return_value = SimpleNamespace(status_code=code, content=b"not audio")
                        with self.assertRaisesRegex(RuntimeError, expected):
                            fresh.get_take(Path(folder), "测试", "zh", voice_id="a" * 32)
                        post.assert_called_once()
                        self.assertEqual(post.call_args.args, ("https://api.fish.audio/v1/tts",))
                        self.assertEqual(post.call_args.kwargs["headers"]["model"], "s3-pro-free")
                        self.assertIs(post.call_args.kwargs["allow_redirects"], False)
                        self.assertNotIn("model", post.call_args.kwargs["json"])
                        self.assertFalse(list(Path(folder).rglob("speech.wav")))

    def test_missing_key_model_drift_and_cache_miss_never_call_fish(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(fish_lines.requests, "post") as post:
            args = (Path(folder), "测试", "zh")
            with patch.dict(os.environ, {"FISH_API_KEY": ""}):
                with self.assertRaisesRegex(ValueError, "凭据"):
                    fish_lines.get_take(*args)
                with self.assertRaises(FileNotFoundError):
                    fish_lines.get_take(*args, cache_only=True)
            with patch.dict(os.environ, {"FISH_API_KEY": "fixture"}):
                for model in ("", "s3-pro", "s3-pro-fre", None):
                    with self.subTest(model=model), patch.object(fish_lines, "MODEL", model):
                        with self.assertRaisesRegex(ValueError, "只允许"):
                            fish_lines.get_take(*args)
            post.assert_not_called()

    def test_connection_failure_does_not_echo_provider_details(self):
        failure = fish_lines.requests.ConnectionError("private-provider-diagnostic")
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"FISH_API_KEY": "fixture"}), \
                patch.object(fish_lines.requests, "post", side_effect=failure) as post:
            with self.assertRaisesRegex(RuntimeError, "^Fish 念词请求连接失败。$"):
                fish_lines.get_take(Path(folder), "示例", "zh")
            post.assert_called_once()


class ResourceAdmission(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.clock = 0.0
        self.flock = Mock()
        self.notice = Mock()
        self.memory = Mock()
        locks = SimpleNamespace(flock=self.flock, LOCK_NB=1, LOCK_EX=2, LOCK_UN=4)
        for override in (
            patch.dict(os.environ, {resources.JOB_ENV: "a" * 24, resources.DEADLINE_ENV: "9999"}),
            patch.dict(sys.modules, {"fcntl": locks}),
            patch.object(resources, "sys", SimpleNamespace(platform="linux")),
            patch.object(resources, "time", SimpleNamespace(monotonic=lambda: self.clock, sleep=self.advance)),
            patch.object(resources, "report", self.notice),
            patch.object(resources, "available_memory_kib", self.memory),
        ):
            override.start()
            self.addCleanup(override.stop)

    def advance(self, seconds):
        self.assertGreater(seconds, 0)
        self.clock += seconds

    def test_memory_shortage_releases_lock_and_does_not_load_model(self):
        self.memory.return_value = 610 * 1024
        with resources.model_admission(self.base) as reserve:
            with self.assertRaisesRegex(RuntimeError, "600 秒.*610 MiB.*2560 MiB"):
                reserve()
        self.assertEqual(self.clock, 600)
        self.notice.assert_called_once_with("waiting_memory")
        self.assertEqual([x.args[1] for x in self.flock.call_args_list], [3, 4] * 121)
        self.assertTrue(self.flock.call_args.args[0].closed)

    def test_lock_then_memory_then_resume_and_reuse_one_lease(self):
        self.flock.side_effect = [BlockingIOError(), BlockingIOError(), None, None, None]
        self.memory.side_effect = [(2560 * 1024) - 1, 2560 * 1024]
        with resources.model_admission(self.base) as reserve:
            self.assertTrue(reserve())
            self.assertFalse(reserve())
            self.assertFalse(self.flock.call_args.args[0].closed)
        self.assertEqual(self.clock, 15)
        self.assertEqual(self.notice.call_args_list, [call("waiting_model_slot"), call("waiting_memory")])
        self.assertEqual(self.memory.call_count, 2)
        self.assertTrue(self.flock.call_args.args[0].closed)

    def test_immediate_admission_does_not_describe_a_queue(self):
        self.memory.return_value = 2560 * 1024
        with resources.model_admission(self.base) as reserve:
            self.assertFalse(reserve())
        self.notice.assert_not_called()
        self.assertEqual(self.clock, 0)

    def test_model_lock_wait_honors_remaining_worker_budget(self):
        self.flock.side_effect = BlockingIOError()
        with patch.dict(os.environ, {resources.DEADLINE_ENV: "7"}), resources.model_admission(self.base) as reserve:
            with self.assertRaisesRegex(RuntimeError, "7 秒.*另一个普通翻唱"):
                reserve()
        self.assertEqual(self.clock, 7)
        self.memory.assert_not_called()
        self.notice.assert_called_once_with("waiting_model_slot")

class CatalogIdentity(unittest.TestCase):
    def test_voice_alias_and_display_are_uniquely_bound_without_starting_a_worker(self):
        from types import ModuleType
        if sys.platform == "win32":
            with patch.dict(sys.modules, fcntl=ModuleType("fcntl")):
                import cover_job
        else:
            import cover_job
        first, second = "1" * 32, "2" * 32
        catalog = [{"name": "标签（中配）", "aliases": ["voice_cn", "重名"], "id": first},
                   {"name": "另一种音色", "aliases": ["other", "重名"], "id": second}]
        with patch.object(cover_job, "voice_catalog", return_value=catalog), \
                patch.object(cover_job, "open_db", side_effect=AssertionError("queue accessed")):
            identify = lambda v: cover_job.handle("voice-identity", {"voice": v})
            hit = identify(" ＶＯＩＣＥ_CN ")
            self.assertEqual(hit, {"id": first, "names": ["标签（中配）", "voice_cn"]})
            self.assertEqual(identify("other")["id"], second)
            self.assertEqual(identify("voice_cn_extra"), {})
            self.assertEqual(identify(first), {})
            with self.assertRaisesRegex(ValueError, "多个音色"):
                identify("重名")

    def test_spacing_variants_require_one_unique_catalog_identity(self):
        from types import ModuleType
        with patch.dict(sys.modules, **({"fcntl": ModuleType("fcntl")} if sys.platform == "win32" else {})):
            import cover_job
        first, second = "1" * 32, "2" * 32
        catalog = [{"name": "雪   原", "aliases": ["northernvoice", "a bc"], "id": first},
                   {"name": "另一种声音", "aliases": ["ab c"], "id": second}]
        with patch.object(cover_job, "voice_catalog", return_value=catalog), \
                patch.object(cover_job, "open_db", side_effect=AssertionError("queue accessed")):
            def identify(value):
                return cover_job.handle("voice-identity", {"voice": value})
            self.assertEqual(identify("雪原")["spacingName"], "雪   原")
            self.assertEqual(identify("northern voice")["id"], first)
            self.assertEqual(identify("ab c")["id"], second)
            self.assertEqual(identify("a bc")["id"], first)
            with self.assertRaisesRegex(ValueError, "多个音色"):
                identify("abc")
            for invalid in ["雪", "原", "northern", "northermvoice", first, "https://example.org"]:
                self.assertEqual(identify(invalid), {})
