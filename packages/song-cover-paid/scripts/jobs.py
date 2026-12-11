"""Durable account-scoped paid cover jobs. The gateway supplies the verified QQ origin."""
import contextlib
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import time
from cover_runtime import load_ordinary_helpers


ROOT = Path(os.environ.get("HOSHINO_PAID_ROOT", Path.home() / ".local/share/hoshino-paid-cover"))
SCRIPT = Path(__file__).resolve()
PARTS = {"voice", "file", "vocals", "backing", "converted"}
BILLING_STAGES = ("split", "convert")
WEB_RETRY_DELAYS = (15, 45, 120)
ROUTE_FIELDS = {"accountId", "to", "replyToId", "sessionKey", "senderId", "sourceMessageId", "receivedAt", "runId"}
ACTIVE = {"queued", "running"}
WAITING = {"waiting_login", "waiting_input", "uncertain_charge"}
PROGRESS_STAGES = {"Fish 分轨": "separating", "Fish 换声": "converting", "匹配人声响度并混音": "mixing"}


def now():
    return int(time.time() * 1000)


def digest(*fields):
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def hexid(value, size):
    if not isinstance(value, str) or not re.fullmatch("[a-f0-9]{%d}" % size, value):
        raise ValueError("任务标识无效。")
    return value


def token(value):
    return isinstance(value, str) and 0 < len(value) <= 1024 and not re.search(r"[\s\x00-\x1f\x7f]", value)


def target_key(route):
    return digest(route["accountId"], route["to"], route["replyToId"])


def validate_route(scope, r):
    if (not isinstance(r, dict) or set(r) != ROUTE_FIELDS or
            not all(token(r[k]) for k in ROUTE_FIELDS - {"receivedAt"}) or type(r["receivedAt"]) is not int
            or not 0 <= now() - r["receivedAt"] <= 48 * 3600000):
        raise ValueError("缺少有效的付费点歌来源。")
    if scope != digest(r["sessionKey"], r["accountId"], r["senderId"]):
        raise ValueError("点歌人与回传会话不匹配。")
    m = re.fullmatch(r"qqbot:(group|c2c):([A-Za-z0-9_-]{6,80})", r["to"])
    session = re.fullmatch(r"agent:main:qqbot:(?:[^:]+:)?(group|direct|c2c):([^:]+)", r["sessionKey"], re.I)
    if not m:
        raise ValueError("无效 QQ 目标。")
    group, peer = m[1] == "group", m[2].lower()
    if not group and peer != r["senderId"].lower():
        raise ValueError("私聊目标与点歌人不匹配。")
    if not (not group and r["sessionKey"] == "agent:main:main") and not (
            session and (session[1].lower() == "group") == group and session[2].lower() == peer):
        raise ValueError("点歌会话与目标不匹配。")


def options(data):
    args = {k: data[k] for k in ("song", "audio", "start", "seconds", "full", "voice", "louder") if k in data}
    if bool(args.get("song")) == bool(args.get("audio")):
        raise ValueError("请提供一首网易云歌曲或本次上传的音频。")
    for k in ("song", "audio", "voice"):
        if k in args and (not isinstance(args[k], str) or not args[k].strip() or len(args[k]) > 2048 or
                          any(ord(c) < 32 for c in args[k])):
            raise ValueError("付费翻唱输入无效。")
    for k in ("full", "louder"):
        if k in args and type(args[k]) is not bool:
            raise ValueError("付费翻唱开关无效。")
    for k in ("start", "seconds"):
        if k in args and (type(args[k]) not in (int, float) or not math.isfinite(args[k]) or args[k]<0):
            raise ValueError("付费翻唱选段无效。")
    if args.get("seconds") == 0 or (args.get("full") and "seconds" in args):
        raise ValueError("请选择整首或指定试听时长。")
    return json.dumps(args, sort_keys=True, ensure_ascii=False)


