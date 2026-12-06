"""Small, best-effort progress writes from an admitted background renderer."""
import os
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path


JOB_ENV = "HOSHINO_COVER_JOB_ID"


def report(stage, completed=None, total=None, *, job_id=None):
    job_id = job_id or os.environ.get(JOB_ENV)
    if not job_id or not re.fullmatch(r"[0-9a-f]{24}", job_id):
        return
    path = Path.home() / ".local/share/hoshino-cover/background/queue.sqlite3"
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=.5,
                                     isolation_level=None)) as db:
            db.execute(
                "INSERT INTO job_progress(job,stage,completed,total,at) "
                "SELECT id,?,?,?,? FROM jobs WHERE id=? AND state='running' "
                "ON CONFLICT(job) DO UPDATE SET stage=excluded.stage,completed=excluded.completed,"
                "total=excluded.total,at=excluded.at",
                (stage, completed, total, time.time_ns()//1_000_000, job_id),
            )
    except sqlite3.Error:
        # Rendering and its final receipt remain independent of telemetry.
        pass
