"""Conservative controls for an already-sung stem, with an optional aligned guide."""

from dataclasses import dataclass
import numpy as np
from scipy.ndimage import median_filter, gaussian_filter1d as blur
from .analysis import Track, HOP, runs, match_key


def interp(values, valid):
    i = np.flatnonzero(valid)
    if not len(i):
        raise ValueError("没有足够的清晰人声用于音高分析。")
    return np.interp(np.arange(len(valid)), i, values[i])


def st(p, center):
    return 12 * np.log2(np.maximum(1, p) / center)


def _consistent(x, sigma):
    n = max(5, int(round(sigma / HOP)) | 1)
    return median_filter(x, n, mode="nearest")


@dataclass
class Contour:
    hz: np.ndarray
    edits: np.ndarray
    voiced: np.ndarray
    key: float | None
    agreement: float
    center: float


def _short_plateaus(v, ref, t, r, horizon):
    """Keep a brief, stable non-octave move only when both flanks agree.

    The tuning pass also followed the guide. Its pitch is not independent
    evidence for an octave jump, so leave those to the existing safeguards.
    """
    strong = (v.voice() & ref.voice() & (v.conf > 0.80) & (ref.conf > 0.80)
              & (v.level > v.typical - 12) & (ref.level > ref.typical - 12)
              & (abs(t - r) < 0.65))
    keep = np.zeros_like(strong)
    for a, b in runs(v.voice() & (abs(t - horizon) > 5.2)):
        if not 16 <= b - a < 48 or a < 15 or b + 15 > len(t):
            continue
        # Leave two analysis hops for attack/release estimation. Never
        # protect an unrelated spike hidden in the middle of the note.
        core = slice(a + 2, b - 2)
        if not strong[core].all() or max(np.ptp(t[core]), np.ptp(r[core])) > 0.90:
            continue
        if np.max(abs(t[a:b] - np.median(t[core]))) > 1.3:
            continue
        for flank in (slice(a - 15, a - 3), slice(b + 3, b + 15)):
            if strong[flank].sum() < 10:
                break
            # Compare with the *local* pitch, not just the song median.
            sides = [f[flank][strong[flank]] for f in (t, r)]
            if max(np.ptp(side) for side in sides) > 1.5:
                break
            steps = [abs(np.median(f[core]) - np.median(side)) for f, side in zip((t, r), sides)]
            if min(steps) < 5.5 or max(steps) > 9.65:
                break
        else:
            keep[a:b] = True
    return keep