def db_open():
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    c = sqlite3.connect(ROOT/"jobs.sqlite3", isolation_level=None, timeout=10)
    c.row_factory = sqlite3.Row
    c.executescript("""
    CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,scope TEXT NOT NULL,request TEXT NOT NULL,
        args TEXT NOT NULL,route TEXT NOT NULL,created INTEGER NOT NULL,updated INTEGER NOT NULL,
        state TEXT NOT NULL,stage TEXT NOT NULL,error TEXT,eligible INTEGER NOT NULL DEFAULT 0,UNIQUE(scope, request));
    CREATE TABLE IF NOT EXISTS parts(job TEXT NOT NULL,part TEXT NOT NULL,artifact TEXT NOT NULL,
        state TEXT NOT NULL,attempt TEXT,updated INTEGER NOT NULL,next INTEGER NOT NULL DEFAULT 0,
        message TEXT,PRIMARY KEY(job,part));
    CREATE TABLE IF NOT EXISTS collections(job TEXT,route_key TEXT,PRIMARY KEY(job,route_key));
    CREATE TABLE IF NOT EXISTS progress_notices(job TEXT,marker TEXT,session TEXT,at INTEGER,PRIMARY KEY(job,marker));
    CREATE INDEX IF NOT EXISTS progress_session_time ON progress_notices(session,at);
    CREATE TABLE IF NOT EXISTS submission_replies(job TEXT PRIMARY KEY,sent INTEGER DEFAULT 0,initial_state TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS job_usage(job TEXT PRIMARY KEY,receipt TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS web_retries(job TEXT NOT NULL,stage TEXT NOT NULL,scheduled INTEGER NOT NULL,
        PRIMARY KEY(job,stage));
    """)
    return c


@contextlib.contextmanager
def transaction(c):
    c.execute("BEGIN IMMEDIATE")
    try:
        yield
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise


def describe(c, r):
    if not r:
        return {"state": "not_found"}
    parts = {p["part"]: dict(json.loads(p["artifact"]), state=p["state"]) for p in
             c.execute("SELECT * FROM parts WHERE job=?", (r["id"],))}
    receipt = c.execute("SELECT receipt FROM job_usage WHERE job=?", (r["id"],)).fetchone()
    return dict(jobId=r["id"], state=r["state"], stage=r["stage"], error=r["error"], parts=parts,
                usage=json.loads(receipt[0]) if receipt else None)


def checked_usage(value):
    if not isinstance(value, dict) or set(value) != set(BILLING_STAGES):
        raise ValueError("Fish 用量缺少分轨或换声记录。")
    for stage in BILLING_STAGES:
        item = value[stage]
        if isinstance(item, dict) and item == {"kind": "unknown"}:
            continue
        if not (isinstance(item, dict) and set(item) == {"kind", "credits"} and
                item["kind"] in ("actual", "quote", "cached") and type(item["credits"]) is int and
                0 <= item["credits"] <= 2**52-1 and (item["kind"] != "cached" or item["credits"] == 0)):
            raise ValueError("Fish 用量记录格式无效。")
    return {stage: dict(value[stage]) for stage in BILLING_STAGES}


def save_usage(c, jid, usage, *, notify=False):
    existing = c.execute("SELECT receipt FROM job_usage WHERE job=?", (jid,)).fetchone()
    prior = json.loads(existing[0]) if existing else {}
    stages = checked_usage(usage)
    for stage, record in prior.items():
        # A retry may have less evidence than its preceding pass.
        kind = stages[stage]["kind"]
        if (kind == "unknown" or (record["kind"] == "actual" and kind != "actual") or
                {record["kind"], kind} == {"cached", "quote"}):
            stages[stage] = record
    c.execute("INSERT OR REPLACE INTO job_usage VALUES(?,?)", (jid,json.dumps(stages,sort_keys=True)))
    if notify:
        c.execute("INSERT OR IGNORE INTO parts(job,part,artifact,state,updated) VALUES(?,'usage','{}','pending',?)",
                  (jid,now()))
    return stages


