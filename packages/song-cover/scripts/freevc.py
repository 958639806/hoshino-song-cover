"""Hosted FreeVC conversion and non-neural pitch restoration with Praat."""
import base64
import hashlib
import os
import tempfile
import uuid
from pathlib import Path
from urllib.parse import quote, urlsplit

import numpy as np
import parselmouth as pm
import requests
import soundfile as sf
from parselmouth.praat import call

from cover import CACHE, ffmpeg, file_key


SPACE = os.environ.get("HOSHINO_FREEVC_URL", "").rstrip("/")
RATE = 44100
OVERLAP = RATE // 8


def audio_field(path):
    content = base64.b64encode(path.read_bytes()).decode("ascii")
    return {"name": path.name, "data": "data:audio/wav;base64," + content, "is_file": False}


def cloud_vocal(source, ref, destination):
    if urlsplit(SPACE).scheme != "https" or not urlsplit(SPACE).hostname:
        raise ValueError("请配置受信任的 HTTPS FreeVC 服务 HOSHINO_FREEVC_URL。")
    payload = {"fn_index": 1, "data": ["FreeVC (24kHz)", audio_field(source), audio_field(ref)],
               "session_hash": uuid.uuid4().hex[:12]}
    result = requests.post(SPACE + "/api/predict", json=payload, timeout=(15, 600))
    result.raise_for_status()
    outputs = result.json().get("data")
    if not outputs or not isinstance(outputs[0], dict):
        raise RuntimeError("云端 FreeVC 没有返回音频。")
    item = outputs[0]
    if item.get("data"):
        data = base64.b64decode(item["data"].split(",", 1)[-1], validate=True)
    else:
        audio = requests.get(SPACE + "/file=" + quote(item["name"]), timeout=(12, 120))
        audio.raise_for_status()
        data = audio.content
    destination.write_bytes(data)


def restore_pitch(original, changed_path):
    audio, rate = sf.read(changed_path, always_2d=True)
    changed = pm.Sound(audio.mean(axis=1), sampling_frequency=rate)
    if rate != RATE:
        changed = changed.resample(RATE)
    if abs(changed.n_samples - len(original)) > RATE // 4:
        raise RuntimeError("云端 FreeVC 人声时长异常。")
    guide = pm.Sound(original, sampling_frequency=RATE).to_pitch(
        time_step=.005, pitch_floor=85, pitch_ceiling=1000)
    if np.any(guide.selected_array["frequency"] > 0):
        manipulation = call(changed, "To Manipulation", .005, 65, 900)
        call([call(guide, "Down to PitchTier"), manipulation], "Replace pitch tier")
        changed = call(manipulation, "Get resynthesis (overlap-add)")
    wave = changed.values[0, :len(original)]
    if not np.isfinite(wave).all():
        raise RuntimeError("FreeVC 返回了无效音频。")
    return np.pad(wave, (0, len(original) - len(wave)))


def convert_on_cpu(vocals, reference, dest):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    cache = CACHE / "freevc-pitch-v1"
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as folder:
        tmp = Path(folder)
        ref, src = tmp / "reference.wav", tmp / "source.wav"
        ffmpeg(["-i", reference, "-t", 25, "-ac", 1, "-ar", 16000, ref])
        ffmpeg(["-i", vocals, "-ac", 1, "-ar", RATE, "-c:a", "pcm_s24le", src])
        guide, _ = sf.read(src)
        result = np.zeros(len(guide))
        ref_hash = file_key(ref).encode()
        for start in range(0, len(guide), 60 * RATE):
            end = min(start + 60 * RATE, len(guide))
            lo, hi = max(0, start - OVERLAP), min(len(guide), end + OVERLAP)
            portion = guide[lo:hi]
            digest = hashlib.sha256(ref_hash)
            digest.update(portion)
            saved = cache / (digest.hexdigest() + ".wav")
            if not saved.is_file():
                sf.write(tmp / "guide.wav", portion, RATE, subtype="PCM_24")
                ffmpeg(["-i", tmp / "guide.wav", "-ac", 1, "-ar", 16000, tmp / "segment.wav"])
                cloud_vocal(tmp / "segment.wav", ref, tmp / "cloud.wav")
                restored = restore_pitch(portion, tmp / "cloud.wav")
                with tempfile.NamedTemporaryFile(dir=cache, suffix=".wav", delete=False) as f:
                    pending = Path(f.name)
                try:
                    sf.write(pending, restored, RATE, subtype="FLOAT")
                    os.replace(pending, saved)
                finally:
                    pending.unlink(missing_ok=True)
            chunk, sr = sf.read(saved)
            if sr != RATE or len(chunk) != hi - lo:
                raise ValueError("FreeVC 分段缓存损坏。")
            if lo < start:
                n = min(len(chunk), 2 * OVERLAP)
                chunk[:n] *= np.linspace(0, 1, n)
            if end < hi:
                n = hi - (end - OVERLAP)
                chunk[-n:] *= np.linspace(1, 0, n)
            result[lo:hi] += chunk
        sf.write(tmp / "out.wav", result / max(1, abs(result).max() / .98), RATE, subtype="PCM_24")
        os.replace(tmp / "out.wav", dest)
