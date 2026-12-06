"""Match the accompaniment to the original recording's local vocal balance."""
import os
import tempfile
from pathlib import Path

import numpy as np
import soundfile as sf


FRAME_SECONDS = .100
POWER_FLOOR = 1e-14


def _frequency_weights(size, rate):
    # BS.1770 prefilter and RLB high-pass coefficients at the 48 kHz reference
    # rate. Evaluate their response at physical frequencies in each input.
    frequencies = np.minimum(np.fft.rfftfreq(size, 1 / rate), 24000.)
    z = np.exp(-2j * np.pi * frequencies / 48000.)
    shelf = ((1.53512485958697 - 2.69169618940638*z + 1.19839281085285*z*z)
             / (1 - 1.69065929318241*z + .73248077421585*z*z))
    highpass = (1 - 2*z + z*z) / (1 - 1.99004745483398*z + .99007225036621*z*z)
    weights = np.abs(shelf*highpass)**2
    weights[1:] *= 2  # rfft omits the conjugate frequencies
    if size % 2 == 0:
        weights[-1] *= .5
    return weights


def _track_levels(path):
    energy = []
    with sf.SoundFile(path) as stream:
        rate = stream.samplerate
        duration = len(stream) / rate
        frame = max(32, round(FRAME_SECONDS * rate))
        window = np.hanning(frame)
        weights = _frequency_weights(frame, rate) / (frame*np.sum(window**2))
        freq = np.fft.rfftfreq(frame, 1 / rate)
        bands = np.stack((weights, weights * ((freq >= 700.) & (freq <= 3500.))))
        for block in stream.blocks(blocksize=32*frame, dtype="float64", always_2d=True):
            samples = len(block)
            if not np.isfinite(block).all():
                raise ValueError(f"音轨含无效采样：{path.name}")
            count = (samples+frame-1)//frame
            if samples < count*frame:
                block = np.pad(block, ((0, count*frame-samples), (0, 0)))
            framed = block.reshape(count, frame, stream.channels) * window[None, :, None]
            spectrum = np.fft.rfft(framed, axis=1)
            power = spectrum.real**2 + spectrum.imag**2
            # Sum channel powers. The FFmpeg mono-to-stereo center pan used in
            # the mix preserves total power and splits it between two channels.
            energy.extend(np.einsum("tfc,bf->tb", power, bands))
    if not energy:
        raise ValueError(f"空音轨：{path.name}")
    times = (np.arange(len(energy))+.5)*frame/rate
    # Smooth power over neighbouring syllables before converting to dB. This
    # reduces sensitivity to tiny alignment offsets between consonants.
    kernel = np.asarray([1., 2., 3., 2., 1.])/9.
    smooth = np.array([np.convolve(np.pad(band, (2,2), mode="edge"), kernel, mode="valid")
                       for band in np.asarray(energy).T])
    return times, 10*np.log10(np.maximum(smooth, POWER_FLOOR)), duration


def _voice_activity(levels):
    audible = levels[levels > -66.]
    if not audible.size:
        return np.zeros(len(levels), dtype=bool)
    return levels >= max(-66., np.percentile(audible,85)-25.)


