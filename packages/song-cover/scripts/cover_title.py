"""QQ attachment names derived from recording metadata, independent of the audio cache key."""
from pathlib import Path
import re
import subprocess
import tempfile
import unicodedata
from urllib.parse import parse_qs, urlsplit

from cover_voices import BUILT_INS, DEFAULT_VOICE, voice_catalog
from song_source import cached_song_title


def label(value, limit):
    if not isinstance(value, str):
        return ""
    clean = "".join(" " if c in '<>:"/\\|?*' or unicodedata.category(c).startswith("C") else c
                    for c in unicodedata.normalize("NFC", value[:1024]))
    return " ".join(clean.split()).encode("utf-8")[:limit].decode("utf-8", "ignore").strip(" .")


def saved_title(path):
    try:
        with path.open(encoding="utf-8") as f:
            return label(f.read(1024), 128)
    except (OSError, UnicodeError):
        return ""


def save_title(path, title):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        pending = Path(tmp) / "title"
        pending.write_text(title, encoding="utf-8")
        pending.replace(path)


def tagged_title(source):
    import imageio_ffmpeg

    try:
        tags = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-nostdin",
                               "-protocol_whitelist", "file,pipe", "-i", str(source),
                               "-map_metadata", "0:g", "-f", "ffmetadata", "pipe:1"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3, check=True).stdout
        for line in tags.decode("utf-8", "replace").splitlines():
            key, _, text = line.partition("=")
            if key.strip().lower() == "title":
                return label(re.sub(r"\\([\\=;#])", r"\1", text), 128)
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def display_title_path(base, job_id):
    return base / "background" / "titles" / (job_id + ".v2.txt")


def recording_title(base, song, source):
    if song:
        return label(cached_song_title(base, song), 128) or "网易云歌曲 " + song
    return tagged_title(source) or label(source.stem, 128) or "翻唱选曲"


def remember_title(base, job_id, title):
    """Store the verified recording name for local-only delivery status lookups."""
    if not job_id or not re.fullmatch(r"[a-f0-9]{24}", job_id):
        return
    try:
        save_title(display_title_path(base, job_id), title)
    except OSError:
        pass


def numeric_id(value):
    if re.fullmatch(r"[1-9][0-9]{0,14}", value):
        return value
    try:
        url = urlsplit(value)
        if url.hostname not in ("music.163.com", "y.music.163.com"):
            return ""
        route = urlsplit(url.fragment) if url.fragment else url
        song = parse_qs(route.query).get("id", [""])[0]
        if route.path.strip("/") in ("song", "m/song") and re.fullmatch(r"[1-9][0-9]{0,14}", song):
            return song
    except ValueError:
        pass
    return ""


def cover_file_name(argv, job_id, *, base, include_voice=True):
    """Read small local metadata only. Called when reporting a successful job."""
    options = dict(arg[2:].split("=", 1) for arg in argv if arg.startswith("--") and "=" in arg)
    title = saved_title(display_title_path(base, job_id)) if re.fullmatch(r"[a-f0-9]{24}", job_id) else ""
    if not title:
        song = numeric_id(options.get("song", ""))
        if song:
            title = label(cached_song_title(base, song), 128) or "网易云歌曲 " + song
        elif options.get("audio"):
            if re.fullmatch(r"[a-f0-9]{24}", job_id):
                title = saved_title(display_title_path(base, job_id).with_name(job_id + ".txt"))
            title = title or label(Path(options["audio"]).stem, 128)
    stem = title or "翻唱选曲"
    if include_voice:
        model = options.get("voice", DEFAULT_VOICE)
        if options.get("method") == "freevc":
            voice = "FreeVC"
        else:
            try:
                voices = voice_catalog()
            except ValueError:
                voices = BUILT_INS
            voice = next((row["name"] for row in voices if row["id"] == model), "Fish " + model[:8])
        stem += " - " + (label(voice, 48) or "Fish") + "翻唱"
    filename = stem + ".mp3"
    if re.match(r"^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])\s*\.", filename, re.I):
        filename = "_" + filename
    return filename
