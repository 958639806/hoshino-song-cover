"""Timing evidence that crosses single syllables. No lyric, title or song ID lookup."""

from dataclasses import dataclass
import numpy as np
from scipy.ndimage import gaussian_filter1d as blur
from .analysis import HOP, runs, smooth_level


@dataclass
class Warp:
    kind: str
    source: np.ndarray
    target: np.ndarray

    def report(self):
        return dict(
            kind=self.kind,
            start=round(float(self.source[0]), 3),
            end=round(float(self.source[-1]), 3),
            anchor_count=len(self.source) - 2,
            largest_offset_ms=round(np.max(np.abs(self.source - self.target)) * 1000),
        )


def has_overlap(a, b, intervals):
    return any(b > i and a < j for i, j in intervals)


def candidate(kind, source, target):
    s = np.asarray(source, dtype="f8")
    d = np.asarray(target, dtype="f8")
    if not np.all(np.diff(s) > 0.003):
        return None
    speeds = np.diff(d) / np.diff(s)
    if speeds.min() < 0.28 or speeds.max() > 3.75:
        return None
    return Warp(kind, s, d)


def drift_groups(v, ref, occupied):
    """Require three consecutive corroborating noises before a large clock edit."""
    vs = v.fricatives(0.030)
    rs = ref.fricatives(0.030)
    rs_onsets = np.array([i for i, _ in rs])
    candidates = []
    for i in range(len(vs) - 2):
        p = np.array(vs[i : i + 3]) * HOP
        if min(np.diff(p[:, 0])) < 0.115 or max(np.diff(p[:, 0])) > 1.77:
            continue
        if np.max(p[:, 1] - p[:, 0]) > 0.245:
            continue
        x = np.searchsorted(rs_onsets, (p[0, 0] + np.array([-0.51, 0.51])) / HOP)
        for j in range(x[0], min(x[1], len(rs) - 2)):
            q = np.array(rs[j : j + 3]) * HOP
            offsets = q[:, 0] - p[:, 0]
            skew = float(np.median(offsets))
            if np.ptp(offsets) > 0.095 or not 0.116 < abs(skew) < 0.50:
                continue
            if np.min(abs(offsets)) < 0.072 or np.max(q[:, 1] - q[:, 0]) > 0.26:
                continue
            # Require a unique match: favour near-synchronous alternatives.
            others = np.min(abs(p[:, 0, None] - rs_onsets[None, :] * HOP), axis=1)
            if np.sum(others < 0.065) >= 2:
                continue
            candidates.append((float(np.ptp(offsets) + abs(skew) * 0.1), i, j, skew))
    out = []
    for _, i, j, skew in sorted(candidates):
        p = np.array(vs[i : i + 3]) * HOP
        q = np.array(rs[j : j + 3]) * HOP
        left = max(0, vs[i - 1][1] * HOP + 0.012 if i else 0, p[0, 0] - 0.98)
        right = min(vs[i + 3][0] * HOP - 0.012 if i + 3 < len(vs) else v.t[-1], p[-1, 1] + 0.66)
        if has_overlap(left, right, occupied):
            continue
        delta = 0.84 * skew
        delta = np.clip(delta, -0.59 * (p[0, 0] - left), 0.59 * (right - p[-1, 1]))
        if abs(delta) < 0.098:
            continue
        anchors = [(left, left)]
        for k in range(3):
            x, y = p[k]
            relative_shift = delta + 0.28 * (q[k, 0] - x - skew)
            dur = float(np.clip(q[k, 1] - q[k, 0] + 0.025, (y - x) * 0.55, (y - x) * 1.1))
            anchors.extend([(x, x + relative_shift), (y, x + relative_shift + dur)])
            if k < 2 and p[k + 1, 0] - y > 0.86:
                # A substantial rest in both stems is a stronger cue than linear interpolation.
                pa, pb = round(y / HOP), round(p[k + 1, 0] / HOP)
                ga, gb = round(q[k, 1] / HOP), round(q[k + 1, 0] / HOP)
                quiet = runs(v.level[pa:pb] < v.typical - 15, 2)
                quiet_ref = runs(ref.level[ga:gb] < ref.typical - 12, 2)
                if quiet and quiet_ref:
                    a, b = max(quiet, key=lambda t: t[1] - t[0])
                    c, d = max(quiet_ref, key=lambda t: t[1] - t[0])
                    mid = (pa + 0.5 * (a + b)) * HOP
                    goal = (ga + 0.5 * (c + d)) * HOP
                    if (
                        min(b - a, d - c) >= 19
                        and abs((goal - mid) - skew) < 0.30
                        and min(mid - y, p[k + 1, 0] - mid) > 0.25
                    ):
                        anchors.append((mid, 0.9 * goal + 0.1 * (mid + delta)))
        if delta < 0:
            # Give time to the final sustained vowel, protect the next syllable.
            edge = p[-1, 1] + min(0.19, (right - p[-1, 1]) * 0.48)
            anchors.append((edge, edge + delta * 0.17))
        anchors.append((right, right))
        s, d = np.array(anchors).T
        op = candidate("consonant_group", s, d)
        if op:
            occupied.append((left, right))
            out.append(op)
    return out


