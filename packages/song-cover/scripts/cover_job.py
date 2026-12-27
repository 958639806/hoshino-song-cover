"""Durable Linux render queue. The OpenClaw host supplies request identity via stdin."""
import contextlib
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import signal
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from cover_progress import JOB_ENV, report
from render_resources import DEADLINE_ENV
from cover_voices import DEFAULT_VOICE, name_key, resolve_voice, voice_catalog
from cover_title import cover_file_name
from cover_library import delivery_media_lock, lookup, ordinary_recipe, sha
from song_catalog import SongChoicesRequired, choose_song, lookup_songs, search_title


ROOT = Path.home() / ".local/share/hoshino-cover/background"
MEDIA = Path.home() / ".openclaw/media/outbound/song-cover"
SCRIPT = Path(__file__).resolve()
SLOTS = 2
DELIVERY_RECOVERY_MS = 48 * 60 * 60 * 1000
DELIVERY_GRACE_MS = 15_000
DELIVERY_FIELDS = {"sessionKey", "accountId", "senderId", "to", "replyToId", "receivedAt", "runId", "sourceMessageId"}
SHARED_STAGES = {"preparing", "separating", "preparing_backing", "tuning", "converting", "polishing", "mixing",
                 "balancing", "encoding", "verifying", "waiting_cache", "waiting_model",
                 "waiting_memory", "waiting_model_slot"}
