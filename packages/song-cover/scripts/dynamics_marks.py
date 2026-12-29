"""Match audible Japanese phones between a guide and a time-aligned sung take."""
from functools import lru_cache
from itertools import groupby
from pathlib import Path

import numpy as np
import soundfile as sf

from sung_japanese import _audio_key, aligner


@lru_cache(maxsize=1)
def _model(base, language):
    return aligner(base, language)


def recipe_lines(score, lyrics):
    """Use take boundaries with their lyrics. Keep the original LRC if pairing is uncertain."""
    takes = score.get("takes", [])
    parts = []
    for take in takes:
        anchors = take.get("anchors") or []
        if len(anchors) < 2:
            return lyrics
        begin, end = float(anchors[0][1]), float(anchors[-1][1])
        if begin >= end:
            return lyrics
        parts.append((begin, end, take.get("text") or take.get("words")))
    if not parts:
        return lyrics
    if all(words for _, _, words in parts):
        return parts
    nearby = [row for row in lyrics if parts[0][0]-.8 <= row[0] <= parts[-1][0]+.8]
    if len(nearby) == len(parts) and all(abs(a-row[0]) < .8 for (a, _, _),row in zip(parts,nearby)):
        return [(a, b, words or row[2]) for (a, b, words),row in zip(parts, nearby)]
    return lyrics


def _window(sound, lo, hi):
    sr = sound.samplerate
    first, last = round(lo*sr), round(hi*sr)
    sound.seek(first)
    x = sound.read(last-first, always_2d=True).mean(axis=1)
    if not len(x) or np.max(np.abs(x)) < .0002:
        return None
    return x, sr


def _post(rec, x, sr, prepared=None):
    # Real FFmpeg trims can differ by a sample. A predicted LRC range alone
    # cannot authorize reuse. Verify the entire decoded waveform and rate.
    post = prepared.pop(_audio_key(x, sr), None) if prepared else None
    if post is None:
        post = rec.posterior(x, sr)
    # The model may emit plausible phones for resampler padding or isolated
    # leakage in an instrumental rest. Measure power around each emission.
    center = np.rint((np.arange(len(post))*.02-.2+.0125)*sr).astype(int)
    a = np.clip(center-round(.025*sr), 0, len(x))
    b = np.clip(center+round(.025*sr), 0, len(x))
    energy = np.r_[0., np.cumsum(x*x)]
    rms = np.sqrt(np.maximum(0.,energy[b]-energy[a])/np.maximum(1,b-a))
    active = rms >= max(.0002, .025*float(np.percentile(rms,90)))
    return post, active


def _peaks(post, active, vocab, lo):
    # Greedy CTC emissions, including separate occurrences of a repeated phone
    # when a CTC blank separates them. The timestamps are emission peaks.
    ignore = {vocab[s] for s in ("PAD", "sil", "pau", "UNK", "SOS", "EOS") if s in vocab}
    peaks = {}
    for label, group in groupby(enumerate(post.argmax(axis=1)), key=lambda iw: iw[1]):
        if label in ignore:
            continue
        frames = [i for i, _ in group]
        i = frames[0] + int(np.argmax(post[frames, label]))
        prob = float(np.exp(post[i, label]))
        if prob >= .40 and active[i]:
            peaks.setdefault(label, []).append((lo-.2+.0125+i*.02, prob))
    return peaks


def _distinct_neighbor(peaks, time, radius):
    ranked = sorted((abs(t-time), t, p) for t,p in peaks if abs(t-time) <= radius)
    if not ranked or (len(ranked) > 1 and ranked[1][0]-ranked[0][0] < .045):
        return None
    return ranked[0][1:]


def _unforced(peaks_a, peaks_b):
    for label, group in peaks_a.items():
        for t, p in group:
            mate = _distinct_neighbor(peaks_b.get(label, []), t, .20)
            if mate is None:
                continue
            u, q = mate
            back = _distinct_neighbor(group, u, .20)
            if back and back[0] == t:
                yield t, u, (p*q)**.5


