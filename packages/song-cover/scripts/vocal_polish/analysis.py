"""Acoustic features on a 5 ms grid. All controls come from the input stems."""

from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import cached_property
from hashlib import sha256
import numpy as np
import parselmouth as pm
from scipy import signal
from scipy.ndimage import gaussian_filter1d as blur
from .media import FS, amp

HOP = 0.005
_window = ContextVar("polish_window", default=None)
_MAX_TRACKS = 14


@contextmanager
def analysis_window():
    """Share read-only features between passes on this one audio window."""
    cache = OrderedDict()
    token = _window.set(cache)
    try:
        yield
    finally:
        cache.clear()
        _window.reset(token)


def runs(mask, gap=0):
    d = np.diff(np.r_[0, np.asarray(mask, dtype=np.int8), 0])
    start = np.flatnonzero(d == 1)
    end = np.flatnonzero(d == -1)
    if not len(start):
        return []
    cuts = np.flatnonzero(start[1:] - end[:-1] > gap)
    return list(zip(np.r_[start[0], start[cuts + 1]], np.r_[end[cuts], end[-1]]))


@dataclass
class Track:
    t: np.ndarray
    p: np.ndarray
    conf: np.ndarray
    level: np.ndarray
    base: np.ndarray
    high: np.ndarray
    presence: np.ndarray
    floor: int

    @cached_property
    def typical(self):
        mx = np.percentile(self.level, 99.6)
        active = self.level > max(mx - 32, -90)
        return float(np.percentile(self.level[active], 72)) if np.any(active) else -70.0

    def noisy(self):
        return (self.high > self.base - 2) & (self.high > self.typical - 25)

    def voice(self):
        return (
            (self.p > 0)
            & (self.conf >= 0.51)
            & (self.level > self.typical - 20)
            & (self.base > self.high + 1.8)
        )

    def fricatives(self, min_duration=0.055):
        return [(int(a), int(b)) for a, b in runs(self.noisy(), 6) if (b - a) * HOP >= min_duration]


