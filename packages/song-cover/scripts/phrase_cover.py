"""Retune a speaker's own lyric recordings on a phoneme-aligned timeline."""
import argparse
import json
from pathlib import Path

import numpy as np
import parselmouth as pm
from parselmouth.praat import call
import soundfile as sf


def validate_transposition(semitones):
    if type(semitones) is not int or not -18 <= semitones <= 18:
        raise ValueError("人声移调需要 -18 到 18 之间的整数半音。")


def transpose_pitch(contour, semitones):
    """Shift the final melody without retiming it or modifying the measured F0."""
    validate_transposition(semitones)
    if not semitones:
        return contour
    times, hz = contour
    return times, hz * 2. ** (semitones / 12.)


def speech_pitch_floor(signal, rate):
    """Select a Praat pitch floor for the spoken take, independent of the melody."""
    if len(signal) < rate * .085:
        return 125
    probe = pm.Sound(signal, rate).to_pitch_ac(time_step=.005, pitch_floor=70, pitch_ceiling=750)
    hz = probe.selected_array["frequency"]
    strong = (hz > 0) & (probe.selected_array["strength"] >= .65)
    low = strong & (hz < 122)
    low_count = np.count_nonzero(low)
    if low_count < 12:
        return 125
    center = np.median(hz[strong])
    if center < 135 and low_count >= .35 * strong.sum():
        return 70
    # A higher phrase can still have a low syllable. Require 120 ms of
    # reliable low pitch within 150 ms, ignoring isolated octave errors.
    if center < 200 and low_count >= 24 and np.convolve(low, np.ones(30), mode="valid").max() >= 24:
        return 70
    return 125


class TruncatedSpeech(ValueError):
    """The overlap-add buffer ended at exactly three cropped input lengths."""


