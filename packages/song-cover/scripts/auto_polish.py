"""Optional local finish for an admitted ordinary Fish render. No service calls."""

import gc
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from cover_progress import JOB_ENV, report
from render_resources import DEADLINE_ENV

VERSION = "vocal-polish-2"
ACOUSTIC_VERSION = "vocal-polish-1"
SWITCH = "HOSHINO_COVER_POLISH"


def polish_version(language):
    # Only Mandarin uses the syllable guard. Keep other voices' existing exports.
    return VERSION if language == "zh" else ACOUSTIC_VERSION


def enabled():
    return os.environ.get(SWITCH, "on").strip().lower() not in ("off", "no", "false", "0")


def model_folder(base):
    return base / "models/zh-syllables"


def available(base, language):
    import importlib.util

    if importlib.util.find_spec("scipy") is None:
        return False
    return language == "ja" or (
        language == "zh" and all((model_folder(base) / f).is_file() for f in ("model_q4.onnx", "vocab.json"))
    )


def scheduled_export(version, dynamic, base, language):
    # An installation being upgraded may still only have its old
    # dependencies. Preserve that export, then switch keys once ready.
    if dynamic and enabled() and available(base, language):
        return version + "-" + polish_version(language)
    return version


def verified_takes(base, work, voice_id, language, start, seconds):
    """Resolve existing take hashes for this job only. Never scan other voices."""
    from cover import file_key
    from fish_lines import get_take, MANDARIN_LOW_REGISTER_DIRECTION

    try:
        path = work / "alignment.json"
        if path.is_symlink() or path.stat().st_size > 16 * 1024 * 1024:
            return []
        audit = json.loads(path.read_bytes())
    except (ValueError, OSError):
        return []
    if (
        not isinstance(audit, dict)
        or not voice_id
        or audit.get("fish_voice_id") != voice_id
        or audit.get("language") != language
        or not isinstance(audit.get("lines"), list)
    ):
        return []
    takes = []
    verified = {}
    root = (base / "cache/fish-takes").resolve()
    for item in audit["lines"]:
        if not isinstance(item, dict):
            continue
        text, digest = item.get("fish_text"), item.get("fish_take_sha256")
        if not (
            isinstance(text, str)
            and text.strip()
            and isinstance(digest, str)
            and re.fullmatch("[a-f0-9]{64}", digest)
        ):
            continue
        try:
            lo, hi = float(item["start"]) - start, float(item["end"]) - start
            if not all(map(math.isfinite, (lo, hi))) or hi <= 0 or lo >= seconds or hi <= lo:
                continue
            direction = (
                MANDARIN_LOW_REGISTER_DIRECTION if item.get("speech_direction") == "low_register" else None
            )
            take, _ = get_take(base, text, language, voice_id=voice_id, direction=direction, cache_only=True)
            if take.is_symlink() or take.parent.is_symlink() or take.resolve().parent.parent != root:
                continue
            if take not in verified:
                verified[take] = file_key(take)
            if verified[take] == digest:
                takes.append([lo, hi, str(take), digest])
        except (OSError, KeyError, TypeError, ValueError, RuntimeError, OverflowError):
            continue
    return takes


def budget(seconds):
    remaining = float(os.environ.get(DEADLINE_ENV, "inf")) - time.monotonic()
    # Reserve time for the existing mix, true-peak check, archive and delivery.
    return min(120.0 + 7.0 * seconds, remaining - max(50.0, 1.0 * seconds))


def clear_alignment_models():
    # A render child handles a single order. Release its old model references
    # before starting a separate, disposable DSP process under the same lease.
    for module, attr in (
        ("dynamics_marks", "_model"),
        ("mandarin", "verifier"),
        ("mandarin", "second_verifier"),
    ):
        cached = getattr(sys.modules.get(module), attr, None)
        if hasattr(cached, "cache_clear"):
            cached.cache_clear()
    gc.collect()


def child_environment(temp):
    keys = (
        "SYSTEMROOT",
        "WINDIR",
        "PATH",
        "PATHEXT",
        "HOME",
        "USERPROFILE",
        "LANG",
        "LC_ALL",
        "LD_LIBRARY_PATH",
        "PYTHONPATH",
        JOB_ENV,
    )
    env = {k: os.environ[k] for k in keys if k in os.environ}
    env.update(
        OPENBLAS_NUM_THREADS="1",
        MKL_NUM_THREADS="1",
        OMP_NUM_THREADS="1",
        TEMP=str(temp),
        TMP=str(temp),
        TMPDIR=str(temp),
    )
    return env


def launch(request, seconds):
    timeout = budget(seconds)
    if timeout < 10.0:
        raise TimeoutError()
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(Path(__file__).resolve()), "_process"],
        input=json.dumps(request, allow_nan=False).encode(),
        timeout=timeout,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=child_environment(Path(request["output"]).parent),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(result.stdout)


