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
import tempfile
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


class GuideCuts:
    """One small, atomically replaced timing record per language and verified stem.

    Only adjacent-phrase cut positions are shared. A previously sung phrase
    and the probabilities for a repeated refrain never enter this record.
    """

    LIMIT = 256 * 1024

    def __init__(self, path, recipe, guide, stamp):
        self.path = path
        self.recipe = recipe
        self.guide = guide
        self.stamp = stamp
        self.groups = {}
        self.dirty = False
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > self.LIMIT:
                return
            with path.open("rb") as f:
                data = f.read(self.LIMIT + 1)
            if len(data) > self.LIMIT:
                return
            record = json.loads(data)
            if not isinstance(record, dict) or record.get("recipe") != recipe:
                return
            groups = record["groups"]
            if isinstance(groups, dict) and record["checksum"] == self.checksum(groups):
                self.groups = groups
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            pass

    @staticmethod
    def stamp_of(path):
        st = path.stat()
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

    @classmethod
    def for_stem(cls, base, guide, source, origin, lines, sequences, language):
        if (language not in ("zh", "ja") or not isinstance(source, str) or not HEX.fullmatch(source)
                or len(lines) < 2 or len(lines) != len(sequences)):
            return None
        try:
            guide = Path(guide)
            folder = guide.parent
            if (guide.name != "guide.wav" or not HEX.fullmatch(folder.name)
                    or folder.parent != Path(base) / "cache/stems" or guide.resolve(strict=True) != guide
                    or not guide.is_file()):
                return None
            stamp = cls.stamp_of(guide)
            # Alternate acoustic representations of a foreign word can share
            # its string spelling. They must not share an alignment by accident.
            units = [[(str(s), getattr(s, "alternatives", ())) for s in seq] for seq in sequences]
            inputs = [source, file_key(guide), origin, lines, units, language, runtime_id(base, language)]
            if cls.stamp_of(guide) != stamp:
                return None
            recipe = hashlib.sha256(encoded(inputs)).hexdigest()
            return cls(folder / f"guide-cuts-v1-{language}.json", recipe, guide, stamp)
        except (AttributeError, ImportError, OSError, RuntimeError, ValueError, TypeError):
            return None

    def checksum(self, groups):
        return hashlib.sha256(encoded([self.recipe, groups])).hexdigest()

    def cuts(self, start, lines):
        points = self.groups.get(str(start))
        if not isinstance(points, list) or len(points) != len(lines) - 1:
            return None
        previous = None
        for t, left, right in zip(points, lines, lines[1:]):
            # Keep cuts on the proper side of both adjacent phrases.
            if (type(t) not in (int, float) or not left[0] < t < right[1]
                    or (previous is not None and t <= previous)):
                return None
            previous = t
        return points.copy()

    def remember(self, start, cuts):
        # repeated_phrase_context may refine its private working list.
        self.groups[str(start)] = list(cuts)
        self.dirty = True

    def publish(self):
        if not self.dirty:
            return
        pending = None
        try:
            payload = encoded(dict(recipe=self.recipe, groups=self.groups, checksum=self.checksum(self.groups)))
            if (len(payload) > self.LIMIT or self.path.is_symlink()
                    or shutil.disk_usage(self.path.parent).free < DISK_RESERVE + self.LIMIT):
                return
            with lock_directory(self.path.parent):
                if self.stamp_of(self.guide) != self.stamp or self.path.is_symlink():
                    return
                with tempfile.NamedTemporaryFile(dir=self.path.parent, prefix=".cuts-", delete=False) as tmp:
                    pending = Path(tmp.name)
                    tmp.write(payload)
                os.replace(pending, self.path)
                pending = None
        except (OSError, RuntimeError, ValueError, TypeError, RecursionError):
            # Neither a cache miss nor a busy sibling job may fail a cover.
            pass
        finally:
            if pending is not None:
                with contextlib.suppress(OSError):
                    pending.unlink(missing_ok=True)


# Only migrate checkpoints from matching published module triples.
# All remaining runtime, voice, recording and guide inputs stay in the key.
# The marker covers this file (pin zeroed), the singer and its audio renderer.
_READER_PIN = "a8c100a2b59a0064173d6bdb5642d2c6db92f13bcd79a1d74daac73989f0af51"
_PREVIOUS_RENDERER = "461faee3ef1148c5e285a746836ed8433aff0e05a07e13168cd64b685488b4d4"
_PREVIOUS_MODULES = (
    # v1.4.2
    ("e6b5da48353ea011df7e017f9e81afa21737492ddc304d9c3d488129d7c20858",
     "b6afa61aa129cec85367a57c829463c08469f9785d7054df919ec7bd47d425f8"),
    # v1.4.1
    ("cf6f2adb3a54b4c3a625bc31b0a638a87ef4b6549f72a290af6735895cf14ef8",
     "28d1a91660e9ee97ddab30a53ce58c1b369e5e902c6406ad53432b67481ef10a"),
)


def _previous_runtimes(runtime):
    if not isinstance(runtime, list) or len(runtime) != 5:
        return ()
    try:
        code, *rest = runtime
        source = Path(__file__).read_bytes()
        pin = _READER_PIN.encode()
        if source.count(pin) != 1 or hashlib.sha256(source).hexdigest() != code["line_resume"]:
            return ()
        # Zero only this file's pin to avoid a self-referential hash.
        normalized = b"\0".join((source.replace(pin, b"0"*64, 1), code["sung_japanese"].encode(),
                                 code["phrase_cover"].encode()))
        if hashlib.sha256(normalized).hexdigest() != _READER_PIN:
            return ()
        return tuple([{**code, "line_resume": resume, "sung_japanese": singer,
                       "phrase_cover": _PREVIOUS_RENDERER}, *rest]
                     for resume, singer in _PREVIOUS_MODULES)
    except (AttributeError, KeyError, OSError, TypeError):
        return ()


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
        self.previous_recipes = ()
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
            inputs = [work.name, source_id, file_key(guide), language, settings, context]
            runtime = runtime_id(base, language)
            recipe = hashlib.sha256(encoded([*inputs, runtime])).hexdigest()
            resume = cls(base, work, recipe, samples)
            if language in ("ja", "zh") and not resume.path.is_symlink() and resume.path.is_file():
                previous_versions = _previous_runtimes(runtime)
                resume.previous_recipes = tuple(
                    hashlib.sha256(encoded([*inputs, previous])).hexdigest()
                    for previous in previous_versions)
            return resume
        except (AttributeError, ImportError, OSError, ValueError, TypeError):
            return None

    def read(self, index):
        if self.path.is_symlink() or not self.path.is_file():
            return None
        try:
            with contextlib.closing(sqlite3.connect(self.path.as_uri()+"?mode=ro", uri=True)) as db:
                for recipe in (self.recipe, *self.previous_recipes):
                    item = db.execute("SELECT meta,pcm,checksum FROM lines WHERE idx=? AND recipe=? "
                                      "AND length(pcm) BETWEEN 8 AND ?", (index, recipe, MAX_LINE)).fetchone()
                    if item:
                        break
            if not item:
                return None
            meta, pcm, checksum = item
            if hashlib.sha256(meta+pcm).hexdigest() != checksum:
                return None
            header = json.loads(meta)
            pos, entry, inputs = header["pos"], header["entry"], header["takes"]
            if (header["recipe"] != recipe or header["index"] != index or not isinstance(entry, dict)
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
