"""Transfer syllable dynamics from an aligned guide using a broadband gain only."""
import math
import os
import tempfile
from pathlib import Path

import numpy as np
import soundfile as sf


HOP_S = .010
WINDOW_S = .045
MAX_GAIN_CHANGE_DB = .5  # Per 10 ms analysis hop.


def _weighted_levels(path):
    """A-weighted 45 ms Hann frames. Read at most ~1.5 s per FFT batch."""
    with sf.SoundFile(path) as source:
        rate = source.samplerate
        length = len(source)
        if not length:
            raise ValueError("不能匹配空音轨的响度。")
        hop = max(1, round(HOP_S * rate))
        size = max(8, 2 * round(WINDOW_S * rate / 2))
        window = np.hanning(size)
        hz2 = np.fft.rfftfreq(size, 1 / rate)**2
        gain = (12194.0**2 * hz2**2 / ((hz2 + 20.6**2) * (hz2 + 12194.0**2)
                * np.sqrt((hz2 + 107.7**2) * (hz2 + 737.9**2))))
        weights = 2 * (gain * 10**.1)**2 / (size * np.sum(window**2))
        weights[[0, -1]] *= .5
        centers = np.arange(0, length, hop)
        levels = np.empty(len(centers))
        for first in range(0, len(centers), 128):
            group = centers[first:first + 128]
            lo, hi = int(group[0] - size//2), int(group[-1] + size//2)
            source.seek(max(0, lo))
            data = source.read(min(length, hi) - max(0, lo), always_2d=True)
            if not np.isfinite(data).all():
                raise ValueError("响度输入中出现非有限采样值。")
            data = np.pad(data, ((max(0, -lo), max(0, hi-length)), (0, 0)))
            frames = np.lib.stride_tricks.sliding_window_view(data, size, axis=0)[::hop]
            spectrum = np.fft.rfft(frames * window, axis=-1)
            energy = ((spectrum.real**2 + spectrum.imag**2) @ weights).mean(axis=1)
            levels[first:first + len(group)] = 10 * np.log10(np.maximum(energy, 1e-12))
    return centers / rate, levels, length / rate


def _valid_marks(markers, duration):
    marks = []
    for guide, sung, confidence in ([] if markers is None else markers):
        if (all(math.isfinite(v) for v in (guide, sung, confidence))
                and .30 <= confidence <= 1 and 0 <= sung < duration and 0 <= guide < duration
                and abs(sung-guide) <= .40):
            marks.append((sung, guide, confidence))
    accepted = []
    for point in sorted(marks):
        if not accepted or (point[0] > accepted[-1][0] + .008 and point[1] > accepted[-1][1]):
            accepted.append(point)
    return np.asarray(accepted, dtype=float).reshape(-1, 3)


def _smooth(curve, sigma):
    radius = math.ceil(3 * sigma)
    offsets = np.arange(-radius, radius + 1) / sigma
    kernel = np.exp(-.5 * offsets**2)
    return np.convolve(np.pad(curve, radius, mode="edge"), kernel / kernel.sum(), mode="valid")


def _activity(level):
    audible = level[level > -80.]
    ceiling = np.percentile(audible, 86) if len(audible) else -80.
    return np.clip((level - max(-68., ceiling - 36.)) / 12., 0., 1.)


def _limit_gain_rate(gain_db):
    def follow(curve):
        limited = np.empty_like(curve)
        limited[0] = curve[0]
        for index in range(1, len(curve)):
            previous = limited[index - 1]
            change = curve[index] - previous
            limited[index] = previous + max(-MAX_GAIN_CHANGE_DB, min(change, MAX_GAIN_CHANGE_DB))
        return limited

    # Use both directions so a large correction cannot make the gain lag the lyric.
    return (follow(gain_db) + follow(gain_db[::-1])[::-1]) / 2.


def _write_gain(dry, output, times, gain_db):
    """Keep channels and samples intact; apply one interpolated gain per sample."""
    output.parent.mkdir(parents=True, exist_ok=True)
    with sf.SoundFile(dry) as source, tempfile.TemporaryDirectory(dir=output.parent) as folder:
        temp = Path(folder) / "adjusted.wav"
        scaled = Path(folder) / "final.wav"
        rate = source.samplerate
        peak = 0.
        with sf.SoundFile(temp, "w", rate, source.channels, subtype="FLOAT") as out:
            for offset in range(0, len(source), 65536):
                block = source.read(65536, always_2d=True)
                t = (offset + np.arange(len(block))) / rate
                adjusted = block * 10**(np.interp(t, times, gain_db)[:, None] / 20.)
                peak = max(peak, np.abs(adjusted).max())
                out.write(adjusted)
        trim = min(1., .985 / max(1.e-12, peak))
        with sf.SoundFile(temp) as raw, sf.SoundFile(scaled, "w", rate, source.channels,
                                                      subtype="PCM_24") as final:
            for block in raw.blocks(blocksize=65536, always_2d=True):
                final.write(trim * block)
        os.replace(scaled, output)
    return float(20*np.log10(trim))


def apply_vocal_dynamics(dry: Path, guide: Path, markers: list, output: Path) -> dict:
    """Markers are (guide seconds, sung seconds, confidence) in the output window."""
    dry, guide, output = map(Path, (dry, guide, output))
    if output.resolve() in (dry.resolve(), guide.resolve()):
        raise ValueError("动态匹配需要独立的输出文件。")
    times, spoken_db, span = _weighted_levels(dry)
    gt, guide_db, gspan = _weighted_levels(guide)
    if abs(gspan - span) > .065:
        raise ValueError("响度参考和合成人声的选段时长不一致。")
    anchors = _valid_marks(markers, min(span, gspan))
    # Default to identity timing away from reliable phonemes. An isolated mark
    # must not drag the envelope across instrumental rests or unrelated lines.
    guide_times = times.copy()
    if len(anchors):
        sung, target, confidence = anchors.T
        after = np.searchsorted(sung, times).clip(0, len(sung)-1)
        before = (np.searchsorted(sung, times, side="right")-1).clip(0, len(sung)-1)
        distance = np.minimum(abs(times-sung[after]), abs(times-sung[before]))
        proximity = np.clip(1.-distance/.25, 0., 1.)
        guide_times += np.interp(times, sung, target-sung) * proximity
    target_db = np.interp(guide_times, gt, guide_db)
    activity = np.minimum(_activity(spoken_db), _activity(target_db))
    comparable = activity > .65
    frame_durations = np.diff(np.r_[times, span])
    report = {"method": "phone_and_envelope" if len(anchors) else "envelope",
              "anchors": int(len(anchors)), "active_seconds": round(float(frame_durations[comparable].sum()), 2)}
    gain = np.zeros_like(spoken_db)
    if comparable.any():
        # Retain the vocal stem's mix level. Match relative stress and releases;
        # a persistent spectral difference between speakers is not a gain error.
        difference = target_db - spoken_db
        difference -= np.median(difference[comparable])
        local = _smooth(np.clip(difference, -10., 10.) * activity, 2.4)
        if len(anchors):
            anchor_db = []
            for t in sung:
                lo, hi = np.searchsorted(times, [t-.045, t+.045])
                good = comparable[lo:hi]
                anchor_db.append(float(np.median(difference[lo:hi][good])) if good.any() else 0.)
            weight = proximity * np.interp(times, sung, confidence) * .65
            stress = np.interp(times, sung, np.clip(anchor_db, -10., 10.))
            local = (1.-weight)*local + weight*stress
        gain = _smooth(np.clip(.82*local, -7., 6.), 1.5) * activity
        # Keep the quiet-frame ceiling after smoothing as well, since nearby
        # voiced frames can otherwise raise the noise or breath between words.
        quiet_ceiling = 6. * np.clip((spoken_db+56.) / 15., 0., 1.)
        gain = np.minimum(_limit_gain_rate(np.minimum(gain, quiet_ceiling)), quiet_ceiling)
        gain[activity == 0.] = 0.
        report.update(relative_mae_before_db=round(float(np.mean(abs(difference[comparable]))), 2),
                      estimated_relative_mae_after_db=round(float(np.mean(
                          abs((difference-gain)[comparable]))), 2))
    trim = _write_gain(dry, output, times, gain)
    # Read the encoded result: account for final peak trim and the effect of
    # time-varying sample gain across each analysis window.
    _, rendered_db, _ = _weighted_levels(output)
    shared = comparable & (_activity(rendered_db) > .65)
    report["residual_level_db"] = None
    anchor_errors = []
    if shared.any():
        before_delta = target_db - spoken_db
        after_delta = target_db - rendered_db
        before_offset = float(np.median(before_delta[shared]))
        after_offset = float(np.median(after_delta[shared]))
        report["residual_level_db"] = round(after_offset, 3)
        for t, _, confidence in anchors:
            if confidence < .50:
                continue
            lo, hi = np.searchsorted(times, [t-.045, t+.045])
            voiced = shared[lo:hi]
            if voiced.sum() < 3:
                continue
            anchor_errors.append([abs(np.median(delta[lo:hi][voiced]) - offset)
                                  for delta, offset in ((before_delta,before_offset),
                                                        (after_delta,after_offset))])
    means = np.mean(anchor_errors, axis=0).round(3).tolist() if anchor_errors else [None, None]
    report.update(per_anchor_mae_before_db=means[0], per_anchor_mae_after_db=means[1],
                  per_anchor_count=len(anchor_errors), per_anchor_global_offset_removed=True)
    report.update(gain_db_range=[round(float(gain.min()), 2), round(float(gain.max()), 2)],
                  peak_trim_db=round(trim, 2))
    return report
