import os
import json
import re
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests

from cover import file_key, lock_directory, parse_song_id
from song_catalog import choose_song, search_title


DOWNLOAD_ERRORS = {
    (401, "web_download_login_expired"): "网易云登录已过期，需要重新授权后再点歌。",
    (403, "web_download_login_required"): "这首歌需要网易云账号登录后才能申请完整原曲。",
    (403, "web_download_denied"): "当前网易云账号没有这首歌的下载权限，可以上传已有音频。",
    (403, "web_download_refused"): "网易云未向当前账号提供这首歌的完整下载，可以上传已有音频。",
    (409, "web_download_owner_mismatch"): "网易云网页账号与设备绑定账号不一致，需要重新绑定。",
    (409, "quality_unavailable"): "网易云没有提供所请求音质的完整下载，可以上传已有音频。",
    (415, "unsupported_download_format"): "网易云只提供当前翻唱工具不支持的下载格式，可以上传 MP3 或 FLAC。",
    (503, "download_lookup_failed"): "网易云未能取得这首歌的完整下载信息，请稍后重试或上传音频。",
    (503, "netease_unavailable"): "网易云下载服务暂不可用（HTTP 503），请稍后重试或上传音频。",
}


def download_failure(response):
    try:
        body = response.json()
    except ValueError:
        body = None
    reason = body.get("error") if isinstance(body, dict) else None
    status = response.status_code
    if isinstance(reason, str) and (status, reason) in DOWNLOAD_ERRORS:
        return DOWNLOAD_ERRORS[status, reason]
    return f"网易云未能取得完整原曲（HTTP {status}），请稍后重试或上传音频。"


def song_id(text, downloads=None):
    text = text.strip()
    url = urlsplit(text)
    if url.hostname != "163cn.tv":
        title = search_title(text)
        if downloads is not None and title:
            return choose_song(downloads, title)
        return parse_song_id(text)
    if url.scheme == "http" and url.netloc == "163cn.tv":
        text = url._replace(scheme="https").geturl()
    for _ in range(4):
        url = urlsplit(text)
        if url.scheme != "https" or url.netloc not in {"163cn.tv", "music.163.com", "y.music.163.com"}:
            break
        if url.hostname != "163cn.tv":
            return parse_song_id(text)
        with requests.get(text, allow_redirects=False, stream=True, timeout=(10, 20)) as response:
            if not response.is_redirect:
                break
            text = urljoin(text, response.headers["Location"])
    raise ValueError("短链未解析出歌曲，请提供网易云数字 ID。")


def get_input_recording(base, media, song, audio):
    """Resolve a NetEase recording or the file attached to this media directory."""
    if bool(song) == bool(audio):
        raise ValueError("请选择一首网易云歌曲或一份本次上传的音频。")
    if song:
        number = song_id(str(song), base / "downloads")
        return number, get_recording(base, number)
    if not isinstance(audio, (Path, str)):
        raise ValueError("请选择本次上传的音频附件。")
    try:
        source = Path(audio).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        raise ValueError("请选择本次上传的音频附件。") from None
    if not source.is_relative_to((media / "inbound").resolve()) or not source.is_file():
        raise ValueError("请选择本次上传的音频附件。")
    return None, source


def cached_recording(directory, song):
    manifest = directory / "source.json"
    if manifest.is_file():
        meta = json.loads(manifest.read_text(encoding="utf8"))
        if (meta.get("song_id") == song and meta.get("quality") == "standard"
                and meta.get("format") in {"flac", "mp3"}):
            source = directory / ("source." + meta["format"])
            if source.is_file() and source.stat().st_size == meta.get("bytes") and file_key(source) == meta.get("sha256"):
                return source
    return None


def get_recording(base, song):
    directory = base / "downloads" / song
    with ExitStack() as stack:
        # Both engines share this cache and the same download entitlement.
        deadline = time.monotonic() + 180
        while True:
            try:
                stack.enter_context(lock_directory(directory))
                break
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise ValueError("同一首原曲仍在下载，请稍后重试。") from None
                time.sleep(.2)
        cached = cached_recording(directory, song)
        if cached:
            return cached
        url = os.environ.get("HOSHINO_SONG_SOURCE_URL", "").strip()
        endpoint = urlsplit(url)
        if endpoint.scheme != "https" or not endpoint.netloc or endpoint.username or endpoint.password:
            raise ValueError("请配置有权使用的 HTTPS 原曲接口 HOSHINO_SONG_SOURCE_URL，或上传音频。")
        token = os.environ.get("HOSHINO_SONG_SOURCE_TOKEN", "").strip()
        headers = {"Authorization": "Bearer " + token} if token else {}
        try:
            res = requests.post(url, params={"id": song, "quality": "standard", "use": "download", "relay": "1"},
                                data=b"", headers=headers,
                                allow_redirects=False, timeout=(12, 60))
        except requests.RequestException:
            raise ValueError("下载接口连接失败，请稍后重试或上传音频。") from None
        if res.status_code != 200:
            raise ValueError(download_failure(res))
        meta = res.json()
        if (meta.get("provider") != "netease" or meta.get("trial") is not False
                or meta.get("format") not in {"mp3", "flac"} or type(meta.get("bytes")) is not int
                or meta["bytes"] <= 0):
            raise ValueError("接口未返回该曲的完整下载授权。")
        cdn = urlsplit(meta["url"])
        if cdn.scheme != "https" or not re.fullmatch(r"m\d+\.music\.126\.net", cdn.netloc):
            raise ValueError("下载地址不是预期的网易云 CDN。")
        relay = meta.get("relayUrl")
        if relay is not None:
            parsed = urlsplit(relay) if isinstance(relay, str) else None
            if (not parsed or parsed.scheme != "https" or parsed.netloc != endpoint.netloc
                    or parsed.username or parsed.password):
                raise ValueError("原曲接口返回的下载中转地址无效。")
        transport = "下载中转" if relay else "网易云 CDN"
        headers = {"Accept-Encoding": "identity"} if relay else {"Referer": "https://music.163.com/"}
        with tempfile.TemporaryDirectory(dir=directory) as staging:
            audio = Path(staging) / ("source." + meta["format"])
            try:
                with requests.get(relay or meta["url"], headers=headers,
                                  allow_redirects=False, stream=True, timeout=(15, 60)) as response:
                    if response.status_code != 200:
                        raise ValueError(f"{transport}返回 HTTP {response.status_code}，请稍后重试或上传音频。")
                    with audio.open("wb") as out:
                        for chunk in response.iter_content(131072):
                            out.write(chunk)
                            if out.tell() > meta["bytes"]:
                                raise ValueError(f"{transport}返回的数据超过授权文件大小。")
            except requests.RequestException:
                raise ValueError(f"{transport}传输失败，请稍后重试或上传音频。") from None
            if audio.stat().st_size != meta["bytes"]:
                raise ValueError("网易云原曲下载不完整。")
            manifest = {key: meta[key] for key in ("format", "bytes", "provider", "trial")}
            manifest.update(song_id=song, quality="standard", sha256=file_key(audio))
            header = Path(staging) / "source.json"
            header.write_text(json.dumps(manifest))
            final = directory / audio.name
            audio.replace(final)
            header.replace(directory / header.name)
            return final
