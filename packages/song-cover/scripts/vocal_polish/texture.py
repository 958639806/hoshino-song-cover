"""Local, source-preserving vocal finishing for the automatic cover editor."""

import numpy as np
from scipy import signal
from scipy.ndimage import gaussian_filter1d as blur

from .analysis import HOP, Track, analyze, metrics, runs, match_key
from .media import FS, amp, db, rms, stereo
from .phrasing import shift_samples
from .texture_attacks import repair_attacks


def filter_band(x, lo=0, hi=0, order=3):
    edge = [lo, hi] if lo and hi else max(lo, hi)
    kind = "bandpass" if lo and hi else "highpass" if lo else "lowpass"
    return signal.sosfiltfilt(signal.butter(order, edge, kind, fs=FS, output="sos"), x)


def sample_gain(x, v, control):
    return x * np.interp(np.arange(len(x)) / FS, v.t, control)


def envelope(x, seconds):
    step = 110
    width = round(FS * seconds)
    integral = np.cumsum(np.r_[0.0, np.pad(x, width) ** 2])
    energy = (integral[2 * width :: step] - integral[: -2 * width : step]) / (2 * width)
    levels = np.sqrt(np.maximum(blur(energy, 3), 1.0e-11))
    return np.interp(np.arange(len(x)), np.arange(len(levels)) * step, levels)


def track_mask(v):
    # The original speech onset and consonant noise are not periodic vowels.
    valid = v.voice() & (v.conf > 0.70)
    if valid.sum() < 16:
        return None, None
    f = np.interp(v.t, v.t[valid], v.p[valid])
    f = 2 ** blur(np.log2(f), 1.25)
    m = valid * np.clip((v.level - v.typical + 21) / 10, 0, 1)
    m *= np.clip((v.conf - 0.69) / 0.21, 0, 1)
    m *= np.clip((v.base - v.high - 1) / 11, 0.0, 1.0)
    return f, blur(m, 2.5)


