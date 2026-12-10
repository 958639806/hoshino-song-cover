"""Find exact NetEase song titles and aliases for either cover worker."""
import re
import time
import unicodedata
from urllib.parse import parse_qs, urlsplit

import requests


def normalized(text):
    return unicodedata.normalize("NFKC", text).strip().casefold()


def artist_key(text):
    return "".join(ch for ch in normalized(text) if not ch.isspace())


def catalog_title(song):
    try:
        reply = requests.get("https://music.163.com/api/song/detail/", params={"ids": "[" + song + "]"},
                             headers={"Referer": "https://music.163.com/"}, timeout=(2, 3), allow_redirects=False)
        if reply.status_code == 200:
            for item in reply.json().get("songs") or []:
                if isinstance(item, dict) and str(item.get("id")) == song:
                    name = item.get("name")
                    if isinstance(name, str) and 0 < len(name.strip()) <= 1024:
                        return name.strip()
    except (requests.RequestException, ValueError, AttributeError, TypeError):
        pass
    return ""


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


def song_label(track, artists):
    def display(text, limit):
        return " ".join(text.split())[:limit] if isinstance(text, str) else ""

    label = f"《{display(track.get('name'), 160)}》"
    album = track.get("album")
    duration = track.get("duration")
    details = ["、".join(display(name, 32) for name in artists)[:100]]
    if isinstance(album, dict):
        details.append(display(album.get("name"), 64))
    if type(duration) is int and duration > 0:
        minute, second = divmod(round(duration / 1000), 60)
        details.append(f"{minute}:{second:02}")
    return " · ".join([label, *filter(None, details)])


class SongChoicesRequired(ValueError):
    def __init__(self, matches):
        self.song_ids = [match["id"] for match in matches[:4]]
        choices = [f"{index}. {match['label']}" for index, match in enumerate(matches[:4], 1)]
        super().__init__("网易云搜到多个同名结果。\n" + "\n".join(choices))


def choose_song(downloads, title, artist=None):
    matches = lookup_songs(downloads, title, artist=artist)
    if len(matches) == 1:
        return matches[0]["id"]
    if not matches:
        label = f"{artist}的《{title}》" if artist else f"《{title}》"
        raise ValueError(f"网易云没有找到{label}。可以发网易云歌曲链接，或换个歌名再搜。")
    raise SongChoicesRequired(matches)


def lookup_songs(_downloads, title, *, artist=None):
    if not isinstance(title, str) or not 0 < len(title.strip()) <= 160:
        raise ValueError("请指定单一歌曲名。")
    title = title.strip()
    name = normalized(title)
    if artist is not None and (not isinstance(artist, str) or not 0 < len(artist.strip()) <= 160):
        raise ValueError("请指定一个要搜索的歌手名称。")
    performer = artist_key(artist) if artist else ""
    terms = f"{title} {artist.strip()}" if performer else title
    matches = {}

    # Stop once ambiguity is established. A partial search cannot establish uniqueness.
    deadline = time.monotonic() + 7
    offset = 0
    try:
        while (remaining := deadline - time.monotonic()) > .1:
            reply = requests.get("https://music.163.com/api/search/get",
                                 params={"s": terms, "type": 1, "limit": 100, "offset": offset},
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
                    artists = [a["name"] for a in track.get("artists") or []
                               if isinstance(a, dict) and isinstance(a.get("name"), str)]
                    if performer and all(artist_key(value) != performer for value in artists):
                        continue
                    matches[number] = {"id": number, "title": track["name"], "artist": "、".join(artists),
                                       "label": song_label(track, artists)}
            offset += len(rows)
            if len(matches) > 1 or offset >= result["songCount"]:
                return list(matches.values())[:10]
            if not rows:
                break
    except (requests.RequestException, ValueError):
        pass
    raise ValueError("网易云搜索暂时无法确认结果，请稍后再搜，或发网易云歌曲链接。")
