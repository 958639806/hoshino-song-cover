"""Find exact NetEase song titles and aliases for either cover worker."""
import re
import time
import unicodedata
from urllib.parse import parse_qs, urlsplit

import requests


def normalized(text):
    return unicodedata.normalize("NFKC", text).strip().casefold()


def search_title(text):
    text = text.strip()
    url = urlsplit(text)
    if url.scheme in {"https", "http"} and url.netloc in {"music.163.com", "y.music.163.com"}:
        route = urlsplit(url.fragment) if url.fragment.startswith("/") else url
        if route.path.rstrip("/") in {"/search", "/search/m"}:
            query = parse_qs(route.query)
            if query.get("type", ["1"]) == ["1"] and len(query.get("s", [])) == 1:
                return query["s"][0]
    elif not url.scheme and not url.netloc and not text.isdecimal() and not text.startswith(("/", "\\")):
        return text
    return None


class SongChoicesRequired(ValueError):
    def __init__(self, matches):
        self.song_ids = [match["id"] for match in matches[:4]]
        choices = []
        for match in matches[:4]:
            artist = re.sub(r"[\s/\\]+", " ", match.get("artist", "")).strip() or "未知歌手"
            choices.append(f"{artist[:22]}（{match['id']}）")
        super().__init__("找到多个同名录音，请用歌曲 ID 选择：" + "、".join(choices) + "。")


def choose_song(downloads, title):
    matches = lookup_songs(downloads, title)
    if len(matches) == 1:
        return matches[0]["id"]
    if not matches:
        raise ValueError("网易云曲库没有找到同名录音，请提供官方歌曲链接或歌曲 ID。")
    raise SongChoicesRequired(matches)


def lookup_songs(downloads, title):
    if not isinstance(title, str) or not 0 < len(title.strip()) <= 160:
        raise ValueError("请指定单一歌曲名。")
    title = title.strip()
    name = normalized(title)
    matches = {}
    for path in downloads.glob("[0-9]*/title.txt"):
        if re.fullmatch(r"[1-9][0-9]{0,14}", path.parent.name):
            label = path.read_text(encoding="utf-8").strip()
            if normalized(label) == name:
                matches[path.parent.name] = {"id": path.parent.name, "title": label}

    # Stop once ambiguity is established. A partial search cannot establish uniqueness.
    deadline = time.monotonic() + 7
    offset = 0
    try:
        while (remaining := deadline - time.monotonic()) > .1:
            reply = requests.get("https://music.163.com/api/search/get",
                                 params={"s": title, "type": 1, "limit": 100, "offset": offset},
                                 headers={"Referer": "https://music.163.com", "User-Agent": "Mozilla/5.0"},
                                 timeout=(min(2, remaining / 2), min(4, remaining / 2)))
            reply.raise_for_status()
            data = reply.json()
            if not isinstance(data, dict) or data.get("code") != 200:
                break
            result = data.get("result")
            if not isinstance(result, dict) or type(result.get("songCount")) is not int:
                break
            rows = result.get("songs", [])
            if not isinstance(rows, list):
                break
            for track in rows:
                if not isinstance(track, dict) or not isinstance(track.get("name"), str):
                    continue
                aliases = track.get("alias", [])
                labels = [track["name"], *(aliases if isinstance(aliases, list) else [])]
                if not any(isinstance(label, str) and normalized(label) == name for label in labels):
                    continue
                number = str(track.get("id"))
                if re.fullmatch(r"[1-9][0-9]{0,14}", number):
                    artists = "、".join(a["name"] for a in track.get("artists") or []
                                      if isinstance(a, dict) and isinstance(a.get("name"), str))
                    matches[number] = {"id": number, "title": track["name"], "artist": artists}
            offset += len(rows)
            if len(matches) > 1 or offset >= result["songCount"]:
                return list(matches.values())[:10]
            if not rows:
                break
    except (requests.RequestException, ValueError):
        pass
    if len(matches) > 1:
        return list(matches.values())[:10]
    raise ValueError("网易云曲库搜索未能确认唯一录音，请提供官方歌曲链接或歌曲 ID。")
