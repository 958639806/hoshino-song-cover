"""Original timed lyrics and reusable, neutrally spoken Fish takes."""
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

import requests

from cover import duration, ffmpeg, lock_directory
from cover_voices import DEFAULT_VOICE


VOICE = DEFAULT_VOICE
# Fish can charge for an unrecognized or missing header. Do not inherit
# model choices from another application that shares the gateway environment.
MODEL = "s3-pro-free"
DIRECTION = "calm, steady pitch, clear Japanese, even timing"
MANDARIN_DIRECTION = "calm, clear Mandarin Chinese, steady speaking pitch, even timing"
MANDARIN_LOW_REGISTER_DIRECTION = (
    "calm Mandarin Chinese, low steady register, read each syllable clearly, "
    "keep the original text and avoid extra pauses"
)
STAMP = re.compile(r"\[(\d+):(\d{1,2})(?:[.:](\d{1,3}))?\]")
CREDIT = re.compile(
    r"^\s*(?:作[词詞曲]|作[词詞]\s*[/・、&\s]+作曲|编曲|編曲|制作人|製作|歌手|翻[唱訳]|歌|演唱|"
    r"歌[词詞]|lyric\w*|music|vocal\w*|arrang\w*)\s*(?:[:：]|by\b)", re.I)
RIGHTS_NOTICE = re.compile(r"^[【（(\[]?\s*(?:本(?:音乐|音樂|歌曲|作品)|未经|未經).*(?:授[权權]|許可|许可|翻[录錄唱])")


def lyric_language(rows):
    text = "".join(words for _, _, words in rows)
    if re.search(r"[ぁ-ゖァ-ヺ]", text):
        return "ja"
    if re.search(r"[\u3400-\u9fff]", text):
        return "zh"
    raise ValueError("当前支持普通话和日语，请提供与录音匹配的原文 LRC。")


def separate_phrase(left, right):
    # A timed blank ended the first phrase. Split only when both recognition
    # margins fit inside the break (240 ms for release, 400 ms for pickup).
    return left[1] + .24 < right[0] - .40


def timed_lines(text, total, *, recording_hash=None):
    offsets = re.findall(r"\[offset:\s*([+-]?\d+)\s*\]", text, re.I)
    offset = int(offsets[-1]) / 1000 if offsets else 0
    points = {}
    for raw in text.splitlines():
        stamps = list(STAMP.finditer(raw))
        if not stamps:
            continue
        words = raw[stamps[-1].end():].strip()
        if CREDIT.match(words) or RIGHTS_NOTICE.match(words) or not re.search(r"[\wぁ-ヿ一-龯]", words):
            words = ""
        for stamp in stamps:
            minutes, seconds, fraction = stamp.groups()
            t = max(0, 60 * int(minutes) + int(seconds) + float("0." + (fraction or "0")) - offset)
            if t < total and (t not in points or not points[t]):
                points[t] = words
    times = sorted(points)
    rows = [(t, end, points[t]) for t, end in zip(times, times[1:] + [total]) if points[t]]
    if not rows:
        raise ValueError("找不到带时间戳的原文歌词，请提供与此录音匹配的 LRC。")
    lyric_language(rows)
    return rows


def lyrics_for(base, song, attachment, inbound, total, *, recording_hash=None):
    if attachment:
        path = attachment.resolve(strict=True)
        if not path.is_relative_to(inbound.resolve()) or not path.is_file():
            raise ValueError("歌词请选择本次上传的 LRC 附件。")
        return timed_lines(path.read_text(encoding="utf-8-sig"), total)
    if not song:
        raise ValueError("请同时上传原文 LRC 歌词，或提供网易云歌曲链接。")
    cache = base / "downloads" / song / "original.lrc"
    if cache.is_file():
        return timed_lines(cache.read_text(encoding="utf8"), total, recording_hash=recording_hash)
    resp = requests.get("https://music.163.com/api/song/lyric", params={"id": song, "lv": -1},
                        headers={"Referer": "https://music.163.com/"}, timeout=(10, 25))
    resp.raise_for_status()
    lyric = (resp.json().get("lrc") or {}).get("lyric", "")
    rows = timed_lines(lyric, total, recording_hash=recording_hash)
    with tempfile.TemporaryDirectory(dir=cache.parent) as tmp:
        p = Path(tmp) / "original.lrc"
        p.write_text(lyric, encoding="utf8")
        p.replace(cache)
    return rows


def get_take(base, words, language="ja", *, voice_id=DEFAULT_VOICE, direction=None, cache_only=False):
    direction = direction or (MANDARIN_DIRECTION if language == "zh" else DIRECTION)
    identity = json.dumps([MODEL, voice_id, direction, words], ensure_ascii=False).encode()
    folder = base / "cache/fish-takes" / hashlib.sha256(identity).hexdigest()
    out = folder / "speech.wav"
    if cache_only:
        if out.is_file():
            return out, False
        raise FileNotFoundError("已通过校验的 Fish 念词缓存不可用。")
    with lock_directory(folder):
        if out.is_file():
            return out, False
        key = os.environ.get("FISH_API_KEY", "").strip()
        if not key:
            raise ValueError("未配置 Fish API 凭据，无法生成新的念词。")
        if MODEL != "s3-pro-free":
            raise ValueError("本插件只允许使用 Fish 免费念词模型，已停止请求。")
        try:
            response = requests.post("https://api.fish.audio/v1/tts",
                                     headers={"Authorization": "Bearer " + key, "model": MODEL},
                                     json={"text": f"[{direction}] {words}", "reference_id": voice_id,
                                           "format": "mp3"}, allow_redirects=False, timeout=(12, 150))
        except requests.RequestException:
            raise RuntimeError("Fish 念词请求连接失败。") from None
        if response.status_code == 429:
            raise RuntimeError("Fish 免费念词暂时限流，请稍后重试。")
        if response.status_code == 402:
            raise RuntimeError("Fish 免费念词请求被拒绝，已停止，未切换到计费模型。")
        if response.status_code == 401:
            raise RuntimeError("Fish API 凭据不可用，请检查念词服务配置。")
        if response.status_code in (403, 404):
            raise RuntimeError("Fish 无法访问该音色或免费模型，请检查访问权限。")
        if response.status_code != 200:
            raise RuntimeError(f"Fish 念词请求返回 HTTP {response.status_code}。")
        raw = response.content
        with tempfile.TemporaryDirectory(dir=folder) as temp:
            mp3, wav = Path(temp) / "fish.mp3", Path(temp) / "take.wav"
            mp3.write_bytes(raw)
            ffmpeg(["-i", mp3, "-ac", 1, "-ar", 44100, "-c:a", "pcm_s16le", wav])
            if duration(wav) < .12:
                raise ValueError("Fish 返回的念词太短。")
            wav.replace(out)
    return out, True
