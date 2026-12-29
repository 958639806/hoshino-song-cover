"""Repair local regions. The accompaniment never enters the renderer."""

import numpy as np
import parselmouth as pm
from parselmouth.praat import call, run as praat_run
from scipy import signal
from scipy.ndimage import gaussian_filter1d as blur

from .media import FS, amp, db, rms
from .analysis import HOP, analyze, metrics, smooth_level, runs
from .detect import contour, diction
from .periodic import recover_periods
from .timing import plan, quiet_releases


def time_map(size, events, warps):
    marks = {0.0: 0.0, size / FS: size / FS}
    for op in events:
        marks[op.left * HOP] = op.left * HOP
        marks[op.start * HOP] = op.new_start
        marks[op.stop * HOP] = op.new_stop
        marks[op.right * HOP] = op.right * HOP
    for w in warps:
        marks.update(zip(w.source, w.target))
    pairs = np.array(sorted(marks.items()))
    if not np.isfinite(pairs).all() or np.min(np.diff(pairs, axis=0)) <= 0:
        raise ValueError("检测到重叠的时间校正。")
    return pairs.T


def edit_regions(v, c, events, warps):
    mask = np.zeros_like(v.t, dtype=bool)
    for a, b in runs(c.edits, 6):
        if b - a >= 3:
            mask[max(0, a - 12) : b + 12] = True
    for ev in events:
        mask[ev.left : ev.right + 1] = True
    for w in warps:
        mask[round(w.source[0] / HOP) : round(w.source[-1] / HOP) + 1] = True
    return [(max(0, i - 10), min(len(mask), j + 10)) for i, j in runs(mask, 32)]


def retime(x, knots, pitch_t, pitch_hz, floor, rate=FS):
    """Pitch-synchronous editing of one preexisting isolated vocal interval.

    Pitch control is evaluated on the *destination* clock after time adjustment.
    """
    sound = pm.Sound(x, rate)
    src, dst = knots
    if not np.isfinite(pitch_hz).all() or np.min(pitch_hz) <= 0:
        raise ValueError("音高控制曲线无效。")
    manip = call(sound, "To Manipulation", 0.005, float(floor), 860.0)
    if np.max(abs(src - dst)) > 1e-6:
        dur = call(manip, "Extract duration tier")
        for a, b, length in zip(src[:-1], src[1:], np.diff(dst)):
            if b - a < 0.5 / rate:
                continue
            factor = length / (b - a)
            if factor <= 0 or factor > 18:
                raise ValueError("拉伸比例过大。")
            offset = min(0.00004, (b - a) / 4)
            for u in (a + offset, b - offset):
                call(dur, "Add point", u, factor)
        call([dur, manip], "Replace duration tier")
    pitch = call(manip, "Extract pitch tier")
    call(pitch, "Remove points between", 0, sound.duration)
    ticks = np.arange(0, sound.duration, 0.0025)
    dest = np.interp(ticks, src, dst)
    curve = 2 ** np.interp(dest, pitch_t, np.log2(pitch_hz))
    for ts, hz in zip(ticks, curve):
        call(pitch, "Add point", ts, hz)
    call([pitch, manip], "Replace pitch tier")
    signal_1 = call(manip, "Get resynthesis (overlap-add)").values[0].copy()
    size = round((dst[-1] - dst[0]) * rate)
    if abs(len(signal_1) - size) > round(0.009 * rate) or not np.isfinite(signal_1).all():
        raise ValueError("无法稳定保持片段边界。")
    return np.pad(signal_1[:size], (0, max(0, size - len(signal_1))))


