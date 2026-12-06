"""Run on Linux to exercise the actual flock inherited by an isolated detached worker."""

import contextlib
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages" / "song-cover-paid" / "scripts"))
if sys.platform.startswith("linux"):
    import jobs


@unittest.skipUnless(sys.platform.startswith("linux"), "需要 Linux flock 和 pass_fds")
class PaidQueueTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        script = self.root / "test-worker.py"
        script.write_text(
            "import os, sys, pathlib, sqlite3\n"
            "root=pathlib.Path(__file__).parent\n"
            "with sqlite3.connect(root/'jobs.sqlite3') as db:\n"
            " db.execute(\"UPDATE jobs SET state='waiting_input' WHERE id=? AND state='running'\", (sys.argv[2],))\n"
            "with (root/'ran').open('a') as receipt: receipt.write(sys.argv[2]+'\\n')\n"
            "os.close(int(sys.argv[3]))\n", encoding="utf8")
        stack.enter_context(patch.object(jobs, "ROOT", self.root))
        stack.enter_context(patch.object(jobs, "SCRIPT", script))
        self.route = dict(accountId="qq-test", to="qqbot:c2c:"+"a"*32, senderId="a"*32,
                          replyToId="raw-128", sourceMessageId="alias-128", runId="test-run",
                          receivedAt=jobs.now(), sessionKey="agent:main:main")
        self.payload = dict(scope=jobs.digest("agent:main:main","qq-test","a"*32),
                            requestKey="b"*64, song="12345", route=self.route)

    def count_workers(self, n):
        deadline = time.monotonic()+4
        path = self.root/"ran"
        while time.monotonic() < deadline:
            if path.is_file() and len(path.read_text().splitlines()) == n:
                import fcntl
                with (self.root/"worker.lock").open("rb") as lease:
                    try:
                        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        return
                    except BlockingIOError:
                        pass
            time.sleep(.02)
        self.fail("expected "+str(n)+" worker launches")

    def test_submit_replay_and_explicit_resume(self):
        first = jobs.command("submit", self.payload)
        jid = first["jobId"]
        self.assertEqual(first["state"], "running")
        self.count_workers(1)
        replay = jobs.command("submit", self.payload)
        self.assertEqual((replay["jobId"],replay["state"]), (jid,"waiting_input"))
        self.assertEqual(jobs.command("pending",{}), {"jobs":[]})
        self.assertEqual((self.root/"ran").read_text().splitlines(), [jid])
        with sqlite3.connect(self.root/"jobs.sqlite3") as db:
            binding=db.execute("SELECT scope,request,args,route FROM jobs WHERE id=?", (jid,)).fetchone()
        marker=self.root/".fish-web-split.json"
        marker.write_text('{"attempted":true}',encoding="utf8")
        for ordinal,phase in enumerate(["waiting_input","uncertain_charge","waiting_login"], 2):
            with sqlite3.connect(self.root/"jobs.sqlite3") as db:
                db.execute("UPDATE jobs SET state=?,eligible=? WHERE id=?", (phase,jobs.now()+120000,jid))
            receipt=jobs.resume_local(jid)
            self.assertEqual(receipt["jobId"],jid)
            self.assertTrue(receipt["resumed"])
            self.count_workers(ordinal)
            with sqlite3.connect(self.root/"jobs.sqlite3") as db:
                self.assertEqual(db.execute("SELECT scope,request,args,route FROM jobs").fetchall(), [binding])
            self.assertEqual(marker.read_text(),'{"attempted":true}')
        with sqlite3.connect(self.root/"jobs.sqlite3") as db:
            db.execute("UPDATE jobs SET state='succeeded' WHERE id=?", (jid,))
        self.assertFalse(jobs.resume_local(jid)["resumed"])
        self.assertEqual((self.root/"ran").read_text().splitlines(), [jid]*4)

    def test_unknown_job_cannot_create_paid_order(self):
        with self.assertRaises(ValueError):
            jobs.resume_local("a"*24)
        with sqlite3.connect(self.root/"jobs.sqlite3") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0],0)
        self.assertFalse((self.root/"ran").exists())

    def test_queue_reads_active_and_paused_jobs_only_in_the_current_scope(self):
        data = {"scope": self.payload["scope"], "queue": True}
        self.assertEqual(jobs.command("queue-status", data)["jobs"], [])
        states = ["running", "queued", "waiting_login", "uncertain_charge", "succeeded", "failed", "running"]
        with sqlite3.connect(self.root/"jobs.sqlite3") as db:
            for i, state in enumerate(states):
                scope = data["scope"] if i < 6 else "c"*64
                db.execute("INSERT INTO jobs(id,scope,request,args,route,created,updated,state,stage) "
                           "VALUES(?,?,?,'{}','{}',?,?,?,?)",
                           (str(i),scope,str(i),i,i,state,"Fish 分轨"))
        with patch.object(jobs, "launch", side_effect=AssertionError("queue read started a worker")):
            queue = jobs.command("queue-status", data)
        self.assertEqual((queue["running"],queue["queued"],queue["paused"]), (1,1,2))
        self.assertEqual([item["state"] for item in queue["jobs"]], states[:4])


if __name__=="__main__":
    unittest.main()
