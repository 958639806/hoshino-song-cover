"""Separate an audio file on the hosted BS-RoFormer CPU worker."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import os
import tempfile
from urllib.parse import quote, urlsplit

from gradio_client import Client, handle_file
import requests
import soundfile as sf


SPACE = os.environ.get("HOSHINO_SEPARATOR_URL", "").rstrip("/")
MODEL = os.environ.get("HOSHINO_SEPARATOR_MODEL", "").strip()


def _stage_wave(file: dict, destination: Path, seconds: float) -> Path:
    # The worker also returns an archive and duplicate stems. Download each WAV once.
    url = SPACE + "/gradio_api/file=" + quote(file["path"])
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".wav", delete=False) as f:
        staged = Path(f.name)
    try:
        with requests.get(url, stream=True, timeout=(15, 120)) as response:
            response.raise_for_status()
            with staged.open("wb") as output:
                for chunk in response.iter_content(256 * 1024):
                    output.write(chunk)
        info = sf.info(staged)
        if info.format not in {"WAV", "WAVEX"} or info.frames == 0:
            raise ValueError("云端分离器返回了无效的 WAV 音频")
        if abs(info.duration - seconds) > 0.15:
            raise ValueError(f"分轨时长与原曲不符：{info.duration:.3f} 秒，预期 {seconds:.3f} 秒")
        return staged
    except BaseException:
        staged.unlink(missing_ok=True)
        raise


def separate(
    source: Path, vocals: Path, backing: Path, *, timeout: float = 3600,
) -> None:
    """Submit once, validate both stems, and save them as standard WAV files."""
    source, vocals, backing = (Path(p).resolve() for p in (source, vocals, backing))
    if len({source, vocals, backing}) != 3:
        raise ValueError("原曲、人声和伴奏需要分别保存")
    if urlsplit(SPACE).scheme != "https" or not urlsplit(SPACE).hostname:
        raise ValueError("请配置受信任的 HTTPS 分轨服务 HOSHINO_SEPARATOR_URL。")
    if not MODEL:
        raise ValueError("请配置分轨服务支持的 HOSHINO_SEPARATOR_MODEL。")
    seconds = sf.info(source).duration
    if seconds <= 0:
        raise ValueError("原曲文件没有音频")

    staged = []
    try:
        with closing(Client(
            SPACE, download_files=False, verbose=False,
            analytics_enabled=False, httpx_kwargs={"timeout": 120},
        )) as client:
            job = client.submit(
                handle_file(str(source)), MODEL, "CPU only", api_name="/separate_auto",
            )
            try:
                result = job.result(timeout=timeout)
            except (TimeoutError, KeyboardInterrupt):
                job.cancel()
                raise
        if (not isinstance(result, (list, tuple)) or len(result) < 2
                or not all(isinstance(row, dict) and isinstance(row.get("path"), str)
                           and row["path"].strip() for row in result[:2])
                or result[0]["path"] == result[1]["path"]):
            raise RuntimeError("云端分离器没有返回两条独立音轨")
        # One separator submission, two independently streamed downloads.
        # Join both before inspecting either result, even on a transfer error.
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="stem") as pool:
            for file, dest in zip(result[:2], (vocals, backing)):
                staged.append((pool.submit(_stage_wave, file, dest, seconds), dest))
        validated = [(task.result(), dest) for task, dest in staged]
        # A partially populated cache is ready only after the missing member
        # appears. Install any existing member first, as for a cropped pair.
        for tmp, dest in sorted(validated, key=lambda pair: not pair[1].exists()):
            os.replace(tmp, dest)
    finally:
        for task, _ in staged:
            if task.done() and not task.cancelled() and task.exception() is None:
                task.result().unlink(missing_ok=True)