def progress_notice(c, row, timestamp):
    state = row["state"]
    marker = state if state in WAITING else PROGRESS_STAGES.get(row["stage"]) if state in ACTIVE else None
    if not marker:
        return None
    reply = c.execute("SELECT sent FROM submission_replies WHERE job=?", (row["id"],)).fetchone()
    # Count from submission: the model can spend minutes before invoking this tool.
    # If the adapter omits its sent hook, a stalled order must still notify the requester.
    if reply and not reply["sent"] and timestamp - row["created"] < 60000:
        return None
    route = json.loads(row["route"])
    # Only the payer's original submission can receive activity notices, even if an older
    # plugin version replaced the delivery route during an early collection request.
    if row["request"] != digest(route["sessionKey"], route["accountId"], route["senderId"], route["replyToId"]):
        return None
    age = timestamp - route["receivedAt"]
    window = 300000 if route["to"].startswith("qqbot:group:") else 3600000
    if not (12000 if marker in WAITING else 30000) <= age < window - 5000:
        return None
    sent = list(c.execute("SELECT marker,at FROM progress_notices WHERE job=?", (row["id"],)))
    if any(n["marker"] == marker for n in sent) or len(sent) >= 3:
        return None
    # At most one routine progress update. Reserve remaining updates for actionable pauses.
    if marker not in WAITING and any(n["marker"] not in WAITING for n in sent):
        return None
    session = digest(route["accountId"], route["to"])
    if c.execute("SELECT 1 FROM progress_notices WHERE session=? AND at>? LIMIT 1",
                 (session, timestamp - 30000)).fetchone():
        return None
    return {"scope": row["scope"], "jobId": row["id"], "route": route, "marker": marker}


def launch(c):
    """One Linux lease for the paid browser profile, inherited by the detached worker."""
    if not c.execute("SELECT 1 FROM jobs WHERE state='running' OR (state IN ('queued','waiting_login') AND eligible<=?) LIMIT 1",(now(),)).fetchone():
        return
    with (ROOT/"worker.lock").open("a+b") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        c.execute("UPDATE jobs SET state='queued',stage='恢复网页任务' WHERE state='running'")
        row = c.execute("SELECT id FROM jobs WHERE state IN ('queued','waiting_login') AND eligible<=? ORDER BY eligible,created LIMIT 1",(now(),)).fetchone()
        if row:
            c.execute("UPDATE jobs SET state='running',stage='准备音频',updated=? WHERE id=?", (now(),row[0]))
            subprocess.Popen([sys.executable,str(SCRIPT),"_render",row[0],str(lease.fileno())],
                             stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                             pass_fds=(lease.fileno(),),start_new_session=True)


