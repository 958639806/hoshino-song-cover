import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import imageio_ffmpeg
import auto_polish

from cover import check_length, duration, ffmpeg, file_key, lock_directory, mix, validate_output
from song_source import get_input_recording
from fish_lines import lyric_language, lyrics_for, separate_phrase, timed_lines
from cover_voices import resolve_voice, voice_catalog
from cover_progress import JOB_ENV, report as report_progress
from cover_title import recording_title, remember_title
from cover_library import archive, delivery_media_lock, label, lookup, ordinary_recipe, sha
from render_resources import model_admission, protect_gateway
from auto_key import VERSION as KEY_VERSION, plan_cover, choose_key, valid_plan, guide_profile, speech_profile
from key_backing import backing_available, transposed_backing


BASE = Path.home() / ".local/share/hoshino-cover"
MEDIA = Path.home() / ".openclaw/media"
MIX_VERSION = "original-dynamics-2"
BALANCE_VERSION = "lead-clearance-1"


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def full_stems_cover(full, stop, total):
    if not all((full / name).is_file() for name in ("guide.wav", "back.wav")):
        return False
    try:
        lengths = [duration(full / name) for name in ("guide.wav", "back.wav")]
    except ValueError:
        return False
    return min(lengths) >= stop - .001 and all(abs(length-total) <= .15 for length in lengths)


def clip_full_stems(full, target, origin, stop, total):
    """Reuse both tracks of the same recording, with their shared time zero."""
    names = ("guide.wav", "back.wav")
    if full == target or not all((full / name).is_file() for name in names):
        return False
    if not full_stems_cover(full, stop, total):
        return False
    with tempfile.TemporaryDirectory(dir=target) as tmp:
        pending = Path(tmp)
        for name in names:
            ffmpeg(["-ss", origin, "-i", full / name, "-t", stop-origin,
                    "-c:a", "pcm_f32le", pending / name])
            check_length(pending / name, stop-origin, .002)
        # For a partial cache, install the missing track last. Both files
        # appearing together tells other workers that the pair is ready.
        for name in sorted(names, key=lambda n: not (target / n).exists()):
            (pending / name).replace(target / name)
    return True


def _range_file(stems, source):
    # Never accept a path from the index. Scope it to the same recording and
    # separator, without putting titles, service URLs or lyrics in the file.
    key = digest("stem-ranges-v1", source, os.environ.get("HOSHINO_SEPARATOR_URL"),
                 os.environ.get("HOSHINO_SEPARATOR_MODEL"))
    return stems.parent.parent / "stem-ranges" / key / "ranges.json"


def _read_ranges(path):
    try:
        if path.resolve(strict=True) != path or not path.is_file() or path.stat().st_size > 16384:
            return []
        rows = json.loads(path.read_bytes())
        if isinstance(rows, list):
            return [r for r in rows[:32] if isinstance(r, list) and len(r) == 4
                    and all(type(t) in (int, float) and math.isfinite(t) for t in r[:2])
                    and all(isinstance(h, str) and re.fullmatch(r"[0-9a-f]{64}", h) for h in r[2:])]
    except (OSError, ValueError, RuntimeError, OverflowError):
        pass
    return []


def _stem_hashes(folder):
    pair = [folder / name for name in ("guide.wav", "back.wav")]
    if any(p.resolve(strict=True) != p or not p.is_file() for p in pair):
        return None
    return [file_key(p) for p in pair]


def remember_preview(stems, source, origin, stop):
    """Register a new direct split only. Never chain trims of trims."""
    path = _range_file(stems, source)
    try:
        if path.parent.resolve() != path.parent or path.is_symlink():
            return
        pair = _stem_hashes(stems)
        if pair is None:
            return
        with lock_directory(path.parent):
            keep = [r for r in _read_ranges(path) if r[:2] != [origin, stop]]
            atomic_report(path, [[origin, stop, *pair], *keep[:31]])
    except (OSError, RuntimeError, ValueError):
        # The index is only an accelerator for future, shorter previews.
        pass