def spectral(x, times):
    # Bound scratch space for long recordings.
    width, nfft = 1536, 2048
    times = np.rint(times * FS).astype(int)
    w = np.hanning(width)
    bins = np.fft.rfftfreq(nfft, 1 / FS)
    frames = np.lib.stride_tricks.sliding_window_view(np.pad(x, width // 2), width)
    basis = ((0, 20000), (50, 3200), (3600, 14500), (1300, 4100))
    masks = np.stack([(bins >= lo) & (bins < hi) for lo, hi in basis], axis=1)
    win_energy = nfft * (w * w).sum() / 2
    masks = masks.astype("f8") / win_energy
    v = np.empty((len(times), len(basis)))
    for offset in range(0, len(times), 360):
        part = frames[times[offset : offset + 360]]
        powers = np.abs(np.fft.rfft(w * part, n=nfft, axis=1)) ** 2
        v[offset : offset + len(part)] = 10 * np.log10(np.maximum(powers @ masks, 1e-13))
    return v.T


def pitch(x, times, floor):
    # Estimate in overlapping windows. Short sections are padded before Praat's analysis.
    p = np.zeros_like(times)
    c = np.zeros_like(times)
    for first in range(0, len(times), 4000):
        ts = times[first : first + 4000]
        start = max(0, round(FS * (ts[0] - 0.16)))
        stop = min(len(x), round(FS * (ts[-1] + 0.17)))
        piece = x[start:stop]
        if not np.any(piece):
            continue
        if len(piece) < int(0.12 * FS):
            piece = np.pad(piece, (0, int(0.12 * FS) - len(piece)))
        snd = pm.Sound(signal.resample_poly(piece, 1, 2), FS / 2)
        ac = snd.to_pitch_ac(
            time_step=HOP,
            pitch_floor=floor,
            pitch_ceiling=860,
            max_number_of_candidates=20,
            very_accurate=True,
            silence_threshold=0.04,
            voicing_threshold=0.435,
            octave_cost=0.055,
            octave_jump_cost=0.26,
            voiced_unvoiced_cost=0.13,
        )
        ids = np.clip(np.rint((ts - start / FS - ac.x1) / ac.dx).astype(int), 0, ac.n_frames - 1)
        p[first : first + len(ts)] = ac.selected_array["frequency"][ids]
        c[first : first + len(ts)] = ac.selected_array["strength"][ids]
    return p, c


def analyze(x, floor=None):
    cache = _window.get()
    if cache is not None and x.ndim == 1 and len(x) <= FS * 60 and floor in (None, 68, 105):
        # Repairs sometimes change a waveform in place. Object identities,
        # pointers and a few sampled positions cannot establish equivalence.
        key = (x.dtype.str, len(x), sha256(np.ascontiguousarray(x)).digest())
        if key in cache:
            cache.move_to_end(key)
        else:
            if len(cache) >= _MAX_TRACKS:
                cache.popitem(last=False)
            cache[key] = {}
        tracks = cache[key]
        if floor in tracks:
            return tracks[floor]
    else:
        tracks = {}

    def at_floor(value):
        if value not in tracks:
            if tracks:
                v = next(iter(tracks.values()))
                times, spec = v.t, (v.level, v.base, v.high, v.presence)
            else:
                times = np.arange(0, len(x) / FS, HOP)
                spec = spectral(x, times)
            hz, confidence = pitch(x, times, value)
            if cache is not None:
                for data in (times, hz, confidence, *spec):
                    data.setflags(write=False)
            tracks[value] = Track(times, hz, confidence, *spec, value)
        return tracks[value]

    result = at_floor(floor or 105)
    if floor is None:
        hz, confidence, level = result.p, result.conf, result.level
        robust = hz[(hz > 0) & (confidence > 0.68) & (level > np.percentile(level, 96) - 18)]
        if not len(robust) or np.median(robust) < 180 or np.mean(robust < 125) > 0.18:
            result = at_floor(68)
        tracks[None] = result
    return result


def metrics(v):
    # A flag marks an acoustic event only, not a verified pronunciation error.
    voiced = (v.p > 0) & (v.conf >= 0.6) & (v.level > v.typical - 14)
    jump = np.zeros(len(v.t))
    k = round(0.045 / HOP)
    if len(v.t) > k:
        both = voiced[:-k] & voiced[k:]
        jump[:-k][both] = np.abs(12 * np.log2(v.p[k:][both] / v.p[:-k][both]))
    flagged = [
        dict(at=round(i * HOP, 3), semitones=round(float(jump[i:j].max()), 2))
        for i, j in runs(jump >= 8, 6)
        if j - i >= 2
    ]
    ess = [round((b - a) * HOP * 1000) for a, b in v.fricatives()]
    return dict(
        jumps=len(flagged),
        jump_events=flagged,
        longest_fricative_ms=max(ess, default=0),
        fricatives_over_300ms=sum(t >= 300 for t in ess),
        voiced_seconds=round(float(np.sum(voiced) * HOP), 3),
    )


def match_key(v, r):
    """Accept only already synchronized guides, including octave-shifted performances."""
    if r is None:
        return None, 0.0
    matches = v.voice() & r.voice() & (v.conf > 0.65) & (r.conf > 0.57)
    if matches.sum() < min(75, max(10, len(v.t) // 6)):
        return None, 0.0
    delta = 12 * np.log2(v.p[matches] / r.p[matches])
    bins = np.arange(-24, 25)
    votes = np.array([np.sum(np.abs(delta - u) < 0.96) for u in bins])
    # Adjacent bins overlap. A whole take just five cents flat can give both
    # bins every vote. Pick the smaller typical residual, not the lower note.
    leaders = bins[votes == votes.max()]
    if votes.max() == 0:
        return None, 0.0
    if len(leaders) > 1:
        losses = np.array([np.median(np.abs(delta - u)) for u in leaders])
        leaders = leaders[np.isclose(losses, losses.min(), rtol=0, atol=1e-8)]
        if len(leaders) != 1:
            return None, 0.0
    key = leaders[0]
    share = np.mean(abs(delta - key) < 1.55)
    return (float(key) if share >= 0.53 else None), round(float(share), 3)


def smooth_level(level, seconds):
    return 10 * np.log10(blur(amp(level) ** 2 + 1e-14, max(0.8, seconds / HOP)))
