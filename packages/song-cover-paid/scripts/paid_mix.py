"""Offline Fish cover mix with the original vocal as the timing and dynamics guide."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unicodedata

import numpy as np


RATE = 44100
HOP = int(0.005 * RATE)
WINDOW = int(0.025 * RATE)
MIX_VERSION = "fish-web-split-vc-envelope-v3"


def ffmpeg(*args):
    exe = shutil.which("ffmpeg")
    if not exe:
        from imageio_ffmpeg import get_ffmpeg_exe
        exe = get_ffmpeg_exe()
    subprocess.run([exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                    *map(str, args)], stdin=subprocess.DEVNULL, check=True)


def safe_label(value, max_bytes):
    text = unicodedata.normalize("NFC", value)
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", text)
    text = "".join(c for c in text if unicodedata.category(c) != "Cf")
    text = text.encode("utf-8")[:max_bytes].decode("utf-8", "ignore").strip(" .")
    if not text:
        raise ValueError("曲名或音色名为空。")
    if re.match(r"^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", text, re.I):
        text = "_" + text
    return text


def voice_levels(audio):
    """Measure centered 25 ms frames, giving presence more weight than bass rumble."""
    centers = np.arange(0, len(audio), HOP)
    window = np.hanning(WINDOW).astype(np.float32)
    frequencies = np.fft.rfftfreq(WINDOW, 1 / RATE)
    weights = np.interp(frequencies, [0, 70, 155, 350, 800, 1600, 3200, 6500, 12000, RATE / 2],
                        [0, .04, .35, .9, 1, 1.2, 2.2, 2.4, 1.5, .5])
    normalization = 2.0 / (WINDOW * np.sum(window * window))
    levels = np.empty(len(centers))
    half = WINDOW // 2
    for start in range(0, len(centers), 512):
        chunk = centers[start:start + 512]
        left, right = int(chunk[0]) - half, int(chunk[-1]) - half + WINDOW
        samples = np.pad(audio[max(0, left):min(len(audio), right)],
                         (max(0, -left), max(0, right - len(audio))))
        frames = np.lib.stride_tricks.sliding_window_view(samples, WINDOW)[::HOP]
        spectrum = np.fft.rfft(frames * window, axis=1)
        energy = np.sum(np.abs(spectrum) ** 2 * weights, axis=1) * normalization
        levels[start:start + len(chunk)] = 10 * np.log10(np.maximum(energy, 1e-12))
    return levels


def smooth_levels(levels, frames):
    radius = frames // 2
    kernel = np.hanning(frames + 2)[1:-1]
    return np.convolve(np.pad(levels, (radius, radius), mode="edge"), kernel / kernel.sum(), "valid")


def onset_lag(reference, take):
    """Move the take only if independent phrases agree on a meaningful fixed delay."""
    span, search = 300, 16  # 1.5 s windows, search up to 80 ms
    count = min(len(reference), len(take))
    if count < span + 2 * search:
        return 0
    # Relative dB slopes emphasize syllable attacks without matching the singers' harmonics.
    def edges(envelope):
        floor = np.percentile(envelope, 90) - 38
        curve = smooth_levels(np.maximum(envelope, floor), 5)
        return np.clip(curve[3:] - curve[:-3], -8, 12)
    ref, cur = edges(reference), edges(take)
    votes = []
    for lo in range(search, min(len(ref), len(cur)) - span - search + 1, span):
        target = ref[lo:lo + span]
        if np.std(target) < 0.8:
            continue
        target = target - np.mean(target)
        candidates = np.lib.stride_tricks.sliding_window_view(cur[lo-search:lo+span+search], span)
        centered = candidates - np.mean(candidates, axis=1, keepdims=True)
        scores = (centered @ target) / np.maximum(np.linalg.norm(centered, axis=1) * np.linalg.norm(target), 1e-9)
        best = int(np.argmax(scores))
        if scores[best] >= 0.55:
            votes.append(best - search if scores[best] - scores[search] > 0.07 else 0)
    if len(votes) < 2:
        return 0
    lag = round(float(np.median(votes)))
    if abs(lag) < 3 or np.count_nonzero(np.abs(np.asarray(votes) - lag) <= 2) < 0.75 * len(votes):
        return 0
    return lag


def vocal_gain(reference, measured):
    """Share a gain baseline across syllables and avoid amplifying missing or unvoiced audio."""
    ref_power, take_power = 10 ** (reference / 10), 10 ** (measured / 10)
    def window_levels(power, frames):
        return 10 * np.log10(np.maximum(smooth_levels(power, frames), 1e-12))
    # Average power before dividing. A brief consonant, dropout or a difference
    # in formants must not set the gain for the vowel that immediately follows.
    ref_word, take_word = window_levels(ref_power, 31), window_levels(take_power, 31)
    phrase = window_levels(ref_power, 135) - window_levels(take_power, 135)
    word = ref_word - take_word
    detail = window_levels(ref_power, 9) - window_levels(take_power, 9)
    target = phrase + .83 * np.clip(word - phrase, -12, 12) + .18 * np.clip(detail - word, -6, 6)
    take_top = np.percentile(take_word, 95)
    active = (take_word > max(take_top - 24, -65)) & (ref_word > max(np.percentile(ref_word, 95) - 24, -65))
    base = np.clip(np.median(word[active]), -16, 16) if np.any(active) else 0.
    # Permit boosts on a quiet sung line, but no extra lift for near-silence.
    confidence = np.clip((take_word - max(take_top - 38, -74)) / 15, 0, 1)
    target = np.clip(target - 1.0, -30, base + 13 * confidence)
    correction = smooth_levels(target, 7)
    for i in range(1, len(correction)):
        correction[i] = max(correction[i - 1] - .56, min(correction[i - 1] + .44, correction[i]))
    return 10 ** (correction / 20)


def limit_vocal_peaks(output, ceiling=.92):
    """Limit isolated peaks locally, keeping the gain of distant phrases intact."""
    blocks = np.arange(0, len(output), HOP)
    peaks = np.empty(len(blocks))
    for start in range(0, len(blocks), 800):
        boundaries = blocks[start:start + 800]
        audio = output[boundaries[0]:boundaries[-1] + HOP]
        peaks[start:start + len(boundaries)] = np.maximum.reduceat(np.abs(audio), boundaries - boundaries[0])
    if np.max(peaks) <= ceiling:
        return
    limits = np.minimum(0, 20 * np.log10(ceiling / np.maximum(peaks, 1e-12)))
    # Both endpoints of each interpolation interval must respect its peak.
    nodes = np.minimum(np.r_[limits[0], limits], np.r_[limits, limits[-1]])
    for i in range(len(nodes) - 2, -1, -1):
        nodes[i] = min(nodes[i], nodes[i + 1] + 2.3)
    for i in range(1, len(nodes)):
        nodes[i] = min(nodes[i], nodes[i - 1] + .48)
    positions = np.arange(len(nodes)) * HOP
    for start in range(0, len(output), 4 * RATE):
        stop = min(len(output), start + 4 * RATE)
        output[start:stop] *= 10 ** (np.interp(np.arange(start, stop), positions, nodes) / 20)


def apply_envelope(original_pcm, converted_pcm, output_pcm):
    """Match vocal phrase and syllable dynamics without changing the aligned Fish pitch."""
    if not original_pcm.stat().st_size or not converted_pcm.stat().st_size:
        raise ValueError("Fish 返回了空的人声轨。")
    original = np.memmap(original_pcm, dtype="<f4", mode="r")
    converted = np.memmap(converted_pcm, dtype="<f4", mode="r")
    count = len(original)
    reference, current = voice_levels(original), voice_levels(converted)
    lag = onset_lag(reference, current)
    times = np.arange(len(reference))
    measured = np.interp(times + lag, np.arange(len(current)), current, left=-120, right=-120)
    gain = vocal_gain(reference, measured)
    frame_times = times * HOP
    shift = lag * HOP
    chunk = 4 * RATE
    output = np.memmap(output_pcm, dtype="<f4", mode="w+", shape=(count,))
    for start in range(0, count, chunk):
        stop = min(count, start + chunk)
        left, right = max(start, -shift), min(stop, len(converted) - shift)
        if right > left:
            scale = np.interp(np.arange(left, right), frame_times, gain)
            output[left:right] = converted[left + shift:right + shift] * scale
    limit_vocal_peaks(output)
    output.flush()


def input_audio(source):
    return ["-protocol_whitelist", "file,pipe", "-i", source]


def export_stem(source, target):
    # Fish downloads are MP3s. Preserve each original stream byte for byte.
    if source.suffix.lower() == ".mp3":
        shutil.copyfile(source, target)
    else:
        ffmpeg(*input_audio(source), "-map", "0:a:0", "-c:a", "libmp3lame", "-b:a", "320k", target)


def export_stereo_mix(backing, mono_vocal, target, encoding):
    # The reference was downmixed to mono at equal power. Pan that vocal back
    # to centre and retain the instrumental's original left/right image.
    graph = (
        "[0:a:0]aformat=channel_layouts=stereo,volume=-4.5dB[bed];"
        "[1:a:0]pan=stereo|FL=0.70710678*c0|FR=0.70710678*c0[voice];"
        "[bed][voice]amix=inputs=2:duration=first:normalize=0,"
        "volume=-2dB,alimiter=limit=0.86:attack=5:release=70:level=0:latency=1[mix]"
    )
    ffmpeg(*input_audio(backing), *input_audio(mono_vocal), "-filter_complex", graph,
           "-map", "[mix]", *encoding, target)


def paid_filenames(song_title, voice_name, louder):
    title, voice = safe_label(song_title, 120), safe_label(voice_name, 52)
    variant = "-人声加大" if louder else ""
    names = {"original_vocal": f"{title}-原曲人声.mp3", "backing": f"{title}-原曲伴奏.mp3",
             "vocal": f"{title}-{voice}人声{variant}.mp3", "mix": f"{title}-{voice}混合{variant}.mp3"}
    if len(set(names.values())) != len(names):
        raise ValueError("音色名称与分轨名称冲突。")
    return names


def mix_stems(original_vocal, converted_vocal, backing, output_dir, *, song_title,
              voice_name="Fish", louder=False):
    """Return original_vocal, backing, vocal, mix paths after all four exports succeed."""
    sources = [Path(p).resolve(strict=True) for p in (original_vocal, converted_vocal, backing)]
    names = paid_filenames(song_title, voice_name, louder)
    key = hashlib.sha256(json.dumps([MIX_VERSION, names, [p.suffix.lower() for p in sources]],
                                    ensure_ascii=False).encode())
    for source in sources:
        with source.open("rb") as stream:
            key.update(hashlib.file_digest(stream, "sha256").digest())
    root = Path(output_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    dest = root / key.hexdigest()
    paths = {role: dest / name for role, name in names.items()}
    if dest.exists():
        if all(p.is_file() and p.stat().st_size for p in paths.values()):
            return paths
        raise ValueError("付费翻唱的本地导出目录不完整。")
    original, converted, bed = sources
    with tempfile.TemporaryDirectory(dir=root) as staging:
        scratch = Path(staging)
        publish = scratch / "export"
        publish.mkdir()
        ref, take, pcm = (scratch / name for name in ("original.f32", "converted.f32", "adjusted.f32"))
        for source, target in ((original, ref), (converted, take)):
            ffmpeg(*input_audio(source), "-map", "0:a:0", "-f", "f32le", "-ac", "1", "-ar", RATE, target)
        apply_envelope(ref, take, pcm)
        wave = scratch / "envelope.wav"
        ffmpeg("-f", "f32le", "-ar", RATE, "-ac", "1", "-i", pcm, "-c:a", "pcm_s16le", wave)
        if louder:
            boosted = scratch / "louder.wav"
            ffmpeg("-i", wave, "-af", "volume=6dB,alimiter=limit=0.95:level=disabled:latency=1",
                   "-c:a", "pcm_s16le", boosted)
            wave = boosted
        encoding = ["-c:a", "libmp3lame", "-b:a", "192k", "-ar", RATE]
        ffmpeg("-i", wave, *encoding, "-ac", "1", publish / names["vocal"])
        export_stereo_mix(bed, wave, publish / names["mix"], encoding)
        export_stem(original, publish / names["original_vocal"])
        export_stem(bed, publish / names["backing"])
        try:
            os.rename(publish, dest)
        except OSError:
            if not all(p.is_file() and p.stat().st_size for p in paths.values()):
                raise
    return paths


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="对 Fish 分轨和换声结果应用响度包络并混音")
    for arg in ("original_vocal", "converted_vocal", "backing", "output_dir"):
        parser.add_argument(arg, type=Path)
    parser.add_argument("--song-title", required=True)
    parser.add_argument("--voice-name", default="Fish")
    parser.add_argument("--louder", action="store_true")
    print(json.dumps(mix_stems(**vars(parser.parse_args())), ensure_ascii=False, default=str))