def clip_preview_stems(target, source, origin, stop, total):
    """Use a single complete matching pair covering the *padded* request."""
    if not 0 <= origin < stop <= total or (origin == 0 and stop == total):
        return False
    for begin, end, *hashes in _read_ranges(_range_file(target, source)):
        if not (0 <= begin <= origin and stop <= end <= total and end-begin > stop-origin):
            continue
        parent = target.parent / digest(source, begin, end)
        try:
            if (parent.resolve(strict=True) != parent or not parent.is_dir()
                    or (parent / ".lock").is_symlink()):
                continue
            with lock_directory(parent):
                if _stem_hashes(parent) == hashes and clip_full_stems(
                        parent, target, origin-begin, stop-begin, end-begin):
                    return True
        except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError):
            continue
    return False


def prepare_lines(source_key, rows, use_known_cues):
    scripts = Path(__file__).parent
    cues = json.loads((scripts / "phrase_cues.json").read_text(encoding="utf-8"))
    cue_map = cues.get(source_key, {}) if use_known_cues else {}
    sections = []
    for a, b, text in rows:
        parts = cue_map.get(text, [])
        if parts and a+parts[-1][0] < b:
            times = [a+offset for offset,_ in parts] + [b]
            sections.extend((times[i], times[i+1], part) for i,(_,part) in enumerate(parts))
        else:
            sections.append((a, b, text))
    known = json.loads((scripts / "readings.json").read_text(encoding="utf-8")).get(source_key, {})
    return sections, {words: known[words] for _, _, words in sections if words in known}


def cover_lyrics(base, media, song, attachment, total, source_key):
    corrected = base / "recipes" / source_key / "corrected.lrc"
    if not attachment and corrected.is_file():
        return timed_lines(corrected.read_text(encoding="utf-8-sig"), total)
    return lyrics_for(base, song, attachment, media / "inbound", total, recording_hash=source_key)


def trim_input(path, start):
    # Decode MP3 from its original time zero to retain encoder-delay and bit-reservoir history.
    if path.suffix.lower() == ".mp3":
        return ["-i", path, "-ss", start]
    return ["-ss", start, "-i", path]


def prepare_mix(work, guide_source, offset, dry, bed, start, seconds, lines, readings, auto, language,
                reserve_model, key_plan=None):
    from backing_balance import balance_backing
    from vocal_dynamics import apply_vocal_dynamics

    # Keep existing Japanese and conversion mix caches usable.
    mode = True if language == "ja" else (language or False)
    shift = [key_plan["vocalSemitones"], key_plan["backingSemitones"]] if key_plan else []
    folder = work / digest(MIX_VERSION, file_key(guide_source), offset, lines, readings, mode, *shift)[:24]
    folder.mkdir(exist_ok=True)
    vocal = folder / "vocal.wav"
    guide = folder / "reference.wav"
    dynamics_info = folder / "vocal.json"
    balance_info = folder / (BALANCE_VERSION + ".json")
    balanced = folder / (BALANCE_VERSION + ".wav")
    if not (vocal.is_file() and dynamics_info.is_file() and guide.is_file()):
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            ref = Path(tmp) / "guide.wav"
            ffmpeg([*trim_input(guide_source, max(0, offset)), "-t", seconds, "-ar", 44100,
                    "-c:a", "pcm_s24le", ref])
            check_length(ref, seconds, .03)
            marks = []
            if language:
                if reserve_model():
                    report_progress("mixing")
                from dynamics_marks import dynamics_marks
                marks = dynamics_marks(BASE, ref, dry, lines, start, seconds, readings, language)
            report = apply_vocal_dynamics(dry, ref, marks, vocal)
            ref.replace(guide)
            info = Path(tmp) / "vocal.json"
            info.write_text(json.dumps(report))
            info.replace(dynamics_info)
    report = {"diction": json.loads(dynamics_info.read_text())}
    if auto:
        if not (balanced.is_file() and balance_info.is_file()):
            measure = balance_backing(guide, bed, vocal, balanced)
            atomic_report(balance_info, measure)
        report["balance"] = json.loads(balance_info.read_text())
        bed = balanced
    return vocal, bed, report


def atomic_report(path, report):
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        pending = Path(tmp) / "report.json"
        pending.write_text(json.dumps(report))
        pending.replace(path)


