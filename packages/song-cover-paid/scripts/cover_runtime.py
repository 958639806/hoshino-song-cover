"""Locate shared ordinary-cover code for the installed paid worker."""
import os
from pathlib import Path
import sys


def ordinary_scripts(paid_scripts):
    """Resolve the sibling package in either a source checkout or an installed site."""
    override = os.environ.get("HOSHINO_COVER_SCRIPTS")
    if override:
        candidates = [Path(override).expanduser()]
    else:
        parent = Path(paid_scripts).resolve().parents[1]
        candidates = [parent / name / "scripts" for name in ("hoshino-song-cover", "song-cover")]
    for scripts in candidates:
        if scripts.is_absolute() and (scripts / "cover_voices.py").is_file():
            return scripts.resolve()
    raise ValueError("请将 HOSHINO_COVER_SCRIPTS 指向普通翻唱包的 scripts 目录。")


def load_ordinary_helpers():
    folder = str(ordinary_scripts(Path(__file__).parent))
    if folder not in sys.path:
        sys.path.insert(1, folder)
