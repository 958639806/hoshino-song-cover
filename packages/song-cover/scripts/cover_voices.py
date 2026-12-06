"""Resolve Fish Audio voice names and model-page links without a network lookup."""
import os
import json
import re
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit


DEFAULT_VOICE = os.environ.get("HOSHINO_DEFAULT_VOICE_ID", "").strip().lower()
BUILT_INS = json.loads(Path(__file__).with_name("voices.json").read_text(encoding="utf-8"))
WORKSPACE_VOICES = Path(os.environ.get("HOSHINO_VOICE_CATALOG", Path.home() / ".openclaw/workspace/voices/voices.json"))
MODEL_ID = re.compile(r"[0-9a-f]{32}", re.ASCII | re.I)
MODEL_PATH = re.compile(r"/(?:[a-z]{2}(?:-[a-z]{2,4})?/)?(?:app/)?m/([0-9a-f]{32})/?",
                        re.ASCII | re.I)


def name_key(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def voice_catalog():
    by_id = {row["id"]: {**row, "aliases": list(row["aliases"])} for row in BUILT_INS}
    if MODEL_ID.fullmatch(DEFAULT_VOICE):
        by_id.setdefault(DEFAULT_VOICE, {"id": DEFAULT_VOICE, "name": "配置的默认音色", "aliases": []})
    try:
        saved = json.loads(WORKSPACE_VOICES.read_text(encoding="utf-8"))["voices"]
        if not isinstance(saved, list):
            raise TypeError()
    except FileNotFoundError:
        saved = []
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("无法读取控制台音色库，请稍后再试。") from exc
    for row in saved:
        if not isinstance(row, dict):
            continue
        model = row.get("id")
        if not isinstance(model, str) or not MODEL_ID.fullmatch(model):
            continue
        model = model.lower()
        labels = [row.get("title"), row.get("alias")]
        if isinstance(row.get("nicknames"), list):
            labels.extend(row["nicknames"])
        names = [name.strip() for name in labels if isinstance(name, str) and name.strip()]
        if not names:
            continue
        short = re.sub(r"[（(][^()（）]*[）)]", "", names[0]).strip()
        entry = by_id.setdefault(model, {"id": model, "name": names[0], "aliases": []})
        entry["aliases"] = list(dict.fromkeys(name for name in [*entry["aliases"], *names, short]
                                              if name and name != entry["name"]))
    return list(by_id.values())


def resolve_voice(value):
    if value is None:
        if not MODEL_ID.fullmatch(DEFAULT_VOICE):
            raise ValueError("请指定有权使用的 Fish 音色，或配置 HOSHINO_DEFAULT_VOICE_ID。")
        return DEFAULT_VOICE
    if not isinstance(value, str) or not value.strip() or len(value) > 2048:
        raise ValueError("请指定音色名称、Fish 模型页链接或 32 位模型 ID。")
    value = value.strip()
    if MODEL_ID.fullmatch(value):
        return value.lower()
    if value.lower().startswith("https://"):
        url = urlsplit(value)
        match = MODEL_PATH.fullmatch(url.path)
        if url.netloc.lower() in {"fish.audio", "www.fish.audio"} and match:
            return match[1].lower()
    else:
        key = name_key(value)
        matches = [entry for entry in voice_catalog() if
                   any(name_key(name) == key for name in [entry["name"], *entry["aliases"]])]
        if len(matches) == 1:
            return matches[0]["id"]
        if matches:
            raise ValueError("这个名字对应多个音色，请用具体的 Fish 模型链接或 ID。")
    raise ValueError("未识别这个音色。可查询「翻唱有哪些音色」，或提供 Fish 模型页链接或 32 位模型 ID。")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="列出翻唱可选 Fish 音色")
    parser.add_argument("--list", action="store_true", required=True)
    parser.parse_args()
    print(json.dumps(voice_catalog(), ensure_ascii=False))
