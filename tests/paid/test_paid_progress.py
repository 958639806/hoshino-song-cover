import contextlib
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "packages" / "song-cover-paid" / "scripts"))
if sys.platform == "win32":
    # Worker launching is mocked. Exercise the real SQLite queue and route checks.
    with patch.dict(sys.modules, fcntl=types.ModuleType("fcntl")):
        import jobs
else:
    import jobs


class PaidProgressTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(jobs, "ROOT", Path(stack.enter_context(tempfile.TemporaryDirectory()))))
        self.launch = stack.enter_context(patch.object(jobs, "launch"))
        self.at = 1700000000000
        stack.enter_context(patch.object(jobs, "now", lambda: self.at))
        self.route = dict(accountId="qq-test", to="qqbot:group:abcdef", senderId="owner",
                          replyToId="original", sourceMessageId="origin", runId="run",
                          receivedAt=self.at, sessionKey="agent:main:qqbot:group:abcdef")
        s, a, u = (self.route[k] for k in ("sessionKey","accountId","senderId"))
        self.scope = jobs.digest(s, a, u)
        self.payload = dict(scope=self.scope, requestKey=jobs.digest(s,a,u,"original"), song="12345", route=self.route)
        self.jid = jobs.command("submit", self.payload)["jobId"]

    def acknowledged(self, **changes):
        args = dict(jobId=self.jid, runId="run", sessionKey=self.route["sessionKey"],
                    accountId=self.route["accountId"], target=self.route["to"])
        return jobs.command("submission-replied",{**args, **changes})["updated"]

    def mark(self, state, stage):
        with contextlib.closing(jobs.db_open()) as c:
            c.execute("UPDATE jobs SET state=?,stage=? WHERE id=?", (state,stage,self.jid))

    def poll(self):
        return jobs.command("pending", {}).get("progress", [])

    def claim(self, marker, **changes):
        args = dict(scope=self.scope, jobId=self.jid, marker=marker, routeKey=jobs.target_key(self.route))
        return jobs.command("claim-progress", {**args, **changes}).get("claimed", False)

    def test_status_never_wakes_paid_work_but_background_poll_does(self):
        another_job = "e" * 24
        with contextlib.closing(jobs.db_open()) as conn:
            conn.execute("INSERT INTO jobs(id,scope,request,args,route,created,updated,state,stage) "
                         "VALUES(?,?,?,'{}','{}',?,?,'queued','等待制作')",
                         (another_job, "f" * 64, another_job, self.at - 1, self.at - 1))
        self.launch.reset_mock()
        self.mark("waiting_login", "Fish 分轨")
        exact = jobs.command("status", dict(scope=self.scope, jobId=self.jid))
        latest = jobs.command("status", dict(scope=self.scope, latest=True))
        queue = jobs.command("queue-status", dict(scope=self.scope))
        self.assertEqual((exact["jobId"], exact["state"]), (self.jid, "waiting_login"))
        self.assertEqual(latest, exact)
        self.assertEqual(queue["paused"], 1)
        self.launch.assert_not_called()
        with contextlib.closing(jobs.db_open()) as conn:
            self.assertEqual(conn.execute("SELECT state FROM jobs WHERE id=?", (another_job,)).fetchone()[0],
                             "queued")
        self.poll()
        self.launch.assert_called_once()

    def test_original_route_only_and_real_state_at_send_time(self):
        self.assertTrue(self.acknowledged())
        self.mark("running","Fish 分轨")
        self.at += 30000
        newer = {**self.route, "replyToId":"collection", "receivedAt":self.at, "runId":"query"}
        jobs.command("status", dict(scope=self.scope, jobId=self.jid, collect=True, route=newer))
        self.assertEqual(self.poll()[0]["route"],self.route)
        self.assertFalse(self.claim("separating", routeKey=jobs.target_key(newer)))
        self.assertFalse(self.claim("separating", scope="d"*64))
        self.mark("waiting_login","Fish 分轨")
        self.assertFalse(self.claim("separating"))
        self.assertEqual(self.poll()[0]["marker"],"waiting_login")
        self.assertTrue(self.claim("waiting_login"))
        self.assertFalse(self.claim("waiting_login"))
        self.assertEqual(self.poll(),[])
        self.mark("succeeded","完成")
        self.assertFalse(self.claim("waiting_login"))

    def test_local_usage_backfill_keeps_the_bill_separate_from_quotes_and_requires_each_file_ack(self):
        self.mark("succeeded","完成")
        payload = dict(scope=self.scope,jobId=self.jid)
        pending = lambda: jobs.command("pending",{})["jobs"]
        self.assertIsNone(jobs.command("status",payload)["usage"])
        receipt = dict(split={"kind":"cached","credits":0}, convert={"kind":"quote","credits":400})
        with contextlib.closing(jobs.db_open()) as c:
            for part in jobs.PARTS:
                c.execute("INSERT INTO parts(job,part,artifact,state,updated) VALUES(?,?,'{}','sent',?)",
                          (self.jid,part,self.at))
            c.execute("UPDATE parts SET state='uncertain' WHERE job=? AND part='voice'", (self.jid,))
        jobs.backfill_usage(self.jid, receipt)
        self.assertNotIn("usage", jobs.command("status",payload)["parts"])
        jobs.backfill_usage(self.jid, receipt, notify=True)
        self.assertEqual(pending(),[])
        claim = dict(**payload,part="usage",attemptId="f"*32,usage=receipt,routeKey=jobs.target_key(self.route))
        self.assertFalse(jobs.command("claim",claim)["claimed"])
        with contextlib.closing(jobs.db_open()) as c:
            c.execute("UPDATE parts SET state='sent' WHERE job=? AND part='voice'", (self.jid,))
        self.assertEqual(pending()[0]["jobId"],self.jid)
        actual = dict(split=receipt["split"],convert={"kind":"actual","credits":375})
        self.assertEqual(jobs.backfill_usage(self.jid,actual,notify=True)["usage"],actual)
        self.assertFalse(jobs.command("claim",claim)["claimed"])
        claim["usage"]=actual
        self.assertTrue(jobs.command("claim",claim)["claimed"])
        self.assertFalse(jobs.command("claim",claim)["claimed"])
        self.assertTrue(jobs.command("finish",dict(**claim,outcome="sent",messageId="qq1"))["updated"])
        jobs.backfill_usage(self.jid,receipt,notify=True)
        self.assertEqual(pending(),[])
        newer = {**self.route,"replyToId":"collection", "runId":"another-run"}
        collected=jobs.command("status",dict(**payload,collect=True,route=newer))
        self.assertEqual(collected["usage"],actual)
        self.assertEqual(collected["parts"]["usage"]["state"],"sent")
        self.assertEqual({collected["parts"][part]["state"] for part in jobs.PARTS},{"pending"})

    def test_usage_retry_does_not_reopen_uncertain_text_or_weaken_existing_charge_evidence(self):
        self.mark("succeeded","完成")
        actual={"kind":"actual","credits":0}
        unknown={"kind":"unknown"}
        usage={"split":actual,"convert":unknown}
        self.assertEqual(jobs.backfill_usage(self.jid,usage,notify=True)["usage"],usage)
        with contextlib.closing(jobs.db_open()) as c:
            c.execute("UPDATE parts SET state='uncertain' WHERE job=? AND part='usage'", (self.jid,))
        saved=jobs.backfill_usage(self.jid,{"split":unknown,"convert":{"kind":"quote","credits":45}},notify=True)["usage"]
        self.assertEqual(saved,{"split":actual,"convert":{"kind":"quote","credits":45}})
        status=jobs.command("status",dict(scope=self.scope,jobId=self.jid))
        self.assertEqual(status["parts"]["usage"]["state"],"uncertain")
        self.assertEqual(status["usage"],saved)
        for invalid in [{"kind":"cached","credits":1},{"kind":"actual","credits":True},
                        {"kind":"actual","credits":-5},{"kind":"unknown","credits":0}]:
            with self.assertRaises(ValueError):
                jobs.backfill_usage(self.jid,{"split":invalid,"convert":unknown},notify=True)

    def test_pickup_with_only_a_bill_outstanding_keeps_all_media_receipts(self):
        self.mark("succeeded", "完成")
        payload = dict(scope=self.scope, jobId=self.jid)
        usage = dict.fromkeys(jobs.BILLING_STAGES, {"kind":"actual", "credits":400})
        jobs.backfill_usage(self.jid, usage, notify=True)
        with contextlib.closing(jobs.db_open()) as db:
            for part in jobs.PARTS:
                db.execute("INSERT INTO parts(job,part,artifact,state,updated,message) VALUES(?,?,'{}','sent',?,?)",
                           (self.jid, part, self.at, "qq-"+part))
            for state in ("pending", "rejected", "uncertain"):
                with self.subTest(state=state):
                    db.execute("UPDATE parts SET state=?,next=? WHERE job=? AND part='usage'",
                               (state, self.at+60000, self.jid))
                    route = {**self.route, "replyToId":"collect-"+state}
                    status = jobs.command("status", dict(**payload, collect=True, route=route))
                    self.assertTrue(all(status["parts"][p]["state"] == "sent" for p in jobs.PARTS))
                    eligible = state != "uncertain"
                    self.assertEqual(status["parts"]["usage"]["state"], "pending" if eligible else "uncertain")
                    self.assertEqual(bool(jobs.command("pending", {})["jobs"]), eligible)
                    if eligible:
                        claim = dict(**payload, part="usage", usage=usage, routeKey=jobs.target_key(route),
                                     attemptId="a"*32)
                        self.assertTrue(jobs.command("claim", claim)["claimed"])
                        self.assertFalse(jobs.command("claim", claim)["claimed"])

    def test_missing_shared_package_marks_order_failed(self):
        self.mark("running", "准备音频")
        with patch.object(jobs, "load_ordinary_helpers", side_effect=ValueError("缺少普通包")), patch.dict(os.environ):
            jobs.worker(self.jid, os.open(os.devnull, os.O_RDONLY))
        with contextlib.closing(jobs.db_open()) as db:
            row = db.execute("SELECT state,error FROM jobs WHERE id=?", (self.jid,)).fetchone()
            self.assertEqual(tuple(row), ("failed", "缺少普通包"))

    def test_worker_cache_recovery_preserves_prior_job_quote_until_actual_arrives(self):
        self.mark("succeeded", "完成")
        unknown = {"kind":"unknown"}
        quote = {"kind":"quote", "credits":400}
        cached = {"kind":"cached", "credits":0}
        jobs.backfill_usage(self.jid, {"split":quote, "convert":unknown})
        saved = jobs.backfill_usage(self.jid, {"split":cached, "convert":cached})["usage"]
        self.assertEqual(saved, {"split":quote, "convert":cached})
        actual = {"kind":"actual", "credits":380}
        saved = jobs.backfill_usage(self.jid, {"split":actual, "convert":unknown})["usage"]
        self.assertEqual(saved, {"split":actual, "convert":cached})

    def test_worker_preserves_same_job_spend_on_resume_and_writes_bill_with_completed_files(self):
        renderer = types.ModuleType("paid_render")
        actual={"kind":"actual","credits":350}
        cached={"kind":"cached","credits":0}
        usage={"split":actual,"convert":{"kind":"unknown"}}
        payload=dict(scope=self.scope,jobId=self.jid)
        first={"state":"waiting_input","stage":"Fish 换声","usage":usage}
        finished={"state":"succeeded","stage":"完成","parts":{p:{} for p in jobs.PARTS},
                  "usage":{"split":cached,"convert":cached}}
        with patch.dict(sys.modules,paid_render=renderer), patch.object(sys,"path",list(sys.path)), patch.dict(os.environ):
            for response in (first,finished):
                renderer.render = lambda *args: response
                self.mark("running","制作中")
                jobs.worker(self.jid,os.open(os.devnull,os.O_RDONLY))
                job=jobs.command("status",payload)
                if response is first:
                    self.assertEqual(job["usage"],usage)
                    self.assertNotIn("usage",job["parts"])
        self.assertEqual(job["usage"],{"split":actual,"convert":cached})
        self.assertEqual(set(job["parts"]),jobs.PARTS|{"usage"})
        self.assertTrue(all(p["state"]=="pending" for p in job["parts"].values()))

    def test_temporary_web_errors_get_a_bounded_durable_budget_per_stage(self):
        renderer = types.ModuleType("paid_render")
        usage = {"split":{"kind":"actual","credits":350},"convert":{"kind":"unknown"}}
        payload = dict(scope=self.scope,jobId=self.jid)
        with patch.dict(sys.modules, paid_render=renderer), patch.object(sys,"path",list(sys.path)), patch.dict(os.environ):
            for stage in ("split", "convert"):
                label = "Fish 分轨" if stage == "split" else "Fish 换声"
                renderer.render = lambda *args: dict(state="retryable",web_stage=stage,stage=label,
                                                      detail="网页连接超时。",usage=usage)
                for attempt, delay in enumerate(jobs.WEB_RETRY_DELAYS, 1):
                    self.mark("running",label)
                    jobs.worker(self.jid,os.open(os.devnull,os.O_RDONLY))
                    with contextlib.closing(jobs.db_open()) as c:
                        row = c.execute("SELECT state,eligible,stage FROM jobs WHERE id=?",(self.jid,)).fetchone()
                        self.assertEqual((row["state"],row["eligible"]),("queued",self.at+delay*1000))
                        self.assertIn(f"{attempt}/{len(jobs.WEB_RETRY_DELAYS)}",row["stage"])
                    self.at += delay*1000
                if stage == "convert":
                    self.mark("running",label)
                    jobs.worker(self.jid,os.open(os.devnull,os.O_RDONLY))
                    held = jobs.command("status",payload)
                    self.assertEqual(held["state"],"waiting_input")
                    self.assertIn("自动重试 3 次",held["error"])
                    self.assertEqual((held["parts"],held["usage"]),({},usage))
        with contextlib.closing(jobs.db_open()) as c:
            self.assertEqual(dict(c.execute("SELECT stage,scheduled FROM web_retries WHERE job=?",(self.jid,))),
                             {"split":3,"convert":3})

    def test_progress_rate_limits_and_terminal_priority(self):
        self.assertTrue(self.acknowledged())
        self.mark("running","Fish 分轨")
        self.assertEqual(self.poll(),[])
        self.at += 30000
        self.assertTrue(self.claim("separating"))
        self.mark("running","Fish 换声")
        self.at += 40000
        self.assertEqual(self.poll(),[])
        self.mark("waiting_login","Fish 换声")
        self.assertTrue(self.claim("waiting_login"))
        self.mark("uncertain_charge","Fish 换声")
        self.assertFalse(self.claim("uncertain_charge"))
        self.at += 31000
        self.assertTrue(self.claim("uncertain_charge"))
        self.mark("waiting_input","Fish 换声")
        self.at += 31000
        self.assertFalse(self.claim("waiting_input"))
        self.mark("failed","制作失败")
        with contextlib.closing(jobs.db_open()) as c:
            c.execute("INSERT INTO parts(job,part,artifact,state,updated) VALUES(?,'failure','{}','pending',?)",
                      (self.jid, self.at))
        response = jobs.command("pending", {})
        self.assertEqual(response["jobs"][0]["route"],self.route)
        self.assertNotIn("progress", response)

    def test_expired_or_rebound_origin_stays_silent(self):
        self.mark("waiting_login","Fish 分轨")
        self.at += 300000
        self.assertEqual(self.poll(),[])
        self.at -= 90000
        with contextlib.closing(jobs.db_open()) as c:
            c.execute("UPDATE jobs SET request=? WHERE id=?", ("b"*64,self.jid))
        self.assertFalse(self.claim("waiting_login"))

    def test_admission_precedes_progress_even_when_original_message_was_received_earlier(self):
        self.mark("waiting_login","Fish 分轨")
        with contextlib.closing(jobs.db_open()) as c:
            old = {**self.route,"receivedAt":self.at-120000}
            c.execute("UPDATE jobs SET route=? WHERE id=?",(jobs.json.dumps(old),self.jid))
        self.at += 15000
        self.assertEqual(self.poll(),[])
        self.assertFalse(self.acknowledged(runId="another-run"))
        self.assertFalse(self.acknowledged(target="qqbot:c2c:anotheruser"))
        self.assertFalse(self.acknowledged(accountId="other-account"))
        self.assertFalse(self.claim("waiting_login"))
        self.assertTrue(self.acknowledged())
        self.assertFalse(self.acknowledged())
        self.assertEqual(self.poll()[0]["marker"],"waiting_login")

    def test_missing_message_sent_hook_expires_and_terminal_is_never_gated(self):
        self.mark("waiting_login","Fish 分轨")
        self.at += 59000
        self.assertEqual(self.poll(),[])
        self.at += 1000
        self.assertTrue(self.claim("waiting_login"))
        self.at -= 40000
        self.mark("succeeded","完成")
        with contextlib.closing(jobs.db_open()) as c:
            for part in jobs.PARTS:
                c.execute("INSERT INTO parts(job,part,artifact,state,updated) VALUES(?,?,'{}','pending',?)",(self.jid,part,self.at))
        self.assertEqual(jobs.command("pending",{})["jobs"][0]["jobId"],self.jid)

    def test_submission_reporting_wait_state_does_not_repeat_the_same_notice(self):
        self.mark("waiting_login","Fish 分轨")
        self.assertEqual(jobs.command("submit",self.payload)["state"],"waiting_login")
        self.assertTrue(self.acknowledged())
        self.at += 65000
        self.assertEqual(self.poll(),[])


if __name__ == "__main__":
    unittest.main()
