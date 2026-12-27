"""Conservative second attempt for short residual doubles on a steady vowel.

Pitch-synchronous overlap-add sometimes preserves a dominant harmonic at its
old frequency. Only borrow cycles from this stem when the two neighbouring
waveforms agree in pitch, periodicity, timbre and loudness.
"""

import numpy as np
from .media import FS, rms, db
from .analysis import HOP, runs


def corr(a, b):
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1.0e-14))


def period_at(x, edge, guess, left):
    length = round(guess * 2.7)
    window = x[edge - length : edge] if left else x[edge : edge + length]
    scores = []
    for p in range(round(0.947 * guess), round(1.054 * guess) + 1):
        other = x[edge - length - p : edge - p] if left else x[edge + p : edge + p + length]
        scores.append((corr(window, other), p))
    return max(scores)


def patch(y, start, stop, hz):
    """Crossfade neighbouring cycles at a whole-cycle boundary; no added oscillator."""
    estimate = FS / hz
    guard = max(round(FS * 0.026), round(2.7 * estimate))
    i, j = start - guard, stop + guard
    if i < estimate * 5 or len(y) - j < estimate * 5:
        return None
    c1, p1 = period_at(y, i, estimate, True)
    c2, p2 = period_at(y, j, estimate, False)
    if min(c1, c2) < 0.958 or abs(p1 / p2 - 1) > 0.037:
        return None
    left = y[i - p1 : i]
    v = np.arange(p1) / p1

    def target(k):
        return np.interp(v * p2, np.arange(p2 + 1), y[k : k + p2 + 1])

    score, j = max((corr(left, target(k)), k) for k in range(j - p2 // 2, j + p2 // 2 + 1))
    right = y[j : j + p2]
    if score < 0.94 or abs(db(rms(left) / rms(right))) > 3.2:
        return None
    n = j - i
    count = round(n / ((p1 + p2) * 0.5))
    if count < 7 or abs(count * FS / n / hz - 1) > 0.045:
        return None
    # Wrap at the measured, aligned endpoints of the supplied sample periods.
    w = np.arange(n) / n
    phase = (w * count) % 1
    a = np.interp(phase * p1, np.arange(p1 + 1), y[i - p1 : i + 1])
    b = np.interp(phase * p2, np.arange(p2 + 1), y[j : j + p2 + 1])
    f = 0.5 - 0.5 * np.cos(np.pi * w)
    return i, j, a * (1 - f) + b * f


def recover_periods(y, c, rendered, events, warps):
    recovered = []
    occupied = [(e.left * HOP, e.right * HOP) for e in events]
    occupied.extend((w.source[0], w.source[-1]) for w in warps)
    for a, b in runs(c.edits, 5):
        if b - a < 10 or b - a > 50 or a < 22 or b + 22 > len(c.hz):
            continue
        if any(lo < b * HOP + 0.11 and hi > a * HOP - 0.11 for lo, hi in occupied):
            continue
        centre = c.hz[a:b]
        observed = rendered.p[a:b]
        wrong = (abs(12 * np.log2(np.maximum(1.0, observed) / centre) - 12) < 1.3) & (
            rendered.conf[a:b] > 0.73
        )
        if np.mean(wrong) < 0.45:
            continue
        sides = np.r_[a - 15 : a - 6, b + 6 : b + 15]
        ref = rendered.p[sides]
        if np.any(ref <= 0) or np.min(rendered.conf[sides]) < 0.8:
            continue
        base = float(np.median(ref))
        if np.ptp(12 * np.log2(ref / base)) > 1.2 or abs(np.median(centre) / base - 1) > 0.065:
            continue
        result = patch(y, round(a * HOP * FS), round(b * HOP * FS), base)
        if result is None:
            continue
        i, j, signal = result
        if abs(db(rms(signal) / rms(y[i:j]))) > 3.5:
            continue
        y[i:j] = signal
        recovered.append([round(i / FS, 3), round(j / FS, 3)])
    return recovered
