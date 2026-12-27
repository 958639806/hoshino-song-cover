"""Matched syllable landmarks, with a single pitch-preserving local time warp."""

from dataclasses import dataclass
from bisect import bisect_left, bisect_right
import numpy as np
from scipy import signal
from scipy.ndimage import gaussian_filter1d as blur
from .media import FS, db, rms
from .analysis import smooth_level


@dataclass(frozen=True)
class Pair:
    src: float
    dst: float
    confidence: float


def matching(left, right, limit=0.16):
    """Monotone one-to-one syllable matches. Skip conflicts and ambiguous repeats."""
    source = left.peaks(0.22)
    guide = right.peaks(0.22)
    times = [m.time for m in guide]
    candidates = []
    for i, m in enumerate(source):
        low = bisect_left(times, m.time - limit)
        r = bisect_right(times, m.time + limit)
        for j in range(low, r):
            g = guide[j]
            if g.phone != m.phone:
                continue
            gap = abs(g.time - m.time)
            conf = (g.confidence * m.confidence) ** 0.5
            if conf < 0.34 or (gap > 0.105 and conf < 0.80):
                continue
            if any(
                abs(m.time - other.time) <= gap + 0.035 and other.phone == m.phone and other is not g
                for other in guide[low:r]
            ):
                continue
            candidates.append((i, j, conf - 0.62 * gap / limit, Pair(m.time, g.time, conf)))
    # A Fenwick tree makes chain selection feasible for full-length stems.
    best = [(0.0, -1)] * (len(guide) + 1)
    history = []
    k = 0
    while k < len(candidates):
        row = candidates[k][0]
        pending = []
        while k < len(candidates) and candidates[k][0] == row:
            _, j, cost, pair = candidates[k]
            parent = (0.0, -1)
            pos = j
            while pos > 0:
                parent = max(parent, best[pos])
                pos -= pos & -pos
            pending.append((j + 1, (parent[0] + cost, k)))
            history.append(parent[1])
            k += 1
        for pos, state in pending:
            while pos < len(best):
                best[pos] = max(best[pos], state)
                pos += pos & -pos
    chain = []
    idx = max(best)[1]
    while idx >= 0:
        chain.append(candidates[idx][-1])
        idx = history[idx]
    return chain[::-1]


def moves(pairs, duration, locked=()):
    """Require agreement from neighbours for large or low-confidence moves."""
    out = []
    if len(pairs) < 3:
        return out
    for i, p in enumerate(pairs):
        delta = p.dst - p.src
        if abs(delta) < 0.029 or any(a - 0.06 < p.src < b + 0.06 for a, b in locked):
            continue
        nearby = pairs[max(0, i - 2) : i] + pairs[i + 1 : i + 3]
        votes = [
            q.dst - q.src
            for q in nearby
            if abs(q.src - p.src) < 1.05 and delta * (q.dst - q.src) > 0 and abs(q.dst - q.src) > 0.013
        ]
        if not votes and (p.confidence < 0.71 or abs(delta) > 0.075):
            continue
        if abs(delta) > 0.105 and len(votes) < 2:
            continue
        left = p.src - (pairs[i - 1].src if i else 0.0)
        right = (pairs[i + 1].src if i + 1 < len(pairs) else duration) - p.src
        # Preserve a fragile syllable in a fast cluster. Reduce the entire
        # neighbouring move, rather than compressing it between two words.
        fragile = any(abs(q.src - p.src) < 0.33 and q.confidence < 0.70 for q in pairs[max(0, i - 3) : i + 4])
        gain = 0.82 if votes else 0.61
        shift = float(np.clip(delta * gain, -min(0.072, 0.37 * left), min(0.072, 0.37 * right)))
        if fragile:
            shift *= 0.35
        if abs(shift) > 0.010:
            out.append((p.src, shift))
    return out


def clock(duration, anchors, shifts, locked=()):
    # There are zero-displacement knots around every isolated edit and at all
    # protected boundaries. The inverse map must be strictly increasing.
    knots = {0.0: 0.0, duration: 0.0}
    for a, b in locked:
        knots[max(0.0, a)] = 0.0
        knots[min(duration, b)] = 0.0
    for a in anchors:
        knots[a.src] = 0.0
    for t, d in shifts:
        knots[t] = d
        for edge in (t - 0.31, t + 0.31):
            if 0 < edge < duration and all(abs(edge - u) > 0.19 for u, _ in shifts):
                knots[edge] = 0.0
    times = np.array(sorted(knots))
    delays = np.array([knots[t] for t in times])
    for _ in range(3):
        for j in range(1, len(times)):
            margin = 0.36 * (times[j] - times[j - 1])
            if abs(delays[j] - delays[j - 1]) > margin:
                if abs(delays[j]) > abs(delays[j - 1]):
                    delays[j] = delays[j - 1] + np.sign(delays[j] - delays[j - 1]) * margin
                else:
                    delays[j - 1] = delays[j] + np.sign(delays[j - 1] - delays[j]) * margin
    if np.any(np.diff(times + delays) <= 0):
        raise ValueError("对齐时间顺序无效。")
    return times, times + delays


