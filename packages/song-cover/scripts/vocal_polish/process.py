"""Bounded finishing of a worker's existing mono vocal, never the guide or backing."""

from pathlib import Path

import numpy as np
import soundfile as sf

from .analysis import HOP, analysis_window, analyze, match_key, metrics, runs
from .media import FS, amp, db, rms
from .performance import improve
from .repair import fine_intonation, repair
from .syllables import Reader, inference_windows
from .texture import finish
from .wordtiming import matching

WINDOW = 45 * FS
CONTEXT = round(1.3 * FS)
BLEND = round(0.045 * FS)


def unmatched_jumps(old, new):
    """Match acoustic events by time and size. Never spend the same witness twice."""
    if not old or not new:
        return list(new)
    from scipy.sparse import csr_matrix
    from scipy.sparse.csgraph import maximum_bipartite_matching

    # An event between two old ones can use the first if another event
    # requires the second. Greedy nearest-neighbour matching rejects this.
    indices, indptr = [], [0]
    for item in new:
        matches = [
            (abs(item["at"] - previous["at"]), i) for i, previous in enumerate(old)
            if abs(item["at"] - previous["at"]) < 0.105 - 1e-10
            and item["semitones"] <= previous["semitones"] + 2.5
        ]
        indices.extend(i for _, i in sorted(matches))
        indptr.append(len(indices))
    graph = csr_matrix((np.ones(len(indices)), indices, indptr), shape=(len(new), len(old)))
    matched = maximum_bipartite_matching(graph, perm_type="column")
    return [item for i, item in enumerate(new) if matched[i] < 0]


def safe_level(x, y, old, out):
    return (
        y.shape == x.shape and np.isfinite(y).all() and np.max(abs(y)) <= 0.985
        and out["voiced_seconds"] >= old["voiced_seconds"] * 0.80
        and abs(db(rms(x) / rms(y))) <= 2.0
    )


