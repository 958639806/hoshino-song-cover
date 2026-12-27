"""Only an unambiguously rejected submission releases the QQ idempotency guard."""
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"
sys.path.insert(0, str(SCRIPTS))
if sys.platform == "win32":
    with patch.dict(sys.modules, fcntl=ModuleType("fcntl")):
        import cover_job as jobs
else:
    import cover_job as jobs

KEY = "a" * 64
SCOPE = "b" * 64

def request(argv):
    return {"scope": SCOPE, "requestKey": KEY, "argv": argv}


class SubmissionBoundary(unittest.TestCase):
    def test_bad_input_is_typed_before_queue(self):
        for bad in [[], ["--song=81001", "--seconds=-1"], ["--bad=123"]]:
            with self.subTest(argv=bad), patch.object(jobs, "open_db") as db:
                with self.assertRaises(jobs.RejectedBeforeQueue) as err:
                    jobs.handle("submit", request(bad))
                self.assertEqual(err.exception.response()["state"], "rejected_before_queue")
                self.assertEqual(err.exception.response()["requestKey"], KEY)
                db.assert_not_called()

    def test_unknown_voice_is_not_queued_or_replaced(self):
        with patch.object(jobs, "resolve_voice", side_effect=ValueError("未识别这个音色。")), \
                patch.object(jobs, "open_db") as db:
            with self.assertRaises(jobs.RejectedBeforeQueue) as err:
                jobs.handle("submit", request(["--song=81001", "--voice=不存在的音色"]))
            self.assertEqual(err.exception.response(), {
                "requestKey": KEY, "error": "未识别这个音色。", "state": "rejected_before_queue"})
            db.assert_not_called()

    def test_database_failure_and_bad_request_key_are_not_typed_as_rejected(self):
        with patch.object(jobs, "resolve_voice", return_value="a1" * 16), \
                patch.object(jobs, "open_db", side_effect=ValueError("database unavailable")):
            with self.assertRaises(ValueError) as err:
                jobs.handle("submit", request(["--song=81001"]))
            self.assertNotIsInstance(err.exception, jobs.RejectedBeforeQueue)
            self.assertEqual(str(err.exception), "database unavailable")
        with self.assertRaises(ValueError) as err:
            jobs.handle("submit", {**request([]), "requestKey": "bad"})
        self.assertNotIsInstance(err.exception, jobs.RejectedBeforeQueue)

    def test_json_error_comes_from_the_real_entry_point(self):
        # Invoke only the pre-DB branch of the worker with an isolated, empty catalog.
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            catalog = folder / "voices.json"
            catalog.write_text('{"voices":[]}', encoding="utf8")
            cli = SCRIPTS / "cover_job.py"
            code = ("import sys,runpy,types;sys.path.insert(0,sys.argv[1]);"
                    "sys.modules['fcntl']=types.ModuleType('fcntl');"
                    "sys.argv=sys.argv[2:];runpy.run_path(sys.argv[0],run_name='__main__')")
            env = {**os.environ, "HOME": tmp, "USERPROFILE": tmp,
                   "HOSHINO_VOICE_CATALOG": str(catalog), "HOSHINO_DEFAULT_VOICE_ID": "a1" * 16}
            r = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", code, str(SCRIPTS),
                                str(cli), "submit"], capture_output=True,
                               input=json.dumps(request(["--song=81001", "--voice=未配置音色"])),
                               cwd=tmp, env=env, timeout=12, encoding="utf-8")
            self.assertEqual(r.returncode, 1, r.stderr[:120])
            data = json.loads(r.stdout)
            self.assertEqual(data["state"], "rejected_before_queue")
            self.assertEqual(data["requestKey"], KEY)
            self.assertNotIn("jobId", data)
            self.assertEqual([p.name for p in folder.iterdir()], ["voices.json"])