def contour(v: Track, ref: Track | None):
    """Keep the selected register. Use a guide only when it agrees across the clip."""
    key, agreement = match_key(v, ref)
    clean = v.voice()
    if clean.sum() < 10:
        return None
    reliable = clean & (v.conf > 0.66) & (v.level > v.typical - 13)
    if reliable.sum() < 10:
        reliable = clean
    center = float(np.median(v.p[reliable]))
    t = st(v.p, center)
    # Remove remote points from the *estimator*, not from the output.
    central = reliable & (t >= -7.9) & (t <= 7.4)
    if np.count_nonzero(central) < 8:
        central = reliable
    context = _consistent(interp(t, central), 0.38)
    observed = interp(t, clean)
    near = _consistent(observed, 0.285)
    clean_ref = np.zeros_like(clean)
    r = observed
    if key is not None:
        r = st(ref.p, center) + key
        voiced_guide = ref.voice()
        clean_ref = voiced_guide & (ref.conf > 0.48) & (r >= -8.55) & (r <= 8.6)
        # A reference transient can corroborate either side of a break, but cannot
        # alone force a new pitch over a stable sung vowel.
        clean_ref &= abs(r - context) < 6.6
    ref_good = clean_ref & (abs(r - context) < 5.0)
    expected = np.where(ref_good, 0.87 * r + 0.13 * context, context)
    gap = np.abs(t - expected)
    outlier = (gap > 7.2) & ((abs(t) > 8.1) | (abs(t - near) > 6.8) | ((abs(t - r) > 8.3) & clean_ref))
    # Find brief octave inversions that sit inside the singer's overall register.
    torn = clean & (abs(t - near) > 6.65) & (abs(t - expected) > 4.9)
    horizon = _consistent(observed, 1.06)
    overshoot = (abs(t - horizon) > 7.3) & (abs(t) > 7.1)
    flags = clean & (outlier | torn | overshoot)
    # A short register reversal immediately before a consonant often lacks a
    # second jump. Look for one unsupported side of an abrupt transition.
    for span_start, h in runs(clean, 4):
        if h - span_start < 22:
            continue
        diff = abs(observed[span_start + 10 : h] - observed[span_start : h - 10])
        for i, j in runs(diff > 7.6, 4):
            k = span_start + i + int(np.argmax(diff[i:j])) + 5
            if k - span_start >= 41 and h - k <= 56 and (h - k) < 0.75 * (k - span_start):
                anchor = np.median(observed[max(span_start, k - 33) : max(span_start, k - 6)])
                if abs(observed[h - 1] - anchor) > 6.9:
                    flags[k:h] |= (abs(observed[k:h] - anchor) > 4.4) & clean[k:h]
            if h - k >= 41 and k - span_start <= 42 and (k - span_start) < 0.72 * (h - k):
                anchor = np.median(observed[k + 7 : min(h, k + 33)])
                if abs(observed[span_start] - anchor) > 7.25:
                    flags[span_start:k] |= (abs(observed[span_start:k] - anchor) > 4.5) & clean[span_start:k]
    # Strong, stable intended notes are not detector glitches. With no reference
    # require a longer, narrower plateau and guard the surrounding transition.
    protected = np.zeros_like(clean)
    for a, b in runs(flags, 8):
        if b - a < 48:
            continue
        sl = slice(a + 4, b - 4)
        supported = clean[sl] & (v.conf[sl] > 0.78)
        if supported.mean() < 0.85:
            continue
        central_note = t[sl][supported]
        width = np.ptp(np.percentile(central_note, [10, 90]))
        confirmed = key is not None and np.mean(voiced_guide[sl] & (abs(t[sl] - r[sl]) < 1.1)) > 0.86
        if (
            confirmed
            and width < 1.45
            or (
                key is None
                and b - a >= 66
                and width < 0.82
                and 8.8 < abs(float(np.median(central_note))) < 13.2
            )
        ):
            protected[a:b] = True
            flags[a:b] = False
    if key is not None and agreement >= 0.70:
        protected |= _short_plateaus(v, ref, t, r, horizon)
        flags &= ~protected
    # Do not reinterpret a long, stable register shift or octave-separated phrase.
    for a, b in runs(flags, 8):
        if b - a > round(0.69 / HOP):
            supported = np.sum(ref_good[a:b] & (abs(t[a:b] - r[a:b]) > 7.2))
            if supported < 0.65 * (b - a):
                flags[a:b] = False
        elif b - a > round(0.29 / HOP):
            at_left = np.any(clean[max(0, a - 14) : a])
            at_right = np.any(clean[b : b + 14])
            # Real register leaps with an audible boundary keep their own contour.
            if not at_left and not at_right and np.mean(abs(t[a:b])) < 12:
                flags[a:b] = False
    if not np.any(clean & ~flags):
        return None
    # Extend through the two edges of a discontinuity, not through an adjacent note.
    for a, b in runs(flags, 6):
        i, j = max(0, a - 7), min(len(t), b + 7)
        edge = clean[i:j] & (abs(t[i:j] - expected[i:j]) > 2.2)
        flags[i:j] |= edge
    flags &= ~protected
    # Prevent clipped boundary estimates inside short syllables causing a second leap.
    trust = clean & ~flags
    if not trust.any():
        return None
    baseline = interp(t, trust)
    # Match a continuous excursion to the pitch on both sides. The original
    # guide may itself have an octave error or a non-vocal effect in the gap.
    for a, b in runs(flags, 12):
        mid = np.arange(a, b)
        other = np.concatenate((np.arange(max(a - 55, 0), a), np.arange(b, min(len(t), b + 55))))
        other = other[trust[other] & (abs(t[other]) < 8)]
        if len(other) < 8:
            continue
        stable = np.median(t[other])
        if np.median(abs(t[mid][clean[mid]] - stable)) > 7:
            context[a:b] = stable
            ref_good[a:b] = clean_ref[a:b] & (abs(r[a:b] - stable) < 4.9)
            baseline[a:b] = stable
    alternative = np.where(
        ref_good,
        0.88 * r + 0.12 * context,
        np.where(abs(baseline - context) < 4.4, 0.72 * baseline + 0.28 * context, context),
    )
    shifts = np.array([-19.01955, -12, 0, 12, 19.01955, 24.0])
    offsets = shifts[np.argmin(abs(t[:, None] + shifts - alternative[:, None]), axis=1)]
    fit = t + offsets
    blend = np.where(abs(fit - alternative) < 2.15, 0.56, 0.07)
    replacement = np.where(
        ref_good & (abs(fit - alternative) > 2.0),
        alternative,
        alternative + blend * np.clip(fit - alternative, -1.7, 1.7),
    )
    # A stable harmonic relative to both flanks is preferable to dragging the
    # whole dip to a non-musical median between two registers.
    for a, b in runs(flags, 7):
        valid = clean[a:b] & (t[a:b] < -10.4)
        if np.sum(valid) < 9:
            continue
        candidates = np.arange(max(0, a - 65), min(len(t), b + 65))
        ok = candidates[trust[candidates] & (abs(t[candidates]) < 7.6)]
        if len(ok) < 6:
            continue
        anchor = np.median(t[ok])
        middle = np.median(t[a:b][valid])
        shift = min([12.0, 19.01955, 24.0], key=lambda s: abs(middle + s - anchor))
        if key is not None:
            # A strong octave in the guide can identify which harmonic was lost.
            octaves = valid & clean_ref[a:b] & (abs(r[a:b] - t[a:b] - 12.0) < 1.7)
            if np.count_nonzero(octaves) >= max(7, 0.25 * np.sum(valid)):
                shift = 12.0
                anchor = np.median(r[a:b][octaves])
        if abs(middle + shift - anchor) < 2.9:
            replacement[a:b][valid] = (
                0.85 * (middle + shift) + 0.15 * anchor + 0.40 * np.clip(t[a:b][valid] - middle, -1.7, 1.7)
            )
    # Short, very high overshoots are more commonly octave doubling than a
    # lower-register note. Favour the nearby corrected vowel on the same side.
    for a, b in runs(flags, 8):
        high = clean[a:b] & (t[a:b] > 8.9)
        if high.sum() > 5:
            middle = np.median(t[a:b][high])
            if abs(middle - 12) < 4.2:
                near_tone = np.clip(t[a:b][high] - 12, middle - 13.2, middle - 10.8)
                restore = replacement[a:b][high]
                replacement[a:b][high] = np.where(abs(near_tone - restore) > 4.2, near_tone, restore)
        if key is not None and b - a < 16:
            agree = clean_ref[a:b] & (abs(t[a:b] - r[a:b]) < 0.9)
            if agree.sum() > 0.55 * (b - a) and abs(np.median(t[a:b])) < 6.8:
                flags[a:b] = False
    raw = np.where(flags, replacement, t)
    # Flag false peaks in the middle of a narrow vowel, retaining slides and vibrato.
    for _ in range(2):
        trace = interp(raw, clean)
        local = _consistent(trace, 0.236)
        spikes = clean & ~protected & (abs(trace - local) > 5.8)
        if not spikes.any():
            break
        raw[spikes] = local[spikes]
        flags |= spikes
    trace = interp(raw, clean)
    filtered = _consistent(trace, 0.045)
    smooth_st = blur(filtered + 0.17 * np.clip(trace - filtered, -0.66, 0.66), 3.4)
    return Contour(center * 2 ** (smooth_st / 12), flags, clean, key, agreement, center)


