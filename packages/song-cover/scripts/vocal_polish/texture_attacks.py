"""Trace stretched noisy attacks to the same sections of the original take.

This stage may only reuse a temporally ordered direct waveform match.  It
does not use text, borrow another singer, or make an unvoiced breath tonal.
"""

import numpy as np
from scipy import signal
import soundfile as sf

from .analysis import analyze, runs, HOP
from .media import FS, amp, db, read, rms
from .onsets import highpass
from .wordtiming import wsola


def dry_sections(paths):
    # Only the content-verified takes selected for this vocal are eligible.
    for number, path in enumerate(paths, 1):
        try:
            if not 0.18 < sf.info(path).duration < 36.0:
                continue
            x = read(path, True)
        except (OSError, RuntimeError, ValueError):
            continue
        v = analyze(x)
        voiced = v.voice()
        filtered = highpass(x)
        previous = 0
        for i, j in runs(voiced, 3):
            if j - i < 9:
                continue
            lo = max(previous, i - 48)
            previous = j
            if i - lo < 13:
                continue
            mask = (v.level[lo : i - 1] > v.typical - 29) & (v.high[lo : i - 1] > v.typical - 45)
            bursts = runs(mask, 4)
            if not bursts:
                continue
            onset = bursts[-1][0] + lo
            start = max(lo, onset - 3)
            stop = i - 1
            if stop - start < 13 or np.median(v.high[onset:stop] - v.base[onset:stop]) > -3:
                continue
            if np.sum(voiced[start:stop]) > 1:
                continue
            a, b = round(start * FS * HOP), round(stop * FS * HOP)
            piece = x[a:b].copy()
            if db(rms(piece)) < -49 or abs(piece).max() >= 0.999:
                continue
            yield number, start * HOP, piece, filtered[a:b].copy()