def rest_edges(v, r, occupied):
    """Lengthen an existing vowel into an early release, with a hard stop before the next word."""
    out = []
    quiet = (v.level < v.typical - 16) & ~v.noisy()
    valid = v.voice()
    strong = (r.level > r.typical - 8.0) & (r.p > 0)
    for a, b in runs(quiet, 4):
        if not 0.145 <= (b - a) * HOP <= 0.52 or np.mean(strong[a:b]) < 0.63:
            continue
        prior = np.flatnonzero(valid[max(0, a - 65) : a]) + max(0, a - 65)
        if len(prior) < 20 or (a - prior[-1]) * HOP > 0.05:
            continue
        last = int(prior[-1])
        end = last - 4
        cut = np.flatnonzero(np.diff(prior) > 6)
        start = int(prior[cut[-1] + 1] if len(cut) else prior[0])
        if end - start < 15 or has_overlap(start * HOP, b * HOP, occupied):
            continue
        reserve = max(0.045, min(0.102, 0.30 * (b - a) * HOP))
        extra = min((b - a) * HOP - reserve, (end - start) * HOP * 1.3)
        if extra < 0.063:
            continue
        times = np.array([start, end, b]) * HOP
        op = candidate("vowel_release", times, times + [0, extra, 0])
        if op is not None:
            occupied.append((times[0], times[-1]))
            out.append(op)
    return out


def plan(v, r, events):
    if r is None:
        return []
    occupied = [(e.left * HOP, e.right * HOP) for e in events]
    shifts = drift_groups(v, r, occupied)
    shifts.extend(rest_edges(v, r, occupied))
    return sorted(shifts, key=lambda w: w.source[0])


def quiet_releases(v, ref, c):
    """Lower the exposed tail only where there is evidence of a guide rest."""
    out = np.zeros_like(v.level)
    if ref is None:
        return out, []
    level = smooth_level(v.level, 0.024)
    rl = smooth_level(ref.level, 0.018)
    voiced = v.voice()
    falling = rl < ref.typical - 8.55
    bridged = np.zeros_like(falling)
    edits = []
    for i, j in runs(falling, 18):
        if j - i < 32:
            continue
        if np.sum(c.edits[max(0, i - 10) : j + 10]) < 9:
            continue
        presence = (level[i:j] > v.typical - 18) & voiced[i:j]
        if np.sum(presence) < 15:
            continue
        gain = min(17.0, max(5.5, float(np.median(ref.typical - rl[i:j]))))
        out[i:j] = -gain
        bridged[i:j] = ~falling[i:j]
        edits.append([round(i * HOP, 3), round(j * HOP, 3), round(gain, 1)])
    out = blur(out, 9)
    # Joining nearby rests keeps noisy releases suppressed, but can swallow
    # a brief voiced nucleus. Restore only the jointly voiced span,
    # never the surrounding quiet frames or an octave repair itself.
    if bridged.any() and c.key is not None:
        aligned = abs(12 * np.log2(np.maximum(1.0, v.p) / np.maximum(1.0, ref.p)) - c.key) < 0.85
        clear = (bridged & voiced & ref.voice() & aligned & ~c.edits
                 & (v.conf > 0.75) & (ref.conf > 0.75)
                 & (v.level > v.typical - 12) & (ref.level > ref.typical - 10))
        for a, b in runs(clear):
            if b - a < 5:
                continue
            # Pin both end frames so interpolated sample gain cannot raise
            # the preceding breath. Keep the 10–15 ms ramps inside the vowel.
            width = min(3, (b - a - 1) // 2)
            edge = np.cos(np.linspace(0., np.pi / 2, width + 1)[:-1]) ** 2
            out[a:a + width] *= edge
            out[a + width:b - width] = 0.
            out[b - width:b] *= edge[::-1]
    # Suppress isolated, weak voiced remnants immediately after a release.
    # Require a flagged octave artifact, quiet flanks and low high-band content.
    active = v.level > v.typical - 13.0
    for i, j in runs(active, 2):
        if not 3 <= j - i <= 12 or not c.edits[i:j].any():
            continue
        if np.max(v.high[i:j]) > v.typical - 18 or np.max(v.level[i:j]) > v.typical - 4:
            continue
        if np.any(active[max(0, i - 15) : i]) or np.any(active[j : j + 8]):
            continue
        knob = np.zeros_like(out)
        knob[max(0, i - 3) : j + 3] = -12
        out = np.minimum(out, blur(knob, 2.7))
        edits.append([round(i * HOP, 3), round(j * HOP, 3), 12.0])
    return out, edits