def remember_rendered_range(job_id, result, start, seconds, key_plan=None):
    """Publish timing only for the exact export returned by this worker."""
    if not job_id or not re.fullmatch(r"[0-9a-f]{24}", job_id):
        return
    directory = BASE / "background" / "rendered-ranges"
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_report(directory / (job_id + ".json"),
                      {"cacheId": result.stem, "start": start, "seconds": round(seconds, 3),
                       **({"autoKey": key_plan} if key_plan else {})})
    except OSError:
        # A metadata write failure must not discard an otherwise valid MP3.
        print("未能保存实际选段，回执将沿用请求范围。", file=sys.stderr)


def encode_mix(master, output, seconds):
    fade = min(.2, seconds / 3)
    fades = f"afade=t=in:d={min(.03, fade)},afade=t=out:st={seconds-fade}:d={fade}"
    trim = 0.
    for _ in range(3):
        ffmpeg(["-i", master, "-af", f"{fades},volume={trim}dB", "-map_metadata", "-1",
                "-c:a", "libmp3lame", "-q:a", 2, output])
        args = [imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-i", str(output),
                "-af", "ebur128=peak=true:framelog=verbose", "-f", "null", "-"]
        log = subprocess.run(args, capture_output=True, check=True).stderr.decode(errors="replace")
        levels = re.findall(r"Peak:\s*([-\d.]+|-inf) dBFS", log)
        if not levels:
            raise ValueError("无法验证导出 MP3 的真峰值。")
        peak = float(levels[-1])
        if peak <= -1.0:
            return {"true_peak_dbtp": peak if math.isfinite(peak) else None, "export_trim_db": round(trim, 2)}
        trim -= peak + 1.3
    raise ValueError("MP3 导出后的峰值超过目标。")


def vocal_gain(path):
    args = [imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-i", str(path),
            "-af", "aresample=44100,aformat=channel_layouts=stereo,ebur128=framelog=verbose",
            "-f", "null", "-"]
    report = subprocess.run(args, capture_output=True, check=True).stderr.decode(errors="replace")
    values = re.findall(r"I:\s*([-\d.]+) LUFS", report)
    if not values:
        raise ValueError("未能测量人声音量。")
    return round(max(-24, min(24, -17.1 - float(values[-1]))), 1)


def prepared_key(plan, original, work):
    """Finalize both parts before tuning. Never deliver a transposed lead over the wrong bed."""
    if not valid_plan(plan):
        raise ValueError("人声和伴奏的移调设置不匹配。")
    step = plan["backingSemitones"]
    if not step:
        return plan, original
    try:
        return plan, transposed_backing(original, work / "back-shifted.wav", step)
    except (OSError, subprocess.SubprocessError, ValueError):
        # A codec can fail on the actual rate or layout even after a successful probe.
        safe = choose_key(plan["speechHz"], plan["guideHz"], False)
        return dict(safe, backingFallback=True), original


def saved_key(work, dry):
    try:
        evidence = json.loads((work / "auto-key.json").read_bytes())
        plan = evidence["plan"]
        if valid_plan(plan) and evidence["drySha256"] == sha(dry):
            return plan
    except (OSError, TypeError, KeyError, ValueError):
        pass
    return None


