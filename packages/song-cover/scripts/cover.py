"""Cloud song cover pipeline. The local machine only decodes, trims and mixes."""
from __future__ import annotations

import contextlib
import hashlib
import math
import os
import re
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import imageio_ffmpeg
import soundfile as sf


CACHE = Path.home() / ".local/share/hoshino-cover/cache"


def parse_song_id(text: str) -> str:
    text = text.strip()
    if re.fullmatch(r"[1-9][0-9]{0,14}", text):
        return text
    url = urlsplit(text)
    if url.scheme in {"http", "https"} and url.hostname in {"music.163.com", "y.music.163.com"}:
        route = url.fragment.lstrip("/") if url.fragment else url.path.lstrip("/") + "?" + url.query
        path, _, query = route.partition("?")
        if path.rstrip("/") in {"song", "m/song"}:
            candidate = parse_qs(query).get("id", [""])[0]
            if re.fullmatch(r"[1-9][0-9]{0,14}", candidate):
                return candidate
    raise ValueError("请输入网易云歌曲 ID、官方歌曲链接，或选择本地歌曲文件。")


def file_key(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


@contextlib.contextmanager
def lock_directory(directory: Path):
    """OS lock automatically released on disconnect or process exit."""
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("a+b") as lock:
        lock.seek(0, 2)
        if not lock.tell():
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("另一个任务正在处理同一份音频，请在它结束后重试。") from None
        yield


def ffmpeg(args):
    command = [imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *map(str, args)]
    subprocess.run(command, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def duration(path: Path) -> float:
    try:
        report = sf.info(str(path))
        value = report.frames / report.samplerate
    except (OSError, RuntimeError, ZeroDivisionError):
        raise ValueError(f"无法读取音频 {path.name}") from None
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"空音频 {path.name}")
    return value


def check_length(path: Path, expected: float, tolerance=0.65):
    actual = duration(path)
    if abs(actual - expected) > tolerance:
        raise ValueError(f"{path.name} 实长 {actual:.2f} 秒，预期 {expected:.2f} 秒。请检查云端结果是否完整。")
    return actual


def validate_output(output: Path, gain_db: float, backing_gain_db: float = 0.0):
    if output.suffix.lower() not in {".mp3", ".wav"}:
        raise ValueError("输出文件请选择 MP3 或 WAV。")
    if not math.isfinite(gain_db) or abs(gain_db) > 24:
        raise ValueError("主唱增益应在 -24 到 +24 dB 之间。")
    if not math.isfinite(backing_gain_db) or abs(backing_gain_db) > 24:
        raise ValueError("伴奏增益应在 -24 到 +24 dB 之间。")


def mix(vocal: Path, backing: Path, target: Path, gain_db: float = 0.0, *, backing_gain_db: float = 0.0):
    validate_output(target, gain_db, backing_gain_db)
    if target.resolve() in {vocal.resolve(), backing.resolve()}:
        raise ValueError("请选择与输入文件不同的输出文件。")
    seconds = duration(backing)
    check_length(vocal, seconds)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        result = Path(tmp) / ("mix" + target.suffix.lower())
        # Keep the accompaniment stereo and compensate for limiter latency.
        graph = (f"[0:a]aresample=44100,aformat=channel_layouts=stereo,volume={backing_gain_db}dB[a];"
                 f"[1:a]aresample=44100,aformat=channel_layouts=stereo,volume={gain_db}dB,apad[v];"
                 "[a][v]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.97:level=0:latency=1")
        codec = ["-c:a", "libmp3lame", "-q:a", "2"] if result.suffix == ".mp3" else ["-c:a", "pcm_s16le"]
        ffmpeg(["-i", backing, "-i", vocal, "-filter_complex", graph, "-map_metadata", "-1", *codec, result])
        check_length(result, seconds, 0.12)
        os.replace(result, target)
