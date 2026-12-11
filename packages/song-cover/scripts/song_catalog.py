"""Find NetEase tracks for either cover worker and suggest close speech matches."""
from difflib import SequenceMatcher
import re
import time
import unicodedata
from urllib.parse import parse_qs, urlsplit

import requests


def normalized(text):
    return unicodedata.normalize("NFKC", text).strip().casefold()


def artist_key(text):
    return "".join(ch for ch in normalized(text) if not ch.isspace())


def spoken_title_key(text):
    return "".join(chr(ord(ch) - 0x60) if "ァ" <= ch <= "ヶ" else ch
                   for ch in normalized(text) if ch.isalnum() or ch == "ー")


def mandarin_reading(text):
    if any(unicodedata.name(ch, "").startswith("CJK UNIFIED IDEOGRAPH-") for ch in text):
        from pypinyin import Style, lazy_pinyin

        return lazy_pinyin(text, style=Style.TONE3)


def latin_words(text):
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    letters = "".join(char for char in decomposed if not unicodedata.combining(char))
    if any(char.isalnum() and not (char.isascii() and char.isalpha()) for char in letters):
        return []
    return re.findall(r"[a-z]+", letters)


def close_spoken_latin_title(words, label):
    other = latin_words(label)
    if min(len(words), len(other)) < 3 or words[0] != other[0] or words[-1] != other[-1]:
        return False
    if len(words) == len(other):
        differences = [(a, b) for a, b in zip(words, other) if a != b]
        if not differences:
            return True
        # Require a single short internal substitution and three stable words.
        if len(words) < 4 or len(differences) != 1:
            return False
        left, right = differences[0]
        return max(len(left), len(right)) <= 5 and sum(map(len, words)) - len(left) >= 8
    # Speech recognition can merge two neighbors and change a consonant.
    if abs(len(words) - len(other)) != 1:
        return False
    short, long = sorted(("".join(words), "".join(other)), key=len)
    return (len(short) >= 10 and len(long) - len(short) <= 2
            and short[:4] == long[:4] and short[-4:] == long[-4:]
            and SequenceMatcher(None, short, long, autojunk=False).ratio() >= 0.85)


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
    elif not url.netloc and not text.isdecimal() and not text.startswith(("/", "\\")):
        # A literal title may resemble a URI scheme, as in Re:Re:.
        if not re.match(r"^(?:[a-z][a-z\d+.-]*://|[a-z]:[/\\])", text, re.IGNORECASE | re.ASCII):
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
        self.spoken_candidates = any(match.get("spokenCandidate") is True for match in matches)
        choices = [f"{index}. {match['label']}" for index, match in enumerate(matches[:4], 1)]
        heading = "下面是网易云返回的可能曲目。" if self.spoken_candidates else "网易云搜到多个同名结果。"
        super().__init__(heading + "\n" + "\n".join(choices))


def choose_song(downloads, title, artist=None, *, spoken_candidates=False):
    matches = lookup_songs(downloads, title, artist=artist, spoken_candidates=spoken_candidates)
    if len(matches) == 1 and matches[0].get("spokenCandidate") is not True:
        return matches[0]["id"]
    if not matches:
        label = f"{artist}的《{title}》" if artist else f"《{title}》"
        raise ValueError(f"网易云没有找到{label}。可以发网易云歌曲链接，或换个歌名再搜。")
    raise SongChoicesRequired(matches)


def lookup_songs(_downloads, title, *, artist=None, spoken_candidates=False):
    if not isinstance(title, str) or not 0 < len(title.strip()) <= 160:
        raise ValueError("请指定单一歌曲名。")
    title = title.strip()
    name = normalized(title)
    if artist is not None and (not isinstance(artist, str) or not 0 < len(artist.strip()) <= 160):
        raise ValueError("请指定一个要搜索的歌手名称。")
    performer = artist_key(artist) if artist else ""
    terms = f"{title} {artist.strip()}" if performer else title
    matches = {}
    suggestions = {}
    written = spoken_title_key(title) if spoken_candidates else ""
    reading = mandarin_reading(written)
    latin = latin_words(title) if written else []

    # Stop once ambiguity is established. A partial search cannot establish uniqueness.
    deadline = time.monotonic() + 7
    offset = 0
    complete = False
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
                number = str(track.get("id"))
                if not re.fullmatch(r"[1-9][0-9]{0,14}", number):
                    continue
                aliases = track.get("alias")
                labels = [track["name"]]
                if isinstance(aliases, list):
                    labels.extend(label for label in aliases if isinstance(label, str))
                exact = any(normalized(label) == name for label in labels)
                if not exact and (not written or matches):
                    continue
                performers = track.get("artists")
                artists = [a["name"] for a in performers if isinstance(a, dict) and isinstance(a.get("name"), str)] \
                    if isinstance(performers, list) else []
                if performer and all(artist_key(value) != performer for value in artists):
                    continue
                match = {"id": number, "title": track["name"], "artist": "、".join(artists),
                         "label": song_label(track, artists)}
                if exact:
                    matches[number] = match
                    continue
                keys = [spoken_title_key(label) for label in labels]
                if written in keys:
                    rank = 0
                elif reading and any(mandarin_reading(key) == reading for key in keys):
                    rank = 1
                elif len(latin) >= 3 and any(close_spoken_latin_title(latin, label) for label in labels):
                    rank = 2
                else:
                    continue
                if number not in suggestions or rank < suggestions[number][0]:
                    suggestions[number] = (rank, {**match, "spokenCandidate": True})
            offset += len(rows)
            complete = offset >= result["songCount"]
            if len(matches) > 1 or complete or not rows:
                break
    except (requests.RequestException, ValueError):
        pass
    if matches and (complete or len(matches) > 1):
        return list(matches.values())[:10]
    if not matches and (complete or suggestions):
        return [match for _, match in sorted(suggestions.values(), key=lambda value: value[0])[:4]]
    raise ValueError("网易云搜索暂时无法确认结果，请稍后再搜，或发网易云歌曲链接。")