@dataclass
class Diction:
    start: int
    stop: int
    new_start: float
    new_stop: float
    left: int
    right: int
    from_guide: bool

    def summary(self):
        return {
            "at": round(self.start * HOP, 3),
            "before_ms": round((self.stop - self.start) * 5),
            "after_ms": round((self.new_stop - self.new_start) * 1000),
            "advance_ms": round((self.start * HOP - self.new_start) * 1000),
            "matched_guide": self.from_guide,
        }


def diction(v, ref=None):
    """Move stretched frication toward the guide and restore time to the next vowel.

    Each correction has two fixed outside boundaries, cannot overlap its neighbour
    and is dropped if there is insufficient voiced audio to stretch.
    """
    sounds = v.fricatives()
    guide = ref.fricatives(0.045) if ref is not None else []
    vowel = v.voice()
    corrected = []
    floor = 0
    for k, (a, b) in enumerate(sounds):
        size = (b - a) * HOP
        if size < 0.212:
            continue
        near = [
            (abs((j - a) * HOP), j, guide_end)
            for j, guide_end in guide
            if abs(j - a) * HOP <= min(0.32, 0.15 + size * 0.31) and j >= floor
        ]
        matched = min(near) if near else None
        if matched:
            _, j, guide_end = matched
            if (guide_end - j) * HOP >= 0.86 * size and size < 0.315:
                continue
            target_len = float(np.clip((guide_end - j) * HOP + 0.024, 0.108, 0.205))
            delta = float(np.clip((j - a) * HOP * 0.9, -0.235, 0.105))
        else:
            if size < 0.25:
                continue
            target_len = float(np.clip(0.385 * size, 0.146, 0.192))
            delta = 0.0
        # Avoid destroying a cluster of short consonants or pulling in a rest.
        next_consonant = sounds[k + 1][0] if k + 1 < len(sounds) else len(v.t) - 1
        right = min(b + round(max(0.30, min(0.65, size * 1.1)) / HOP), next_consonant - 2, len(v.t) - 1)
        near_vowel = np.flatnonzero(vowel[b:right])
        if len(near_vowel) < 18 or near_vowel[0] * HOP > 0.085:
            continue
        gaps = np.flatnonzero(np.diff(near_vowel) > 11)
        end = near_vowel[gaps[0]] if len(gaps) else near_vowel[-1]
        right = min(right, b + int(end) + 2)
        if right <= b + 15:
            continue
        # A short release cannot support redistribution of a much longer hiss.
        # Leave the timing alone instead of creating a synthetic sustained vowel.
        if size > 0.35 and size > 3.25 * (right - b) * HOP:
            continue
        left = max(
            corrected[-1].right if corrected else 0,
            a - round(max(0.14, min(0.60, abs(delta) * 2.5 + 0.1)) / HOP),
        )
        delta = max(delta, -0.52 * (a - left) * HOP)
        delta = min(delta, 0.62 * (a - left) * HOP, size * 0.82 - target_len)
        target_start = a * HOP + delta
        target_end = max(target_start + target_len, (b - 2.25 * (right - b)) * HOP)
        if target_end - target_start > 0.224:
            target_start = min(a * HOP, target_end - 0.214)
        if target_end - target_start > 0.79 * size or target_end >= b * HOP - 0.025:
            continue
        if matched:
            floor = matched[2]
        corrected.append(Diction(a, b, target_start, target_end, left, right, bool(matched)))
    return corrected