def pitch_regressions(v, final, guide, key):
    """Only compare stable vowels present in all three tracks, on the original clock."""
    matched = guide.voice() & v.voice() & final.voice()
    matched &= (v.conf > 0.67) & (guide.conf > 0.66) & (final.conf > 0.67)
    before, after = [
        np.abs(1200 * np.log2(np.maximum(t.p, 1) / np.maximum(guide.p, 1)) - 100 * key)
        for t in (v, final)
    ]
    worse = matched & (before < 108) & (after > 110) & (after > before + 20)
    return [float(v.t[(i + j) // 2]) for i, j in runs(worse, 2)
            if j - i >= 8 and worse[i:j].mean() >= 0.7]


def consistent_vowels(voice, final, guide, key):
    """Do not improve apparent pitch by losing difficult notes or worsening the tail."""
    errors = [
        abs(1200 * np.log2(np.maximum(t.p, 1) / np.maximum(guide.p, 1)) - 100 * key)
        for t in (voice, final)
    ]
    strong = (guide.voice() & voice.voice() & (guide.conf > 0.66)
              & (voice.conf > 0.67) & (errors[0] < 132))
    joint = strong & final.voice() & (final.conf > 0.67)
    if strong.sum() < 24:
        return False
    if joint.sum() < 0.94 * strong.sum():
        return False
    old, new = [np.percentile(e[joint], [50, 90]) for e in errors]
    return bool(new[0] <= old[0] + 1.5 and new[1] <= old[1] + 3.0)


def verified_intonation(x, guide, key, keep, voice=None):
    if voice is None:
        voice = analyze(x)
    old = metrics(voice)
    step, share = match_key(voice, guide)
    if key is None or step != key or share < 0.70:
        return x, {}
    y, log = fine_intonation(x, voice, guide, step, keep=keep)
    if y is x:
        return x, {}
    post = analyze(y)
    out = metrics(post)
    risks = [e["at"] for e in unmatched_jumps(old["jump_events"], out["jump_events"])]
    risks += pitch_regressions(voice, post, guide, key)
    if risks:
        y, _ = restore_words(x, y, risks, [])
        post = analyze(y)
        out = metrics(post)
        log["protected"] = len(risks)
    if (unmatched_jumps(old["jump_events"], out["jump_events"])
            or pitch_regressions(voice, post, guide, key)
            or not consistent_vowels(voice, post, guide, key)
            or not safe_level(x, y, old, out)
            or out["voiced_seconds"] < old["voiced_seconds"] * 0.97):
        return x, {}
    return y, log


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


def restore_words(previous, current, times, edits, *, contexts=()):
    """Copy the prior vocal exactly inside a repair, with fades at its edges."""
    regions = [(t - 0.19, t + 0.34) for t in times]
    # Keep the 38 ms fades outside the acoustic input, including its padding.
    regions.extend((a / FS - 0.05, b / FS + 0.05) for a, b in contexts)
    spans = []
    for lo, hi in regions:
        # An onset and a pitch glide can overlap. Expand to include the
        # complete edits regardless of the order they were detected in.
        while True:
            old = lo, hi
            for entry in edits:
                left, right = entry["start"], entry.get("stop", entry.get("end"))
                if left <= hi and right >= lo:
                    lo, hi = min(lo, left - 0.04), max(hi, right + 0.04)
            if (lo, hi) == old:
                break
        i, j = max(0, round(lo * FS)), min(len(previous), round(hi * FS))
        if i < j:
            spans.append((i, j))
    merged = []
    for i, j in sorted(spans):
        if merged and i <= merged[-1][1] + round(0.055 * FS):
            merged[-1] = (merged[-1][0], max(j, merged[-1][1]))
        else:
            merged.append((i, j))
    out = current.copy()
    for i, j in merged:
        out[i:j] = previous[i:j]
        n = min((j - i) // 3, round(0.038 * FS))
        if n > 1:
            edge = np.sin(np.linspace(0.0, np.pi / 2.0, n)) ** 2
            if i:
                out[i : i + n] = current[i : i + n] * (1 - edge) + previous[i : i + n] * edge
            if j < len(out):
                out[j - n : j] = current[j - n : j] * (1 - edge[::-1]) + previous[j - n : j] * edge[::-1]
    return out, merged


def checked_texture(before, candidate, guide, reader, edits):
    """Judge an optional timbre change against the exact same guide and prior take."""
    details = dict(anchors=0, kept=0, protected=0, rejected=False)
    if reader is None or guide is None:
        return candidate, details
    ref = reader.infer(guide)
    original = reader.infer(before)
    expected = matching(original, ref)
    details["anchors"] = len(expected)
    if not expected:
        return candidate, details

    checked = reader.infer(candidate, volatile=True)
    bad = risks(expected, matching(checked, ref))
    details.update(initial_risks=len(bad), context_windows=0, checks=1)
    if bad:
        repaired, spans = restore_words(before, candidate, bad, edits)
        retry = reader.infer(repaired, volatile=True, reuse=((candidate, checked), (before, original)))
        remaining = risks(expected, matching(retry, ref))
        details.update(checks=2, retry_risks=len(remaining))
        protected = set(bad).union(remaining)
        if remaining:
            # A local edit can change a different word in the same CTC input.
            # Restore newly affected words locally. For a word already restored,
            # protect the model's entire original input once, including context.
            persistent = [t for t in remaining if any(i <= t * FS < j for i, j in spans)]
            contexts = [
                (a, b)
                for lo, hi, a, b in inference_windows(len(before))
                if any(lo <= t * FS < hi for t in persistent)
            ]
            details["context_windows"] = len(contexts)
            final, spans = restore_words(before, candidate, protected, edits, contexts=contexts)
            if not np.array_equal(final, before) and not np.array_equal(final, repaired):
                last = reader.infer(final, volatile=True, reuse=((repaired, retry), (before, original)))
                remaining = risks(expected, matching(last, ref))
                details["checks"] = 3
            details["final_risks"] = len(remaining)
            repaired = before if remaining else final
        details.update(
            protected=len(protected),
            restored_ms=round(sum(b - a for a, b in spans) / FS * 1000),
            rejected=bool(remaining) or np.array_equal(repaired, before),
        )
        candidate = repaired
    details["kept"] = len(expected)
    return candidate, details


def review_japanese(x, candidate, current, accepted, basic, perf, shape, japanese, edges, rows, crossing):
    """Guard the audible signal after time changes, pitch corrections and word restores."""
    original = basic["before"]
    old_jumps = original["jump_events"]
    result, actual, review = candidate, metrics(current), {}
    if accepted is None or basic["agreement"] < 0.7:
        return x, actual, review
    if not safe_level(x, result, original, actual):
        return x, actual, review
    changed = list(basic.get("moved_spans", ()))
    changed += perf["attacks"] + perf["sustains"] + shape["attacks"] + shape["glides"]
    changed = [e for e in changed if "start" in e and ("stop" in e or "end" in e)]
    keep = list(edges)
    if crossing:
        result, frozen = restore_words(x, result, (), changed, contexts=crossing)
        keep.extend(frozen)
        current = analyze(result)
        actual = metrics(current)
        review["held_across_join"] = len(crossing)
    new_jumps = unmatched_jumps(old_jumps, actual["jump_events"])
    if new_jumps:
        # Keep both sides of a moved consonant. A recovered window must
        # still supply the original samples at each shared crossfade.
        result, keep = restore_words(x, result, [e["at"] for e in new_jumps], changed, contexts=keep)
        current = analyze(result)
        actual = metrics(current)
        if (unmatched_jumps(old_jumps, actual["jump_events"])
                or actual["jumps"] >= original["jumps"] or not safe_level(x, result, original, actual)):
            return x, actual, review
        review["restored_jumps"] = len(new_jumps)
    target = analyze(accepted)
    key = basic["guide_shift_semitones"]
    result, review["intonation"] = verified_intonation(result, target, key, keep, current)

    def new_breaks(y):
        found = metrics(analyze(y))["jump_events"]
        return [e["at"] for e in unmatched_jumps(old_jumps, found)]

    if rows:
        result, review["diction"] = japanese.check(
            x, result, rows, changed, new_breaks=new_breaks,
            alternate=lambda: verified_intonation(x, target, key, keep)[0],
        )
    actual = metrics(analyze(result))
    fixed = list(crossing) + (list(edges) if new_jumps else [])
    if (np.array_equal(result, x) or unmatched_jumps(old_jumps, actual["jump_events"])
            or not safe_level(x, result, original, actual)
            or any(not np.array_equal(result[a:b], x[a:b]) for a, b in fixed)):
        return x, actual, review
    return result, actual, review


def finish_section(x, guide, takes=(), reader=None, *, japanese=None, edges=(), rows=(), crossing=()):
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
    current = analyze(result)
    actual = metrics(current)
    old_jumps = original["jump_events"]
    review = {}
    if japanese is not None and reader is None and (rows or crossing):
        result, actual, review = review_japanese(
            x, result, current, accepted, basic, perf, shape, japanese, edges, rows, crossing
        )
        if result is x:
            return x, dict(status="protected", review=review)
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
        **({"review": review} if review else {}),
    )


def windows(length, window=WINDOW, lines=()):
    """Each slice has context on both sides, with a single crossfade per join."""
    start = 0
    while start < length:
        end = min(length, start + window)
        if lines and length - end > 3 * FS:
            # Fit the full crossfade between verified phrases. Limit movement
            # to keep the DSP working set independent of the song duration.
            slack = min(window // 6, round(2.5 * FS))
            occupied = [(a, b) for a, b, _ in lines if a < end + slack + BLEND and b > end - slack]
            options = [end] + [t for a, b in occupied for t in (a - BLEND, b)]
            safe = [t for t in options if abs(end - t) <= slack
                    and not any(a < t + BLEND and b > t for a, b in occupied)]
            if safe:
                end = min(safe, key=lambda t: abs(end - t))
        if length - end <= 3 * FS:
            end = length
        yield start, end, max(0, start - CONTEXT), min(length, end + CONTEXT)
        start = end


def section_options(japanese, edges, lo, hi, start, stop, length):
    # A tie without a usable rest must not split an unreviewed phoneme.
    joins = [t for t in (start, stop) if 0 < t < length]
    crossing = [(max(a - lo, 0), min(b, hi) - lo) for a, b, _ in japanese.lines
                if a < hi and b > lo and any(a < t + BLEND and b > t for t in joins)]
    return dict(japanese=japanese, edges=edges, rows=japanese.window(lo, hi, start, stop),
                crossing=crossing)


def process(vocal, reference, output, takes=(), model=None, progress=None, japanese=None):
    """Only approved, verified speech takes are supplied by the parent worker."""
    reader = Reader(Path(model)) if model else None
    if japanese is not None:
        if model is not None:
            raise ValueError("ambiguous_review_language")
        from .syllables import JapaneseReview

        japanese = JapaneseReview(**japanese)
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
        lines = japanese.lines if japanese else ()
        layout = list(windows(len(source), lines=lines))
        if japanese is not None:
            summary["verified_readings"] = len(lines)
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
                options = {}
                if japanese is not None:
                    edges = []
                    if start:
                        edges.append((0, start - lo + BLEND))
                    if stop != len(source):
                        edges.append((stop - lo, hi - lo))
                    options = section_options(japanese, edges, lo, hi, start, stop, len(source))
                with analysis_window():
                    y, report = finish_section(x, g, paths, reader, **options)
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
