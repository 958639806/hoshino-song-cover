"""Content-verified, human-readable shared cover library for both renderers."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import unicodedata


KINDS = {"ordinary": "普通翻唱", "paid": "付费翻唱"}
ROLES = {"ordinary": {"mix"}, "paid": {"mix", "original_vocal", "backing", "vocal"}}


@contextlib.contextmanager
def delivery_media_lock(target):
    """Serialize an ordinary MP3's final publication and restoration."""
    directory = target.parent
    if directory.resolve() != directory:
        raise ValueError("任务的成品目录无效。")
    if os.name == "nt":
        from cover import lock_directory
        with contextlib.ExitStack() as lock:
            try:
                lock.enter_context(lock_directory(directory))
            except RuntimeError as exc:
                raise BlockingIOError(str(exc)) from exc
            yield
        return
    import fcntl
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def ordinary_recipe(cache_id):
    # New export keys bind the display name and song ID alongside the render recipe.
    # Accept legacy keys so existing job receipts can restore their exact audio.
    if not re.fullmatch(r"[0-9a-f]{24}", cache_id):
        raise ValueError("无效的普通翻唱缓存标识。")
    return {"ordinaryExportId": cache_id}


def label(value, limit):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", unicodedata.normalize("NFC", value))
    value = "".join(c for c in value if unicodedata.category(c) != "Cf")
    value = value.encode()[:limit].decode("utf-8", "ignore").strip(" .") or "未命名"
    if re.match(r"^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", value, re.I):
        value = "_" + value
    return value


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def recipe_key(recipe):
    return hashlib.sha256(json.dumps(recipe, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                                    allow_nan=False).encode()).hexdigest()


def lookup(base, kind, recipe):
    """Find and verify the files for the caller's exact recipe."""
    category = base / "library" / KINDS[kind]
    if category.is_symlink() or category.parent.is_symlink():
        raise ValueError("无效的成品库目录。")
    key = recipe_key(recipe)
    for directory in category.glob("*/*-" + key[:20]):
        if directory.is_symlink() or directory.parent.is_symlink() or not directory.is_dir():
            continue
        document = directory / "manifest.json"
        if document.is_symlink() or not document.is_file():
            raise ValueError("成品库缺少有效的音频清单。")
        manifest = json.loads(document.read_text(encoding="utf-8"))
        if manifest.get("recipe") != recipe or manifest.get("key") != key:
            continue
        if set(manifest.get("files", {})) != ROLES[kind]:
            raise ValueError("成品库的音频清单不完整。")
        files = {}
        for role, item in manifest["files"].items():
            name = item["name"]
            if name != label(name, 248) or not name.lower().endswith(".mp3"):
                raise ValueError("成品库存在无效的音频文件名。")
            audio = directory / name
            if audio.is_symlink() or not audio.is_file() or audio.stat().st_size != item["bytes"] or sha(audio) != item["sha256"]:
                raise ValueError("成品库中的音频已变更，请检查缓存文件。")
            files[role] = audio
        return files
    return None


def archive(base, kind, recipe, title, voice_name, start, seconds, files, *, settings=None):
    """Publish all files and the manifest together; files maps role to (path, display filename)."""
    if set(files) != ROLES[kind]:
        raise ValueError("不完整的翻唱音频不能入库。")
    cached = lookup(base, kind, recipe)
    if cached:
        return cached
    key = recipe_key(recipe)
    parent = base / "library" / KINDS[kind] / label(title, 120)
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if parent.is_symlink() or parent.parent.is_symlink():
        raise ValueError("无效的成品库目录。")
    section = f"{start:.3f}-{start+seconds:.3f}秒" if start is not None else f"原试听选段{seconds:.3f}秒"
    name = f"{label(voice_name, 64)} {section}-{key[:20]}"
    directory = parent / name
    info = {}
    with tempfile.TemporaryDirectory(dir=parent) as tmp:
        staged = Path(tmp) / "publish"
        staged.mkdir()
        for role, (source, name) in files.items():
            filename = label(Path(name).stem, 224) + ".mp3"
            if filename in (item["name"] for item in info.values()):
                raise ValueError("成品库文件名称冲突。")
            target = staged / filename
            if source.suffix.lower() != ".mp3" or not source.is_file() or source.is_symlink() or not source.stat().st_size:
                raise ValueError("缺少可存档的翻唱音频。")
            shutil.copyfile(source, target)
            info[role] = {"name":filename, "sha256":sha(target), "bytes":target.stat().st_size}
        receipt = {"key":key,"recipe":recipe,"kind":kind,"title":title,"voice":voice_name,
                   "start":start,"seconds":seconds,"files":info}
        if settings is not None:
            receipt["settings"] = settings
        (staged / "manifest.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            staged.rename(directory)
        except OSError:
            if not directory.is_dir():
                raise
            existing = lookup(base, kind, recipe)
            if not existing:
                raise
            return existing
    return {role: directory / item["name"] for role, item in info.items()}
