"""Choose one transposition for a complete Fish performance from its actual source audio."""
import math
from pathlib import Path

import numpy as np
import parselmouth as pm
import soundfile as sf

VERSION = "voice-range-v1"
MAX_SPEECH_TAKES = 3
MAX_BACKING_SHIFT = 5
STEP = .01


def _pitched_frames(signal, rate, *, speech=False):
    """Return confident, sustained pitch estimates. Exclude rests and isolated pulses."""
    if len(signal) < .12*rate or not np.isfinite(signal).all():
        return np.empty(0)
    sound = pm.Sound(signal, rate)
    ceiling = 750 if speech else 900
    pitch = sound.to_pitch_ac(time_step=STEP, pitch_floor=70, pitch_ceiling=ceiling)
    hz = pitch.selected_array["frequency"]
    strong = (pitch.selected_array["strength"] >= .65) & (hz > 0) & np.isfinite(hz)
    # The microphone noise floor and low-level stem leakage can be highly periodic.
    hop = max(1, round(STEP*rate))
    energy = np.mean(signal[:len(signal)//hop*hop].reshape(-1, hop)**2, axis=1)
    index = np.minimum((pitch.xs()*rate/hop).astype(int), len(energy)-1)
    strong &= energy[index] >= max(1e-7, np.percentile(energy, 90)*.003)
    strong &= np.convolve(strong.astype(int), np.ones(5), mode="same") >= 3
    return hz[strong]


def _summary(parts, minimum):
    if not parts:
        return None
    hz = np.concatenate(parts)
    if len(hz) < minimum:
        return None
    quantiles = np.percentile(hz, [10, 50, 90])
    return {**{k:round(float(v), 2) for k, v in zip(("p10", "p50", "p90"), quantiles)},
            "sampledSeconds": round(len(hz)*STEP, 2)}


def guide_profile(path, origin, start, seconds, lines):
    """Sample up to one minute across the requested sung sections, including the ending."""
    spans = []
    for a, b, _ in lines:
        lo, hi = max(start, a), min(start+seconds, b)
        if hi <= lo:
            continue
        if spans and lo <= spans[-1][1]+.08:
            spans[-1] = (spans[-1][0], max(spans[-1][1], hi))
        else:
            spans.append((lo, hi))
    blocks = []
    for left, right in spans:
        count = max(1, math.ceil((right-left)/6))
        cuts = np.linspace(left, right, count+1)
        blocks.extend(zip(cuts[:-1], cuts[1:]))
    if len(blocks) > 10:
        blocks = [blocks[i] for i in np.rint(np.linspace(0, len(blocks)-1, 10)).astype(int)]
    parts = []
    with sf.SoundFile(path) as src:
        rate = src.samplerate
        for lo, hi in blocks:
            first, last = max(0, round((lo-origin)*rate)), min(len(src), round((hi-origin)*rate))
            if last-first < .12*rate:
                continue
            src.seek(first)
            samples = src.read(last-first, always_2d=True).mean(axis=1)
            parts.append(_pitched_frames(samples, rate))
    return _summary(parts, 80)


def speech_profile(paths):
    """Estimate a voice's speaking register, not a claim about its physiological range."""
    parts = []
    for path in dict.fromkeys(map(Path, paths)):
        with sf.SoundFile(path) as src:
            rate = src.samplerate
            samples = src.read(round(6*rate), always_2d=True).mean(axis=1)
        hz = _pitched_frames(samples, rate, speech=True)
        if len(hz) >= 20:
            # Cap the influence of one long spoken verse.
            parts.append(hz[::max(1, math.ceil(len(hz)/150))])
    if len(parts) < 2:
        return None
    centers = np.log2([np.median(p) for p in parts])
    typical = np.median(centers)
    parts = [part for part, center in zip(parts, centers) if abs(center-typical)*12 <= 5.]
    if len(parts) < 2:
        return None
    return _summary(parts, 65)


def _valid(profile):
    if not isinstance(profile, dict):
        return False
    values = [profile.get(k) for k in ("p10", "p50", "p90")]
    return (all(type(v) in (float, int) and math.isfinite(v) for v in values)
            and 70 <= values[0] <= values[1] <= values[2] <= 900)


def choose_key(voice, melody, allow_backing):
    """Penalize strain at both tails, then prefer an unprocessed backing and a small move."""
    base = dict(version=VERSION, vocalSemitones=0, backingSemitones=0)
    if not _valid(voice) or not _valid(melody):
        return dict(base, reason="insufficient_pitch")
    center = voice["p50"]
    def semitones(hz):
        return 12 * math.log2(hz/center)
    lo, mid, hi = [semitones(melody[k]) for k in ("p10", "p50", "p90")]
    # Speaking pitch is a proxy, not a hard singing limit. Allow a moderate
    # rise into singing register, with more headroom for expressive voices.
    bottom = max(-8., min(-4., semitones(voice["p10"])-2.5))
    top = min(13., max(10., semitones(voice["p90"])+6.5), semitones(650.))
    def cost(move, bed):
        high = max(0., hi+move-top)
        low = max(0., bottom-lo-move)
        # Non-octave movement requires processing every instrument. Avoid it
        # for small deviations, or when staying in the original key is viable.
        effect = (1.3 + .35*abs(bed) + .13*bed**2) if bed else 0.
        return (.19*(mid+move-4.)**2 + high**2 + .8*low**2
                + effect + 1.5*abs(move-bed)/12)
    candidates = []
    for move in range(-17, 18):
        bed = (move+6) % 12 - 6
        if abs(bed) <= (MAX_BACKING_SHIFT if allow_backing else 0):
            candidates.append((cost(move, bed), abs(bed), abs(move), move, bed))
    score, _, _, move, bed = min(candidates)
    if (bottom <= lo and hi <= top and -3.5 <= mid <= 8.) or cost(0, 0)-score < 1.5:
        move = bed = 0
    return dict(base, reason="transpose" if bed else "octave" if move else "native",
                speechHz=voice, guideHz=melody, vocalSemitones=move, backingSemitones=bed)


def plan_cover(guide, origin, start, seconds, rows, get_speech, allow_backing):
    """Use only primary takes that the renderer itself requests, never a calibration prompt."""
    melody = guide_profile(guide, origin, start, seconds, rows)
    if melody is None:
        return choose_key(None, None, False), 0
    words = dict.fromkeys(text for a, b, text in rows
                          if text.strip() and min(b, start+seconds)-max(a, start) >= .25)
    if len(words) < 2:
        return choose_key(None, melody, False), 0
    paths, requests = [], 0
    for text in list(words)[:MAX_SPEECH_TAKES]:
        take, fresh = get_speech(text)
        paths.append(take)
        requests += int(fresh)
    voice = speech_profile(paths)
    return choose_key(voice, melody, allow_backing), requests


def valid_plan(plan):
    if not isinstance(plan, dict) or plan.get("version") != VERSION:
        return False
    move, bed = plan.get("vocalSemitones"), plan.get("backingSemitones")
    return (type(move) is int and type(bed) is int and abs(move) <= 17
            and abs(bed) <= MAX_BACKING_SHIFT and (move-bed) % 12 == 0)
