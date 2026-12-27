"""Only local file decoding and signal helpers. The worker owns the final mix."""

import math
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

FS = 44100


def db(x):
    return 20 * np.log10(np.maximum(x, 1e-10))


def amp(x):
    return 10 ** (np.asarray(x) / 20)


def rms(x, axis=None):
    return np.sqrt(np.mean(x * x, axis=axis) + 1e-20)


def read(path, mono=False, rate=FS):
    path = Path(path)
    if not path.is_file():
        raise ValueError(f"找不到输入文件 {path.name}")
    with sf.SoundFile(path) as f:
        if f.channels not in (1, 2) or not 8000 <= f.samplerate <= 192000:
            raise ValueError(f"{path.name} 的声道数或采样率不受支持。")
        x = f.read(always_2d=True, dtype="float64")
        src = f.samplerate
    if not len(x) or not np.isfinite(x).all():
        raise ValueError(f"{path.name} 为空或包含无效样本。")
    if mono:
        x = x.mean(axis=1)
    if src != rate:
        g = math.gcd(src, rate)
        x = resample_poly(x, rate // g, src // g, axis=0)
    return x


def stereo(x):
    if x.ndim == 1:
        x = x[:, None]
    return np.repeat(x, 2, axis=1) if x.shape[1] == 1 else x
