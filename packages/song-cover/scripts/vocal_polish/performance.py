"""Second pass on the pre-existing, already tuned vocal. No network access."""

import numpy as np
from .media import FS, db, rms, read, sf
from .analysis import analyze, metrics, match_key
from .wordtiming import matching, moves, clock, wsola, word_gain
from .onsets import candidates, reuse
from .phrasing import phrase_ends
from .sustain import expression
from .repair import multiply


def build_bank(paths, ev, issues):
    bank = []
    scanned = 0
    for n, path in enumerate(paths, 1):
        try:
            if not 0.18 < sf.info(path).duration < 36.0:
                continue
            clip = read(path, True)
            if np.max(abs(clip)) < 0.0001:
                continue
            bank.extend(candidates(clip, ev.infer(clip, volatile=True), n))
            scanned += 1
        except (OSError, ValueError, RuntimeError):
            issues.append("take_skipped")
    return bank, scanned


def phone_score(post, symbol, start, stop):
    if post is None:
        return 0.0
    target = post.best(symbol, start, stop)
    return 0.0 if target is None else target.confidence


def verify_attack(change, after, before, y, ev):
    symbol = change["_phone"]
    at = change["_at"]
    old = phone_score(before, symbol, at - 0.20, at + 0.19)
    new = phone_score(after, symbol, at - 0.22, at + 0.19)
    change.update(pre_score=round(old, 3), post_score=round(new, 3))
    if new >= max(0.30, old * 0.65):
        return True
    # A long CTC context can suppress a rare initial. Two differently cut
    # windows must independently recover it if the full view is uncertain.
    scores = []
    for pad, width in ((0.40, 3.2), (1.04, 3.64)):
        start = max(0.0, at - pad)
        clip = y[round(start * FS) : round((at + width) * FS)]
        short = ev.infer(clip, volatile=True)
        center = at - start
        points = short.peaks()
        score = max(
            [m.confidence for m in points if m.phone == symbol and center - 0.22 < m.time < center + 0.19],
            default=0.0,
        )
        scores.append(round(score, 3))
    change["short_checks"] = scores
    return min(scores) >= 0.14 and max(scores) >= 0.40 and new >= min(0.18, old * 0.6)


def stats(pairs, checked):
    prior = {round(p.dst, 4): p for p in pairs}
    later = {round(p.dst, 4): p for p in checked}
    same = sorted(prior.keys() & later.keys())

    def error(data):
        return (
            round(float(np.mean([abs(data[t].src - data[t].dst) for t in same])) * 1.0e3, 2) if same else None
        )

    return dict(
        matched_before=len(prior),
        matched_after=len(later),
        common=len(same),
        before_ms=error(prior),
        after_ms=error(later),
    )


def check_words(pairs, shifts, after, ref):
    if not shifts or after is None or ref is None:
        return False
    checked = matching(after, ref)
    valid = {round(p.dst, 4): p for p in checked}
    errors = []
    for p in pairs:
        if not any(abs(p.src - src) < 0.036 for src, _ in shifts):
            continue
        aligned = valid.get(round(p.dst, 4))
        if aligned is None:
            return True
        delta = abs(aligned.src - p.dst) - abs(p.src - p.dst)
        if delta > 0.029:
            return True
        errors.append(delta)
    return bool(errors and sum(errors) > 0.005)


def arrange(base, attacks, pairs, shifts, track, guide, key, marks, amount):
    locked = [(c["start"], c["end"]) for c in attacks]
    src, dst = clock(len(base) / FS, pairs, shifts, locked)
    y = wsola(base, src, dst) if shifts else base.copy()
    current = analyze(y, track.floor) if shifts or attacks else track
    out, releases = phrase_ends(y, current, guide, key, pairs)
    if pairs:
        out = multiply(out, current.t, word_gain(current, guide, pairs, src, dst))
    current = analyze(out, track.floor) if releases else current
    out, notes = expression(out, current, marks, amount)
    return out, releases, notes