def trace(observed, source):
    """Require high-band agreement plus one consistent local stretch factor."""
    n = round(FS * 0.008)
    if len(source) < 5 * n or len(observed) < len(source):
        return None
    square = np.r_[0.0, np.cumsum(observed * observed)]
    scale = np.sqrt(np.maximum(square[n:] - square[:-n], 0)) + 1.0e-15
    hits = []
    starts = np.linspace(0.007 * FS, len(source) - n - 0.003 * FS, min(12, len(source) // n)).astype(int)
    # Probe spread-out windows first. Stop early on unrelated releases.
    order = sorted(range(len(starts)), key=lambda j: (j % 3, j))
    for k, index in enumerate(order):
        a = starts[index]
        part = source[a : a + n]
        if db(rms(part)) < -68:
            continue
        corr = signal.correlate(observed, part, "valid", method="fft") / (
            np.linalg.norm(part) * scale + 1.0e-15
        )
        b = int(corr.argmax())
        if corr[b] > 0.74:
            hits.append((a / FS, b / FS, corr[b]))
        if k >= 5 and not hits:
            break
    if len(hits) < 5:
        return None
    hits.sort()
    xs, ys, scores = np.array(hits).T
    keep = np.zeros_like(xs, dtype=bool)
    for u, (a, b, _) in enumerate(hits):
        for e, f, _ in hits[u + 1 :]:
            if e - a < 0.03:
                continue
            slope = (f - b) / (e - a)
            if not 1.2 < slope < 5.6:
                continue
            mask = abs(ys - (b + (xs - a) * slope)) < 0.022
            if mask.sum() > keep.sum():
                keep = mask
    if keep.sum() < 5 or np.ptp(xs[keep]) < 0.034 or np.median(scores[keep]) < 0.80:
        return None
    return int(keep.sum()), float(np.median(scores[keep])), float(np.min(ys[keep])), float(np.max(ys[keep]))


def find_spans(original, raw, edited, sections, locked):
    stable = raw.voice() & (raw.conf > 0.885) & (raw.level > raw.typical - 14)
    previous = 0
    oldmask = raw.voice()
    newmask = edited.voice()
    for i, j in runs(stable, 5):
        if j - i < 17:
            continue
        a = max(previous, i - 110)
        previous = j
        if i - a < 29 or oldmask[a:i].sum() < 6 or newmask[a:i].sum() < 9:
            continue
        if any(lo < i * HOP + 0.24 and hi > a * HOP for lo, hi in locked):
            continue
        start = round(a * HOP * FS)
        end = round(i * FS * HOP)
        # The samples must already be present here. No search across songs.
        window = highpass(original[start:end])
        votes = []
        for number, at, piece, filtered in sections:
            if not 1.41 * len(filtered) <= len(window) <= 5.1 * len(filtered):
                continue
            hit = trace(window, filtered)
            if hit is None:
                continue
            n, sim, first, final = hit
            if len(window) - final * FS > 0.088 * FS or (final - first) * FS < 1.28 * len(piece):
                continue
            left = max(start, start + round((first - 0.019) * FS))
            if not 1.55 * len(piece) <= end - left <= 4.3 * len(piece):
                continue
            if np.mean(newmask[round(left / FS / HOP) : i]) < 0.23:
                continue
            votes.append((n * sim, left, end, piece, number, at, n, sim))
        if votes:
            votes.sort(key=lambda v: -v[0])
            if len(votes) > 1 and votes[1][0] > 0.90 * votes[0][0]:
                continue
            _, onset_sample, r, head, number, at, n, sim = votes[0]
            yield onset_sample, r, head, j, number, at, n, sim


def stretched_vowel(x, advance):
    length = len(x)
    n = min(round(0.042 * FS), advance, length // 3)
    padded = np.pad(x, (advance, 0), mode="reflect")
    src = np.array([0.0, advance, advance + n, len(padded) - n, len(padded)]) / FS
    dst = np.array([0.0, 0.003, n * 1.18 / FS, (len(padded) - n) / FS, len(padded) / FS])
    return wsola(padded, src, dst)


def repair_attacks(x, original, track, raw, paths, locked=()):
    if not paths or original is None or raw is None:
        return x.copy(), []
    choices = list(dry_sections(paths))
    if not choices:
        return x.copy(), []
    result = x.copy()
    events = []
    for a, b, head, j, number, at, n, sim in find_spans(original, raw, track, choices, locked):
        old = x[a:b]
        end = min(round((j - 4) * FS * HOP), b + round(FS * 0.252), len(x))
        advance = min(round((len(old) - len(head)) * 0.81), round(0.211 * FS), round((end - b) * 0.85))
        if advance < 0.03 * FS or end - b < 0.09 * FS:
            continue
        onset = b - advance - len(head)
        left = max(a, onset)
        if left < 0 or onset < a or np.sum(track.voice()[round(b / FS / HOP) : round(end / FS / HOP)]) < 9:
            continue
        body = x[b:end]
        more = stretched_vowel(body, advance)
        if abs(db(rms(more) / rms(body))) > 2.8:
            continue
        head = head.copy()
        # Retain the natural consonant transient, not an entire new syllable.
        gain = np.clip(db(rms(old)) - db(rms(head)), -4.0, 7.8)
        early = np.sin(np.pi * np.clip(np.arange(len(head)) / FS / 0.061, 0.0, 1.0)) ** 2
        head *= amp(gain + 1.4 * early)
        m = round(0.008 * FS)
        fade = np.sin(np.linspace(0, np.pi / 2, m)) ** 2
        head[:m] *= fade
        width = round(0.005 * FS)
        head[-width:] *= np.cos(np.linspace(0, np.pi / 2, width)) ** 2
        more[:width] *= np.sin(np.linspace(0, np.pi / 2, width)) ** 2
        more[-m:] = more[-m:] * (1 - fade) + body[-m:] * fade
        lead = old[: onset - a].copy()
        lead *= amp(-8 * np.sin(np.linspace(0, np.pi / 2, len(lead))) ** 1.3)
        k = min(m, len(lead))
        if k:
            lead[-k:] *= np.linspace(1, 0, k)
        joined = np.r_[lead, head, more]
        if len(joined) != end - a or not np.isfinite(joined).all() or abs(joined).max() > 0.98:
            continue
        if not -4.5 < db(rms(joined) / rms(x[a:end])) < 4.5:
            continue
        result[a:end] = joined
        events.append(
            dict(
                start=round(a / FS, 3),
                stop=round(end / FS, 3),
                source_number=number,
                source_at=round(float(at), 3),
                hits=n,
                match=round(sim, 3),
                advance_ms=round(advance * 1000 / FS),
            )
        )
    return result, events
