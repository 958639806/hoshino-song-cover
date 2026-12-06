"""Interrupted Fish tuning checkpoints. The ordinary worker holds the job lock throughout."""
import contextlib
import hashlib
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import time

import numpy as np

from cover import file_key, lock_directory


NAME = "tuning-lines-v1.sqlite3"
MIB = 1024 * 1024
JOB_LIMIT = 96 * MIB
GLOBAL_LIMIT = 384 * MIB
DISK_RESERVE = 1024 * MIB
MAX_LINE = 32 * MIB
HEX = re.compile(r"[0-9a-f]{64}")


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode()


def runtime_id(base, language):
    modules = ["line_resume", "sung_japanese", "fish_lines", "phrase_cover", "score_guide", "high_sung"]
    packages = ["numpy", "praat-parselmouth", "soundfile", "onnxruntime"]
    model_names = ["ja-phones"]
    if language == "zh":
        modules += ["mandarin", "mandarin_numbers"]
        packages += ["pypinyin", "faster-whisper", "ctranslate2", "sherpa-onnx"]
        model_names = ["zh-syllables", "zh-whisper-base", "zh-sensevoice"]
    else:
        packages.append("pyopenjtalk")
    code = {name: file_key(Path(importlib.util.find_spec(name).origin)) for name in modules}
    versions = {}
    for package in packages:
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = None
    models = {}
    for name in model_names:
        folder = base / "models" / name
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                # This machine-local cache invalidates on replacement or an in-place edit,
                # including an edit with its mtime restored. No scan of large model bytes.
                st = path.stat()
                models[name + "/" + str(path.relative_to(folder))] = (
                    st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    return [code, versions, models, sys.version, sys.platform]


class TakeTrace:
    def __init__(self, get_take):
        self.get_take = get_take
        self.files = {}
        self.complete = True

    def __call__(self, *args, **kwargs):
        try:
            path, fresh = self.get_take(*args, **kwargs)
        except Exception:
            self.complete = False
            raise
        try:
            if path.name != "speech.wav" or not HEX.fullmatch(path.parent.name):
                self.complete = False
            else:
                self.files[path.parent.name] = file_key(path)
        except OSError:
            self.complete = False
        return path, fresh


def clear(work):
    # These files belong solely to this job. Caller has the worker's exclusive lock.
    for ext in ("-journal", "-wal", "-shm", ""):
        with contextlib.suppress(OSError):
            (work / (NAME+ext)).unlink(missing_ok=True)


class LineResume:
    def __init__(self, base, work, recipe, samples):
        self.base = base
        self.work = work
        self.path = work / NAME
        self.recipe = recipe
        self.samples = samples
        self.hits = 0

    @classmethod
    def for_job(cls, base, destination, source_id, guide, language, settings, repeated, samples):
        work = destination.parent
        if (not isinstance(source_id, str) or not HEX.fullmatch(source_id) or not HEX.fullmatch(work.name)
                or work.parent != base / "cache/jobs" or destination.name != "sung.pending.wav"
                or not (work / ".lock").is_file() or work.resolve() != work):
            return None
        try:
            context = {i: [begin, hashlib.sha256(np.ascontiguousarray(post)).hexdigest(),
                           hashlib.sha256(np.ascontiguousarray(marks)).hexdigest()]
                       for i, (begin, post, marks) in repeated.items()}
            recipe = hashlib.sha256(encoded([work.name, source_id, file_key(guide), language, settings,
                                             context, runtime_id(base, language)])).hexdigest()
            return cls(base, work, recipe, samples)
        except (AttributeError, ImportError, OSError, ValueError, TypeError):
            return None

    def read(self, index):
        if self.path.is_symlink() or not self.path.is_file():
            return None
        try:
            with contextlib.closing(sqlite3.connect(self.path.as_uri()+"?mode=ro", uri=True)) as db:
                item = db.execute("SELECT meta,pcm,checksum FROM lines WHERE idx=? AND recipe=? "
                                  "AND length(pcm) BETWEEN 8 AND ?", (index, self.recipe, MAX_LINE)).fetchone()
            if not item:
                return None
            meta, pcm, checksum = item
            if hashlib.sha256(meta+pcm).hexdigest() != checksum:
                return None
            header = json.loads(meta)
            pos, entry, inputs = header["pos"], header["entry"], header["takes"]
            if (header["recipe"] != self.recipe or header["index"] != index or not isinstance(entry, dict)
                    or not inputs or ("fish_take_sha256" in entry and entry["fish_take_sha256"] not in inputs.values())):
                return None
            for key, expected in inputs.items():
                if not HEX.fullmatch(key) or file_key(self.base / "cache/fish-takes" / key / "speech.wav") != expected:
                    return None
            wave = np.frombuffer(pcm, dtype="<f8")
            if (type(pos) is not int or pos < 0 or pos+len(wave) > self.samples or not np.isfinite(wave).all()):
                return None
            self.hits += 1
            return pos, wave, entry
        except (OSError, sqlite3.Error, UnicodeError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def write(self, index, pos, wave, entry, trace):
        if (not trace.complete or not trace.files or
                ("fish_take_sha256" in entry and entry["fish_take_sha256"] not in trace.files.values())
                or len(wave)*8 > MAX_LINE or self.path.is_symlink()
                or not np.isfinite(wave).all()):
            return
        try:
            meta = encoded(dict(recipe=self.recipe, index=index, pos=pos, entry=entry, takes=trace.files))
            pcm = np.asarray(wave, dtype="<f8").tobytes()
            bound = len(pcm) + len(meta) + 32768
            # Writers can run in different locked jobs. Serialize quota checks and commits.
            with lock_directory(self.base / "cache/line-resume-quota"):
                files = [p for p in self.work.parent.glob("*/"+NAME) if not p.is_symlink()]
                used = sum(p.stat().st_size for p in files)
                if used + bound > GLOBAL_LIMIT:
                    for path in files:
                        if path.parent != self.work and path.stat().st_mtime < time.time()-7*86400:
                            with contextlib.suppress(OSError, RuntimeError):
                                with lock_directory(path.parent):
                                    clear(path.parent)
                    used = sum(p.stat().st_size for p in files if p.is_file())
                if used + bound > GLOBAL_LIMIT or shutil.disk_usage(self.work).free < DISK_RESERVE + 2*bound:
                    return
                with contextlib.closing(sqlite3.connect(self.path)) as db, db:
                    page = db.execute("PRAGMA page_size").fetchone()[0]
                    db.execute("PRAGMA max_page_count="+str(JOB_LIMIT//page))
                    db.execute("CREATE TABLE IF NOT EXISTS lines(idx INTEGER PRIMARY KEY,recipe TEXT NOT NULL,"
                               "meta BLOB NOT NULL,pcm BLOB NOT NULL,checksum TEXT NOT NULL)")
                    db.execute("INSERT OR REPLACE INTO lines VALUES(?,?,?,?,?)",
                               (index, self.recipe, meta, pcm, hashlib.sha256(meta+pcm).hexdigest()))
        except (OSError, sqlite3.Error, RuntimeError, ValueError, TypeError):
            # Disk pressure, an interrupted journal, or another writer must never block singing.
            return