def signature(vocal, guide, language, takes, model):
    from cover import file_key

    # The stem cache intentionally excludes the final backing gain.
    files = [file_key(vocal), file_key(guide)]
    refs = [[a, b, sha] for a, b, _, sha in takes]
    data = [polish_version(language), language, files, refs, bool(model)]
    return hashlib.sha256(json.dumps(data, allow_nan=False).encode()).hexdigest()


def valid_audio(path, source):
    import numpy as np
    import soundfile as sf

    if path.is_symlink() or not path.is_file():
        return False
    a, b = sf.info(path), sf.info(source)
    if not (
        a.samplerate == b.samplerate == 44100
        and a.frames == b.frames
        and a.frames > 0
        and a.channels == b.channels == 1
        and a.subtype == "PCM_24"
        and a.format == "WAV"
    ):
        return False

    def energy(audio):
        return sum(float(np.sum(chunk * chunk)) for chunk in sf.blocks(audio, blocksize=65536))

    initial, final = energy(source), energy(path)
    return initial > 1.0e-10 and 0.5 * initial < final < 2.0 * initial


def lookup(path, receipt, key, vocal, version=VERSION):
    from cover import file_key

    try:
        if receipt.is_symlink() or not receipt.is_file():
            return None
        data = json.loads(receipt.read_bytes())
        if (
            isinstance(data, dict)
            and data.get("version") == version
            and data.get("key") == key
            and data.get("state") in ("applied", "preserved")
            and valid_audio(path, vocal)
            and data.get("sha256") == file_key(path)
        ):
            return dict(data, cache_hit=True)
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def polish(base, work, vocal, language, voice_id, start, seconds, reserve_model):
    """All publications occur under the worker's existing job lock."""
    from cover import file_key

    version = polish_version(language)

    def fallback(reason):
        # The caller uses a separate export id; a transient failure cannot
        # convert the unprocessed master into a permanent successful cache hit.
        return vocal, dict(state="fallback", version=version, reason=reason, cache_hit=False)

    try:
        guide = vocal.parent / "reference.wav"
        if not guide.is_file() or guide.is_symlink() or vocal.is_symlink():
            return fallback("missing_stem")
        if budget(seconds) < 10:
            return fallback("deadline")
        model = model_folder(base) if language == "zh" else None
        if model and not all((model / f).is_file() for f in ("model_q4.onnx", "vocab.json")):
            return fallback("missing_model")
        takes = verified_takes(base, work, voice_id, language, start, seconds)
        key = signature(vocal, guide, language, takes, model)
        dest = vocal.parent / (version + ".wav")
        receipt = dest.with_suffix(".json")
        saved = lookup(dest, receipt, key, vocal, version)
        if saved:
            return dest, saved
        clear_alignment_models()
        reserve_model(max_wait=max(0.0, budget(seconds) - 10.0))
        if sys.platform.startswith("linux"):
            from render_resources import MIN_AVAILABLE_KIB, available_memory_kib

            if available_memory_kib() < MIN_AVAILABLE_KIB:
                return fallback("low_memory")
        report("polishing")
        with tempfile.TemporaryDirectory(prefix=".finish-", dir=dest.parent) as tmp:
            audio = Path(tmp) / "lead.wav"
            data = launch(
                dict(
                    vocal=str(vocal),
                    reference=str(guide),
                    output=str(audio),
                    takes=takes,
                    model=str(model) if model else None,
                ),
                seconds,
            )
            if (
                not isinstance(data, dict)
                or data.get("state") not in ("applied", "preserved")
                or not valid_audio(audio, vocal)
            ):
                return fallback("invalid_output")
            data.update(key=key, version=version, sha256=file_key(audio), cache_hit=False)
            info = Path(tmp) / "lead.json"
            info.write_text(json.dumps(data, allow_nan=False), encoding="utf8")
            audio.replace(dest)
            info.replace(receipt)
        return dest, data
    except (subprocess.TimeoutExpired, TimeoutError):
        return fallback("deadline")
    except (
        OSError,
        ValueError,
        RuntimeError,
        TypeError,
        ImportError,
        MemoryError,
        OverflowError,
        subprocess.SubprocessError,
    ):
        return fallback("processor_unavailable")


def child():
    from cover import file_key
    from vocal_polish.process import process

    request = json.load(sys.stdin)
    verified = {}
    takes = []
    for a, b, path, sha in request.pop("takes"):
        if path not in verified:
            verified[path] = file_key(Path(path))
        if verified[path] != sha:
            raise ValueError("take_changed")
        takes.append((a, b, path))

    def progress(index, total):
        report("polishing", index, total)

    result = process(**request, takes=takes, progress=progress)
    print(json.dumps(result, default=float, allow_nan=False))


if __name__ == "__main__" and sys.argv[1:] == ["_process"]:
    child()