def _paired(rec, posts, peaks, words, readings, lo):
    reading = readings.get(words) or words
    if isinstance(reading, (tuple, list)):
        reading = reading[0]
    phones = rec.sequence(reading)
    ref, take = (rec.align(p, phones, lo) for p in posts)
    pairs = []
    for phone, (t,p), (u,q) in zip(phones, ref, take):
        if min(p,q) < .38 or abs(t-u) > .28:
            continue
        label = rec.vocab[phone]
        # A plausible forced path can assign time to a missing syllable.
        # Require stand-alone phone evidence on each side at that occurrence.
        if all(_distinct_neighbor(group.get(label, []), at, .032)
               for group, at in zip(peaks, (t, u))):
            pairs.append((t, u, (p*q)**.5))
    return pairs


def _consistent(points):
    points = sorted(points)
    result = []
    for i, (t, u, conf) in enumerate(points):
        local = [b-a for a,b,_ in points[max(0,i-4):i+5] if abs(a-t) <= .65]
        if len(local) < 2 or abs(u-t-np.median(local)) > .12:
            continue
        if result and (t <= result[-1][0] or u <= result[-1][1]):
            continue
        result.append((float(t), float(u), float(conf)))
    return result


def dynamics_marks(base, guide: Path, dry: Path, lines: list, start: float, seconds: float, readings: dict,
                   language="ja"):
    """Return (guide seconds, sung seconds, joint confidence) relative to this clip.

    Supply original-song timestamps and lyrics, optionally from recipe_lines().
    Unknown lyrics, partial lines and unusually long intervals use reciprocal
    free-CTC phone matches. Silence or unreliable matches yield no anchors.
    Never use planned score times as evidence that the dry take hit a phone.
    """
    with sf.SoundFile(guide) as source, sf.SoundFile(dry) as sung:
        length = min(seconds, len(source)/source.samplerate, len(sung)/sung.samplerate)
        if length <= .10:
            return []
        intervals = []
        cursor = 0.
        rows = sorted((a-start, b-start, words) for a,b,words in lines if b > start and a < start+length)
        for a,b,words in rows:
            left, right = max(cursor, a, 0.), min(length, b)
            if right-left < .10:
                continue
            if left-cursor > .10:
                intervals.append((cursor, left, ""))
            complete = a >= -.08 and b <= length+.08 and right-left <= 15.
            intervals.append((left, right, words if complete else ""))
            cursor = right
        if length-cursor > .10:
            intervals.append((cursor, length, ""))
        rec = _model(Path(base), language)
        prepared = vars(rec).pop("_mix_post", None) if hasattr(rec, "__dict__") else None
        points = []
        for begin, end, words in intervals:
            # Stream both recordings a phrase at a time, bounding model input even on a full song.
            for left in np.arange(begin, end, 15.):
                right = min(left+15., end)
                if right-left < .10:
                    continue
                lo, hi = max(0., left-.20), min(length, right+.20)
                # An anchor needs evidence on both sides. During rests a
                # silent dry track needs no model calls, even with guide bleed.
                take = _window(sung, lo, hi)
                if take is None:
                    continue
                reference = _window(source, lo, hi)
                if reference is None:
                    continue
                observations = [_post(rec, *reference, prepared), _post(rec, *take)]
                posts = [p for p, _ in observations]
                peaks = [_peaks(p, active, rec.vocab, lo) for p, active in observations]
                if words:
                    try:
                        matches = _paired(rec, posts, peaks, words, readings or {}, lo)
                    except ValueError:
                        matches = _unforced(*peaks)
                else:
                    matches = _unforced(*peaks)
                points.extend((a,b,c) for a,b,c in matches if left <= a < right and 0 <= b < length)
        return _consistent(points)
