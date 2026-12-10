import hashlib
import os
import json
import re
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests

from song_catalog import catalog_title, choose_song, search_title


SOURCE_VERSION = 2
SOURCE_FIELDS = ("song_id", "title", "provider", "quality", "trial", "format", "bytes", "sha256")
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


def song_id(text, downloads=None, artist=None):
    from cover import parse_song_id

    text = text.strip()
    url = urlsplit(text)
    if url.hostname != "163cn.tv":
        title = search_title(text)
        if downloads is not None and title:
            return choose_song(downloads, title, artist)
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


def get_input_recording(base, media, song, audio, artist=None):
    """Resolve a NetEase recording or the file attached to this media directory."""
    if bool(song) == bool(audio):
        raise ValueError("请选择一首网易云歌曲或一份本次上传的音频。")
    if song:
        number = song_id(str(song), base / "downloads", artist)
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


def manifest_key(meta):
    # Detect a partially edited or mismatched manifest, not a forged local manifest.
    fields = [meta.get(key) for key in SOURCE_FIELDS]
    return hashlib.sha256(json.dumps(fields, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def source_manifest(directory, song):
    manifest = directory / "source.json"
    if manifest.is_symlink() or not manifest.is_file():
        return None
    try:
        meta = json.loads(manifest.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(meta, dict) or meta.get("song_id") != song or meta.get("quality") != "standard"
            or meta.get("provider") != "netease" or meta.get("trial") is not False
            or meta.get("format") not in ("flac", "mp3") or type(meta.get("bytes")) is not int
            or meta["bytes"] <= 0 or not isinstance(meta.get("sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", meta["sha256"])):
        return None
    if "version" not in meta:
        return meta if "identity" not in meta else None
    title = meta.get("title")
    if (type(meta["version"]) is not int or meta["version"] != SOURCE_VERSION
            or not isinstance(title, str) or len(title) > 1024
            or any("\ud800" <= c <= "\udfff" for c in title) or meta.get("identity") != manifest_key(meta)):
        return None
    return meta


def cached_song_title(base, song):
    meta = source_manifest(base / "downloads" / song, song)
    return meta["title"] if meta is not None and meta.get("version") == SOURCE_VERSION else ""


def write_manifest(path, meta, title):
    bound = {key: meta[key] for key in SOURCE_FIELDS if key != "title"}
    bound.update(version=SOURCE_VERSION, title=title)
    bound["identity"] = manifest_key(bound)
    path.write_text(json.dumps(bound, ensure_ascii=False), encoding="utf-8")


def cached_recording(directory, song):
    from cover import file_key

    meta = source_manifest(directory, song)
    if meta is None:
        return None
    source = directory / ("source." + meta["format"])
    if (source.is_symlink() or not source.is_file() or source.stat().st_size != meta["bytes"]
            or file_key(source) != meta["sha256"]):
        return None
    if meta.get("version") != SOURCE_VERSION or not meta["title"]:
        # Older manifests were written after the trusted download endpoint checked the upstream ID.
        # Their detached title files were never tied to that verification.
        title = catalog_title(song)
        if title:
            with tempfile.TemporaryDirectory(dir=directory) as staging:
                pending = Path(staging) / "source.json"
                write_manifest(pending, meta, title)
                pending.replace(directory / pending.name)
    return source


def get_recording(base, song):
    from cover import file_key, lock_directory

    if not isinstance(song, str) or not re.fullmatch(r"[1-9][0-9]{0,14}", song):
        raise ValueError("请输入有效的网易云歌曲 ID。")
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
        try:
            meta = res.json()
        except ValueError:
            meta = None
        if (not isinstance(meta, dict) or meta.get("provider") != "netease" or meta.get("trial") is not False
                or meta.get("format") not in ("mp3", "flac") or type(meta.get("bytes")) is not int
                or meta["bytes"] <= 0 or not isinstance(meta.get("url"), str)):
            raise ValueError("接口未返回该曲的完整下载授权。")
        for key in ("id", "song_id", "songId"):
            if key in meta and str(meta[key]) != song:
                raise ValueError("下载接口返回的曲目与请求的网易云歌曲 ID 不一致。")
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
            if "sha256" in meta and meta["sha256"] != manifest["sha256"]:
                raise ValueError("网易云原曲与下载接口返回的文件校验值不一致。")
            header = Path(staging) / "source.json"
            write_manifest(header, manifest, catalog_title(song))
            final = directory / audio.name
            audio.replace(final)
            header.replace(directory / header.name)
            return final
