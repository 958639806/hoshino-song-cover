"""Transpose a backing stem without changing its sample clock or stereo image."""
from functools import lru_cache
import os
from pathlib import Path
import subprocess
import tempfile

import imageio_ffmpeg
import numpy as np
import soundfile as sf


def _run(binary, *args, **kwargs):
    return subprocess.run(
        [binary, "-nostdin", "-hide_banner", "-loglevel", "error", "-filter_threads", "1", *args],
        check=True, stderr=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        **kwargs)


def _filter(semitones):
    ratio = 2 ** (semitones / 12)
    # The longer window stabilizes the pitch of sustained instruments and
    # bass notes. Keep transient detection and process the stereo pair jointly.
    return f"rubberband=tempo=1:pitch={ratio:.12f}:pitchq=quality:channels=together:window=long"


@lru_cache(maxsize=32)
def _latency(binary, rate, channels, semitones):
    # Rubber Band's live pitch shifter advances upward shifts and delays
    # downward shifts. Measure this build at the actual rate, outside the song.
    hop = round(rate * .12)
    probe = np.zeros((6 * hop, channels), dtype="<f4")
    burst = np.random.default_rng(58).uniform(-.85, .85, (round(rate * .002), 1))
    for offset in (hop, 3 * hop, 5 * hop):
        probe[offset:offset + len(burst)] = burst
    result = _run(binary, "-f", "f32le", "-ar", str(rate), "-ac", str(channels),
                  "-i", "pipe:0", "-af", _filter(semitones), "-f", "f32le", "pipe:1",
                  input=probe.tobytes(), stdout=subprocess.PIPE, timeout=8)
    output = np.frombuffer(result.stdout, dtype="<f4").reshape(-1, channels)

    def center(segment):
        energy = np.cumsum(np.sum(segment.astype(float)**2, axis=1))
        if not len(energy) or not np.isfinite(energy[-1]) or energy[-1] < .01:
            raise ValueError("伴奏移调校准未检测到有效信号。")
        return np.searchsorted(energy, energy[-1] / 2)

    offsets = [center(output[i:i + 2 * hop]) - center(probe[i:i + 2 * hop])
               for i in (0, 2 * hop, 4 * hop)]
    if max(abs(n) for n in offsets) > .05 * rate or np.ptp(offsets) > .01 * rate:
        raise ValueError("伴奏移调校准未通过节奏检查。")
    return int(np.median(offsets))


@lru_cache(maxsize=1)
def _backend():
    candidates = []
    try:
        candidates.append(imageio_ffmpeg.get_ffmpeg_exe())
    except (OSError, RuntimeError):
        pass
    # A bundled Linux binary can lack librubberband even when the system
    # FFmpeg has it. Never install a codec or a second runtime here.
    if os.name == "posix" and Path("/usr/bin/ffmpeg").is_file():
        candidates.append("/usr/bin/ffmpeg")
    for binary in dict.fromkeys(candidates):
        try:
            _latency(binary, 44100, 2, -3)
            return binary
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
    return None


def backing_available() -> bool:
    """Allow non-octave shifts only when the installed filter works."""
    return _backend() is not None


def transposed_backing(source: Path, target: Path, semitones: int) -> Path:
    """Publish a frame-exact WAV. Octave changes belong to the singer only."""
    if type(semitones) is not int or not -6 <= semitones <= 6:
        raise ValueError("伴奏移调须为 -6 至 6 的整数半音。")
    if not semitones:
        return source
    if (target.suffix.lower() != ".wav" or target.is_symlink() or source.resolve() == target.resolve()
            or (target.exists() and target.samefile(source))):
        raise ValueError("伴奏移调需要独立的 WAV 输出文件。")
    info = sf.info(str(source))
    rate, channels, frames = info.samplerate, info.channels, info.frames
    if channels not in (1, 2) or not 8000 <= rate <= 192000 or frames <= 0:
        raise ValueError("伴奏应为有效的单声道或立体声音轨。")
    binary = _backend()
    if not binary:
        raise ValueError("当前环境没有可用的保速伴奏移调器。")
    try:
        # Pad both ends before processing so compensating the measured
        # offset cannot cut off the first attack or move the last beat.
        pad = round(rate * .25)
        first = pad + _latency(binary, rate, channels, semitones)
        effects = (f"adelay={pad}S:all=1,apad=pad_len={pad},{_filter(semitones)},"
                   f"atrim=start_sample={first}:end_sample={first + frames},asetpts=PTS-STARTPTS")
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            stage = Path(tmp) / "shifted.wav"
            _run(binary, "-protocol_whitelist", "file", "-i", str(source.resolve()),
                 "-map", "0:a:0", "-map_metadata", "-1", "-af", effects, "-c:a", "pcm_f32le",
                 str(stage), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                 timeout=max(30, 2 * frames / rate))
            with sf.SoundFile(stage) as audio:
                if (audio.samplerate, audio.channels, len(audio)) != (rate, channels, frames):
                    raise ValueError("移调后的伴奏长度或声道与原始音轨不符。")
                for block in audio.blocks(blocksize=65536, dtype="float32"):
                    if not np.isfinite(block).all():
                        raise ValueError("移调后的伴奏包含无效采样。")
            stage.replace(target)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("伴奏保速移调失败，未替换原有音频。") from exc
    return target