def command(op, data):
    if op == "list-voices" and not data:
        load_ordinary_helpers()
        from cover_voices import DEFAULT_VOICE, voice_catalog
        return dict(defaultId=DEFAULT_VOICE, voices=[{"name": v["name"], "id": v["id"]} for v in voice_catalog()])
    if op == "lookup-song":
        free = Path.home() / ".local/share/hoshino-cover"
        load_ordinary_helpers()
        from song_catalog import lookup_songs
        return {"matches": lookup_songs(free / "downloads", data.get("title"), artist=data.get("artist"),
                                        spoken_candidates=data.get("spokenCandidates") is True)}
    with contextlib.closing(db_open()) as c, transaction(c):
        if op == "pending" and not data:
            c.execute("UPDATE parts SET state='uncertain' WHERE state='sending' AND updated<?",(now()-2*3600000,))
            launch(c)
            rows=c.execute("SELECT j.* FROM jobs j WHERE EXISTS (SELECT 1 FROM parts p WHERE p.job=j.id "
                           "AND p.state='pending' AND p.next<=? AND (p.part!='usage' OR "
                           "(SELECT count(*) FROM parts a WHERE a.job=j.id AND a.part NOT IN ('usage','failure') AND a.state='sent')=?)) "
                           "AND j.updated>? ORDER BY j.created LIMIT 50",
                           (now(),len(PARTS),now()-48*3600000))
            result = {"jobs":[dict(scope=r["scope"],jobId=r["id"],route=json.loads(r["route"])) for r in rows]}
            timestamp = now()
            active = c.execute("SELECT * FROM jobs WHERE state NOT IN ('succeeded','failed') AND created>? "
                               "ORDER BY created", (timestamp-3600000,))
            notices = []
            for row in active:
                notice = progress_notice(c, row, timestamp)
                if notice:
                    notices.append(notice)
                if len(notices) >= 2:
                    break
            if notices:
                result["progress"] = notices
            return result
        if op == "submission-replied":
            jid = hexid(data.get("jobId"),24)
            r = c.execute("SELECT jobs.route,s.initial_state FROM jobs JOIN submission_replies s ON s.job=jobs.id "
                          "WHERE jobs.id=? AND s.sent=0", (jid,)).fetchone()
            if not r:
                return {"updated":False}
            route = json.loads(r["route"])
            target = data.get("target")
            if not (token(data.get("runId")) and data["runId"]==route["runId"]
                    and data.get("sessionKey")==route["sessionKey"] and data.get("accountId")==route["accountId"]
                    and target in {route["to"],route["to"].removeprefix("qqbot:"),route["to"].split(":")[-1]}):
                return {"updated":False}
            c.execute("UPDATE submission_replies SET sent=? WHERE job=?", (now(),jid))
            if r["initial_state"] in WAITING:
                c.execute("INSERT OR IGNORE INTO progress_notices VALUES(?,?,?,?)",
                          (jid,r["initial_state"],digest(route["accountId"],route["to"]),now()))
            return {"updated":True}
        scope=hexid(data.get("scope"),64)
        r=None
        if op == "queue-status":
            rows = c.execute("SELECT id,state,stage FROM jobs WHERE scope=? AND state NOT IN ('succeeded','failed') "
                             "ORDER BY created,id", (scope,)).fetchall()
            return {"state": "queue", "queued": sum(row["state"] == "queued" for row in rows),
                    "running": sum(row["state"] == "running" for row in rows),
                    "paused": sum(row["state"] in WAITING for row in rows),
                    "jobs": [dict(jobId=row["id"], state=row["state"], stage=row["stage"]) for row in rows[:5]]}
        if op == "submit":
            route=data.get("route")
            validate_route(scope,route)
            key=hexid(data.get("requestKey"),64)
            args=options(data)
            r=c.execute("SELECT * FROM jobs WHERE scope=? AND request=?",(scope,key)).fetchone()
            if r and args!=r["args"]:
                raise ValueError("同一点歌消息已有其他参数的付费订单。")
            if not r:
                jid=secrets.token_hex(12)
                c.execute("INSERT INTO jobs(id,scope,request,args,route,created,updated,state,stage) VALUES(?,?,?,?,?,?,?,'queued','等待制作')",
                          (jid,scope,key,args,json.dumps(route,ensure_ascii=False),now(),now()))
                c.execute("INSERT INTO submission_replies(job,initial_state) VALUES(?,'queued')",(jid,))
            else:
                jid=r["id"]
        elif op=="status" and data.get("latest") and not data.get("jobId"):
            r=c.execute("SELECT * FROM jobs WHERE scope=? ORDER BY created DESC LIMIT 1",(scope,)).fetchone()
            if not r:return {"state":"not_found"}
            jid=r["id"]
        else:
            jid=hexid(data.get("jobId"),24)
        r=c.execute("SELECT * FROM jobs WHERE scope=? AND id=?",(scope,jid)).fetchone()
        if not r:return {"state":"not_found"}
        if op=="claim-progress":
            notice = progress_notice(c, r, now())
            if not notice or notice["marker"] != data.get("marker") or target_key(notice["route"]) != data.get("routeKey"):
                return {"claimed": False}
            route = notice["route"]
            c.execute("INSERT INTO progress_notices VALUES(?,?,?,?)",
                      (jid, notice["marker"], digest(route["accountId"], route["to"]), now()))
            return {"claimed": True}
        if op=="status" and data.get("collect") and r["state"] in {"succeeded", "failed"}:
            route=data.get("route");validate_route(scope,route)
            k=target_key(route)
            sending=c.execute("SELECT 1 FROM parts WHERE job=? AND state='sending'",(jid,)).fetchone()
            if not sending and c.execute("INSERT OR IGNORE INTO collections VALUES(?,?)",(jid,k)).rowcount:
                c.execute("UPDATE jobs SET route=?,updated=? WHERE id=?",(json.dumps(route),now(),jid))
                # A fresh pickup replays media only if the entire order was acknowledged.
                incomplete=c.execute("SELECT 1 FROM parts WHERE job=? AND state!='sent' LIMIT 1",(jid,)).fetchone()
                c.execute("UPDATE parts SET state='pending', next=0 WHERE job=? AND "
                          "((part!='usage' AND (state!='sent' OR ?)) OR "
                          "(part='usage' AND state IN ('pending','rejected')))",(jid,not incomplete))
        if op in ("submit","status"):
            if op == "submit" and (r["state"] in ACTIVE or r["state"] == "waiting_login"):
                launch(c)
            job = describe(c,c.execute("SELECT * FROM jobs WHERE id=?",(jid,)).fetchone())
            if op=="submit":
                c.execute("UPDATE submission_replies SET initial_state=? WHERE job=? AND sent=0",(job["state"],jid))
            return job
        part=data.get("part")
        if part not in PARTS | {"failure", "usage"}:raise ValueError("未知交付项目。")
        attempt=hexid(data.get("attemptId"),32)
        if op=="claim":
            if target_key(json.loads(r["route"]))!=data.get("routeKey"):return {"claimed":False}
            if part == "usage":
                delivered = {v[0] for v in c.execute("SELECT part FROM parts WHERE job=? AND state='sent'", (jid,))}
                receipt = c.execute("SELECT receipt FROM job_usage WHERE job=?", (jid,)).fetchone()
                if r["state"] != "succeeded" or not PARTS <= delivered or not receipt or json.loads(receipt[0]) != data.get("usage"):
                    return {"claimed":False}
            n=c.execute("UPDATE parts SET state='sending',attempt=?,updated=? WHERE job=? AND part=? AND state='pending' AND next<=?",
                        (attempt,now(),jid,part,now())).rowcount
            return {"claimed":bool(n)}
        if op=="finish":
            outcome=data.get("outcome");message=data.get("messageId")
            if outcome not in {"sent","retry","uncertain","rejected"} or (outcome=="sent" and not token(message)):
                raise ValueError("投递回执无效。")
            n=c.execute("UPDATE parts SET state=?,message=?,updated=?,next=? WHERE job=? AND part=? AND state='sending' AND attempt=?",
                        ("pending" if outcome=="retry" else outcome,message,now(),now()+60_000,jid,part,attempt)).rowcount
            return {"updated":bool(n)}
        raise ValueError("未知付费翻唱操作。")