def _balance_curve(times, guide_bands, backing_bands, vocal_bands):
    guide, presence_guide = guide_bands
    backing, presence_bed = backing_bands
    vocal, presence_vocal = vocal_bands
    source_ratio = guide - backing
    dry_ratio = vocal - backing
    # Vocal leakage in a loud bed, near-silent accompaniment, and gaps in
    # either performance provide little evidence of the intended mix.
    reliable = (_voice_activity(guide) & _voice_activity(vocal)
                & (backing > -68.) & (source_ratio > -25.))
    gain = np.zeros(len(times))
    report = {"measured_seconds": round(float(reliable.sum()*FRAME_SECONDS),2)}
    if not np.any(reliable):
        report.update(global_gain_db=0., local_gain_range_db=[0.,0.],
                      reason="no_jointly_audible_vocal_and_backing")
        return gain, np.zeros(len(times)), report

    delta = dry_ratio - source_ratio
    baseline = float(np.clip(np.median(delta[reliable]), -18., 18.))
    marks = np.r_[times[::10], times[-1]]
    marks = np.unique(marks)
    section_gain = []
    for mark in marks:
        left, right = np.searchsorted(times, [mark-2.25, mark+2.25])
        active = reliable[left:right]
        if active.sum() >= min(4, max(1, (right-left)//3)):
            local = np.median(delta[left:right][active])
            section_gain.append(baseline + np.clip(local-baseline, -6., 6.))
        else:
            section_gain.append(baseline)
    gain = np.interp(times, marks, section_gain)
    # Across an instrumental break keep one common makeup gain and retain all
    # original dynamics. Crossfade away from a phrase-specific correction.
    indices = np.flatnonzero(reliable)
    frame = np.arange(len(times))
    after = np.searchsorted(indices, frame)
    nearest = np.minimum(abs(frame-indices[np.maximum(after-1,0)]),
                         abs(frame-indices[np.minimum(after,len(indices)-1)]))
    influence = np.clip((1.5-nearest*FRAME_SECONDS)/1., 0., 1.)
    gain = baseline + influence*(gain-baseline)

    # Leave space for the quieter cover voice. Broadband matching alone can
    # reproduce a dense original mix, even where the cover loses consonants.
    old_gain = gain.copy()
    wide_margin = vocal - backing - old_gain
    presence_margin = presence_vocal - presence_bed - old_gain
    source_presence = presence_guide - presence_bed
    # Tails and breaths should not set the level for a whole phrase.
    lead = (reliable & (guide >= np.percentile(guide[reliable], 85) - 16.)
            & (vocal >= np.percentile(vocal[reliable], 85) - 16.))
    if not np.any(lead):
        lead = reliable
    def clearance(frames):
        # A soft arrangement needs little change. With a dense accompaniment,
        # reserve more room for the lead while keeping its original dynamics.
        wide_need = 6. - np.median(wide_margin[frames])
        mid_need = np.median(np.minimum(source_presence[frames], 12.) - presence_margin[frames])
        return float(np.clip(max(wide_need, mid_need), 1.5, 7.))

    global_cut = clearance(lead)
    cuts = []
    for mark in marks:
        left, right = np.searchsorted(times, [mark-2.25, mark+2.25])
        selected = np.flatnonzero(lead[left:right]) + left
        cuts.append(clearance(selected) if selected.size >= 4 else global_cut)
    # Hold through short breaths, then release smoothly into an instrumental.
    # This reduction is on the backing only. Leave the vocal waveform intact.
    weight = np.clip((1.8 - nearest * FRAME_SECONDS) / 1.4, 0., 1.)
    weight = weight * weight * (3. - 2. * weight)
    extra = weight * np.interp(times, marks, cuts)
    # Split the requested reduction between the entire bed and its lyric
    # frequency range. This keeps bass and drums present in a dense section.
    # Ease off in gaps where both vocals drop below their phrase level.
    relative = np.minimum(guide - np.percentile(guide[lead], 85),
                          vocal - np.percentile(vocal[lead], 85))
    phrase = np.clip((relative + 28.) / 14., 0., 1.)
    kernel = np.array([1., 2., 3., 2., 1.]) / 9.
    phrase = np.convolve(np.pad(phrase, (2, 2), mode="edge"), kernel, mode="valid")
    wide_cut = np.minimum(4.5, .65 * extra) * (.6 + .4 * phrase)
    presence_cut = (extra - np.minimum(4.5, .65 * extra)) * phrase
    gain -= wide_cut

    def median(values):
        return round(float(np.median(values[reliable])),2)

    report.update(global_gain_db=round(baseline,2),
                  local_gain_range_db=[round(float(np.min(gain)),2), round(float(np.max(gain)),2)],
                  source_vocal_over_backing_db=median(source_ratio),
                  vocal_section_wide_cut_db=median(old_gain-gain),
                  vocal_section_presence_cut_db=median(presence_cut),
                  lead_over_backing_before_clearance_db=median(wide_margin),
                  lead_presence_margin_before_db=median(presence_margin),
                  median_absolute_ratio_error_before_db=median(np.abs(delta)))
    return gain, presence_cut, report


def balance_backing(guide: Path, backing: Path, vocal: Path, output: Path) -> dict:
    """Write a float WAV backing matched to the supplied *unscaled* cover vocal.

    The final mixer should apply the same master gain to both tracks. An
    explicit user accompaniment adjustment is then relative to this balance.
    """
    guide, backing, vocal, output = map(Path, (guide, backing, vocal, output))
    if output.resolve() in {p.resolve() for p in (guide, backing, vocal)}:
        raise ValueError("请将配平伴奏输出到单独的文件。")
    times, bed, seconds = _track_levels(backing)
    aligned = []
    for path in (guide, vocal):
        track_time, db, other_duration = _track_levels(path)
        if abs(other_duration-seconds) > .03:
            raise ValueError(f"配平需要时长对齐的音轨：{path.name}")
        aligned.append(np.array([np.interp(times, track_time, band) for band in db]))
    gain, presence_cut, report = _balance_curve(times, aligned[0], bed, aligned[1])
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as folder:
        staged = Path(folder) / "balanced.wav"
        with sf.SoundFile(backing) as source, sf.SoundFile(
            staged, "w", samplerate=source.samplerate, channels=source.channels, subtype="FLOAT"
        ) as sink:
            rate = source.samplerate
            half = max(16, round(.009 * rate))
            upper = min(3800., rate * .46)
            apply_eq = upper > 650. and np.any(presence_cut > .01)
            if apply_eq:
                taps = np.arange(-half, half+1)
                low, high = 2.*650./rate, 2.*upper/rate
                kernel = (high*np.sinc(high*taps) - low*np.sinc(low*taps)) * np.blackman(len(taps))
                fft_size = 1 << (65536 + 4*half - 1).bit_length()
                response = np.fft.rfft(kernel, n=fft_size)[:, None]
            for offset in range(0, len(source), 65536):
                count = min(65536, len(source)-offset)
                # Symmetric FIR with real overlap on both sides keeps all
                # channels sample-aligned, including across block boundaries.
                lo = max(0, offset-half) if apply_eq else offset
                end = min(len(source), offset+count+half) if apply_eq else offset+count
                source.seek(lo)
                extended = source.read(end-lo, dtype="float64", always_2d=True)
                block = extended[offset-lo:offset-lo+count]
                sample_time = (offset+np.arange(len(block))) / source.samplerate
                if apply_eq:
                    filtered = np.fft.irfft(np.fft.rfft(extended, n=fft_size, axis=0) * response,
                                            n=fft_size, axis=0)
                    band = filtered[half+offset-lo:half+offset-lo+count]
                    band_scale = 10**(-np.interp(sample_time, times, presence_cut)/20.)
                    block = block + (band_scale-1.)[:, None]*band
                scale = 10**(np.interp(sample_time, times, gain)/20.)
                sink.write(block * scale[:, None])
        _, measured, _ = _track_levels(staged)
        g, v = aligned[0][0], aligned[1][0]
        active = _voice_activity(g) & _voice_activity(v) & (bed[0] > -68.) & (g-bed[0] > -25.)
        if active.any():
            report["cover_vocal_over_backing_db"] = round(float(np.median((v-measured[0])[active])), 2)
            report["lead_presence_margin_after_db"] = round(float(np.median((aligned[1][1]-measured[1])[active])), 2)
            report["median_absolute_ratio_error_after_db"] = round(float(np.median(
                np.abs((v-measured[0]) - (g-bed[0]))[active])), 2)
        os.replace(staged, output)
    return report