def clean_record(change):
    return {k: v for k, v in change.items() if not k.startswith("_")}


def improve(x, reference=None, *, phrases=(), reader=None, expression_amount=1.0):
    """Use measured time, pitch and the input singer only. Return (mono float audio, report)."""
    if x.ndim != 1 or not len(x) or not np.isfinite(x).all():
        raise ValueError("需要有效的单声道人声。")
    if reference is not None and (reference.shape != x.shape or not np.isfinite(reference).all()):
        raise ValueError("参考轨与输入人声应等长。")
    if not 0 <= expression_amount <= 1:
        raise ValueError("自然长音强度须在 0 到 1 之间。")
    track = analyze(x)
    report = dict(
        issues=[],
        asr=False,
        dry_takes=0,
        attacks=[],
        sustains=[],
        phrasing=[],
        word_moves=[],
        before=metrics(track),
    )
    if track.voice().sum() < 12:
        report["after"] = report["before"]
        return x.copy(), report
    guide = analyze(reference) if reference is not None else None
    key, agreement = match_key(track, guide)
    report.update(guide_shift=key, agreement=agreement)
    if key is None:
        guide = None
    pairs = []
    take_post = ref_post = None
    marks = []
    bank = []
    if reader is not None and (guide is not None or phrases):
        take_post = reader.infer(x)
        if guide is not None:
            ref_post = reader.infer(reference)
            pairs = matching(take_post, ref_post)
            if len(pairs) < 3 or len(pairs) < 0.14 * min(len(take_post.peaks()), len(ref_post.peaks())):
                pairs = []
                report["issues"].append("few_anchors")
        marks = take_post.peaks(0.35)
        if phrases:
            bank, report["dry_takes"] = build_bank(phrases, reader, report["issues"])
        report["asr"] = True
    base, changes = reuse(x, track, take_post, bank) if bank else (x.copy(), [])
    locked = [(c["start"], c["end"]) for c in changes]
    shifted = moves(pairs, len(x) / FS, locked)
    final, ends, notes = arrange(base, changes, pairs, shifted, track, guide, key, marks, expression_amount)
    checked = None
    rejected = 0
    if take_post is not None and (changes or shifted):
        checked = reader.infer(final)
        accepted = []
        for change in changes:
            if verify_attack(change, checked, take_post, final, reader):
                accepted.append(change)
            else:
                i = round(change["start"] * FS)
                j = round(change["end"] * FS)
                base[i:j] = x[i:j]
                rejected += 1
        bad_shift = check_words(pairs, shifted, checked, ref_post)
        if bad_shift:
            shifted = []
            report["issues"].append("逐字移动未通过读音或时序复核，保留原节奏。")
        if rejected or bad_shift:
            changes = accepted
            final, ends, notes = arrange(
                base, changes, pairs, shifted, track, guide, key, marks, expression_amount
            )
            checked = reader.infer(final)
    if checked is not None and ref_post is not None:
        report["alignment"] = stats(pairs, matching(checked, ref_post))
    post = analyze(final, track.floor)
    after = metrics(post)
    # A timing or expression pass is never allowed to add large pitch breaks.
    # Keep the entire preceding successful pass for safety on a failed check.
    risk = (
        not np.isfinite(final).all()
        or len(final) != len(x)
        or after["jumps"] > report["before"]["jumps"]
        or abs(db(rms(final) / rms(x))) > 2.2
        or np.max(abs(final)) > np.max(abs(x)) * 1.45
    )
    if risk:
        report["issues"].append("复查检测到新增跳音或电平异常，本次保留基础优化。")
        report.update(after=report["before"], retained_base=True)
        report.pop("alignment", None)
        return x.copy(), report
    report.update(
        after=after,
        retained_base=False,
        attacks=[clean_record(c) for c in changes],
        rejected_attacks=rejected,
        sustains=notes,
        phrasing=ends,
        word_moves=[dict(at=round(float(t), 4), shift_ms=round(float(dt) * 1000, 2)) for t, dt in shifted],
    )
    return final, report
