"""Phrase breaks follow corroborated boundaries, without inventing breaths."""

import numpy as np
from scipy.ndimage import gaussian_filter1d as blur
from .analysis import HOP, runs
from .media import FS
from .repair import multiply


def shift_samples(x, positions):
    """Four-point interpolation of the original voice; no oscillator or new sound."""
    p = np.clip(positions, 1.0, len(x) - 2.0001)
    j = np.floor(p).astype(int)
    t = p - j
    a, b, c, d = x[j - 1], x[j], x[j + 1], x[j + 2]
    return b + 0.5 * t * ((c - a) + t * ((2 * a - 5 * b + 4 * c - d) + t * (3 * (b - c) + d - a)))


def phrase_ends(x, v, ref, shift, pairs=()):
    if ref is None or shift is None or not np.any(v.voice()):
        return x.copy(), []
    sig = v.voice()
    midpoint = np.median(v.p[sig])
    rp = ref.p * 2 ** (shift / 12.0)
    tone = abs(12 * np.log2(np.maximum(1.0, rp) / midpoint)) < 9.1
    support = ref.voice() & (ref.conf > 0.60) & (ref.level > ref.typical - 10.5) & tone
    confirmed = [(a, b) for a, b in runs(support, 10) if b - a > 11]
    source = [(a, b) for a, b in runs(sig & (v.level > v.typical - 14), 6) if b - a > 15]
    glevel = ref.typical
    vlevel = v.typical
    shape = np.zeros_like(v.t)
    actions = []
    out = x.copy()
    mask_ref = ref.noisy()
    mask_v = v.noisy()
    # Leave the clip boundary untouched. A cut-off word is not evidence of a rest.
    for (a, b), (c, _) in zip(confirmed, confirmed[1:]):
        if b - a < 28 or c - b < 34:
            continue
        if np.mean(support[b:c]) > 0.16:
            continue
        # The previous and next pitches must both be consistent with real speech.
        prior = next(((i, j) for i, j in source if i + 17 <= b < j + 11), None)
        if prior is None:
            continue
        i, j = prior
        window = slice(b - 25, b)
        overlap = sig[window] & support[window]
        if np.sum(overlap) < 10:
            continue
        spread = abs(12 * np.log2(v.p[window][overlap] / rp[window][overlap]))
        if np.median(spread) > 2.7:
            continue
        if any(b * HOP + 0.038 < pt.dst < c * HOP - 0.060 and pt.confidence > 0.57 for pt in pairs):
            continue
        tail = (j - b) * HOP
        following = next((k for k, _ in source if k >= j), len(v.t))
        # The guide may have a reverb or an unpitched effect after the actual stop.
        # A caesura is supported by a level drop or a sustained unvoiced section.
        cutoff = min(j, c)
        if 0.16 <= tail < 0.85 and j <= c + 3 and following >= j + 10:
            if np.mean(mask_v[b:cutoff]) > 0.06:
                continue
            pivot = np.median(v.p[max(i, b - 34) : b - 12])
            last = np.median(v.p[j - 18 : j - 3])
            bend = 12 * np.log2(max(1.0, last) / max(1.0, pivot))
            weak_level = np.median(ref.level[b : min(c, b + 36)]) < glevel - 10.0
            hollow = np.mean(ref.conf[b:cutoff] > 0.62) < 0.15
            if not weak_level and not (hollow and bend > 2.55):
                continue
            if np.mean(mask_ref[b : min(c, b + 25)]) > 0.62:
                continue
            # Fade the sustained vowel; end the gain change before the next attack.
            before = max(i + 4, b - 7)
            after = min(j - 5, b + round(np.clip(tail * 0.36, 0.085, 0.125) / HOP))
            if after <= before + 8:
                continue
            soft = np.linspace(0, 1, after - before)
            curve = -44 * (1 - np.cos(soft * np.pi / 2)) ** 1.36
            shape[before:after] = np.minimum(shape[before:after], curve)
            shape[after:j] = -44.0
            exit_at = min(len(shape), j + 9, following)
            shape[j:exit_at] = np.linspace(-44.0, 0.0, exit_at - j)
            capped = False
            if bend > 2.55 and pivot > 0:
                # Slow only the unsupported glide under the fading part. Return
                # to the unaltered clock when the vowel is below audibility.
                start = max(i, b - 33)
                cap = pivot * 2 ** (1.58 / 12.0)
                rate = blur(np.clip(cap / np.maximum(1.0, v.p[start:after]), 0.78, 1.0), 3.8)
                rate[:6] = 1 + (rate[:6] - 1) * np.linspace(0, 1, 6)
                delta = np.zeros(after - start)
                delta[1:] = np.cumsum((rate[1:] + rate[:-1]) * 0.5 - 1.0) * HOP * FS
                lo, hi = round(start * HOP * FS), round(j * HOP * FS)
                p = np.arange(lo, hi, dtype=float)
                y = shift_samples(x, p + np.interp(p / FS, v.t[start:after], delta))
                fade = min(round(0.017 * FS), len(y) // 4)
                y[-fade:] = x[hi - fade : hi] + (y[-fade:] - x[hi - fade : hi]) * np.linspace(1, 0, fade)
                out[lo:hi] = y
                capped = True
            actions.append(
                dict(
                    kind="release",
                    reference_end=round(float(b * HOP), 3),
                    old_end=round(float(j * HOP), 3),
                    fade_end=round(float(after * HOP), 3),
                    glide_softened=capped,
                )
            )
        elif j < b + 24 and 0.21 <= (c - b) * HOP <= 0.65 and b + 15 < following < c - 7:
            # A pause already exists but the next onset is leaking into a weak gap.
            gap = v.level[b:c]
            if np.mean(mask_v[b:c]) > 0.10 or np.median(ref.level[b:c]) > glevel - 8.8:
                continue
            if gap.min() > vlevel - 15 or np.max(support[b:c]):
                continue
            left = max(b, j - 5)
            right = min(c, following + 21)
            if right - left < 22 or np.max(v.level[following : min(right, following + 8)]) > vlevel - 6:
                continue
            duration = right - left
            gain = -10.0 * np.sin(np.pi * np.arange(duration) / duration) ** 1.4
            shape[left:right] = np.minimum(shape[left:right], gain)
            actions.append(
                dict(kind="articulation_gap", start=round(left * HOP, 3), end=round(right * HOP, 3))
            )
    return multiply(out, v.t, blur(shape, 1.4)), actions