def soften_glides(x, v, g, key, amount):
    """Dampen unsupported terminal pitch spikes, leaving sustained changes intact."""
    if g is None or key is None:
        return x.copy(), []
    out = x.copy()
    marks = []
    voice = v.voice() & (v.conf > 0.74) & (v.level > v.typical - 15)
    supported = g.voice() & (g.level > g.typical - 13)
    guide = g.p * 2.0 ** (key / 12.0)
    for a, b in runs(voice, 4):
        if b - a < 35 or b + 4 >= len(v.t):
            continue
        before = slice(max(a, b - 36), b - 17)
        sub = voice[before]
        if np.sum(sub) < 11:
            continue
        center = float(np.median(v.p[before][sub]))
        values = v.p[before][sub]
        if np.ptp(12 * np.log2(values / center)) > 1.8:
            continue
        bend = 12 * np.log2(np.maximum(1.0, v.p[b - 16 : b]) / center)
        high = (bend > 2.85) & voice[b - 16 : b]
        if high.sum() < 4 or np.median(bend[-4:]) < 3.0:
            continue
        hit = b - 16 + np.flatnonzero(high)[0]
        if np.max(bend) > 8.8 or b - hit > 17:
            continue
        # Both singer and reference need a stable base before this release.
        corroborated = supported[before] & (abs(guide[before] - center) < 0.1 * center)
        if corroborated.sum() < 6:
            continue
        close = slice(max(a, hit - 2), min(len(guide), b + 4))
        supported_rise = supported[close] & (guide[close] > 1.145 * center)
        if np.count_nonzero(supported_rise) >= 3:
            continue
        if np.mean(voice[b : b + 7]) > 0.16:
            continue
        start = hit - 9
        kstop = b + int(np.argmin(v.level[b : b + 5]))
        if v.level[kstop] > v.typical - 9:
            continue
        lo, hi = round(v.t[start] * FS), round(v.t[kstop] * FS)
        pts = np.arange(lo, hi, dtype=float)
        t = pts / FS
        actual = np.interp(t, v.t[start:b], v.p[start:b])
        limit = center * 2 ** (0.72 / 12)
        ratio = blur(np.clip(limit / np.maximum(actual, 1.0), 0.69, 1.0), FS * 0.0035)
        # Keep the displacement local and join the unedited, low-energy boundary.
        phase = pts + np.cumsum((ratio - 1) * amount)
        y = shift_samples(x, phase)
        original_level = envelope(x[lo:hi], 0.005)
        adjusted_level = envelope(y, 0.005)
        y *= amp(np.clip(db(original_level / adjusted_level), -11.0, 2.0))
        n = min(round(0.007 * FS), len(y) // 3)
        w = np.sin(np.linspace(0, np.pi / 2, n)) ** 2
        y[:n] = x[lo : lo + n] * (1 - w) + y[:n] * w
        y[-n:] = x[hi - n : hi] * w + y[-n:] * (1 - w)
        out[lo:hi] = y
        marks.append(
            dict(
                start=round(lo / FS, 3), end=round(hi / FS, 3), before_semitones=round(float(np.max(bend)), 2)
            )
        )
    return out, marks


def smooth_flutter(x, v, f, mask, amount):
    """Sub-cycle displacement. Do not quantize pitch or change the note clock."""
    log_f = np.log(f)
    residual = blur(log_f, 4.2) - log_f
    rate = blur(abs(residual), 1.95)
    residual = np.clip(residual, -0.054, 0.054) * mask * amount * np.clip((rate - 0.001) / 0.009, 0.22, 0.98)
    integrated = np.cumsum(np.expm1(residual)) * HOP * FS
    disp = 35 * np.tanh((integrated - blur(integrated, 7.3)) / 35) * mask
    out = x.copy()
    for a, b in runs(mask > 0.03, 6):
        if b - a < 10:
            continue
        lo, hi = max(0, round(a * HOP * FS)), min(len(x), round(b * HOP * FS))
        pos = np.arange(lo, hi)
        delta = np.interp(pos / FS, v.t, disp)
        n = min(len(pos) // 3, round(0.009 * FS))
        taper = np.sin(np.linspace(0, np.pi / 2, n)) ** 2
        delta[:n] *= taper
        delta[-n:] *= taper[::-1]
        out[lo:hi] = shift_samples(x, pos + delta)
    return out


def spectral_balance(x, v, f, mask, amount):
    """Adaptive reduction of vowel ringing; keep speech edges and upper air."""
    size = 2048
    hop = 220
    win = np.hanning(size)
    ext = np.pad(x, size // 2)
    out = np.zeros_like(ext)
    weight = np.zeros_like(ext)
    frames = np.lib.stride_tricks.sliding_window_view(ext, size)[::hop]
    hz = np.fft.rfftfreq(size, 1 / FS)
    t = np.arange(len(frames)) * hop / FS
    pitch = np.interp(t, v.t, f)
    active = np.interp(t, v.t, mask)

    def band(p, u):
        return 10 * np.log10(np.maximum(np.sum(p * u, axis=1), 1.0e-15))

    def harmonic(i, j):
        fundamental = pitch[i:j, None].clip(70.0, 880.0)
        order = np.maximum(1, np.rint(hz[None, :] / fundamental))
        diff = abs(hz[None, :] - order * fundamental)
        width = 33 + fundamental * 0.048 + order * 2.2
        return order, np.exp(-0.5 * (diff / width) ** 2)

    values = []
    for i in range(0, len(t), 180):
        j = min(len(t), i + 180)
        p = abs(np.fft.rfft(win * frames[i:j])) ** 2 / ((win**2).sum() * size / 2)
        idx, w = harmonic(i, j)
        full = band(p, hz < 7200)
        main = band(p, (idx == 1) * w) - full
        second = band(p, (idx == 2) * w) - full
        middle = band(p, ((idx == 3) | (idx == 4)) * w) - full
        edge = band(p, (hz > 1800) & (hz < 5300)) - full
        air = band(p, (hz > 3800) & (hz < 9000)) - full
        presence = (hz > 1300) & (hz < 5800)
        side = band(p, presence * (1.0 - w) ** 2) - band(p, presence)
        rough = band(p, ((hz > 550) & (hz < 3400)) * (1.0 - w) ** 2) - full
        values.append(np.stack([full, main, second, middle, edge, air, side, rough], axis=1))
    level, b1, b2, b3, ub, hiss, side, rough = blur(np.concatenate(values), 3.35, axis=0).T
    high = np.clip((pitch - 300) / 210, 0, 1)
    tone = np.clip((b1 + 2.6) / 2.4, 0, 1)
    hissy = np.clip((hiss + 27) / 14, 0, 1)
    glare = np.clip((ub + 24) / 15, 0, 1)
    grain = np.clip((rough + 32) / 15, 0, 1)
    between = np.clip((side + 16) / 11, 0, 1)
    gain1 = -tone * (0.52 + high * 0.7)
    gain2 = np.clip((-b2 - 8) * 0.46, -0.4, 6.2) * (0.16 + 0.84 * tone)
    gain3 = np.clip((-b3 - 14) * 0.29, -1.9, 4.1) * (0.25 + 0.75 * tone)
    balance = np.clip((blur(level, 6.0) - level) * 0.36, -1.35, 1.38)
    focus = np.exp(-0.5 * (np.log2((hz + 23) / 3220.0) / 0.73) ** 2)
    broad = np.exp(-0.5 * (np.log2((hz + 23) / 2220.0) / 1.37) ** 2)
    shine = np.exp(-0.5 * (np.log2((hz + 23) / 5030.0) / 0.54) ** 2)
    for i in range(0, len(t), 128):
        j = min(len(t), i + 128)

        def column(vec):
            return vec[i:j, None]

        spectrum = np.fft.rfft(frames[i:j] * win)
        idx, w = harmonic(i, j)
        change = column(gain1) * (idx == 1) * w
        change += column(gain2) * (idx == 2) * w
        change += column(gain3) * ((idx == 3) | (idx == 4)) * w
        change -= column(0.90 + 2.7 * glare + high * 0.85) * focus
        change -= column(2.0 * hissy) * shine
        change -= (1.0 - w) ** 1.5 * broad * column(0.72 + 6.4 * grain + 2.8 * between)
        change -= w * focus * column(np.clip(1.25 - 1.3 * between, 0, 1.25))
        gain = amp(change * column(active) * amount)
        dry = np.sum(abs(spectrum) ** 2, axis=1)
        wet = np.sum(abs(spectrum * gain) ** 2, axis=1)
        correction = 10 * np.log10((dry + 1.0e-9) / (wet + 1.0e-9))
        correction = blur(np.clip(correction, -2.0, 2.5), 1.2)
        scale = amp(correction[:, None] + column(balance * active) * amount)
        wave = np.fft.irfft(spectrum * gain * scale, n=size)
        for k, row in enumerate(wave):
            a = (i + k) * hop
            out[a : a + size] += row * win
            weight[a : a + size] += win**2
    return (out / np.maximum(weight, 1.0e-8))[size // 2 : size // 2 + len(x)]


def reduce_grain(x, v, f, amount):
    """Compare the current cycle with its neighbours, only on pitched vowels."""
    voiced = np.clip((v.level - v.typical + 22) / 11, 0, 1) * np.clip((v.base - v.high + 3) / 9, 0, 1)
    voiced *= np.clip((v.conf - 0.48) / 0.33, 0, 1) * (v.p > 0)
    voiced = blur(voiced, 1.92)
    index = np.arange(len(x), dtype=float)
    phase = np.cumsum(np.interp(index / FS, v.t, f)) / FS
    local = filter_band(x, hi=4100)
    before = shift_samples(local, np.interp(phase - 1, phase, index))
    after = shift_samples(local, np.interp(phase + 1, phase, index))
    residue = local - 0.5 * (before + after)
    relative = db(envelope(residue, 0.009) / envelope(local, 0.012))
    ratio = np.interp(v.t, index / FS, relative)
    reduction = amount * voiced * (0.10 + 0.61 * np.clip((ratio + 22) / 17, 0, 1))
    return x - sample_gain(residue, v, blur(reduction, 2.0))


def soften_edges(x, v, mask, amount):
    """Reduce low-level pitched residue but keep fricatives and breaths."""
    quiet = np.clip((v.typical - 7 - v.level) / 14, 0, 1) * np.clip((0.97 - v.conf) / 0.29, 0, 1)
    quiet *= 1.0 - np.clip((v.high - v.base + 6) / 12, 0, 1) * 0.65
    y = sample_gain(x, v, amp(-9.5 * amount * blur(quiet, 3.0)))
    change = np.clip(db(envelope(y, 0.075) / envelope(y, 0.011)) * 0.51, -2.0, 1.4)
    change = blur(np.interp(v.t, np.arange(len(y)) / FS, change) * mask, 1.2)
    return sample_gain(y, v, amp(change * amount))


def restore_body(x, v, mask, amount):
    """Light asymmetric saturation only when the fundamental overwhelms the mids."""
    low = filter_band(x, hi=620, order=5)
    mid = filter_band(x, lo=640, hi=1820)
    a = envelope(low, 0.016)
    ratio = np.interp(v.t, np.arange(len(x)) / FS, db(a / envelope(mid, 0.016)))
    weight = blur(mask * np.clip((ratio - 5) / 9, 0, 1), 2.2)
    z = np.clip(low / (a + 0.002), -1.7, 1.7)
    drive = np.clip((z * z - 1.0) * 0.158 - (z * z - 1.50) * z * 0.107, -0.3, 0.3)
    body = filter_band(drive * a, lo=380, hi=1940)
    return x + sample_gain(body, v, weight * amount)


def soften_air(x, v, mask, amount):
    """Decorrelate bright vowel overtones with small, repeatable delays."""
    index = np.arange(len(x), dtype=float)
    top = filter_band(x, lo=2850, hi=11600)
    rng = np.random.default_rng(416)
    air = np.zeros_like(x)
    for k in range(4):
        # The generator controls delay, never amplitude or a source of audio.
        mod = signal.sosfilt(
            signal.butter(2, 150.0 + k * 50, fs=FS, output="sos"), rng.standard_normal(len(x))
        )
        mod *= FS * 0.000081 / max(1.0e-12, np.std(mod))
        air += shift_samples(top, index - mod - 45 * k)
    upper = np.clip((v.high - v.level + 47) / 21, 0.1, 1.0)
    weight = blur((0.43 + 0.47 * np.clip((v.conf - 0.96) / 0.038, 0, 1)) * mask * upper, 1.8)
    y = x + sample_gain(0.5 * air - top, v, weight * 0.36 * amount)
    sibilant = filter_band(y, lo=5300)
    level = np.interp(v.t, index / FS, db(envelope(sibilant, 0.013)))
    sibilance = blur(np.clip((level - v.typical + 11.0) * 0.55, 0.0, 4.4), 2.1)
    return y + sample_gain(sibilant, v, amp(-sibilance * 0.72 * amount) - 1.0)


def soften_block(x, v, amount):
    f, mask = track_mask(v)
    if f is None or not np.any(mask):
        return x.copy()
    y = smooth_flutter(x, v, f, mask, 1.05 * amount)
    y = spectral_balance(y, v, f, mask, 1.15 * amount)
    y = reduce_grain(y, v, f, amount)
    y = soften_edges(y, v, mask, amount)
    y = restore_body(y, v, mask, 0.80 * amount)
    return soften_air(y, v, mask, amount)


def soften_voice(x, v, amount, block_seconds=12):
    """Bound the working set. Reuse global pitch and level estimates at seams."""
    block = round(FS * block_seconds)
    guard = round(FS * 0.30)
    overlap = round(FS * 0.035)
    if block <= 2 * (guard + overlap):
        raise ValueError("处理分块太短。")
    out = np.empty_like(x)
    for pos in range(0, len(x), block):
        stop = min(pos + block, len(x))
        begin = max(0, pos - guard)
        end = min(len(x), stop + guard)
        section = slice(*np.searchsorted(v.t, [begin / FS, end / FS]))
        sub = Track(
            v.t[section] - begin / FS,
            *(getattr(v, k)[section] for k in ("p", "conf", "level", "base", "high", "presence")),
            v.floor,
        )
        sub.typical = v.typical
        block_audio = soften_block(x[begin:end], sub, amount)
        part = block_audio[pos - begin : stop - begin]
        if pos:
            n = min(len(part), overlap)
            ramp = np.sin(np.linspace(0, np.pi / 2, n)) ** 2
            part[:n] = out[pos : pos + n] * (1.0 - ramp) + part[:n] * ramp
        width = min(stop + overlap, len(x))
        out[pos:width] = block_audio[pos - begin : width - begin]
    return out


def reflections(x, amount):
    """A short, quiet stereo field derived solely from the recorded vocal."""
    if not amount or not np.any(x):
        return stereo(x)
    rng = np.random.default_rng(787)
    q = signal.sosfilt(signal.butter(2, [310, 6400], btype="bandpass", fs=FS, output="sos"), x)
    channels = []
    t = np.arange(round(FS * 0.59)) / FS
    for _ in range(2):
        impulse = np.zeros(len(t))
        for delay, gain in [(0.022, 0.25), (0.032, 0.19), (0.047, -0.16), (0.064, 0.102), (0.082, -0.13)]:
            impulse[round((delay + rng.uniform(-0.003, 0.003)) * FS)] = gain
        tail = rng.normal(size=len(t)) * np.exp(-t / 0.085) * np.clip((t - 0.035) / 0.027, 0, 1)
        impulse += 0.75 * tail / np.linalg.norm(tail)
        channels.append(signal.oaconvolve(q, impulse)[: len(q)])
    wet = np.column_stack(channels)
    wet *= min(2.5, rms(x) / rms(wet)) * amp(-19.2) * amount
    n = min(round(0.045 * FS), len(wet))
    wet[-n:] *= np.linspace(1.0, 0.0, n)[:, None]
    return x[:, None] + wet


def finish(x, original=None, reference=None, phrases=None, protected=(), amount=1.0, space=True):
    """Return a level-matched stereo vocal and a text-free edit log."""
    if not 0 <= amount <= 1 or x.ndim != 1 or not np.isfinite(x).all():
        raise ValueError("需要有效的单声道人声和 0 至 1 之间的柔和强度。")
    if any(s is not None and s.shape != x.shape for s in (original, reference)):
        raise ValueError("对齐参考及原始人声必须与待处理人声等长。")
    log = dict(amount=float(amount), space=bool(space), attacks=[], glides=[], issues=[], applied=False)
    if not amount or len(x) < int(0.25 * FS) or np.max(np.abs(x)) < 1.0e-7:
        return stereo(x), log
    v = analyze(x)
    log["before"] = metrics(v)
    log["after"] = log["before"]
    if track_mask(v)[0] is None:
        return stereo(x), log
    raw = analyze(original) if original is not None and phrases else None
    y, attacks = repair_attacks(x, original, v, raw, phrases, protected)
    if attacks:
        # Crossfading a stretched consonant against the original can double it.
        # Treat a certain timing repair as a single indivisible edit.
        v = analyze(y)
    guide = analyze(reference) if reference is not None else None
    key, share = match_key(v, guide)
    log.update(guide_shift_semitones=key, guide_agreement=share)
    y, glides = soften_glides(y, v, guide, key, 0.94 * amount)
    if glides:
        v = analyze(y)
    smooth = soften_voice(y, v, amount)
    # Never fill a truly silent span with filter ringing. Room is separately optional.
    silent = np.abs(y) < 1.0e-10
    for a, b in runs(silent):
        if b - a > FS * 0.018:
            smooth[a:b] = 0.0
    result = reflections(smooth, amount if space else 0.0)
    if not np.isfinite(result).all() or result.shape != (len(x), 2):
        raise ValueError("柔和处理不满足波形或时长约束。")
    result *= amp(np.clip(db(rms(x) / rms(result)), -2.0, 2.0))
    after = metrics(analyze(result.mean(axis=1)))
    old = log["before"]["jump_events"]
    new = [j for j in after["jump_events"] if not any(abs(j["at"] - o["at"]) < 0.09 for o in old)]
    if new or after["voiced_seconds"] < log["before"]["voiced_seconds"] * 0.88 or np.max(abs(result)) > 1.0:
        log["issues"].append("柔和处理出现新跳音、异常人声衰减或峰值风险，保留上一版人声。")
        return stereo(x), log
    log.update(attacks=attacks, glides=glides, after=after, applied=True)
    return result, log
