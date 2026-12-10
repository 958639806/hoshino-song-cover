"""Drive a paid Fish cover; only the web stages can spend Fish credits."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile

from cover_runtime import load_ordinary_helpers
from paid_mix import MIX_VERSION, ffmpeg, input_audio, mix_stems, paid_filenames, safe_label
from fish_web import persist

FREE_ROOT = Path.home() / ".local/share/hoshino-cover"
PAID_ROOT = Path(os.environ.get("HOSHINO_PAID_ROOT", Path.home() / ".local/share/hoshino-paid-cover"))
MEDIA = Path.home() / ".openclaw/media"
INPUT_RATE = 48000
SHA = re.compile(r"[a-f0-9]{64}")
SPLIT_KEYS = ("vocals", "backing")
CONVERT_KEYS = ("converted",)

load_ordinary_helpers()


def digest_file(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def cache_dir(kind, *identity):
    key = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    return PAID_ROOT / "cache" / kind / key


def split_dir(source_hash, start_frames, frames):
    return cache_dir("split", "fish-vocals-v1", source_hash, start_frames, frames)


def convert_dir(vocal_hash, voice_id):
    return cache_dir("convert", "fish-voice-changer-v1", vocal_hash, voice_id)


def read_files(folder, roles):
    directory = folder / "results"
    if not directory.exists():
        return {}
    data = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    files = {}
    for role in roles:
        item = data[role]
        name = item["name"]
        if not re.fullmatch(role + r"\.(?:mp3|wav|flac|m4a|ogg|aac)", name):
            raise ValueError("Fish 结果清单包含无效的音频文件名。")
        path = directory / name
        if not path.is_file() or path.is_symlink() or item["sha256"] != digest_file(path):
            raise ValueError("已有 Fish 结果校验失败，请检查原任务导出。")
        files[role] = path
    return files


def store_files(folder, files, seconds):
    from cover import duration
    previous = read_files(folder, tuple(files))
    if previous:
        if any(digest_file(files[k]) != digest_file(previous[k]) for k in files):
            raise ValueError("相同 Fish 配方已有不同的结果，未替换原文件。")
        return previous
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        stage = Path(tmp) / "results"
        stage.mkdir()
        manifest = {}
        for key, raw in files.items():
            path = Path(raw)
            if path.suffix.lower() not in {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".aac"}:
                raise ValueError("Fish 导出格式无法识别，请检查原任务导出。")
            name = key + path.suffix.lower()
            target = stage / name
            shutil.copyfile(path, target)
            if abs(duration(target) - seconds) > 0.65:
                raise ValueError("Fish 导出时长与本次选段不符，请检查原任务。")
            manifest[key] = {"name": name, "sha256": digest_file(target)}
        (stage / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        try:
            stage.rename(folder / "results")
        except OSError:
            if not (folder / "results").is_dir():
                raise
            return store_files(folder, files, seconds)
    return {key: folder / "results" / item["name"] for key, item in manifest.items()}


def frames(value, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or value < 0:
        raise ValueError("选段起点和时长需要有效的秒数。")
    n = round(value * INPUT_RATE)
    if positive and not n:
        raise ValueError("选段时长必须大于零。")
    return n


def source_info(params):
    from song_source import get_input_recording
    from cover_title import recording_title
    number, source = get_input_recording(FREE_ROOT, MEDIA, params.get("song"), params.get("audio"))
    return number, source, recording_title(FREE_ROOT, number, source)


def read_job_usage(job_id, job_dir):
    file = Path(job_dir) / "usage.json"
    if not file.exists():
        return None
    ledger = json.loads(file.read_text(encoding="utf-8"))
    if ledger.get("job_id") != job_id:
        raise ValueError("积分记录与订单不匹配。")
    usage = ledger["usage"].copy()
    for stage, key in ledger.get("cache_keys", {}).items():
        if stage in ("split","convert") and SHA.fullmatch(key):
            update_charge(job_id, usage, stage, PAID_ROOT/"cache"/stage/key)
    return usage


def update_charge(job_id, usage, stage, folder):
    checkpoint = folder / (".fish-web-" + stage + ".json")
    cp = json.loads(checkpoint.read_text(encoding="utf-8")) if checkpoint.is_file() else {}
    owner = cp.get("charge_job_id") if cp.get("attempted") else None
    if owner == job_id:
        for field, kind in (("actual_credits","actual"), ("quote_credits","quote")):
            n = cp.get(field)
            if type(n) is int and n >= 0:
                if usage[stage]["kind"] != "actual":
                    usage[stage] = {"kind":kind,"credits":n}
                break
    elif owner and usage[stage]["kind"] == "unknown":
        usage[stage] = {"kind":"cached","credits":0}


def record_stage(job_id, job_dir, stage, folder=None, reused=False):
    file = Path(job_dir) / "usage.json"
    ledger = json.loads(file.read_text(encoding="utf-8")) if file.is_file() else {"job_id":job_id,"cache_keys":{}}
    usage = read_job_usage(job_id, job_dir) or {s:{"kind":"unknown"} for s in ("split","convert")}
    if folder:
        if folder.parent == PAID_ROOT/"cache"/stage and SHA.fullmatch(folder.name):
            ledger.setdefault("cache_keys", {})[stage] = folder.name
        update_charge(job_id, usage, stage, folder)
    if reused and usage[stage]["kind"] == "unknown":
        usage[stage] = {"kind":"cached","credits":0}
    ledger["usage"] = usage
    persist(file, ledger)
    return usage


def web_result(stage, folder, input_path, model, seconds, params, job_id, job_dir):
    from fish_web import run_web
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    profile = Path(os.environ.get("FISH_WEB_PROFILE", PAID_ROOT / "profile"))
    # Store the cache key before entering Fish. Even a worker killed directly
    # after submission can report the durable charge-fence evidence for this job.
    record_stage(job_id, job_dir, stage, folder)
    result = run_web(stage, folder, input_path, model, profile, allow_charge=params.get("allow_charge") is True,
                     task_url=params.get(stage + "_task_url"), job_id=job_id)
    usage = record_stage(job_id, job_dir, stage, folder)
    if result["state"] == "ready":
        roles = SPLIT_KEYS if stage == "split" else CONVERT_KEYS
        return store_files(folder, {r: result["files"][r] for r in roles}, seconds), None
    states = {"submitted": "running", "running": "running", "retryable": "retryable", "waiting_input": "waiting_input", "failed":"failed",
              "waiting_login": "waiting_login", "uncertain": "uncertain_charge"}
    if result["state"] not in states:
        raise ValueError("Fish 未能返回可用结果，请检查网页任务。")
    message = "Fish 分轨" if stage == "split" else "Fish 换声"
    return None, {"state": states[result["state"]], "stage": message, "web_stage": stage,
                  "detail": result.get("detail", ""), "usage":usage}


def publish(source):
    root = MEDIA / "outbound/song-cover"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    checksum = digest_file(source)
    target = root / (checksum[:24] + ".mp3")
    if not target.exists():
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            pending = Path(tmp) / target.name
            shutil.copyfile(source, pending)
            if digest_file(pending) != checksum:
                raise ValueError("导出音频复制失败。")
            try:
                os.link(pending, target)
            except FileExistsError:
                pass
    if target.is_symlink() or not target.is_file() or digest_file(target) != checksum:
        raise ValueError("QQ 成品文件校验不一致。")
    return {"path": str(target), "sha256": checksum, "fileName": source.name}


def prepare_clip(stage, source, start, count, total, upload_limit):
    from cover import duration
    seconds = count / INPUT_RATE
    long_clip = 4 * count + 4096 > upload_limit
    copy_source = (long_clip and not start and count == total and source.suffix.lower() == ".mp3"
                   and source.stat().st_size <= upload_limit)
    clip = stage / ("input.mp3" if long_clip else "input.wav")
    if clip.is_file():
        return clip
    with tempfile.TemporaryDirectory(dir=stage) as tmp:
        pending = Path(tmp) / clip.name
        if copy_source:
            shutil.copyfile(source, pending)
        else:
            encoding = ["-c:a", "pcm_s16le"]
            if long_clip:
                # Reserve space for MP3 frames and headers at the web upload limit.
                max_kbps = (upload_limit - 65536) * 8 / (seconds * 1000)
                rate = next((k for k in (320,256,224,192,160,128,112,96,80,64,56,48,40,32)
                             if k <= max_kbps), None)
                if not rate:
                    raise ValueError("完整选段超过 Fish 单次分轨文件上限，请指定较短的选段。")
                encoding = ["-c:a", "libmp3lame", "-b:a", f"{rate}k"]
            ffmpeg("-ss", f"{start / INPUT_RATE:.9f}", *input_audio(source), "-t", f"{seconds:.9f}",
                   "-map", "0:a:0", "-map_metadata", "-1", "-ar", INPUT_RATE, "-ac", "2", *encoding, pending)
        if pending.stat().st_size > upload_limit or abs(duration(pending) - seconds) > .1:
            raise ValueError("完整选段未通过 Fish 上传尺寸或时长检查。")
        pending.replace(clip)
    return clip


def render(job_id, params, job_dir, update):
    from cover import duration
    from cover_library import archive, lookup
    from cover_voices import resolve_voice, voice_catalog
    job_dir = Path(job_dir)
    job_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    update("准备原曲")
    model = resolve_voice(params.get("voice"))
    voice = next((row["name"] for row in voice_catalog() if row["id"] == model), "Fish " + model[:8])
    song, source, title = source_info(params)
    total = frames(duration(source), positive=True)
    start = frames(params.get("start", 0))
    if start >= total:
        raise ValueError("选段起点超过歌曲时长。")
    if params.get("full") and params.get("seconds") is not None:
        raise ValueError("请选择整首或选段时长。")
    count = total - start if params.get("full") else min(frames(params.get("seconds", 45), positive=True), total-start)
    seconds = count / INPUT_RATE
    source_hash = digest_file(source)
    legacy = dict(version=MIX_VERSION, sourceSha256=source_hash,
                  startFrames=start, frames=count, sampleRate=INPUT_RATE, voiceId=model,
                  louder=params.get("louder") is True)
    recipe = dict(legacy, songId=song, title=title)
    tracks = lookup(FREE_ROOT, "paid", recipe)
    if not tracks:
        previous = lookup(FREE_ROOT, "paid", legacy)
        if previous:
            names = paid_filenames(title, voice, recipe["louder"])
            tracks = archive(FREE_ROOT, "paid", recipe, title, voice, start / INPUT_RATE, seconds,
                             {role: (path, names[role]) for role, path in previous.items()})
    if tracks:
        update("复用已验证的付费翻唱成品")
        for step in ("split","convert"):
            usage = record_stage(job_id, job_dir, step, reused=True)
        return dict(finished(tracks, title, cached=True), usage=usage)
    stage = split_dir(source_hash, start, count)
    stems = read_files(stage, SPLIT_KEYS)
    if not stems:
        from fish_web import MAX_MB
        update("Fish 分轨")
        stage.mkdir(mode=0o700, parents=True, exist_ok=True)
        clip = prepare_clip(stage, source, start, count, total, MAX_MB["split"] * 1024**2)
        # Separation is independent of the chosen conversion voice.
        stems, waiting = web_result("split", stage, clip, "", seconds, params, job_id, job_dir)
        if waiting:
            return waiting
    else:
        record_stage(job_id, job_dir, "split", stage, reused=True)
    stage = convert_dir(digest_file(stems["vocals"]), model)
    converted = read_files(stage, CONVERT_KEYS)
    if not converted:
        update("Fish 换声")
        converted, waiting = web_result("convert", stage, stems["vocals"], model, seconds, params, job_id, job_dir)
        if waiting:
            return waiting
    else:
        record_stage(job_id, job_dir, "convert", stage, reused=True)
    update("匹配人声响度并混音")
    tracks = mix_stems(stems["vocals"], converted["converted"], stems["backing"], job_dir / "mixes",
                       song_title=title, voice_name=voice, louder=recipe["louder"])
    tracks = archive(FREE_ROOT, "paid", recipe, title, voice, start / INPUT_RATE, seconds,
                     {role: (path, path.name) for role, path in tracks.items()})
    return dict(finished(tracks, title, cached=False), usage=read_job_usage(job_id, job_dir))


def finished(tracks, title, cached):
    parts = {name: publish(tracks[role]) for name, role in
             (("file", "mix"), ("vocals", "original_vocal"), ("backing", "backing"), ("converted", "vocal"))}
    parts["file"]["fileName"] = safe_label(title, 120) + ".mp3"
    parts["voice"] = parts["file"].copy()
    return {"state": "succeeded", "stage": "命中成品缓存" if cached else "完成", "parts": parts, "cached": cached}


def seed(source_hash, start, seconds, original_vocal, backing, converted, voice_id):
    """Register an operator-verified Fish run for exactly this recording, slice and model."""
    if not SHA.fullmatch(source_hash) or not re.fullmatch(r"[a-f0-9]{32}", voice_id):
        raise ValueError("种子清单的音源 SHA256 或音色 ID 无效。")
    count = frames(seconds, positive=True)
    split = split_dir(source_hash, frames(start), count)
    stems = store_files(split, {"vocals": original_vocal, "backing": backing}, count / INPUT_RATE)
    store_files(convert_dir(digest_file(stems["vocals"]), voice_id), {"converted": converted}, count / INPUT_RATE)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="注册已核实的 Fish 分轨和换声，复用已有付费结果")
    sub = parser.add_subparsers(dest="command", required=True).add_parser("seed")
    source_choice = sub.add_mutually_exclusive_group(required=True)
    source_choice.add_argument("--source", type=Path)
    source_choice.add_argument("--source-sha256")
    sub.add_argument("--start", type=float, default=0)
    sub.add_argument("--seconds", type=float, required=True)
    for name in ("original-vocal", "backing", "converted"):
        sub.add_argument("--" + name, type=Path, required=True)
    sub.add_argument("--voice-id", required=True)
    args = parser.parse_args()
    seed(digest_file(args.source) if args.source else args.source_sha256,
         args.start, args.seconds, args.original_vocal, args.backing, args.converted, args.voice_id)
    print("已登记本选段的 Fish 结果。")
