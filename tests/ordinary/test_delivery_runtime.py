"""Focused queue and restart regression tests for ordinary QQ delivery."""
from contextlib import closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / "packages/song-cover/scripts"
sys.path.insert(0, str(SCRIPTS))
if sys.platform == "win32":
    with patch.dict(sys.modules, fcntl=ModuleType("fcntl")):
        import cover_job
else:
    import cover_job
from cover_library import archive, ordinary_recipe


class DeliveryRuntime(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = folder
        self.enterContext(patch.object(cover_job, "ROOT", folder / "background"))
        self.enterContext(patch.object(cover_job, "MEDIA", folder / "outbound"))
        self.time = 1_800_000_000_000
        self.enterContext(patch.object(cover_job, "now", lambda: self.time))
        sender, account, session = "a" * 32, "fixture", "agent:main:main"
        self.scope = cover_job.hash_parts(session, account, sender)
        self.route = dict(accountId=account, senderId=sender, sessionKey=session, to="qqbot:c2c:" + sender,
                          replyToId="request", sourceMessageId="request", runId="run", receivedAt=self.time-45_000)
        self.job = {"scope": self.scope, "jobId": "a" * 24}

    @staticmethod
    def route_key(route):
        return cover_job.hash_parts(route["accountId"], route["to"], route["replyToId"])

    def insert_job(self, state, *, argv=('--song=123',), job_id=None):
        request = self.job if job_id is None else {"scope": self.scope, "jobId": job_id}
        job_id = request["jobId"]
        path = str(cover_job.ROOT / ("e" * 24 + ".mp3")) if state == "succeeded" else None
        with closing(cover_job.open_db()) as db:
            db.execute("INSERT INTO jobs(id,scope,argv,state,created,updated,path,sha256,error) VALUES(?,?,?,?,?,?,?,?,?)",
                       (job_id, self.scope, json.dumps(list(argv)), state, self.time-45_000, self.time,
                        path, "a" * 64, "测试中断" if state == "failed" else None))
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            self.assertTrue(cover_job.register_delivery(db, row, self.route))
            db.execute("UPDATE qq_deliveries SET registered_at=? WHERE job=?", (self.time-45_000, job_id))

    def attempt(self, part, attempt_id="d" * 32):
        return dict(self.job, part=part, attemptId=attempt_id)

    def ready(self, request=None, route=None):
        return cover_job.handle("delivery-status", dict(request or self.job, routeKey=self.route_key(route or self.route)))

    def collection(self):
        route = dict(self.route, replyToId="collect", sourceMessageId="collect", receivedAt=self.time)
        return dict(self.job, route=route, collect=True)

    def test_failure_stays_recoverable_until_qq_acknowledges(self):
        self.insert_job("failed")
        self.assertFalse(cover_job.handle("claim-failure", self.job)["claimed"])
        self.assertEqual(self.ready()["deliveryReadyParts"], ["failure"])
        attempt = self.attempt("failure")
        self.assertTrue(cover_job.handle("begin-delivery",
                                         dict(attempt, routeKey=self.route_key(self.route)))["claimed"])
        self.assertFalse(cover_job.handle("begin-delivery",
                                          dict(self.attempt("failure", "c" * 32), routeKey=self.route_key(self.route)))["claimed"])
        self.assertTrue(cover_job.handle("finish-delivery", dict(attempt, outcome="sent", messageId="qq-ack"))["updated"])
        self.assertEqual(cover_job.handle("list-deliveries", {})["deliveries"], [])
        with closing(cover_job.open_db()) as db:
            self.assertEqual(tuple(db.execute("SELECT state,message_id FROM qq_delivery_parts WHERE part='failure'").fetchone()),
                             ("sent", "qq-ack"))

    def test_restart_recovers_racing_collection_for_unconfirmed_part(self):
        self.insert_job("succeeded")
        attempt = self.attempt("voice")
        self.assertTrue(cover_job.handle("begin-delivery", dict(attempt, routeKey=self.route_key(self.route)))["claimed"])
        collection = self.collection()
        response = cover_job.handle("status", collection)
        self.assertTrue(response["collectionDeferred"])
        self.assertFalse(response["deliveryRouteBound"])
        self.assertTrue(cover_job.handle("finish-delivery", dict(attempt, outcome="sent", messageId="voice-ack"))["updated"])
        self.assertFalse(cover_job.handle("begin-delivery",
                                          dict(self.attempt("file"), routeKey=self.route_key(self.route)))["claimed"])
        self.time += cover_job.DELIVERY_GRACE_MS
        self.assertEqual(cover_job.handle("list-deliveries", {})["deliveries"],
                         [dict(self.job, route=collection["route"])])
        response = cover_job.handle("status", collection)
        self.assertEqual(response["deliveryParts"], {"voice": "sent", "file": "pending"})

    def test_collection_during_failure_send_preserves_later_ack(self):
        self.insert_job("failed")
        attempt = self.attempt("failure")
        self.assertTrue(cover_job.handle("begin-delivery", dict(attempt, routeKey=self.route_key(self.route)))["claimed"])
        requested = self.collection()
        self.assertTrue(cover_job.handle("status", requested)["collectionDeferred"])
        self.assertTrue(cover_job.handle("finish-delivery", dict(attempt, outcome="sent", messageId="failure-ack"))["updated"])
        # A replay can reach the worker before the service's next recovery poll.
        self.assertFalse(cover_job.handle("status", requested)["deliveryRouteBound"])
        self.assertEqual(cover_job.handle("list-deliveries", {})["deliveries"], [])
        self.assertEqual(cover_job.handle("status", self.job)["deliveryParts"], {"failure": "sent"})

    def test_broken_audio_stays_recoverable_without_blocking_other_jobs(self):
        self.insert_job("succeeded")
        other = dict(scope=self.scope, jobId="b" * 24)
        self.insert_job("succeeded", job_id=other["jobId"])

        def restore(row):
            # This opens another writer while the media preflight is running.
            with closing(cover_job.open_db()) as db, cover_job.transaction(db):
                db.execute("UPDATE jobs SET updated=updated WHERE id=?", (row["id"],))
            raise ValueError("missing archive")

        with patch.object(cover_job, "ensure_delivery_media", side_effect=restore) as preflight:
            result = self.ready()
            self.assertTrue(result["deliveryMediaUnavailable"])
            self.assertEqual(result["deliveryReadyParts"], [])
            self.assertEqual(self.ready()["deliveryReadyParts"], [])
            preflight.assert_called_once()
        self.assertEqual(cover_job.handle("list-deliveries", {})["deliveries"], [dict(other, route=self.route)])
        self.time += cover_job.DELIVERY_GRACE_MS
        with patch.object(cover_job, "ensure_delivery_media"):
            self.assertCountEqual(self.ready()["deliveryReadyParts"], ["voice", "file"])

    def media_fixture(self, archived_bytes, expected_bytes):
        export = cover_job.MEDIA / ("c" * 24 + ".mp3")
        source = self.folder / "sample.mp3"
        source.write_bytes(archived_bytes)
        library = archive(self.folder, "ordinary", ordinary_recipe(export.stem), "Sample", "Voice", 0, 45,
                          {"mix": (source, "Sample.mp3")})
        return export, library["mix"], {"path": str(export), "sha256": sha256(expected_bytes).hexdigest()}

    def test_restores_missing_and_damaged_transient_media_from_matching_archive(self):
        target, source, job = self.media_fixture(b"verified archived content", b"verified archived content")
        cover_job.ensure_delivery_media(job)
        self.assertEqual(target.read_bytes(), source.read_bytes())
        target.write_bytes(b"damaged local copy")
        cover_job.ensure_delivery_media(job)
        self.assertEqual(target.read_bytes(), source.read_bytes())
        with patch.object(cover_job, "lookup") as lookup:
            cover_job.ensure_delivery_media(job)
            lookup.assert_not_called()

    def test_refuses_mismatched_archive_and_nonregular_targets(self):
        target, _, job = self.media_fixture(b"verified archive for different bytes", b"expected")
        target.parent.mkdir()
        target.write_bytes(b"damaged local copy")
        with self.assertRaisesRegex(ValueError, "成品库中的音频与任务记录不一致"):
            cover_job.ensure_delivery_media(job)
        self.assertEqual(target.read_bytes(), b"damaged local copy")
        target.unlink()
        target.mkdir()
        with self.assertRaisesRegex(ValueError, "普通文件"):
            cover_job.ensure_delivery_media(job)
        self.assertTrue(target.is_dir())

    def test_rejects_symbolic_file_metadata_before_accessing_media(self):
        # Covers the file-type check even on Windows accounts without symlink rights.
        import stat
        from types import SimpleNamespace
        with self.assertRaisesRegex(ValueError, "普通文件"):
            cover_job.file_stamp(SimpleNamespace(st_mode=stat.S_IFLNK | 0o777))

    def test_refuses_symbolic_outbound_target(self):
        target, source, job = self.media_fixture(b"expected", b"expected")
        target.parent.mkdir()
        try:
            target.symlink_to(source)
        except (NotImplementedError, OSError):
            self.skipTest("This test account cannot create file symlinks")
        with self.assertRaisesRegex(ValueError, "普通文件"):
            cover_job.ensure_delivery_media(job)
        self.assertTrue(target.is_symlink())
        self.assertEqual(source.read_bytes(), b"expected")

    def test_does_not_overwrite_a_concurrent_replacement(self):
        target, _, job = self.media_fixture(b"verified", b"verified")
        target.parent.mkdir()
        original_hash = cover_job.sha
        replacement = self.folder / "replacement.mp3"
        original_lock = cover_job.delivery_media_lock
        locked = False

        @contextmanager
        def track_lock(path):
            nonlocal locked
            with original_lock(path):
                locked = True
                try:
                    yield
                finally:
                    locked = False

        for initial in (None, b"damaged initial"):
            for updated in (b"verified", b"new but unverified"):
                with self.subTest(initial=initial, updated=updated):
                    target.unlink(missing_ok=True)
                    if initial is not None:
                        target.write_bytes(initial)
                    replacement.write_bytes(updated)
                    replacement_inode = replacement.stat().st_ino

                    def publish_during_restore(staged):
                        self.assertFalse(locked)
                        with original_lock(target):
                            replacement.replace(target)
                        return original_hash(staged)

                    with (patch.object(cover_job, "sha", side_effect=publish_during_restore),
                          patch.object(cover_job, "delivery_media_lock", track_lock)):
                        if updated == b"verified":
                            cover_job.ensure_delivery_media(job)
                        else:
                            with self.assertRaisesRegex(ValueError, "音频已变化"):
                                cover_job.ensure_delivery_media(job)
                    self.assertEqual(target.read_bytes(), updated)
                    self.assertEqual(target.stat().st_ino, replacement_inode)

    def test_legacy_claim_also_checks_media_outside_a_database_write_transaction(self):
        self.insert_job("succeeded")

        def restore(row):
            with closing(cover_job.open_db()) as db, cover_job.transaction(db):
                db.execute("UPDATE jobs SET updated=updated WHERE id=?", (row["id"],))

        with patch.object(cover_job, "ensure_delivery_media", side_effect=restore):
            self.assertTrue(cover_job.handle("claim-delivery", self.job)["claimed"])
            self.assertFalse(cover_job.handle("claim-delivery", self.job)["claimed"])

    def test_status_uses_verified_measured_range_and_falls_back_to_request(self):
        self.insert_job("succeeded", argv=("--song=123", "--full", "--start=12.5", "--lyrics=not-a-range"))
        default_id = "b" * 24
        self.insert_job("queued", job_id=default_id)
        self.assertEqual(cover_job.handle("status", {"scope": self.scope, "jobId": default_id})["range"],
                         {"full": False, "seconds": 45})
        read = lambda: cover_job.handle("status", self.job)
        self.assertEqual(read()["range"], {"full": True, "start": 12.5})
        receipt = cover_job.ROOT / "rendered-ranges" / (self.job["jobId"] + ".json")
        receipt.parent.mkdir()
        for cache_id, duration in (("f" * 24, 88.5), ("e" * 24, -1), ("e" * 24, float("inf"))):
            receipt.write_text(json.dumps({"start": 12.5, "seconds": duration, "cacheId": cache_id}), encoding="utf-8")
            self.assertEqual(read()["range"], {"full": True, "start": 12.5})
        receipt.write_text(json.dumps({"start": 12.5, "seconds": 88.5, "cacheId": "e" * 24}), encoding="utf-8")
        result = read()
        self.assertEqual(result["range"], {"full": True, "start": 12.5, "seconds": 88.5, "measured": True})
        self.assertTrue(result["fileName"].endswith(".mp3"))
