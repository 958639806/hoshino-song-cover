"""Small, phase-continuous edits to sustained vowels in the existing recording."""

import numpy as np
from scipy.ndimage import gaussian_filter1d as blur
from .media import FS, amp
from .analysis import HOP, runs
from .phrasing import shift_samples
from .wordtiming import wsola


def held(v, marks=()):
    mask = v.voice() & (v.level > v.typical - 13.0) & (v.conf > 0.77)
    if mask.sum() < 60:
        return []
    f = np.interp(v.t, v.t[mask], 12 * np.log2(v.p[mask]))
    trend = blur(f, 10)
    # Exclude note attacks, portamento, and runs through another syllable.
    stable = mask & (np.abs(np.gradient(trend) / HOP) < 8.5) & (abs(f - trend) < 0.9)
    for m in marks:
        idx = round(m.time / HOP)
        if m.confidence > 0.47:
            stable[max(0, idx - 5) : idx + 5] = False
    found = []
    for i, j in runs(stable, 7):
        if j - i < 83 or np.mean(mask[i:j]) < 0.87:
            continue
        target = f[i:j]
        wander = np.ptp(np.percentile(target, [10, 90]))
        if wander > 1.48:
            continue
        # Measure existing natural vibrato in cents and refuse to double it.
        time = v.t[i:j] - v.t[i]
        residual = target - blur(target, 11)
        win = np.hanning(j - i)
        band = np.exp(2j * np.pi * np.outer(np.arange(4.0, 7.2, 0.16), time))
        depth = 200 * np.max(abs(band @ (residual * win))) / max(1.0, win.sum())
        if depth > 25 or np.std(residual) > 0.225:
            continue
        found.append((i, j, float(depth)))
    return found


def expression(x, v, marks=(), amount=1.0):
    if not 0 <= amount <= 1.0:
        raise ValueError("自然长音强度范围为 0 到 1。")
    if amount <= 0:
        return x.copy(), []
    out = x.copy()
    summary = []
    for i, j, present in held(v, marks):
        a, b = round(i * HOP * FS), min(len(x), round(j * HOP * FS))
        length = (b - a) / FS
        t = np.arange(b - a) / FS
        pos = t / length
        # Slow swells are tied to the vowel rather than a constant compressor.
        gate = np.sin(np.pi * 0.5 * np.clip((t - 0.08) / min(0.21, length * 0.39), 0, 1)) ** 2
        # At a cut the caller may append more audio. Leave the final 5 ms
        # of a cut-off vowel sample-exact instead of fading up to the last sample.
        edge = 0.005 if b == len(x) else 0.0
        gate *= np.sin(np.pi * 0.5 * np.clip((length - t - edge) / 0.15, 0, 1)) ** 2
        center = float(np.median(v.p[i:j]))
        drift = np.median(v.p[j - 8 : j]) - np.median(v.p[i : i + 8])
        rate = np.clip(4.98 + 0.28 * np.sin(center * 0.021) + 0.09 * np.sign(drift), 4.6, 5.35)
        cycles = rate * t * (0.976 + 0.045 * pos) + 0.014 * np.sin(2 * np.pi * t * 1.6)
        phase = 2 * np.pi * cycles + 1.63 * np.sin(center * 0.013)
        # A time-varying delay imparts small pitch variation without replacing
        # formants or fabricating voiced material. Both ends land on the old clock.
        extent = np.clip((length - 0.34) / 0.37, 0.26, 1.0)
        cents = float(min(19.0, max(0.0, 17.6 - 1.12 * present)) * extent * amount)
        if cents < 3.0:
            cents = 0.0
        delay = -(2 ** (cents / 1200.0) - 1.0) * FS / (2 * np.pi * rate) * np.cos(phase) * gate
        air = v.presence[i:j] - v.level[i:j]
        harsh = float(np.median(air[-13:]) - np.median(air[len(air) // 4 : 2 * len(air) // 3]))
        fall = float(np.median(v.level[j - 10 : j]) - np.median(v.level[i:j]))
        tail = 0.0
        stretch = 0.0
        # A late weak/raspy release can be over-stretched by the earlier
        # retuning. Spend a little more time in the clean vowel, not the hiss.
        if length > 0.63 and harsh > 4.2 and fall < -2.0 and j < len(v.t) - 3:
            tail = float(np.clip((harsh - 3) * 1.46, 0, 8.6)) * amount
            move = min(0.082, length * 0.106) * amount
            p = np.array([0.0, length * 0.33, length - 0.272, length - 0.035, length])
            q = p.copy()
            q[2] += move
            if np.min(np.diff(p)) > 0.031 and np.min(np.diff(q)) > 0.031:
                out[a:b] = wsola(out[a:b], p, q)
                stretch = move
        unmod = out[a:b].copy()
        if cents:
            clip = shift_samples(unmod, np.arange(len(t)) + delay)
            clip[:2] = unmod[:2]
            clip[-2:] = unmod[-2:]
        else:
            clip = unmod
        changed = (0.46 * np.sin(np.pi * pos) ** 1.5 - 0.24 * pos) * gate * extent
        changed += 0.21 * np.sin(phase - 0.55) * gate * min(1.0, cents / 12.0)
        fade = np.clip((t - length + 0.333) / 0.236, 0, 1)
        # Taper only into a weak or unvoiced boundary.
        if tail:
            low = j + int(v.level[j : min(len(v.t), j + 9)].argmin())
            if low > j and v.level[low] < v.typical - 21:
                end = min(round(low * HOP * FS), len(out))
                # Release the gain reduction in the first true gap, not on
                # the vowel itself or on the next word's initial consonant.
                out[b:end] *= amp(-tail * (np.cos(np.linspace(0, np.pi / 2, end - b)) ** 2))
                finish = 1.0
            else:
                finish = np.sin(0.5 * np.pi * np.clip((length - t) / 0.024, 0.0, 1.0)) ** 2
            attenuation = tail * fade**1.55 * finish
        else:
            attenuation = 0.0
        out[a:b] = clip * amp(changed * amount - attenuation)
        summary.append(
            dict(
                start=round(a / FS, 3),
                end=round(b / FS, 3),
                natural_cents=round(present, 2),
                added_cents=round(cents, 2),
                rate_hz=round(float(rate), 2) if cents else 0.0,
                stable_extension_ms=round(stretch * 1000),
                release_softening_db=round(tail, 2),
            )
        )
    return out, summary