def render_phrase(path, anchors, guide_pitch, *, intonation_mix=0., speech_floor=None,
                  reserve_stretch=False, prepared=None):
    if prepared is None:
        signal, rate = sf.read(path, always_2d=True)
        signal = signal.mean(axis=1)
    else:
        # The verified in-memory extension of the same Fish take.
        signal, rate = prepared
        if not reserve_stretch or signal.ndim != 1 or not np.isfinite(signal).all():
            raise ValueError("Invalid held vowel")
    source, target = np.asarray(anchors, dtype=float).T
    if not np.isfinite(anchors).all() or np.any(np.diff(source) <= 0) or np.any(np.diff(target) <= 0):
        raise ValueError(f"Invalid alignment for {path.name}")
    start, stop = np.rint(source[[0, -1]] * rate).astype(int)
    if start < 0 or stop > len(signal) or start >= stop:
        raise ValueError(f"Alignment lies outside {path.name}")
    floor = speech_pitch_floor(signal[start:stop], rate) if speech_floor is None else speech_floor
    if intonation_mix:
        # Retain part of the Fish take's pitch movement around the guide's
        # musical register while keeping the same alignment.
        natural = pm.Sound(signal, rate).to_pitch_ac(time_step=.005, pitch_floor=floor, pitch_ceiling=750)
        f0 = natural.selected_array["frequency"]
        valid = f0 > 0
        if np.count_nonzero(valid) >= 8:
            time = np.interp(natural.xs()[valid], source, target)
            guide = np.interp(time, guide_pitch[0], np.log2(guide_pitch[1]))
            voice = np.log2(f0[valid])
            centered = voice + np.median(guide) - np.median(voice)
            softened = guide + np.clip(intonation_mix*(centered-guide), -1.0, 1.0)
            unique, first = np.unique(time, return_index=True)
            guide_pitch = unique, 2**softened[first]
    sound = pm.Sound(signal[start:stop], rate)
    source = source - source[0]
    source[-1] = sound.duration
    expected = round((target[-1] - target[0]) * rate)
    samples = stop - start
    if reserve_stretch and not 0 < expected <= 9 * samples:
        raise ValueError("语音的目标时长超过可安全拉伸的范围。")
    # On short recordings Praat's overlap-add may expose at most three
    # input lengths of samples, even when Sound.duration is longer. Reserve
    # a separate silent workspace behind the spoken audio. It maps 1:1 and
    # is removed after resynthesis. No missing syllable is filled with silence.
    reserve = 0
    work_sound = sound
    if reserve_stretch and expected > 3 * samples:
        reserve = (expected - 3*samples + 1)//2 + round(.035*rate)
        work_sound = pm.Sound(np.pad(signal[start:stop], (0, reserve)), rate)
    manip = call(work_sound, "To Manipulation", .005, floor, 750)
    duration = call(manip, "Extract duration tier")
    # Apply one duration ratio per interval. Keep sharp changes on phoneme
    # boundaries so a held vowel does not stretch the preceding consonant.
    for left, right, length in zip(source[:-1], source[1:], np.diff(target)):
        ratio = length / (right - left)
        edge = min(.0001, (right - left) / 4)
        for time in (left + edge, right - edge):
            call(duration, "Add point", time, ratio)
    if reserve:
        for t in (sound.duration + .0001, work_sound.duration - .0001):
            call(duration, "Add point", t, 1.)
    call([duration, manip], "Replace duration tier")
    tier = call(manip, "Extract pitch tier")
    call(tier, "Remove points between", 0, work_sound.duration)
    source_pitch = sound.to_pitch_ac(time_step=.005, pitch_floor=floor, pitch_ceiling=750)
    time = source_pitch.xs()
    voice = source_pitch.selected_array["frequency"]
    voiced = voice > 0
    if np.count_nonzero(voiced) < 8:
        raise ValueError(f"Too little voiced speech in {path.name}")
    destination = np.interp(time[voiced], source, target)
    pitch_time, pitch_hz = guide_pitch
    good = (pitch_time >= target[0] - .035) & (pitch_time <= target[-1] + .035)
    if good.sum() < 4:
        raise ValueError(f"No sung pitch for {path.name}")
    guide = np.interp(destination, pitch_time[good], np.log2(pitch_hz[good]))
    # Retain some of the speaker's inflection, and preserve all unvoiced audio.
    spoken = np.log2(voice[voiced])
    contour = guide + .12 * np.clip(spoken - np.median(spoken), -.45, .45)
    for t, hz in zip(time[voiced], 2**contour):
        call(tier, "Add point", t, hz)
    call([tier, manip], "Replace pitch tier")
    wave = call(manip, "Get resynthesis (overlap-add)").values[0].copy()
    if not reserve and expected - len(wave) > rate * .008 and abs(len(wave) - 3*samples) <= 1:
        raise TruncatedSpeech(f"Time warp failed for {path.name}")
    if abs(len(wave) - (expected + reserve)) > rate * .008 or (reserve and len(wave) < expected):
        raise ValueError(f"Time warp failed for {path.name}")
    wave = np.pad(wave[:expected], (0, max(0, expected - len(wave))))
    edge = min(round(.006 * rate), len(wave) // 2)
    wave[:edge] *= np.linspace(0, 1, edge)
    wave[-edge:] *= np.linspace(1, 0, edge)
    return wave, rate


def render(score_path, guide_path, output, *, transpose_semitones=0):
    score = json.loads(score_path.read_text(encoding="utf-8"))
    guide, rate = sf.read(guide_path, always_2d=True)
    pitch = pm.Sound(guide.mean(axis=1), rate).to_pitch_ac(
        time_step=.005, pitch_floor=score["pitch_floor"], pitch_ceiling=score["pitch_ceiling"])
    hz = pitch.selected_array["frequency"]
    good = hz > 0
    pitch_track = transpose_pitch((pitch.xs()[good] + score["guide_start"], hz[good]), transpose_semitones)
    sample_rate = sf.info(score_path.parent / score["takes"][0]["source"]).samplerate
    out = np.zeros(round((score["end"] - score["start"]) * sample_rate))
    for take in score["takes"]:
        anchors = take["anchors"]
        wave, sr = render_phrase(score_path.parent / take["source"], anchors, pitch_track)
        start = round((anchors[0][1] - score["start"]) * sample_rate)
        stop = start + len(wave)
        if sr != sample_rate or start < 0 or stop > len(out):
            raise ValueError(f"Take does not fit timeline: {take['source']}")
        out[start:stop] += wave
    if not np.isfinite(out).all() or not np.any(out):
        raise ValueError("Invalid vocal render")
    output.parent.mkdir(exist_ok=True, parents=True)
    sf.write(output, out / max(1, abs(out).max() / .94), sample_rate, subtype="PCM_24")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("score", "guide", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    render(args.score, args.guide, args.output)