def worker(jid, lease):
    hexid(jid,24)
    os.environ.setdefault("FISH_WEB_PROFILE",str(ROOT/"profile"))
    with contextlib.closing(db_open()) as c:
        with transaction(c):
            row=c.execute("SELECT * FROM jobs WHERE id=? AND state='running'",(jid,)).fetchone()
        if not row:return
        def update(stage):
            c.execute("UPDATE jobs SET stage=?,updated=? WHERE id=?",(str(stage)[:200],now(),jid))
        job_dir=ROOT/"jobs"/jid
        try:
            load_ordinary_helpers()
            from paid_render import render
            params=json.loads(row["args"]);params["allow_charge"]=True
            job_dir.mkdir(parents=True,exist_ok=True,mode=0o700)
            result=render(jid,params,job_dir,update)
            state=result["state"]
            if state not in {"succeeded","waiting_login","waiting_input","uncertain_charge","running","submitted","retryable","failed"}:
                raise ValueError("付费流程返回未知状态。")
            if state=="retryable" and result.get("web_stage") not in BILLING_STAGES:
                raise ValueError("Fish 重试步骤无效。")
            if state=="succeeded" and set(result["parts"])!=PARTS:
                raise ValueError("付费成品文件不完整。")
        except Exception as e:
            # Do not include URLs with tokens, environment contents or exception payloads.
            state="failed";result={"stage":"制作失败","error":"付费流程中断（"+type(e).__name__+"）。"}
            if type(e) is ValueError and re.fullmatch(r"[\w\u3000-\u303f\uff00-\uffef ，。()（）-]{1,160}",str(e)):
                result["error"]=str(e)
        try:
            usage = result.get("usage")
            if usage is None:
                from paid_render import read_job_usage
                usage = read_job_usage(jid, job_dir)
            usage = checked_usage(usage)
        except (ImportError, OSError, ValueError, KeyError, TypeError):
            # Media delivery must still proceed if Fish omitted its bill.
            usage = {stage: {"kind": "unknown"} for stage in BILLING_STAGES}
        with transaction(c):
            timestamp=now()
            next_at=timestamp+(120000 if state=="waiting_login" else 15000)
            stage=result.get("stage",state)
            error=result.get("error") or result.get("detail")
            if state=="retryable":
                web_stage=result["web_stage"]
                retry=c.execute("SELECT scheduled FROM web_retries WHERE job=? AND stage=?",(jid,web_stage)).fetchone()
                scheduled=retry[0] if retry else 0
                if scheduled<len(WEB_RETRY_DELAYS):
                    delay=WEB_RETRY_DELAYS[scheduled]
                    scheduled+=1
                    c.execute("INSERT OR REPLACE INTO web_retries(job,stage,scheduled) VALUES(?,?,?)",
                              (jid,web_stage,scheduled))
                    stage=f"{stage}，{delay} 秒后自动重试（{scheduled}/{len(WEB_RETRY_DELAYS)}）"
                    next_at=timestamp+delay*1000
                    state="queued"
                else:
                    state="waiting_input"
                    error=f"{stage}已自动重试 {scheduled} 次。"+(error or "请检查 Fish 网页。")
            elif state in ("running","submitted"):
                state="queued"
            c.execute("UPDATE jobs SET state=?,stage=?,error=?,eligible=?,updated=? WHERE id=?",
                      (state,stage,error,next_at,timestamp,jid))
            save_usage(c, jid, usage, notify=state=="succeeded")
            if state=="succeeded":
                for part,item in result["parts"].items():
                    c.execute("INSERT OR IGNORE INTO parts(job,part,artifact,state,updated) VALUES(?,?,?,'pending',?)",(jid,part,json.dumps(item,ensure_ascii=False),now()))
            if state=="failed":
                c.execute("INSERT OR IGNORE INTO parts(job,part,artifact,state,updated) VALUES(?,'failure','{}','pending',?)",(jid,now()))
        os.close(lease)


