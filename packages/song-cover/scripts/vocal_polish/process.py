"""Bounded finishing of a worker's existing mono vocal, never the guide or backing."""

from pathlib import Path

import numpy as np
import soundfile as sf

from .analysis import analyze, metrics
from .media import FS, amp, db, rms
from .performance import improve
from .repair import repair
from .syllables import Reader
from .texture import finish
from .wordtiming import matching

WINDOW = 45 * FS
CONTEXT = round(1.3 * FS)
BLEND = round(0.045 * FS)


def risks(anchors, checked):
    """Return the previous vocal times of missed or substantially displaced syllables."""
    actual = {round(p.dst, 4): p for p in checked}
    bad = []
    for mark in anchors:
        hit = actual.get(round(mark.dst, 4))
        if (
            hit is None
            or abs(hit.src - hit.dst) > abs(mark.src - mark.dst) + 0.035
            or (mark.confidence > 0.78 and hit.confidence < mark.confidence * 0.54)
        ):
            bad.append(mark.src)
    return bad


def restore_words(previous, current, times, edits):
    """Blend in the previous waveform at phrase boundaries around a risky change."""
    spans = []
    for t in sorted(times):
        lo, hi = t - 0.19, t + 0.34
        for entry in edits:
            left, right = entry["start"], entry.get("stop", entry.get("end"))
            if left <= hi and right >= lo:
                lo, hi = min(lo, left - 0.04), max(hi, right + 0.04)
        i, j = max(0, round(lo * FS)), min(len(previous), round(hi * FS))
        if spans and i <= spans[-1][1] + round(0.055 * FS):
            spans[-1] = (spans[-1][0], max(j, spans[-1][1]))
        elif i < j:
            spans.append((i, j))
    out = current.copy()
    for i, j in spans:
        weight = np.ones(j - i)
        n = min(len(weight) // 3, round(0.038 * FS))
        if n > 1:
            edge = np.sin(np.linspace(0.0, np.pi / 2.0, n)) ** 2
            if i:
                weight[:n] = edge
            if j < len(out):
                weight[-n:] = edge[::-1]
        out[i:j] += weight * (previous[i:j] - out[i:j])
    return out, spans


def checked_texture(before, candidate, guide, reader, edits):
    """Judge an optional timbre change against the exact same guide and prior take."""
    details = dict(anchors=0, kept=0, protected=0, rejected=False)
    if reader is None or guide is None:
        return candidate, details
    ref = reader.infer(guide)
    expected = matching(reader.infer(before), ref)
    details["anchors"] = len(expected)
    if not expected:
        return candidate, details

    def problems(y):
        return risks(expected, matching(reader.infer(y, volatile=True), ref))

    bad = problems(candidate)
    if bad:
        candidate, spans = restore_words(before, candidate, bad, edits)
        details["protected"] = len(bad)
        details["restored_ms"] = round(sum(b - a for a, b in spans) / FS * 1000)
        if problems(candidate):
            # An uncertain second check must never trigger more and more retuning.
            candidate = before
            details["rejected"] = True
    details["kept"] = len(expected)
    return candidate, details


def finish_section(x, guide, takes=(), reader=None):
    if len(x) < FS // 2 or np.max(abs(x)) < 1.0e-6:
        return x, dict(status="silent")
    if reader is not None:
        reader.memo.clear()
    base, basic = repair(x, guide)
    original = basic["before"]
    if basic["after"]["jumps"] > original["jumps"]:
        return x, dict(status="protected")
    # Do not trust a guide from a different time range or key profile.
    accepted = guide if basic["guide_shift_semitones"] is not None else None
    if accepted is None:
        takes = ()
    before, perf = improve(base, accepted, phrases=takes, reader=reader)
    protected = [(e["start"], e["end"]) for e in perf["attacks"]]
    stage, shape = finish(
        before, original=x, reference=accepted, phrases=takes, protected=protected, amount=0.82, space=True
    )
    result = before
    check = {}
    if shape["applied"]:
        # Keep the worker's original mono-to-stereo downmix law intact.
        result, check = checked_texture(
            before, stage.mean(axis=1), accepted, reader, shape["attacks"] + shape["glides"]
        )
    if not np.isfinite(result).all() or result.shape != x.shape:
        return x, dict(status="protected")
    drift = float(db(rms(x) / rms(result)))
    if abs(drift) > 3.0:
        return x, dict(status="protected")
    result = result * amp(drift)
    if abs(result).max() > 0.985:
        result *= 0.985 / abs(result).max()
    actual = metrics(analyze(result))
    old_jumps = original["jump_events"]
    if (
        any(not any(abs(e["at"] - prev["at"]) < 0.105 for prev in old_jumps) for e in actual["jump_events"])
        or actual["voiced_seconds"] < original["voiced_seconds"] * 0.80
        or abs(db(rms(x) / rms(result))) > 2.0
    ):
        return x, dict(status="protected")
    return result, dict(
        status="applied",
        before=original["jumps"],
        after=actual["jumps"],
        matches=check,
        texture=bool(shape["applied"] and not check.get("rejected")),
        homophones=len(perf["attacks"]),
        holds=len(perf["sustains"]),
        word_moves=len(perf["word_moves"]),
        endings=len(perf["phrasing"]),
        attack_candidates=len(shape["attacks"]),
        glide_candidates=len(shape["glides"]),
    )


def windows(length, window=WINDOW):
    """Each slice has context on both sides, with a single crossfade per join."""
    start = 0
    while start < length:
        end = min(length, start + window)
        if length - end <= 3 * FS:
            end = length
        yield start, end, max(0, start - CONTEXT), min(length, end + CONTEXT)
        start = end


def process(vocal, reference, output, takes=(), model=None, progress=None):
    """Only approved, verified speech takes are supplied by the parent worker."""
    reader = Reader(Path(model)) if model else None
    summary = dict(parts=[], syllables=bool(reader))
    with sf.SoundFile(vocal) as source, sf.SoundFile(reference) as ref:
        if (
            source.channels != 1
            or ref.channels not in (1, 2)
            or source.samplerate != FS
            or ref.samplerate != FS
            or abs(len(source) - len(ref)) > 0.031 * FS
            or not len(source)
        ):
            raise ValueError("incompatible_stems")
        previous = None
        layout = list(windows(len(source)))
        with sf.SoundFile(output, "x", FS, 1, subtype="PCM_24", format="WAV") as dest:
            for index, (start, stop, lo, hi) in enumerate(layout):
                if progress:
                    progress(index, len(layout))
                source.seek(lo)
                ref.seek(lo)
                x = source.read(hi - lo)
                g = ref.read(hi - lo, always_2d=True, fill_value=0.0).mean(axis=1)
                paths = list(
                    dict.fromkeys(
                        Path(path) for begin, end, path in takes if begin < hi / FS and end > lo / FS
                    )
                )
                y, report = finish_section(x, g, paths, reader)
                if len(y) != len(x) or not np.isfinite(y).all() or np.max(abs(y)) > 1.0:
                    raise ValueError("bad_section")
                summary["parts"].append(report)
                block = y[start - lo : stop - lo].copy()
                if previous is not None:
                    w = np.sin(np.linspace(0.0, np.pi / 2.0, len(previous))) ** 2
                    block[: len(previous)] = previous * (1.0 - w) + block[: len(previous)] * w
                dest.write(block)
                previous = y[stop - lo : stop - lo + BLEND].copy()
                del x, g, y, block
            if dest.tell() != len(source):
                raise ValueError("length_changed")
    summary["state"] = "applied" if any(p["status"] == "applied" for p in summary["parts"]) else "preserved"
    return summary
