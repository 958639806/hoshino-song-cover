"""Borrow verified unvoiced onsets only. No donor vowel, guide audio or voice model."""

from dataclasses import dataclass
import numpy as np
from scipy import signal
import parselmouth as pm
from .analysis import HOP, analyze, runs
from .media import FS, rms, db, amp
from .repair import retime


@dataclass
class Attack:
    phone: str
    start: float
    end: float
    score: float
    confidence: float
    clip: np.ndarray
    file_no: int


def spans(track):
    mask = (track.p > 0) & (track.conf > 0.63) & (track.level > track.typical - 20)
    return [(a, b) for a, b in runs(mask, 3) if b - a >= 7]


def describe(x, track, mark, file_no):
    # Unvoiced stops and affricates only. Do not borrow nasal/vowel onsets.
    if not mark.phone.startswith(("k", "p", "t", "q", "c", "ch", "b", "d", "g", "j", "zh", "z")):
        return None
    centre = round(mark.time / HOP)
    voiced = spans(track)
    following = [(a, b) for a, b in voiced if centre - 4 <= a <= centre + 41]
    if not following:
        return None
    a, b = following[0]
    lo = max(0, centre - 31, a - 47, max((j for i, j in voiced if j <= a), default=0))
    if a - lo < 11:
        return None
    # Locate the release of a closure. Require a quiet boundary or prior vowel.
    active = track.level[lo:a] > track.typical - 25.0
    segments = runs(active, 4)
    if not segments:
        return None
    onset = segments[-1][0] + lo
    if onset > centre + 11 or onset < centre - 22 or a - onset < 9 or a - onset > 42:
        return None
    first = max(lo, onset - 3)
    last = a - 1
    if last - first < 9:
        return None
    body = track.level[onset:last]
    ref = float(np.percentile(body, 85))
    early = track.level[onset : min(last, onset + 5)]
    strength = float(np.max(early) - ref)
    # Strong plosive attack, concentrated at the beginning, short quiet closure.
    front = np.max(track.level[onset : min(last, onset + 6)])
    mid = np.min(track.level[min(last - 1, onset + 4) : min(last, onset + 9)])
    score = strength + 0.55 * max(0.0, float(front - mid))
    left = round(first * HOP * FS)
    right = round(last * HOP * FS)
    take = x[left:right].copy()
    if len(take) < 0.04 * FS or db(rms(take)) < -60 or np.max(abs(take)) >= 0.999:
        return None
    return Attack(mark.phone, first * HOP, last * HOP, score, mark.confidence, take, file_no)


def candidates(x, p, number):
    v = analyze(x)
    out = []
    for m in p.peaks(0.58):
        z = describe(x, v, m, number)
        if z is not None:
            out.append(z)
    return out


def templates(items):
    records = {}
    for item in items:
        records.setdefault(item.phone, []).append(item)
    for choices in records.values():
        if len(choices) < 2:
            continue
        choices.sort(key=lambda z: (z.score, z.confidence), reverse=True)
        for weak in choices[1:]:
            for donor in choices[:3]:
                if donor is weak or donor.confidence < 0.82:
                    continue
                clear_difference = weak.score <= -6 and donor.score >= -3 and donor.score - weak.score >= 5.5
                aspirated = (
                    weak.phone.startswith(("p", "k", "t", "q", "c"))
                    and weak.score < -2
                    and donor.score > 0.35
                    and donor.score - weak.score >= 3.8
                    and len(donor.clip) > 0.14 * FS
                    and len(weak.clip) > 0.10 * FS
                )
                if not (clear_difference or aspirated):
                    continue
                yield weak, donor
                break


def highpass(x):
    return signal.sosfiltfilt(signal.butter(3, [2900, 12700], btype="bandpass", fs=FS, output="sos"), x)