def backfill_usage(jid, usage=None, *, notify=False):
    """Local operator only. Never render or submit a Fish job during reconciliation."""
    jid = hexid(jid,24)
    with contextlib.closing(db_open()) as c, transaction(c):
        row = c.execute("SELECT state FROM jobs WHERE id=?", (jid,)).fetchone()
        if not row or row[0] not in ("succeeded","failed"):
            raise ValueError("仅支持为已结束的付费任务回填用量。")
        if usage is None:
            from paid_render import read_job_usage
            usage = read_job_usage(jid, ROOT/"jobs"/jid)
            if usage is None:
                raise ValueError("未找到属于本单的 Fish 记录，可用 --stdin 导入已核实的分项。")
        receipt = save_usage(c, jid, usage, notify=notify and row[0]=="succeeded")
        if notify:
            c.execute("UPDATE jobs SET updated=? WHERE id=?", (now(),jid))
        return {"jobId":jid,"usage":receipt}


def resume_local(jid):
    """Operator CLI only. Re-enter the original job with its existing Fish charge checkpoints."""
    jid = hexid(jid, 24)
    with contextlib.closing(db_open()) as c, transaction(c):
        row = c.execute("SELECT state FROM jobs WHERE id=?", (jid,)).fetchone()
        if not row:
            raise ValueError("找不到指定的付费翻唱任务。")
        if row["state"] not in {"waiting_input", "uncertain_charge", "waiting_login"}:
            return {"jobId": jid, "state": row["state"], "resumed": False}
        c.execute("UPDATE jobs SET state='queued',stage='恢复原任务',error=NULL,eligible=0,updated=? WHERE id=?",
                  (now(), jid))
        launch(c)
        return {"jobId": jid, "state": c.execute("SELECT state FROM jobs WHERE id=?", (jid,)).fetchone()[0],
                "resumed": True}


if __name__=="__main__":
    os.umask(0o077)
    try:
        if len(sys.argv)==4 and sys.argv[1]=="_render":worker(sys.argv[2],int(sys.argv[3]))
        elif len(sys.argv)==3 and sys.argv[1]=="resume":print(json.dumps(resume_local(sys.argv[2]),ensure_ascii=False))
        elif 3<=len(sys.argv)<=5 and sys.argv[1]=="backfill-usage" and set(sys.argv[3:])<={"--stdin","--notify"}:
            print(json.dumps(backfill_usage(sys.argv[2],json.load(sys.stdin) if "--stdin" in sys.argv else None,
                                            notify="--notify" in sys.argv),ensure_ascii=False))
        elif len(sys.argv)==2 and sys.argv[1] not in ("resume","backfill-usage"):print(json.dumps(command(sys.argv[1],json.load(sys.stdin)),ensure_ascii=False))
        else:raise ValueError("用法为 jobs.py resume 任务号，或 jobs.py backfill-usage 任务号 [--stdin] [--notify]。")
    except (ValueError,OSError,sqlite3.Error) as exc:
        print(json.dumps({"error":str(exc) if type(exc) is ValueError else "付费翻唱服务暂不可用。"},ensure_ascii=False))
        sys.exit(1)