WORKER_PROGRESS_LINES = {"正在进行云端分轨", "正在合成 Fish 念词并逐音素调音"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
 id TEXT PRIMARY KEY, scope TEXT NOT NULL, argv TEXT NOT NULL, state TEXT NOT NULL,
 created INTEGER NOT NULL, updated INTEGER NOT NULL, slot INTEGER,
 path TEXT, sha256 TEXT, error TEXT, delivery_claimed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS requests (
 scope TEXT NOT NULL, key TEXT NOT NULL, job TEXT NOT NULL REFERENCES jobs(id),
 PRIMARY KEY (scope,key)
);
CREATE TABLE IF NOT EXISTS request_song_queries (
 scope TEXT NOT NULL, key TEXT NOT NULL, input_argv TEXT NOT NULL,
 PRIMARY KEY (scope,key), FOREIGN KEY (scope,key) REFERENCES requests(scope,key)
);
CREATE INDEX IF NOT EXISTS jobs_by_state ON jobs(state,created);
CREATE TABLE IF NOT EXISTS job_progress (
 job TEXT PRIMARY KEY REFERENCES jobs(id), stage TEXT NOT NULL,
 completed INTEGER, total INTEGER, at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS progress_notices (
 route TEXT NOT NULL, job TEXT NOT NULL REFERENCES jobs(id), stage TEXT NOT NULL,
 bucket INTEGER NOT NULL, PRIMARY KEY(route,job,stage,bucket)
);
CREATE TABLE IF NOT EXISTS qq_deliveries (
 job TEXT PRIMARY KEY REFERENCES jobs(id), route TEXT NOT NULL, route_key TEXT NOT NULL,
 received_at INTEGER NOT NULL, registered_at INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
 attempt TEXT, attempts INTEGER NOT NULL DEFAULT 0, next_attempt INTEGER NOT NULL DEFAULT 0,
 started_at INTEGER, message_id TEXT
);
CREATE INDEX IF NOT EXISTS qq_delivery_recovery ON qq_deliveries(state,received_at);
CREATE TABLE IF NOT EXISTS qq_delivery_parts (
 job TEXT NOT NULL REFERENCES qq_deliveries(job), part TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
 attempt TEXT, attempts INTEGER NOT NULL DEFAULT 0, next_attempt INTEGER NOT NULL DEFAULT 0,
 started_at INTEGER, message_id TEXT, PRIMARY KEY(job,part)
);
CREATE TABLE IF NOT EXISTS qq_collection_requests (
 job TEXT NOT NULL REFERENCES qq_deliveries(job), route_key TEXT NOT NULL, PRIMARY KEY(job,route_key)
);
CREATE TABLE IF NOT EXISTS qq_pending_collections (
 job TEXT PRIMARY KEY REFERENCES qq_deliveries(job), route TEXT NOT NULL, route_key TEXT NOT NULL, received_at INTEGER NOT NULL
);
"""


def open_db():
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(ROOT / "queue.sqlite3", timeout=12, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(SCHEMA)
    return db


@contextlib.contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


def check_hex(value, digits):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{%d}" % digits, value):
        raise ValueError("翻唱任务标识无效。")
    return value


def checked_args(args):
    if not isinstance(args, list) or not 1 <= len(args) <= 9:
        raise ValueError("翻唱参数无效。")
    options = {}
    for arg in args:
        if not isinstance(arg, str) or len(arg) > 4096 or any(ord(c) < 32 for c in arg):
            raise ValueError("翻唱参数无效。")
        flag, sep, value = arg.partition("=")
        if flag in options:
            raise ValueError("翻唱参数重复。")
        if flag == "--full" and not sep:
            pass
        elif flag not in {"--song","--artist","--audio","--lyrics","--method","--voice","--start","--seconds",
                           "--backing-db","--backing-trim-db"} or not value:
            raise ValueError("翻唱参数无效。")
        elif flag == "--method" and value not in {"fish","freevc"}:
            raise ValueError("翻唱方法无效。")
        elif flag == "--voice":
            if len(value) > 2048 or "\x7f" in value:
                raise ValueError("请提供 Fish 音色名称、模型 ID 或官方模型链接。")
            value = resolve_voice(value)
        elif flag in {"--start","--seconds","--backing-db","--backing-trim-db"}:
            try:
                number = float(value)
            except ValueError:
                raise ValueError("翻唱参数需要有效数值。") from None
            if not math.isfinite(number):
                raise ValueError("翻唱参数需要有效数值。")
            if flag == "--start" and number < 0:
                raise ValueError("起点需要大于或等于 0 秒。")
            if flag == "--seconds" and number <= 0:
                raise ValueError("试听时长需要大于 0 秒。")
            if flag in {"--backing-db", "--backing-trim-db"} and not -24 <= number <= 24:
                raise ValueError("伴奏增益需要在 -24 到 24 dB 之间。")
        options[flag] = value
    if (("--audio" in options) == ("--song" in options) or ("--artist" in options and "--song" not in options) or
            ("--seconds" in options and "--full" in options) or
            ("--backing-trim-db" in options and "--backing-db" in options)):
        raise ValueError("翻唱输入或参数组合无效。")
    if "--voice" in options and options.get("--method") == "freevc":
        raise ValueError("选择 Fish 音色请使用 Fish 翻唱。")
    if options.get("--method", "fish") == "fish" and "--voice" not in options:
        options["--voice"] = resolve_voice(None)
    normalized = [flag + "=" + value if value else flag for flag, value in options.items()]
    return json.dumps(sorted(normalized), ensure_ascii=False)


def job_range(row, argv):
    selection = {"full": "--full" in argv}
    if not selection["full"]:
        selection["seconds"] = 45
    for option in argv:
        if option.startswith("--start=") or (not selection["full"] and option.startswith("--seconds=")):
            key, _, value = option.partition("=")
            selection[key[2:]] = float(value)
    if row["state"] != "succeeded" or not row["path"]:
        return selection
    try:
        with (ROOT / "rendered-ranges" / (row["id"] + ".json")).open("rb") as receipt:
            evidence = json.loads(receipt.read(4097))
        start, seconds = evidence["start"], evidence["seconds"]
        if (evidence["cacheId"] == Path(row["path"]).stem
                and type(start) in (int, float) and type(seconds) in (int, float)
                and math.isfinite(start) and math.isfinite(seconds) and start >= 0 and seconds > 0
                and math.isfinite(start + seconds)):
            selection.update(start=start, seconds=seconds, measured=True)
    except (OSError, TypeError, KeyError, ValueError, OverflowError):
        # Old renders can lack an exact decoded range.
        pass
    return selection


def status(db, row):
    argv = json.loads(row["argv"])
    out = dict(jobId=row["id"], state=row["state"], createdAt=row["created"], updatedAt=row["updated"],
               range=job_range(row, argv))
    # Terminal state wins, including cached outputs and jobs from older workers.
    progress = {"stage": row["state"]}
    if row["state"] == "running":
        progress["stage"] = "starting"
        current = db.execute("SELECT * FROM job_progress WHERE job=?", (row["id"],)).fetchone()
        if current is not None:
            progress["stage"] = current["stage"]
            out["updatedAt"] = max(row["updated"], current["at"])
            if current["completed"] is not None:
                progress.update(completed=current["completed"], total=current["total"])
    elif row["state"] == "queued":
        # Match drain()'s exact reuse condition. Only expose render progress for
        # the same input, never another request's identity, location or error.
        shared = db.execute(
            "SELECT a.updated, p.stage, p.completed, p.total, p.at FROM jobs a "
            "LEFT JOIN job_progress p ON p.job=a.id WHERE a.state='running' AND a.argv=? "
            "ORDER BY a.created,a.id LIMIT 1", (row["argv"],)).fetchone()
        if shared:
            phase = shared["stage"] if shared["stage"] in SHARED_STAGES else "starting"
            progress.update(stage="waiting_shared", sharedStage=phase)
            if (phase in ("tuning", "polishing") and shared["completed"] is not None
                    and shared["total"] is not None):
                progress.update(completed=shared["completed"], total=shared["total"])
            out["updatedAt"] = max(row["updated"], shared["at"] or shared["updated"])
        elif db.execute("SELECT count(*) FROM jobs WHERE state='running'").fetchone()[0] >= SLOTS:
            progress["stage"] = "waiting_slot"
    out["progress"] = progress
    if row["state"] == "succeeded":
        out.update(path=row["path"], sha256=row["sha256"],
                   fileName=cover_file_name(argv, row["id"], base=ROOT.parent, include_voice=False))
    if row["state"] in {"succeeded", "failed"}:
        parts = part_states(db, row)
        if parts:
            out["deliveryParts"] = parts
    if row["state"] == "failed":
        # Older supervisors saved a progress banner when a worker exited
        # without reporting its failure.
        error = row["error"]
        out["error"] = worker_error(error) if error in WORKER_PROGRESS_LINES else error
    return out


def file_stamp(info):
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("待投递音频必须是普通文件。")
    # On Windows path and descriptor stat can disagree on the meaning of ctime.
    timestamp = getattr(info, "st_birthtime_ns", info.st_ctime_ns) if os.name == "nt" else info.st_ctime_ns
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, timestamp


def media_stamp(path):
    try:
        return file_stamp(path.lstat())
    except FileNotFoundError:
        return None


@contextlib.contextmanager
def read_media(path, stamp):
    if stamp is None:
        raise FileNotFoundError(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if file_stamp(opened) != stamp:
            raise ValueError("校验时音频已变化，请稍后重新投递。")
        yield stream
        finished = os.fstat(stream.fileno())
        if file_stamp(finished) != stamp or finished.st_ctime_ns != opened.st_ctime_ns or media_stamp(path) != stamp:
            raise ValueError("校验时音频已变化，请稍后重新投递。")


def matches_media(path, stamp, expected):
    if stamp is None:
        return False
    with read_media(path, stamp) as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == expected


def ensure_delivery_media(row):
    """Restore only the exact completed render from the verified ordinary archive."""
    target = Path(row["path"] or "")
    expected = row["sha256"]
    if (not target.is_absolute() or target.parent != MEDIA or MEDIA.resolve() != MEDIA
            or not re.fullmatch(r"[0-9a-f]{24}\.mp3", target.name)
            or not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected)):
        raise ValueError("任务的成品路径或校验记录无效。")
    original = media_stamp(target)
    if matches_media(target, original, expected):
        return
    files = lookup(ROOT.parent, "ordinary", ordinary_recipe(target.stem))
    if not files:
        raise ValueError("成品库中缺少这次任务的原始成品。")
    source = files["mix"]
    if source.resolve() != source:
        raise ValueError("成品库中的音频路径无效。")
    MEDIA.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=MEDIA) as folder:
        staged = Path(folder) / "restore.mp3"
        with read_media(source, media_stamp(source)) as archive, staged.open("xb") as copy:
            shutil.copyfileobj(archive, copy)
        if sha(staged) != expected:
            raise ValueError("成品库中的音频与任务记录不一致。")
        with delivery_media_lock(target):
            current = media_stamp(target)
            if current == original:
                if original is not None:
                    staged.replace(target)
                    return
                # An absent target can be installed without overwriting any publisher.
                try:
                    os.link(staged, target)
                    return
                except FileExistsError:
                    current = media_stamp(target)
    if not matches_media(target, current, expected):
        raise ValueError("待投递音频已变化，请稍后重新投递。")


def now():
    return int(time.time()*1000)


def hash_parts(*parts):
    # index.js hashParts uses UTF-8 JSON.stringify on an array of strings.
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def valid_id(value):
    return isinstance(value, str) and 0 < len(value) <= 1024 and not re.search(r"[\s\x00-\x1f\x7f\ud800-\udfff]", value)


def same_peer(first, second):
    pattern = r"(?:[a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})"
    return first == second or (bool(re.fullmatch(pattern, first, re.I)) and first.lower() == second.lower())


def required_parts(row):
    return ("failure",) if row["state"] == "failed" else ("voice", "file")


def part_states(db, row):
    parts = {r["part"]: r["state"] for r in db.execute(
        "SELECT part,state FROM qq_delivery_parts WHERE job=?", (row["id"],)) if r["part"] in required_parts(row)}
    if parts:
        return parts
    legacy = db.execute("SELECT state FROM qq_deliveries WHERE job=?", (row["id"],)).fetchone()
    if legacy is None:
        return {}
    # A legacy synchronous MEDIA handoff set delivery_claimed without a QQ
    # receipt or a guarantee that the channel sent an MP3 file.
    state = legacy["state"]
    return {"failure": state} if row["state"] == "failed" else {"file": state, "voice": "pending"}


def seed_parts(db, row, previous):
    if db.execute("SELECT 1 FROM qq_delivery_parts WHERE job=? LIMIT 1", (row["id"],)).fetchone():
        return
    # The previous format sent one MP3 (or a failure notice). Its receipt,
    # including an ambiguous in-flight attempt, belongs only to that part.
    for part in ("voice", "file", "failure"):
        if previous and part == ("failure" if row["state"] == "failed" else "file"):
            db.execute("INSERT INTO qq_delivery_parts VALUES(?,?,?,?,?,?,?,?)",
                       (row["id"], part, previous["state"], previous["attempt"], previous["attempts"],
                        previous["next_attempt"], previous["started_at"], previous["message_id"]))
        else:
            db.execute("INSERT INTO qq_delivery_parts(job,part) VALUES(?,?)", (row["id"], part))


def summarize_delivery(db, row):
    states = set(part_states(db, row).values())
    state = next((s for s in ("sending", "pending", "uncertain", "rejected") if s in states), "sent")
    db.execute("UPDATE qq_deliveries SET state=? WHERE job=?", (state, row["id"]))
    db.execute("UPDATE jobs SET delivery_claimed=? WHERE id=?", (int(state == "sent"), row["id"]))


def register_delivery(db, row, route, collect=False, replay_confirmed=True):
    ts = now()
    if (not isinstance(route, dict) or set(route) != DELIVERY_FIELDS
            or not all(valid_id(route[k]) for k in DELIVERY_FIELDS - {"receivedAt"})
            or type(route["receivedAt"]) is not int or not ts-DELIVERY_RECOVERY_MS <= route["receivedAt"] <= ts):
        raise ValueError("翻唱回报路由无效。")
    session, account, sender = (route[k] for k in ("sessionKey", "accountId", "senderId"))
    if hash_parts(session, account, sender) != row["scope"]:
        raise ValueError("翻唱回报与当前请求身份不一致。")
    target = re.fullmatch(r"qqbot:(group|c2c):([a-zA-Z0-9_-]{6,80})", route["to"])
    if not target:
        raise ValueError("翻唱回报目标无效。")
    kind, peer = target.groups()
    session_peer = re.fullmatch(r"agent:main:qqbot:(?:[^:]+:)?(group|direct|c2c):([^:]+)", session, re.I)
    matches = session_peer and (session_peer[1].lower() == "group") == (kind == "group") and same_peer(session_peer[2], peer)
    if not (matches or (kind == "c2c" and session == "agent:main:main")) or (kind == "c2c" and not same_peer(sender, peer)):
        raise ValueError("翻唱回报目标与原会话不一致。")
    key = hash_parts(account, route["to"], route["replyToId"])
    previous = db.execute("SELECT * FROM qq_deliveries WHERE job=?", (row["id"],)).fetchone()
    if previous and route["receivedAt"] < previous["received_at"]:
        return False
    if not collect and (row["delivery_claimed"] or (previous and previous["state"] != "pending")):
        return bool(previous and key == previous["route_key"])
    encoded = json.dumps(route, ensure_ascii=False)
    registered_at = ts
    if not previous:
        db.execute("INSERT INTO qq_deliveries(job,route,route_key,received_at,registered_at) VALUES(?,?,?,?,?)",
                   (row["id"], encoded, key, route["receivedAt"], ts))
    seed_parts(db, row, previous)
    if collect:
        pending = db.execute("SELECT route_key FROM qq_pending_collections WHERE job=?", (row["id"],)).fetchone()
        if previous and previous["state"] == "sending":
            if not db.execute("SELECT 1 FROM qq_collection_requests WHERE job=? AND route_key=?",
                              (row["id"], key)).fetchone():
                db.execute("INSERT INTO qq_pending_collections VALUES(?,?,?,?) "
                           "ON CONFLICT(job) DO UPDATE SET route=excluded.route, route_key=excluded.route_key, "
                           "received_at=excluded.received_at "
                           "WHERE excluded.received_at>=qq_pending_collections.received_at",
                           (row["id"], encoded, key, route["receivedAt"]))
            return False
        inserted = db.execute("INSERT OR IGNORE INTO qq_collection_requests VALUES(?,?)", (row["id"], key))
        if not inserted.rowcount:
            return bool(previous and key == previous["route_key"])
        db.execute("DELETE FROM qq_pending_collections WHERE job=? AND received_at<=?",
                   (row["id"], route["receivedAt"]))
        # Explicitly asking again after a complete pair starts a fresh pair.
        # A collection received mid-send keeps anything the original attempt confirms.
        both_sent = all(s == "sent" for s in part_states(db, row).values())
        deferred = not replay_confirmed or (pending and pending["route_key"] == key)
        if both_sent and deferred:
            return False
        if deferred:
            registered_at = route["receivedAt"]
        db.execute("UPDATE qq_delivery_parts SET state='pending',attempt=NULL,attempts=0,next_attempt=0,"
                   "started_at=NULL,message_id=NULL WHERE job=? AND (state!='sent' OR ?)",
                   (row["id"], both_sent))
        summarize_delivery(db, row)
    if previous and key != previous["route_key"]:
        db.execute("UPDATE qq_deliveries SET route=?,route_key=?,received_at=?,registered_at=? WHERE job=?",
                   (encoded, key, route["receivedAt"], registered_at, row["id"]))
    return True


def recover_collections(db, timestamp, job_id=None):
    db.execute("DELETE FROM qq_pending_collections WHERE received_at<?", (timestamp-DELIVERY_RECOVERY_MS,))
    ready = db.execute("SELECT j.*,p.route AS pending_route FROM qq_pending_collections p "
                       "JOIN qq_deliveries d ON d.job=p.job JOIN jobs j ON j.id=p.job "
                       "WHERE d.state!='sending' AND p.received_at<=? AND (? IS NULL OR p.job=?)",
                       (timestamp, job_id, job_id)).fetchall()
    for row in ready:
        db.execute("DELETE FROM qq_pending_collections WHERE job=?", (row["id"],))
        register_delivery(db, row, json.loads(row["pending_route"]), collect=True, replay_confirmed=False)


def list_deliveries(db):
    ts = now()
    # A gateway that died after begin may already have posted to QQ. Retire
    # abandoned attempts without making them automatically eligible again.
    stale = ts-2*60*60*1000
    jobs = db.execute("SELECT DISTINCT j.* FROM jobs j JOIN qq_delivery_parts p ON p.job=j.id "
                      "WHERE p.state='sending' AND p.started_at<?", (stale,)).fetchall()
    if jobs:
        db.execute("UPDATE qq_delivery_parts SET state='uncertain' WHERE state='sending' AND started_at<?", (stale,))
        for row in jobs:
            summarize_delivery(db, row)
    legacy = db.execute("SELECT job FROM qq_deliveries d WHERE state='sending' AND started_at<? "
                        "AND NOT EXISTS (SELECT 1 FROM qq_delivery_parts p WHERE p.job=d.job)", (stale,)).fetchall()
    for delivery in legacy:
        row = db.execute("SELECT * FROM jobs WHERE id=?", (delivery["job"],)).fetchone()
        db.execute("UPDATE qq_deliveries SET state='uncertain' WHERE job=?", (row["id"],))
        seed_parts(db, row, db.execute("SELECT * FROM qq_deliveries WHERE job=?", (row["id"],)).fetchone())
        summarize_delivery(db, row)
    recover_collections(db, ts)
    rows = db.execute(
        "SELECT j.scope,d.job,d.route FROM qq_deliveries d JOIN jobs j ON j.id=d.job "
        "WHERE d.state IN ('pending','sending') AND j.delivery_claimed=0 AND d.registered_at<=? AND d.received_at>=? "
        "AND (EXISTS (SELECT 1 FROM qq_delivery_parts p WHERE p.job=d.job AND p.state='pending' "
        "AND p.next_attempt<=? AND ((p.part='failure')=(j.state='failed'))) "
        "OR (d.state='pending' AND d.next_attempt<=? AND NOT EXISTS (SELECT 1 FROM qq_delivery_parts p WHERE p.job=d.job))) "
        "ORDER BY j.state IN ('succeeded','failed') DESC,d.registered_at,d.job LIMIT 64",
        (ts-DELIVERY_GRACE_MS, ts-DELIVERY_RECOVERY_MS, ts, ts))
    return {"deliveries": [dict(scope=r["scope"], jobId=r["job"], route=json.loads(r["route"])) for r in rows]}


def delivery_retry_delay(attempts):
    return min(300_000, DELIVERY_GRACE_MS * 2**min(5, attempts-1))


def source_route(db, job_id, route_key, timestamp):
    return db.execute("SELECT * FROM qq_deliveries WHERE job=? AND route_key=? AND received_at>=?",
                      (job_id, route_key, timestamp-DELIVERY_RECOVERY_MS)).fetchone()


def delivery_status(data, scope):
    if set(data) != {"scope", "jobId", "routeKey"}:
        raise ValueError("成品投递需要绑定原会话地址。")
    job_id = check_hex(data["jobId"], 24)
    route_key = check_hex(data["routeKey"], 64)
    timestamp = now()
    with contextlib.closing(open_db()) as db:
        row = db.execute("SELECT * FROM jobs WHERE id=? AND scope=?", (job_id, scope)).fetchone()
        if row is None:
            return dict(jobId=job_id, state="not_found")
        result = status(db, row)
        result["deliveryReadyParts"] = ready = []
        source = source_route(db, job_id, route_key, timestamp)
        if (source is None or row["delivery_claimed"] or row["state"] not in {"succeeded", "failed"}):
            return result
        schedule = {part["part"]: part["next_attempt"] for part in db.execute(
            "SELECT part,next_attempt FROM qq_delivery_parts WHERE job=?", (job_id,))}
        ready.extend(part for part, state in result.get("deliveryParts", {}).items()
                     if state == "pending" and schedule.get(part, source["next_attempt"]) <= timestamp)
    if ready and row["state"] == "succeeded":
        try:
            # Copying from the archive and hashing whole files must not block queue writers.
            ensure_delivery_media(row)
        except (OSError, ValueError):
            with contextlib.closing(open_db()) as db, transaction(db):
                source = source_route(db, job_id, route_key, now())
                if source:
                    seed_parts(db, row, source)
                    for part in ready:
                        delivery = db.execute("SELECT attempts FROM qq_delivery_parts WHERE job=? AND part=? "
                                              "AND state='pending' AND next_attempt<=?", (job_id, part, timestamp)).fetchone()
                        if delivery:
                            attempts = delivery["attempts"] + 1
                            db.execute("UPDATE qq_delivery_parts SET attempts=?,next_attempt=? WHERE job=? AND part=?",
                                       (attempts, now() + delivery_retry_delay(attempts), job_id, part))
            result["deliveryReadyParts"] = []
            result["deliveryMediaUnavailable"] = True
    return result


def attempt_delivery(db, command, row, data):
    attempt = check_hex(data.get("attemptId"), 32)
    part = data.get("part", "failure" if row["state"] == "failed" else "file")
    if part not in required_parts(row):
        raise ValueError("翻唱投递类型与任务状态不一致。")
    if command == "begin-delivery":
        route_key = check_hex(data.get("routeKey"), 64)
        if row["delivery_claimed"] or row["state"] not in ("succeeded", "failed"):
            return {"claimed": False}
        ts = now()
        source = source_route(db, row["id"], route_key, ts)
        if not source:
            return {"claimed": False}
        seed_parts(db, row, source)
        changed = db.execute(
            "UPDATE qq_delivery_parts SET state='sending',attempt=?,attempts=attempts+1,started_at=? "
            "WHERE job=? AND part=? AND state='pending' AND attempt IS NOT ? AND next_attempt<=?",
            (attempt, ts, row["id"], part, attempt, ts))
        if changed.rowcount:
            summarize_delivery(db, row)
        return {"claimed": changed.rowcount == 1}
    outcome = data.get("outcome")
    message = data.get("messageId")
    if outcome not in ("sent", "retry", "uncertain", "rejected") or (outcome == "sent" and not valid_id(message)):
        raise ValueError("翻唱投递回执无效。")
    delivery = db.execute("SELECT attempts FROM qq_delivery_parts WHERE job=? AND part=? AND state='sending' AND attempt=?",
                          (row["id"], part, attempt)).fetchone()
    if delivery is None:
        return {"updated": False}
    delay = delivery_retry_delay(delivery["attempts"]) if outcome == "retry" else 0
    db.execute("UPDATE qq_delivery_parts SET state=?,next_attempt=?,message_id=? WHERE job=? AND part=?",
               ("pending" if outcome == "retry" else outcome, now()+delay, message if outcome == "sent" else None,
                row["id"], part))
    summarize_delivery(db, row)
    recover_collections(db, now(), job_id=row["id"])
    return {"updated": True}


def queue_status(db, scope):
    active = "FROM jobs WHERE scope=? AND state IN ('queued','running')"
    count = db.execute("SELECT count(*) " + active, (scope,)).fetchone()[0]
    jobs = [status(db, row) for row in db.execute(
        "SELECT * " + active + " ORDER BY created DESC,id DESC LIMIT 5", (scope,))]
    latest = db.execute("SELECT * FROM jobs WHERE scope=? AND state IN ('succeeded','failed') "
                        "ORDER BY updated DESC,id DESC LIMIT 1", (scope,)).fetchone()
    if latest:
        if latest["state"] == "failed":
            result = status(db, latest)
            latest = {k: result[k] for k in ("jobId", "state", "updatedAt", "error")}
        else:
            latest = dict(jobId=latest["id"], state=latest["state"], updatedAt=latest["updated"])
    return dict(activeCount=count, jobs=jobs, latest=latest)


def claim_progress(db, row, data):
    # handle() owns the BEGIN IMMEDIATE transaction, shared by every renderer
    # and poller. A claim counts even if the transport cannot confirm sending.
    route = check_hex(data.get("routeKey"), 64)
    progress = status(db, row)["progress"]
    stage = progress["stage"]
    if row["state"] not in {"queued", "running"} or data.get("stage") != stage:
        return {"claimed": False}
    if stage == "waiting_shared" and data.get("sharedStage") != progress["sharedStage"]:
        return {"claimed": False}
    count, total = progress.get("completed"), progress.get("total")
    expected = data.get("completed")
    bucket = 0
    if count is not None:
        if (type(expected) is not int or type(data.get("total")) is not int
                or data["total"] != total or not 0 <= expected <= count):
            return {"claimed": False}
        bucket = int(2*count >= total)
        if bucket != int(2*expected >= total):
            return {"claimed": False}
    elif expected is not None or data.get("total") is not None:
        return {"claimed": False}
    if db.execute("SELECT count(*) FROM progress_notices WHERE route=?", (route,)).fetchone()[0] >= 2:
        return {"claimed": False}
    marker = f"waiting_shared:{progress['sharedStage']}" if stage == "waiting_shared" else stage
    receipt = db.execute("INSERT OR IGNORE INTO progress_notices VALUES(?,?,?,?)",
                         (route, row["id"], marker, bucket))
    if receipt.rowcount != 1:
        return {"claimed": False}
    return {"claimed": True, "progress": progress}


def assign_next(db, slot):
    # Assignment and deduplication must be visible in the same transaction,
    # including the very first response for a newly submitted request.
    row = db.execute("SELECT id,argv FROM jobs q WHERE q.state='queued' AND NOT EXISTS "
                     "(SELECT 1 FROM jobs a WHERE a.state='running' AND a.argv=q.argv) "
                     "ORDER BY created,id LIMIT 1").fetchone()
    if row:
        db.execute("UPDATE jobs SET state='running',slot=?,updated=? WHERE id=?",
                   (slot, now(), row["id"]))
    return row


def start_drainers(db):
    # Caller holds the DB write lock. Drainers release their slot under this
    # same lock when the queue empties, so a concurrent submit cannot miss them.
    for slot in range(SLOTS):
        with (ROOT / f"slot-{slot}.lock").open("a+b") as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            # A free OS lock proves the previous supervisor AND its render child
            # are gone. Do not claim an unrelated artifact or rerun it silently.
            db.execute("UPDATE jobs SET state='failed', error=?, updated=?, slot=NULL "
                       "WHERE slot=? AND state='running'",
                       ("后台渲染进程已中断，请重新点歌。", now(), slot))
            row = assign_next(db, slot)
            if row is None:
                continue
            try:
                subprocess.Popen([sys.executable, str(SCRIPT), "_drain", str(slot), str(lease.fileno())],
                                 pass_fds=(lease.fileno(),), start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                db.execute("UPDATE jobs SET state='failed',error=?,updated=?,slot=NULL WHERE id=?",
                           ("未能启动后台翻唱进程。", now(), row["id"]))


def scoped_job_id(db, data, scope):
    job_id = check_hex(data["jobId"], 24) if data.get("jobId") is not None else ""
    if not job_id or data.get("requestKey") is not None:
        request = check_hex(data.get("requestKey"), 64)
        bound = db.execute("SELECT job FROM requests WHERE scope=? AND key=?", (scope, request)).fetchone()
        if job_id and (not bound or bound[0] != job_id):
            raise ValueError("未找到当前请求的翻唱任务。")
        job_id = bound[0] if bound else ""
    return job_id


def legacy_claim_delivery(data, scope):
    if data.get("collect"):
        raise ValueError("请在原点歌会话中领取指定任务。")
    with contextlib.closing(open_db()) as db:
        job_id = scoped_job_id(db, data, scope)
        row = db.execute("SELECT * FROM jobs WHERE id=? AND scope=?", (job_id, scope)).fetchone()
        if row is None:
            raise ValueError("未找到当前请求的翻唱任务。")
        if db.execute("SELECT 1 FROM qq_deliveries WHERE job=? AND state='sending'", (job_id,)).fetchone():
            return {"claimed": False, "inFlight": True}
        if row["state"] != "succeeded" or row["delivery_claimed"]:
            return {"claimed": False}
        ensure_delivery_media(row)
        with transaction(db):
            if db.execute("SELECT 1 FROM qq_deliveries WHERE job=? AND state='sending'", (job_id,)).fetchone():
                return {"claimed": False, "inFlight": True}
            changed = db.execute("UPDATE jobs SET delivery_claimed=1 WHERE id=? AND scope=? "
                                 "AND state='succeeded' AND path=? AND sha256=? AND delivery_claimed=0",
                                 (job_id, scope, row["path"], row["sha256"]))
            return {"claimed": changed.rowcount == 1}


class RejectedBeforeQueue(ValueError):
    """Deterministic input failure before any request or job can be created."""
    def __init__(self, request_key, message):
        super().__init__(message)
        self.request_key = request_key

    def response(self):
        return {"error": str(self), "state": "rejected_before_queue", "requestKey": self.request_key}


def handle(command, data):
    if not isinstance(data, dict):
        raise ValueError("翻唱任务请求无效。")
    if command == "voice-identity" and set(data) == {"voice"}:
        # No DB or network access. A label attributed to more than one ID
        # cannot establish that two different spellings select the same voice.
        value = data["voice"]
        if not isinstance(value, str) or not value.strip() or len(value) > 2048:
            raise ValueError("请提供有效的翻唱音色。")
        entries = voice_catalog()
        by_name = {}
        for entry in entries:
            for label in [entry["name"], *entry.get("aliases", [])]:
                if isinstance(label, str) and label.strip():
                    by_name.setdefault(name_key(label), set()).add(entry["id"])
        key = name_key(value)
        compact = key.replace(" ", "")
        if not compact or len(key) > 160 or re.fullmatch(r"[a-f0-9]{32}", compact) or "://" in key:
            return {}
        matched = by_name.get(key, set())
        exact = bool(matched)
        # Prefer exact labels. Ignore spacing only when all such spellings
        # belong to one catalog entry. Never infer a voice from a partial name.
        if not exact:
            matched = {model for label, models in by_name.items() if label.replace(" ", "") == compact
                       for model in models}
        if len(matched) > 1:
            raise ValueError("这个名字对应多个音色，请用具体的 Fish 模型链接或 ID。")
        if not matched:
            return {}
        model = next(iter(matched))
        row = next(entry for entry in entries if entry["id"] == model)
        names = [label for label in [row["name"], *row.get("aliases", [])]
                 if isinstance(label, str) and 0 < len(label) <= 160 and by_name.get(name_key(label)) == {model}]
        result = {"id": model, "names": list(dict.fromkeys(names))[:24]}
        if not exact:
            canonical = next((s for s in names if name_key(s).replace(" ", "") == compact), None)
            if canonical is None:
                return {}
            result["spacingName"] = canonical
            if canonical not in result["names"]:
                result["names"][-1:] = [canonical]
        return result
    if command == "list-voices" and not data:
        return dict(defaultId=DEFAULT_VOICE, voices=[{"name": v["name"], "id": v["id"]} for v in voice_catalog()])
    if command == "lookup-song":
        return {"matches": lookup_songs(ROOT.parent / "downloads", data.get("title"),
                                        artist=data.get("artist"), spoken_candidates=data.get("spokenCandidates") is True)}
    if command == "list-deliveries" and not data:
        with contextlib.closing(open_db()) as db, transaction(db):
            # The delivery service polls this endpoint independently of QQ
            # queries. Recover the render queue even before it has a reply route.
            if db.execute("SELECT 1 FROM jobs WHERE state IN ('queued','running') LIMIT 1").fetchone():
                start_drainers(db)
            return list_deliveries(db)
    scope = check_hex(data.get("scope"), 64)
    if command == "delivery-status":
        return delivery_status(data, scope)
    if command == "claim-delivery":
        return legacy_claim_delivery(data, scope)
    if command == "submit":
        request = check_hex(data.get("requestKey"), 64)
        # Only the pure argument validation phase can vouch for non-submission.
        # A database, subprocess or transport error may have lost an actual receipt.
        try:
            raw_args = args = checked_args(data.get("argv"))
        except ValueError as exc:
            raise RejectedBeforeQueue(request, str(exc)) from exc
        options = json.loads(args)
        artist = next((arg[9:] for arg in options if arg.startswith("--artist=")), None)
        selection_error = None
        for index, arg in enumerate(options):
            title = search_title(arg[7:]) if arg.startswith("--song=") else None
            if not title:
                continue
            with contextlib.closing(open_db()) as reader:
                bound = reader.execute("SELECT 1 FROM requests WHERE scope=? AND key=?", (scope, request)).fetchone()
            if not bound:
                try:
                    options[index] = "--song=" + choose_song(
                        ROOT.parent / "downloads", title, artist,
                        spoken_candidates=data.get("spokenCandidates") is True,
                    )
                    args = json.dumps(sorted(arg for arg in options if not arg.startswith("--artist=")),
                                      ensure_ascii=False)
                except ValueError as exc:
                    selection_error = exc
            break
    with contextlib.closing(open_db()) as db, transaction(db):
        if command == "queue-status":
            if set(data) != {"scope"}:
                raise ValueError("查询本会话翻唱队列时无需其他参数。")
            return queue_status(db, scope)
        if command == "submit":
            row = db.execute("SELECT j.*,COALESCE(q.input_argv,j.argv) AS input_argv FROM jobs j "
                             "JOIN requests r ON r.job=j.id LEFT JOIN request_song_queries q "
                             "ON q.scope=r.scope AND q.key=r.key "
                             "WHERE r.scope=? AND r.key=?", (scope, request)).fetchone()
            reused = row is not None
            # A retried QQ request may now supply the same recording already
            # pinned by the worker on the first, title-based submission.
            if row is not None and raw_args not in (row["input_argv"], row["argv"]):
                raise ValueError("此请求已绑定到其他翻唱参数。")
            if row is None:
                if selection_error:
                    raise selection_error
                row = db.execute("SELECT * FROM jobs WHERE scope=? AND argv=? AND state IN "
                                 "('queued','running') ORDER BY created LIMIT 1", (scope, args)).fetchone()
                reused = row is not None
                job_id = row["id"] if row else secrets.token_hex(12)
                if not row:
                    ts = now()
                    db.execute("INSERT INTO jobs(id,scope,argv,state,created,updated) "
                               "VALUES(?,?,?,'queued',?,?)", (job_id, scope, args, ts, ts))
                db.execute("INSERT INTO requests VALUES(?,?,?)", (scope, request, job_id))
                if raw_args != args:
                    db.execute("INSERT INTO request_song_queries VALUES(?,?,?)", (scope, request, raw_args))
            else:
                job_id = row["id"]
        elif command in {"status", "claim-failure", "claim-progress",
                         "begin-delivery", "finish-delivery"}:
            if command in {"claim-progress", "begin-delivery", "finish-delivery"} and data.get("jobId") is None:
                raise ValueError("发送进度或成品需要明确的翻唱任务号。")
            job_id = scoped_job_id(db, data, scope)
        else:
            raise ValueError("未知的翻唱任务操作。")
        row = db.execute("SELECT * FROM jobs WHERE id=? AND scope=?", (job_id,scope)).fetchone()
        if row is None:
            if command == "status" and data.get("jobId") and data.get("requestKey") is None:
                return dict(jobId=job_id, state="not_found")
            raise ValueError("未找到当前请求的翻唱任务。")
        if command in {"begin-delivery", "finish-delivery"}:
            return attempt_delivery(db, command, row, data)
        collect = data.get("collect", False)
        if collect and (collect is not True or command != "status" or not data.get("route") or not data.get("jobId")):
            raise ValueError("请在原点歌会话中领取指定任务。")
        route_bound = None
        if data.get("route") is not None and (command == "submit" or
                (command == "status" and (collect or row["state"] in {"queued", "running"}))):
            route_bound = register_delivery(db, row, data["route"], collect=collect)
        if command == "submit" and row["state"] in {"queued", "running"}:
            start_drainers(db)
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if command == "claim-failure":
            sending = db.execute("SELECT 1 FROM qq_deliveries WHERE job=? AND state='sending'", (job_id,)).fetchone()
            if sending:
                return {"claimed": False, "inFlight": True}
            # Older gateways called this before sending their response.
            # Current failure notifications must have a durable QQ acknowledgement.
            return {"claimed": False}
        if command == "claim-progress":
            return claim_progress(db, row, data)
        result = status(db, row)
        if collect and not route_bound:
            route = data["route"]
            key = hash_parts(route["accountId"], route["to"], route["replyToId"])
            if db.execute("SELECT 1 FROM qq_pending_collections WHERE job=? AND route_key=?", (job_id, key)).fetchone():
                result["collectionDeferred"] = True
        if route_bound is not None:
            result["deliveryRouteBound"] = route_bound
        if command == "submit":
            result["reused"] = reused
        return result


def last_line(stream):
    stream.seek(0, os.SEEK_END)
    stream.seek(max(0, stream.tell()-4096))
    lines = stream.read().decode("utf-8", errors="replace").splitlines()
    return lines[-1].strip() if lines else ""


def worker_error(message, code=None, stage=None):
    # Preserve a specific final worker diagnostic when one was actually logged.
    if (message and message not in WORKER_PROGRESS_LINES and re.search(r"[\u3400-\u9fff]", message)
            and not re.search(r"[/\\]|https?:|Bearer|token|api.key", message, re.I)):
        return message[:220]
    if code is not None and code < 0:
        return f"翻唱进程被信号 {-code} 终止，本次没有生成成品。"
    if message in WORKER_PROGRESS_LINES or not message:
        return "翻唱进程提前退出，未返回具体错误，本次没有生成成品。"
    # Only propagate known categories. Library errors can contain paths, URLs
    # or complete requests. A stored stage is the last progress checkpoint.
    phases = {"preparing": "准备原曲和歌词", "separating": "分离人声与伴奏", "preparing_backing": "截取伴奏选段",
              "waiting_model": "等待调音资源", "waiting_memory": "等待可用内存",
              "waiting_model_slot": "等待其他任务释放调音模型",
              "tuning": "逐句合成和调音", "converting": "转换人声", "balancing": "配平人声和伴奏",
              "polishing": "优化人声", "mixing": "混音",
              "encoding": "导出音频", "verifying": "校验成品"}
    names = {"TimeoutError": "服务超时", "ReadTimeout": "服务读取超时",
             "ConnectTimeout": "服务连接超时", "ConnectionError": "服务连接失败",
             "ModuleNotFoundError": "缺少运行依赖", "FileNotFoundError": "运行文件缺失",
             "PermissionError": "无法访问运行文件", "MemoryError": "内存分配失败"}
    prefix = re.match(r"^(?:[A-Za-z_][\w]*\.)*([A-Za-z_][\w]*)(?::|$)", message)
    category = names.get(prefix[1]) if prefix else None
    if code is not None:
        last = "，最后报告的阶段是" + phases[stage] if stage in phases else ""
        return f"{category or '音频处理进程退出'}（退出码 {code}）{last}。"
    return "音频处理服务返回错误，本次没有生成成品。"


def render(args, lease, job_id):
    seconds = 7200 if "--full" in args else 1800
    deadline = time.monotonic() + seconds
    backoff = 2.
    with tempfile.TemporaryFile(dir=ROOT) as out, tempfile.TemporaryFile(dir=ROOT) as err:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError(f"后台翻唱达到 {seconds//60} 分钟上限。")
            for stream in (out, err):
                stream.seek(0)
                stream.truncate()
            # Child inherits the lease until exit even if this supervisor crashes.
            child = subprocess.Popen(["/bin/sh", str(SCRIPT.with_name("song-cover")), *args],
                                     stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                     env={**os.environ, JOB_ENV: job_id, DEADLINE_ENV: str(deadline - 2)},
                                     start_new_session=True, pass_fds=(lease,))
            try:
                code = child.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
                child.wait()
                raise ValueError(f"后台翻唱达到 {seconds//60} 分钟上限。") from None
            # Different options or URLs can still resolve to a single worker
            # cache lock. Wait for that one recoverable case inside the budget.
            if not code or last_line(err) != "另一个任务正在处理同一份音频，请在它结束后重试。":
                break
            report("waiting_cache", job_id=job_id)
            time.sleep(max(0., min(backoff, deadline-time.monotonic())))
            backoff = min(20., backoff*2)
        if code:
            phase = None
            with contextlib.suppress(sqlite3.Error):
                uri = (ROOT / "queue.sqlite3").as_uri() + "?mode=ro"
                with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=.5)) as progress_db:
                    phase = progress_db.execute("SELECT stage FROM job_progress WHERE job=?", (job_id,)).fetchone()
            raise ValueError(worker_error(last_line(err), code, phase[0] if phase else None))
        line = last_line(out)
        if not line.startswith("MEDIA:"):
            raise ValueError("本次翻唱没有返回音频文件。")
        target = Path(line[6:])
        if (not target.is_absolute() or target.is_symlink() or target.parent.resolve() != MEDIA.resolve()
                or not re.fullmatch("[0-9a-f]{24}\\.mp3", target.name)
                or not target.is_file() or not target.stat().st_size):
            raise ValueError("本次翻唱返回了无效音频文件。")
        with target.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        return str(target.resolve()), digest


def drain(slot, lease):
    with contextlib.closing(open_db()) as db:
        with transaction(db):
            row = db.execute("SELECT id,argv FROM jobs WHERE slot=? AND state='running'", (slot,)).fetchone()
            if row is None:
                # A launcher from an earlier version didn't reserve a row yet.
                row = assign_next(db, slot)
            if row is None:
                os.close(lease)
        while row:
            try:
                path, digest = render(json.loads(row["argv"]), lease, row["id"])
                state, error = "succeeded", None
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                state, path, digest = "failed", None, None
                error = str(exc) if isinstance(exc, ValueError) else "后台渲染进程或音频文件不可用。"
            with transaction(db):
                db.execute("UPDATE jobs SET state=?,path=?,sha256=?,error=?,updated=?,slot=NULL WHERE id=?",
                           (state, path, digest, error, now(), row["id"]))
                row = assign_next(db, slot)
                if row is None:
                    os.close(lease)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        if len(sys.argv) == 4 and sys.argv[1] == "_drain":
            drain(int(sys.argv[2]), int(sys.argv[3]))
        elif len(sys.argv) == 2:
            print(json.dumps(handle(sys.argv[1], json.load(sys.stdin)), ensure_ascii=False))
        else:
            raise ValueError("翻唱任务调用方式无效。")
    except RejectedBeforeQueue as exc:
        print(json.dumps(exc.response(), ensure_ascii=False))
        sys.exit(1)
    except SongChoicesRequired as exc:
        print(json.dumps({"error": str(exc), "state": "needs_song", "songIds": exc.song_ids,
                          **({"spokenCandidates": True} if exc.spoken_candidates else {})}, ensure_ascii=False))
        sys.exit(1)
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"error": str(exc) if isinstance(exc, ValueError) else "后台翻唱任务状态暂不可用。"},
                         ensure_ascii=False))
        sys.exit(1)