def wsola(x, src, dst):
    """Windowed waveform similarity overlap-add, operating only where clocks differ."""
    changed = np.flatnonzero(np.abs(src - dst) > 0.0001)
    if not len(changed):
        return x.copy()
    # 40 ms grains with 10 ms hops. Do not change pitch to hit a word onset.
    hop = round(0.01 * FS)
    size = 4 * hop
    search = round(0.006 * FS)
    weight = np.sin(np.pi * (np.arange(size) + 0.5) / size) ** 2
    padding = size + search
    padded = np.pad(x, padding)
    result = x.copy()
    spans = []
    for k in changed:
        lo = max(0, round(dst[max(0, k - 1)] * FS))
        hi = min(len(x), round(dst[min(k + 1, len(dst) - 1)] * FS))
        if spans and lo <= spans[-1][1] + size:
            spans[-1] = (spans[-1][0], max(hi, spans[-1][1]))
        else:
            spans.append((lo, hi))
    for lo, hi in spans:
        if hi - lo < 2 * hop:
            continue
        out = np.zeros(hi - lo + 3 * size)
        den = np.zeros_like(out)
        last = None
        for n in range(-size // 2, hi - lo + size // 2, hop):
            time = lo + n
            pos = round(np.interp(time / FS, dst, src) * FS)
            if time < 0 or time >= len(x):
                pos = time
            origin = pos + padding - size // 2
            radius = min(search, round(1.12 * abs(pos - time)))
            if last is not None and radius >= 2:
                test = padded[origin - radius : origin + radius + size - hop]
                tmpl = last[hop:]
                den2 = np.r_[0.0, np.cumsum(test * test)]
                mag = np.sqrt(np.maximum(den2[len(tmpl) :] - den2[: -len(tmpl)], 0.0) + 1.0e-13)
                similarity = signal.correlate(test, tmpl, "valid", method="fft") / (
                    np.linalg.norm(tmpl) * mag + 1.0e-14
                )
                penalty = np.linspace(-1.0, 1.0, len(similarity)) ** 2 * 0.17
                origin += int(np.argmax(similarity - penalty)) - radius
            grain = padded[origin : origin + size]
            at = n + size // 2
            out[at : at + size] += grain * weight
            den[at : at + size] += weight
            last = grain
        part = out[size : size + hi - lo] / np.maximum(den[size : size + hi - lo], 1.0e-9)
        if abs(db(rms(part) / rms(x[lo:hi]))) > 3.0 or not np.isfinite(part).all():
            continue
        fade = np.sin(np.linspace(0, np.pi / 2, min(hop, (hi - lo) // 2))) ** 2
        part[: len(fade)] = part[: len(fade)] * fade + x[lo : lo + len(fade)] * (1 - fade)
        part[-len(fade) :] = part[-len(fade) :] * fade[::-1] + x[hi - len(fade) : hi] * (1 - fade[::-1])
        result[lo:hi] = part
    return result


def word_gain(v, ref, pairs, src, dst):
    """Use relative stress, not the absolute level of the reference singer."""
    t = v.t
    points = [0.0]
    gains = [0.0]
    if ref is None:
        return np.zeros_like(t)
    body = smooth_level(v.level, 0.057) - smooth_level(v.level, 0.73)
    other = smooth_level(ref.level, 0.057) - smooth_level(ref.level, 0.73)
    for p in pairs:
        if p.confidence < 0.45:
            continue
        a = float(np.interp(p.src, src, dst)) + 0.041
        b = p.dst + 0.041
        if not 0.085 < a < t[-1] - 0.105:
            continue
        difference = np.interp(b, t, other) - np.interp(a, t, body)
        gain = np.clip(difference * 0.44 * p.confidence, -1.35, 1.35)
        if a - points[-1] > 0.47:
            points.extend([points[-1] + 0.166, a - 0.178])
            gains.extend([0.0, 0.0])
        points.append(a)
        gains.append(gain)
    if t[-1] - points[-1] > 0.27:
        points.append(points[-1] + 0.17)
        gains.append(0.0)
    points.append(t[-1])
    gains.append(0.0)
    voiced = blur(v.voice().astype(float), 3)
    return blur(np.interp(t, points, gains), 4) * voiced