def make_cover(args):
    started = time.monotonic()
    report_progress("preparing")
    requested_voice = getattr(args, "voice", None)
    if requested_voice is not None and args.method != "fish":
        raise ValueError("指定 Fish 音色时请选择 Fish 翻唱。")
    voice_id = resolve_voice(requested_voice) if args.method == "fish" else None

    song, source = get_input_recording(BASE, MEDIA, args.song, args.audio, artist=getattr(args, "artist", None))
    source_key = file_key(source)
    title = recording_title(BASE, song, source)
    remember_title(BASE, os.environ.get(JOB_ENV), title)
    total = duration(source)
    # Optional operator-authored scores are scoped to the exact recording digest.
    recipe = BASE / "recipes" / source_key
    score = recipe / "score.json" if recipe else None
    preset = json.loads(score.read_text()) if score and score.is_file() and not args.lyrics else None
    rows = []
    def get_lines():
        return cover_lyrics(BASE, MEDIA, song, args.lyrics, total, source_key)
    start = args.start if args.start is not None else 0.
    if args.start is None and not args.full and args.method == "fish":
        if preset:
            start = preset["start"]
        else:
            rows = get_lines()
            start = max(0., rows[0][0]-.35)
    preview_seconds = args.seconds if args.seconds is not None else 45.
    if not args.full and args.start is None:
        start = min(start, max(0., total - preview_seconds))
    if not math.isfinite(start) or not 0 <= start < total:
        raise ValueError("起点应落在原曲时长范围内。")
    requested = total - start if args.full else preview_seconds
    if not math.isfinite(requested) or requested <= 0:
        raise ValueError("试听时长需要大于 0 秒。")
    seconds = min(requested, total - start)
    # Pre-recorded takes can only be used for their declared voice.
    use_score = (preset and args.method == "fish" and preset.get("voiceId") == voice_id and start >= preset["start"]-.0001
                 and start+seconds <= preset["end"]+.0001)
    use_dynamic = args.method == "fish" and not use_score
    ref = BASE / "voice.wav"
    selected = []
    readings = {}
    score_cues = {}
    language = "ja" if use_score else None
    origin, stop = start, start+seconds
    if use_score:
        dependencies = [score, recipe / "back.wav"]
        if "rendered_vocal" in preset:
            dependencies.append(recipe / preset["rendered_vocal"])
        else:
            takes = {item["source"] for item in preset["takes"]}
            dependencies.extend([recipe / "guide.wav", *(recipe / n for n in sorted(takes))])
        voice_key = digest(*map(file_key, dependencies))
    elif use_dynamic:
        rows = rows or get_lines()
        language = lyric_language(rows)
        selected = [r for r in rows if r[0] < stop and r[1] > start]
        if not selected:
            raise ValueError("这个时间段没有带时间戳的歌词，请指定有人声的选段。")
        origin = max(0., min(start, selected[0][0]-.40))
        stop = min(total, max(stop, min(selected[-1][1]+.24,selected[-1][0]+60.)))
        selected, readings = prepare_lines(source_key, selected, not args.lyrics)
        engine = "fish-zh-syllable-ctc-v3" if language == "zh" else "fish-jp-ctc-v3"
        if any(separate_phrase(a,b) for a,b in zip(selected, selected[1:])):
            engine += "-marked-breaks-v1"
        voice_key = digest(engine, selected, readings)
        if language == "ja" and not args.lyrics:
            from score_guide import find_cue
            for begin, end, words in selected:
                cue = find_cue(source_key, words)
                if cue and abs(cue["start"] - begin) <= .55:
                    score_cues[words] = cue
            if score_cues:
                voice_key = digest(voice_key, score_cues)
        from fish_lines import MODEL
        voice_key = digest(voice_key, voice_id, MODEL)
    else:
        voice_key = file_key(ref)
    # Reuse the source, stems and raw takes. A vocal tuned with the old
    # fixed pitch floor must not masquerade as an adaptive render.
    auto_key = use_dynamic or (use_score and "rendered_vocal" not in preset)
    shift_available = bool(auto_key and backing_available())
    if auto_key:
        voice_key = digest(voice_key, "adaptive-speech-pitch-v1", KEY_VERSION, shift_available)
    auto = args.backing_db is None
    validate_output(Path("cover.mp3"), 0, args.backing_trim_db if auto else args.backing_db)
    key = digest("cover-v1", source_key, start, seconds, voice_key)
    export_version = "mp3-tp1-" + BALANCE_VERSION if auto else "mp3-tp1"
    # Keep the original tuning, guide, and balance caches. Only the new
    # export recipe changes when the local voice finish is enabled.
    previous_export = export_version
    export_version = auto_polish.scheduled_export(previous_export, use_dynamic, BASE, language)
    polish_report = None
    previous_key = digest(MIX_VERSION, export_version, key, args.backing_db, args.backing_trim_db)
    export_id = digest(previous_key, song, title)[:24]
    result = MEDIA / "outbound/song-cover" / (export_id + ".mp3")
    legacy = ordinary_recipe(previous_key[:24])
    work = BASE / "cache" / "jobs" / key
    stems = BASE / "cache" / "stems" / digest(source_key, origin, stop)
    full_stems = stems.parent / digest(source_key, 0., total)
    receipt = work / (result.stem + ".json")
    route = ("fish-score" if use_score else "fish-phoneme") if args.method == "fish" else "bs-roformer-freevc"
    stem_request = conversion_request = False
    audit = None
    key_plan = None
    with lock_directory(work), model_admission(BASE) as reserve_model:
        identity = ordinary_recipe(result.stem)
        archived = lookup(BASE, "ordinary", identity)
        previous = archived or lookup(BASE, "ordinary", legacy)
        if previous and (not result.is_file() or sha(result) != sha(previous["mix"])):
            result.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=result.parent) as tmp:
                restored = Path(tmp) / "restored.mp3"
                shutil.copyfile(previous["mix"], restored)
                with delivery_media_lock(result):
                    restored.replace(result)
        reused = previous is not None or (result.is_file() and receipt.is_file())
        if auto_key and reused:
            if previous:
                saved = json.loads((previous["mix"].parent / "manifest.json").read_bytes())
                key_plan = saved.get("settings", {}).get("autoKey")
            elif receipt.is_file():
                key_plan = json.loads(receipt.read_bytes()).get("autoKey")
        if not reused:
            dry, backing = work / "sung.wav", work / "back.wav"
            if auto_key and dry.is_file():
                key_plan = saved_key(work, dry)
            needs_singing = not dry.is_file() or (auto_key and key_plan is None)
            tuned_bed = None
            if use_score:
                backing = recipe / "back.wav"
                partial_score = abs(start-preset["start"]) > .0001 or abs(start+seconds-preset["end"]) > .0001
                if partial_score:
                    if not (work / "back.wav").is_file():
                        ffmpeg(["-ss", start-preset["start"], "-i", backing, "-t", seconds,
                                "-c:a", "pcm_s24le", work / "back.pending.wav"])
                        (work / "back.pending.wav").replace(work / "back.wav")
                    backing = work / "back.wav"
                if needs_singing:
                    report_progress("tuning")
                    pending = work / "sung.pending.wav"
                    if "rendered_vocal" in preset:
                        ffmpeg(["-ss", start-preset["start"], "-i", recipe / preset["rendered_vocal"],
                                "-t", seconds, "-c:a", "pcm_s24le", pending])
                    else:
                        from phrase_cover import render
                        takes = [recipe / row["source"] for row in preset["takes"]
                                 if row["anchors"][0][1] < start+seconds and row["anchors"][-1][1] > start]
                        profile = speech_profile(list(dict.fromkeys(takes))[:3])
                        guide = guide_profile(recipe / "guide.wav", preset.get("guide_start", preset["start"]),
                                              start, seconds, [(start, start+seconds, "")])
                        key_plan, tuned_bed = prepared_key(choose_key(profile, guide, shift_available), backing, work)
                        render(score, recipe / "guide.wav", pending,
                               transpose_semitones=key_plan["vocalSemitones"])
                        if partial_score:
                            ffmpeg(["-ss", start-preset["start"], "-i", pending, "-t", seconds,
                                    "-c:a", "pcm_s24le", work / "trim.wav"])
                            (work / "trim.wav").replace(pending)
                    check_length(pending, seconds, .03)
                    if auto_key:
                        atomic_report(work / "auto-key.json", {"plan":key_plan, "drySha256":sha(pending)})
                    pending.replace(dry)
            elif needs_singing or not backing.is_file():
                vocals, bed = stems / "guide.wav", stems / "back.wav"
                with lock_directory(stems):
                    if (not (vocals.is_file() and bed.is_file())
                            and not clip_full_stems(full_stems, stems, origin, stop, total)
                            and not clip_preview_stems(stems, source_key, origin, stop, total)):
                        with tempfile.TemporaryDirectory(dir=stems) as tmp:
                            clip = Path(tmp) / "clip.wav"
                            ffmpeg(["-ss", origin, "-i", source, "-t", stop-origin, "-ar", 44100, "-ac", 2, clip])
                            print("正在进行云端分轨", file=sys.stderr, flush=True)
                            report_progress("separating")
                            from separation import separate
                            separate(clip, vocals, bed)
                            stem_request = True
                            if origin > 0. or stop < total:
                                remember_preview(stems, source_key, origin, stop)
                if not backing.is_file():
                    report_progress("preparing_backing")
                    ffmpeg([*trim_input(bed, start-origin), "-t", seconds, "-c:a", "pcm_s24le",
                            work / "back.pending.wav"])
                    (work / "back.pending.wav").replace(backing)
                if needs_singing:
                    if use_dynamic:
                        from sung_japanese import check_full_lyric_timing, sing
                        if args.full and start == 0.:
                            check_full_lyric_timing(vocals, origin, selected, stop)
                        reserve_model()
                        report_progress("tuning", 0, len(selected))
                        print("正在合成 Fish 念词并逐音素调音", file=sys.stderr, flush=True)
                        pending = work / "sung.pending.wav"
                        def select_key():
                            nonlocal key_plan, tuned_bed
                            from fish_lines import get_take
                            def primary(text):
                                return get_take(BASE, text, language, voice_id=voice_id)
                            choice, fresh = plan_cover(vocals, origin, start, seconds, selected,
                                                       primary, shift_available)
                            key_plan, tuned_bed = prepared_key(choice, backing, work)
                            return key_plan["vocalSemitones"], fresh
                        audit = sing(BASE, vocals, origin, selected, start, seconds, pending,
                                     readings=readings, language=language, progress=report_progress,
                                     voice_id=voice_id, score_cues=score_cues, resume_source=source_key,
                                     plan_key=select_key, prepare_dynamics=True)
                        check_length(pending, seconds, .03)
                        if not valid_plan(key_plan) or audit.get("transpose_semitones", 0) != key_plan["vocalSemitones"]:
                            raise ValueError("已生成的人声与选调记录不匹配。")
                        audit["autoKey"] = key_plan
                        atomic_report(work / "alignment.json", audit)
                        atomic_report(work / "auto-key.json", {"plan":key_plan, "drySha256":sha(pending)})
                        pending.replace(dry)
                    else:
                        report_progress("converting")
                        import freevc
                        freevc.CACHE = BASE / "cache"
                        freevc.convert_on_cpu(vocals, ref, dry)
                        conversion_request = True
            if use_dynamic and dry.is_file() and (work / "alignment.json").is_file():
                from line_resume import clear
                clear(work)
            report_progress("balancing" if export_version != previous_export else "mixing")
            result.parent.mkdir(parents=True, exist_ok=True)
            if auto_key:
                if not valid_plan(key_plan):
                    raise ValueError("无法核实当前人声的选调记录。")
                # On resume the vocal already has a fixed key. Failure to reproduce its
                # backing must stop the mix instead of silently resetting one stem.
                backing = tuned_bed or transposed_backing(backing, work / "back-shifted.wav",
                                                          key_plan["backingSemitones"])
            if use_score:
                from dynamics_marks import recipe_lines
                guide_source = recipe / "guide.wav"
                offset = start - preset.get("guide_start", preset["start"])
                score_rows = recipe_lines(preset, get_lines())
                selected, readings = prepare_lines(source_key, score_rows, not args.lyrics)
            else:
                guide_source = stems / "guide.wav"
                offset = start-origin
                if not guide_source.is_file() and (work / "guide.wav").is_file():
                    guide_source = work / "guide.wav"
            vocal, bed, measure = prepare_mix(work, guide_source, offset, dry, backing, start, seconds,
                                              selected, readings, auto, language, reserve_model, key_plan)
            if export_version != previous_export:
                vocal, polish_report = auto_polish.polish(
                    BASE, work, vocal, language, voice_id, start, seconds, reserve_model,
                    cues=selected, readings=readings)
                measure["polish"] = polish_report
                report_progress("mixing")
            elif use_dynamic:
                measure["polish"] = {"state": "unavailable" if auto_polish.enabled() else "disabled"}
            if key_plan:
                measure["autoKey"] = key_plan
            with tempfile.TemporaryDirectory(dir=result.parent) as tmp:
                tmp = Path(tmp)
                if auto:
                    # Match the reference level after matching variations in diction.
                    # Both tracks share the same gain; the trim changes their balance.
                    correction = measure["diction"]["residual_level_db"]
                    master = max(-18., min(18., correction or 0.))
                    # Do a common pre-attenuation for extreme positive manual trims.
                    master -= max(0., master+args.backing_trim_db-24.)
                    mix(vocal, bed, tmp / "mix.wav", master, backing_gain_db=master+args.backing_trim_db)
                else:
                    master = vocal_gain(vocal)
                    mix(vocal, bed, tmp / "mix.wav", master, backing_gain_db=args.backing_db)
                measure.update(mode="auto" if auto else "fixed", master_db=master,
                               backing_trim_db=args.backing_trim_db, fixed_backing_db=args.backing_db)
                report_progress("encoding")
                measure.update(encode_mix(tmp / "mix.wav", tmp / "mix.mp3", seconds))
                check_length(tmp / "mix.mp3", seconds, .12)
                if polish_report and polish_report["state"] == "fallback":
                    # Still deliver this successful render and keep it retrievable.
                    # A new order should be able to retry the optional finish.
                    export_version = previous_export + "-fallback"
                    fallback_id = digest(export_version, export_id, sha(tmp / "mix.mp3"))[:24]
                    result = result.with_name(fallback_id + ".mp3")
                    identity = ordinary_recipe(fallback_id)
                    receipt = work / (fallback_id + ".json")
                with delivery_media_lock(result):
                    (tmp / "mix.mp3").replace(result)
                atomic_report(receipt, measure)
        report_progress("verifying")
        actual = check_length(result, seconds, .12)
        voice = "FreeVC" if args.method == "freevc" else next(
            (v["name"] for v in voice_catalog() if v["id"] == voice_id), "Fish " + voice_id[:8])
        settings = dict(version=MIX_VERSION, export=export_version, sourceSha256=source_key,
                        songId=song,
                        start=start, seconds=seconds, method=args.method, voiceId=voice_id, vocalRecipe=voice_key,
                        backingDb=args.backing_db, backingTrimDb=args.backing_trim_db, cacheId=result.stem)
        if valid_plan(key_plan):
            settings["autoKey"] = key_plan
        if polish_report:
            settings["polish"] = polish_report
        filename = label(title, 120) + " - " + label(voice, 48) + "翻唱.mp3"
        if not archived:
            archive(BASE, "ordinary", identity, title, voice, start, seconds, {"mix": (result, filename)}, settings=settings)
        remember_rendered_range(os.environ.get(JOB_ENV), result, start, actual, key_plan)
    print(json.dumps(dict(route=route, fish_voice_id=voice_id, seconds=round(actual, 3), start=start, backing_db=args.backing_db,
                          finished_cache_hit=reused, separation_submitted=stem_request,
                          conversion_step_ran=conversion_request, alignment=audit, autoKey=key_plan,
                          mix=json.loads(receipt.read_text()) if receipt.is_file() else {},
                          elapsed_s=round(time.monotonic()-started, 2))))
    print("MEDIA:" + str(result))


def main():
    parser = argparse.ArgumentParser(description="用指定的 Fish 音色生成翻唱 MP3，未指定时使用配置的默认音色")
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--song")
    src.add_argument("--audio", type=Path)
    parser.add_argument("--artist", help="按网易云歌名搜索时限定歌手")
    parser.add_argument("--method", choices=["fish","freevc"], default="fish")
    parser.add_argument("--voice", help="Fish 音色别名、模型 ID 或模型链接，未指定时使用配置的默认音色")
    parser.add_argument("--lyrics", type=Path, help="已上传的 UTF-8 原文 LRC 歌词")
    parser.add_argument("--start", type=float)
    length = parser.add_mutually_exclusive_group()
    length.add_argument("--seconds", type=float)
    length.add_argument("--full", action="store_true")
    backing = parser.add_mutually_exclusive_group()
    backing.add_argument("--backing-db", type=float, help="手动指定伴奏固定增益（dB）")
    backing.add_argument("--backing-trim-db", type=float, default=0., help="在自动配平基础上微调伴奏（dB）")
    args = parser.parse_args()
    try:
        protect_gateway()
        make_cover(args)
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