def edit_stem(x, v, c, events, ref, issues, warps):
    if c is None:
        return x.copy()
    src, dst = time_map(len(x), events, warps)
    result = x.copy()
    hz = c.hz.copy()
    # For consonants only, the new vowel starts earlier. Follow a reliable
    # reference onset, otherwise extend pitch from the original vowel body.
    support = ref.voice() if ref is not None else None
    for op in events:
        t0, t1 = op.new_stop, op.right * HOP
        region = (v.t >= t0) & (v.t < t1)
        ts = v.t[region]
        orig = np.interp(ts, dst, src)
        shape = np.interp(orig, v.t, c.hz)
        if ref is not None and c.key is not None:
            guide = ref.p[region] * 2 ** (c.key / 12)
            valid = support[region] & (abs(12 * np.log2(np.maximum(1.0, guide) / shape)) < 5.0)
            if np.sum(valid) > 10:
                filled = np.interp(ts, ts[valid], np.log2(guide[valid]))
                sig = blur(valid.astype(float), 6) * 0.74
                shape = 2 ** (np.log2(shape) * (1 - sig) + blur(filled, 4) * sig)
        hz[region] = blur(shape, 3)
    for op in warps:
        selected = (v.t >= op.source[0]) & (v.t <= op.source[-1])
        ts = v.t[selected]
        orig = np.interp(ts, dst, src)
        f0 = np.interp(orig, v.t, c.hz)
        if op.kind == "consonant_group":
            # The original tuning curve already runs on the reference clock.
            # Once the consonant moves, its vowel must acquire the destination pitch.
            f0 = c.hz[selected].copy()
        if support is not None:
            g = ref.p[selected] * 2 ** (c.key / 12)
            valid = support[selected] & (abs(12 * np.log2(np.maximum(1.0, g) / f0)) < 6.0)
            valid &= abs(12 * np.log2(np.maximum(1.0, g) / c.center)) < 8.3
            if np.sum(valid) > 10:
                p = np.interp(ts, ts[valid], np.log2(g[valid]))
                w = blur(valid.astype(float), 5.6) * 0.78
                f0 = 2 ** ((1 - w) * np.log2(f0) + w * blur(p, 4))
        hz[selected] = blur(f0, 4.5)
    praat_run("random_initializeWithSeedUnsafelyButPredictably (777)")
    for left, right in edit_regions(v, c, events, warps):
        lo, hi = round(left * HOP * FS), min(len(x), round(right * HOP * FS))
        if hi - lo < 0.095 * FS:
            continue
        extract = x[lo:hi]
        take = (src > lo / FS + 0.0002) & (src < hi / FS - 0.0002)
        s = np.r_[lo / FS, src[take], hi / FS] - lo / FS
        d = np.r_[lo / FS, dst[take], hi / FS] - lo / FS
        try:
            wet = retime(extract, (s, d), v.t - lo / FS, hz, v.floor)
        except (pm.PraatError, ValueError) as exc:
            issues.append(f"{lo / FS:.2f} 秒保留原人声，{exc}")
            continue
        delta = float(db(rms(wet) / rms(extract)))
        if abs(delta) > 8 or np.max(abs(wet)) > 3.5 * np.max(abs(extract)):
            issues.append(f"{lo / FS:.2f} 秒局部电平变化异常，保留原人声。")
            continue
        # Do not shift a consonant across the splice. Blend only in the unchanged margins.
        n = min(round(FS * 0.027), len(wet) // 4)
        f = np.sin(np.linspace(0, np.pi / 2, n)) ** 2
        wet[:n] = wet[:n] * f + extract[:n] * (1 - f)
        wet[-n:] = wet[-n:] * f[::-1] + extract[-n:] * (1 - f[::-1])
        result[lo:hi] = wet
    return result


def revert_new_breaks(x, y, v, post, events, warps, regions):
    """Roll back new discontinuities within an edit. Never splice across a moved sound."""
    original = metrics(v)["jump_events"]
    proposed = metrics(post)["jump_events"]
    restored = []
    bounds = [(ev.left * HOP, ev.right * HOP) for ev in events]
    bounds += [(w.source[0], w.source[-1]) for w in warps]
    for jump in proposed:
        at = jump["at"]
        already = [e for e in original if abs(e["at"] - at) < 0.105]
        if already and max(e["semitones"] for e in already) > jump["semitones"] - 2.5:
            continue
        if not any(a * HOP - 0.06 < at < b * HOP + 0.04 for a, b in regions):
            continue
        start, stop = at - 0.054, at + 0.105
        for a, b in bounds:
            if a - 0.016 < at < b - 0.038 and (a - start < -0.045 or b - stop < 0.06):
                start, stop = min(a - 0.01, start), max(b + 0.01, stop)
        i, j = max(0, round(start * FS)), min(len(x), round(stop * FS))
        fades = min(round(FS * 0.021), (j - i) // 3)
        if fades < 1:
            continue
        weight = np.ones(j - i)
        edge = np.sin(np.linspace(0, np.pi / 2, fades)) ** 2
        if i:
            weight[:fades] = edge
        if j < len(x):
            weight[-fades:] = edge[::-1]
        y[i:j] += weight * (x[i:j] - y[i:j])
        restored.append([round(i / FS, 3), round(j / FS, 3)])
    return restored


def multiply(x, t, gain):
    # Bounded scratch memory during long offline edits.
    out = np.empty_like(x)
    for a in range(0, len(x), FS * 14):
        b = min(len(x), a + FS * 14)
        out[a:b] = x[a:b] * amp(np.interp(np.arange(a, b) / FS, t, gain))
    return out


def fine_intonation(x, voice, guide, key, *, keep=()):
    """Nudge existing cycles toward a synchronized guide without re-synthesizing the voice."""
    from scipy.ndimage import map_coordinates

    idle = dict(active_ms=0, max_offset_ms=0.0)
    if guide is None or key is None or not np.isfinite(key) or len(x) < FS // 4:
        return x, idle
    if voice.t.shape != guide.t.shape or not np.array_equal(voice.t, guide.t):
        return x, idle
    cents = 1200 * np.log2(np.maximum(guide.p, 1) / np.maximum(voice.p, 1)) + 100 * key
    usable = (
        voice.voice() & guide.voice() & (voice.conf > 0.65) & (guide.conf > 0.64)
        & (voice.level > voice.typical - 17) & (guide.level > guide.typical - 18)
        & (abs(cents) < 132)
    )
    # Short, noisy onsets and octave ambiguities are not tuning instructions.
    for i, j in runs(usable):
        if j - i < 6:
            usable[i:j] = False
    if usable.sum() < 20:
        return x, idle

    def smooth(a, seconds):
        return blur(np.asarray(a, dtype=float), seconds / HOP, mode="nearest")

    weight = smooth(usable, 0.009)
    local = smooth(np.where(usable, cents, 0.0), 0.009) / np.maximum(weight, 0.0001)
    delta = np.clip(0.72 * local, -65, 65) * np.clip((weight - 0.26) / 0.52, 0, 1)
    # Integrate the rate difference, then remove slow drift. The sample map
    # cannot move a phrase in time, or compound a detuning across a long note.
    rate = np.exp2(delta / 1200) - 1
    area = (np.cumsum(rate) - rate * 0.5) * HOP
    limit = 0.003
    offset = limit * np.tanh((area - smooth(area, 0.18)) / limit)
    support = np.clip((smooth(usable, 0.035) - 0.017) / 0.28, 0, 1)
    offset = smooth(offset * support, 0.008)
    edge = np.minimum(voice.t, voice.t[-1] - voice.t)
    for i, j in keep:
        # Also protect the two surrounding frames used in interpolation.
        edge = np.minimum(edge, np.maximum(i / FS - voice.t, voice.t - j / FS) - 2 * HOP)
    offset *= np.sin(np.clip(edge / 0.10, 0, 1) * np.pi / 2) ** 2
    peak = float(np.max(abs(np.diff(offset)))) / HOP
    offset *= min(1.0, 0.047 / max(peak, 1e-12))
    if max(abs(offset)) < 0.00002:
        return x, idle
    y = x.copy()
    for lo in range(0, len(x), 5 * FS):
        hi = min(len(x), lo + 5 * FS)
        samples = np.arange(lo, hi)
        drift = np.interp(samples, voice.t * FS, offset) * FS
        active = abs(drift) > 1e-5
        if not np.any(active):
            continue
        a, b = max(0, lo - FS // 20), min(len(x), hi + FS // 20)
        pos = samples[active]
        y[pos] = map_coordinates(x[a:b], [pos - a + drift[active]], order=3, mode="nearest")
    if not np.isfinite(y).all() or np.max(abs(y)) > 0.985:
        return x, idle
    return y, dict(active_ms=round(float(np.sum(usable)) * HOP * 1000),
                   max_offset_ms=round(float(max(abs(offset))) * 1000, 3))


def dynamics(x, v, ref=None, strength=1.0):
    """Preserve broad dynamics and silence while reducing harsh or buried attacks."""
    t = v.t
    typical = v.typical
    if not np.any(v.voice()):
        return x.copy()
    baseline = smooth_level(v.level, 0.23)
    near = smooth_level(v.level, 0.048)
    attack = smooth_level(v.level, 0.013)
    around = np.clip(baseline - typical, -5, 3)
    desired = typical + 0.52 * around
    if ref is not None:
        ref_tone = np.clip(smooth_level(ref.level, 0.065) - ref.typical, -4.6, 3.7)
        desired = typical + 0.21 * around + 0.48 * ref_tone
    active = np.clip((near - typical + 24) / 16, 0, 1)
    lift = np.clip((desired - near) * 0.53, -3.2, 3.7) * active
    hf = smooth_level(v.high, 0.014)
    body = smooth_level(v.base, 0.016)
    hiss = np.clip((hf - body + 6) / 12, 0, 1)
    lift -= 0.86 * hiss * np.maximum(0, lift)
    lift -= np.clip((attack - typical - 3.6) * 0.37, 0, 2.3)
    # Suppress only the high band; do not erase soft consonants with a wide-band gate.
    band = signal.sosfiltfilt(signal.butter(2, 4220, "highpass", fs=FS, output="sos"), x)
    de_ess = -np.clip((hf - typical + 9.3) * 0.68, 0, 4.2) * (0.4 + 0.6 * hiss)
    cleaned = x + multiply(band, t, blur(de_ess, 2.4) * strength) - band
    cleaned = multiply(cleaned, t, blur(lift, 3) * strength)
    # Global stability for use without any file or mix helpers.
    cleaned *= amp(np.clip(float(db(rms(x) / rms(cleaned))), -2.0, 2.0))
    return cleaned


def repair(x, reference=None, *, strength=1.0, progress=lambda _: None):
    """Process one mono stem, return samples plus a JSON-compatible audit report."""
    if x.ndim != 1 or not len(x) or not np.isfinite(x).all():
        raise ValueError("需要一条有效的单声道人声轨。")
    if reference is not None and (reference.shape != x.shape or not np.isfinite(reference).all()):
        raise ValueError("参考人声需要与目标人声严格等长。")
    if not 0 <= strength <= 1:
        raise ValueError("动态处理强度需要在 0 和 1 之间。")
    progress("检查人声音高、音量和辅音")
    v = analyze(x)
    r = analyze(reference) if reference is not None else None
    c = contour(v, r)
    issues = []
    if r is not None and (c is None or c.key is None):
        issues.append("参考人声和翻唱的音高或时序一致性不足，已忽略参考。")
        r = None
    report = dict(
        before=metrics(v),
        issues=issues,
        guide_shift_semitones=None if c is None else c.key,
        agreement=None if c is None else c.agreement,
    )
    if c is None or len(x) < round(FS * 0.16):
        issues.append("清晰浊音不足，保留原轨。")
        report.update(after=report["before"], edits=[], consonants=[])
        return x.copy(), report
    events = diction(v, r)
    changes = [
        dict(start=round(i * HOP, 3), end=round(j * HOP, 3)) for i, j in runs(c.edits, 6) if j - i >= 3
    ]
    progress(f"候选修正涉及 {len(changes)} 段音高、{len(events)} 处延长辅音")
    warps = plan(v, r, events)
    y = edit_stem(x, v, c, events, r, issues, warps)
    # A later local rollback must retain the complete source-time movement,
    # including the vowel displaced by an earlier consonant.
    report["moved_spans"] = [
        dict(start=float(e.left * HOP), end=float(e.right * HOP)) for e in events
    ] + [dict(start=float(w.source[0]), end=float(w.source[-1])) for w in warps]
    report["timing"] = [op.report() for op in warps]
    after = analyze(y, v.floor)
    report["periodic_repairs"] = recover_periods(y, c, after, events, warps)
    if report["periodic_repairs"]:
        after = analyze(y, v.floor)
    report["restored"] = revert_new_breaks(x, y, v, after, events, warps, edit_regions(v, c, events, warps))
    if report["restored"]:
        after = analyze(y, v.floor)
    out = dynamics(y, after, r, strength)
    duck, releases = quiet_releases(after, r, c)
    out = multiply(out, after.t, duck)
    report["releases"] = releases
    # Re-measure the actual output, including the gain and de-essing stages.
    final = analyze(out, v.floor)
    report.update(edits=changes, consonants=[op.summary() for op in events], after=metrics(final))
    return out, report