def fingerprint(attack, hf, offset):
    """Prove a specific dry take occurs here by ordered short waveform matches."""
    n = round(0.010 * FS)
    x = highpass(attack.clip)
    if len(hf) <= n or len(x) < n * 3:
        return None
    sq = np.r_[0.0, np.cumsum(hf * hf)]
    norms = np.sqrt(np.maximum(1.0e-12, sq[n:] - sq[:-n]))
    hits = []
    for a in np.linspace(0.008 * FS, len(x) - n - 0.005 * FS, min(11, len(x) // n)).astype(int):
        piece = x[a : a + n]
        power = np.linalg.norm(piece)
        if power < 1.0e-4:
            continue
        score = signal.correlate(hf, piece, "valid", method="fft") / (norms * power + 1.0e-14)
        j = int(np.argmax(score))
        if score[j] > 0.67:
            hits.append((a / FS, (offset + j) / FS, float(score[j])))
    if len(hits) < 3:
        return None
    # A single strong match is common in hiss. Require a plausible time warp.
    pairs = np.asarray(hits)
    best = None
    for i, (u, v, _) in enumerate(hits):
        for s, t, _ in hits[i + 1 :]:
            if s - u < 0.019:
                continue
            slope = (t - v) / (s - u)
            if not 0.32 < slope < 4.8:
                continue
            accepted = np.abs(pairs[:, 1] - (v + slope * (pairs[:, 0] - u))) < 0.018
            if accepted.sum() < 3:
                continue
            aligned = pairs[accepted]
            if np.ptp(aligned[:, 0]) < 0.020:
                continue
            quality = (len(aligned), float(np.median(aligned[:, 2])))
            item = (
                quality,
                float(np.median(aligned[:, 1])),
                float(np.min(aligned[:, 1])),
                float(np.max(aligned[:, 1])),
            )
            if best is None or quality > best[0]:
                best = item
    return best


def find_matches(item, wet, post):
    """Use speech recognition for coarse indexing, not permission to splice."""
    if item.phone not in post.tokens:
        return []
    idx = post.tokens.index(item.phone)
    probs = post.prob[:, idx]
    if not len(probs):
        return []
    # Even a badly slurred onset may leave a weak phonetic alternate. It still
    # needs multiple ordered waveform matches before it can be edited.
    peaks, _ = signal.find_peaks(probs, distance=7)
    ranked = peaks[np.argsort(-probs[peaks])]
    likely = ranked[probs[ranked] >= 0.004][:20]
    weak = ranked[probs[ranked] < 0.004][:8]
    found = []
    for strict, indices in ((False, likely), (True, weak)):
        if strict and found:
            break
        for k in indices:
            time = post.time[k]
            lo = max(0, round((time - 0.19) * FS))
            hi = min(len(wet), round((time + 0.32) * FS))
            match = fingerprint(item, wet[lo:hi], lo)
            if match is None:
                continue
            # A short crop changes the recognition context. A weak alternate
            # may nominate a location but must pass a stricter waveform proof.
            (count, correlation), mid, first, last = match
            if strict and (count < 6 or correlation < 0.82 or last - first < 0.035):
                continue
            found.append(match)
    return found


def bounds(v, proof):
    _, mid, early, late = proof
    voiced = spans(v)
    # Praat may mark brief high-frequency noise as voiced. Require stable support.
    strong = [(i, j) for i, j in voiced if j - i >= 11]
    nxt = [(i, j) for i, j in strong if i * HOP >= late - 0.014 and i * HOP < mid + 0.285]
    if not nxt:
        return None
    a, b = nxt[0]
    left = max(0, a - 65, max((j for i, j in strong if j <= a), default=0))
    signal_runs = runs(v.level[left:a] > v.typical - 25, 5)
    if not signal_runs:
        return None
    start = max(left, signal_runs[-1][0] + left - 3)
    if start * HOP > early + 0.009 or mid < start * HOP or a - start < 10:
        return None
    if np.any(v.voice()[start + 3 : a - 3]) or (a - start) * HOP > 0.29:
        return None
    return start, a, b


def prepare_burst(donor):
    """Shorten the noisy middle of a sustained aspiration, preserving both edges."""
    raw = donor.clip
    if len(raw) < 0.145 * FS or not donor.phone.startswith(("p", "k", "t", "q", "c")):
        return raw
    t = np.arange(len(raw)) / FS
    boost = float(np.clip(3.9 + donor.score, 2.5, 5.4))
    x = raw * amp(
        np.interp(t, [0, 0.024, 0.042, 0.072, 0.14, len(raw) / FS], [0, boost, boost, -1.0, -1.4, -1.0])
    )
    size = round(0.110 * FS)
    stop = round(0.057 * FS)
    n = round(0.014 * FS)
    w = np.linspace(0, 1, n)
    head = x[:size].copy()
    tail = x[-size:]
    head[stop : stop + n] = x[stop : stop + n] * np.cos(np.pi / 2 * w) + tail[stop : stop + n] * np.sin(
        np.pi / 2 * w
    )
    head[stop + n :] = tail[stop + n :]
    return head


def insert_onset(y, v, span, donor):
    a, b, c = span
    start = round(a * HOP * FS)
    vowel = round(b * HOP * FS)
    # Keep a little unvoiced material from the recipient at the join.
    old_stop = vowel - round(0.010 * FS)
    raw = prepare_burst(donor)
    old = y[start:old_stop]
    if len(old) < 0.5 * len(raw) or len(old) > 2.9 * len(raw):
        return None
    # Recover natural closure length while keeping the next note in place.
    advance = min(max(0, len(old) - len(raw)), round(0.135 * FS), round(0.6 * (c - b) * HOP * FS))
    head_len = len(old) - advance
    if head_len < 0.7 * len(raw) or head_len > 1.42 * len(raw):
        return None
    if abs(len(raw) - head_len) < 0.010 * FS and len(raw) <= head_len:
        head = np.pad(raw, (head_len - len(raw), 0))
    else:
        head = signal.resample(raw, head_len)
    gain = np.clip(db(rms(old) / rms(head)), -4.0, 3.8)
    head = head * amp(gain)
    fade = min(round(0.008 * FS), len(head) // 5)
    f = np.sin(np.linspace(0, np.pi / 2, fade)) ** 2
    head[:fade] = old[:fade] * (1 - f) + head[:fade] * f
    head[-fade:] = old[-fade:] * f + head[-fade:] * (1 - f)
    stop = old_stop
    patch = head
    if advance:
        stop = min(round((c - 3) * HOP * FS), vowel + round(0.272 * FS))
        orig = y[old_stop:stop]
        if len(orig) < 0.085 * FS or advance > len(orig) * 0.86:
            return None
        body = np.flatnonzero(v.voice()[b:c]) + b
        if len(body) < 9:
            return None
        t = v.t[body] - old_stop / FS
        src_len = len(orig) / FS
        dst_len = (len(orig) + advance) / FS
        wave = retime(
            orig, (np.array([0, src_len]), np.array([0, dst_len])), t * dst_len / src_len, v.p[body], v.floor
        )
        edge = round(0.007 * FS)
        f = np.sin(np.linspace(0, np.pi / 2, edge)) ** 2
        wave[:edge] = wave[:edge] * f + orig[:edge] * (1 - f)
        wave[-edge:] = wave[-edge:] * (1 - f) + orig[-edge:] * f
        patch = np.r_[head, wave]
    if (
        len(patch) != stop - start
        or not np.isfinite(patch).all()
        or np.max(abs(patch)) > min(1.0, 2.6 * np.max(abs(y[start:stop])))
        or abs(db(rms(patch) / rms(y[start:stop]))) > 5.8
    ):
        return None
    return start, stop, patch, advance


def reuse(x, v, post, bank):
    result = x.copy()
    choices = list(templates(bank))
    if not choices:
        return result, []
    wet = highpass(x)
    changed = []
    occupied = []
    cache = {}
    for weak, donor in choices:

        def find(item):
            key = (item.file_no, item.start)
            if key not in cache:
                cache[key] = find_matches(item, wet, post)
            return cache[key]

        # Do not accept an unrelated speaker or a different recording as donor:
        # different takes must also be traceable to this very same output stem.
        if weak.file_no != donor.file_no and not find(donor):
            continue
        found = find(weak)
        for hit in found:
            if weak.confidence < 0.72 and (hit[0][0] < 6 or hit[0][1] < 0.82):
                continue
            span = bounds(v, hit)
            if not span:
                continue
            try:
                patch = insert_onset(x, v, span, donor)
            except (ValueError, RuntimeError, pm.PraatError):
                continue
            if patch is None:
                continue
            i, j, a, delta = patch
            if any(start < j and i < h for start, h in occupied):
                continue
            occupied.append((i, j))
            result[i:j] = a
            changed.append(
                dict(
                    _phone=weak.phone,
                    _at=hit[1],
                    start=round(i / FS, 3),
                    end=round(j / FS, 3),
                    source_number=donor.file_no,
                    source_at=round(donor.start, 3),
                    support=hit[0][0],
                    wave_match=round(hit[0][1], 3),
                    clarity_gain_db=round(donor.score - weak.score, 2),
                    advance_ms=round(1000 * delta / FS),
                )
            )
    return result, changed
