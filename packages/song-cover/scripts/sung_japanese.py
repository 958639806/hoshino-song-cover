"""Fit Fish speech to sung Japanese using CTC phone landmarks and the guide F0."""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from threading import Event
import json
import math
import itertools

import numpy as np
import parselmouth as pm
import soundfile as sf

from cover import file_key
from cover_voices import DEFAULT_VOICE
from fish_lines import get_take, separate_phrase, MANDARIN_LOW_REGISTER_DIRECTION
from phrase_cover import TruncatedSpeech, render_phrase, speech_pitch_floor, transpose_pitch, validate_transposition


RATE = 44100


def check_full_lyric_timing(vocals, origin, lines, stop):
    """Detect a displaced lyric block with both a silent gap and an uncovered vocal tail."""
    if len(lines) < 6:
        return
    starts = np.array([begin for begin, _, _ in lines])
    typical_line = float(np.median(np.diff(starts)))
    tail_start = starts[-1] + max(8., 3*typical_line)
    if stop - tail_start < 5.:
        return
    with sf.SoundFile(vocals) as guide:
        hop = round(guide.samplerate / 10)
        samples = min(len(guide), round((stop-origin)*guide.samplerate))
        levels = []
        for offset in range(0, samples-hop+1, 100*hop):
            n = min(100, (samples-offset)//hop)
            frames = guide.read(n*hop, dtype="float32", always_2d=True).reshape(n, hop, -1)
            levels.extend(np.mean(frames**2, axis=(1, 2)))
        timeline = origin + (np.arange(len(levels)) + .5)*hop/guide.samplerate
    power = np.asarray(levels)
    reference = np.quantile(power, .85)
    if reference < 1e-5:
        return
    late = (timeline >= tail_start) & (power >= reference*.025)
    if late.sum() < 50:
        return
    silent = power < max(1e-7, reference*.001)
    boundaries = np.flatnonzero(np.diff(np.r_[False, silent, False])).reshape(-1, 2)
    for first, end in boundaries:
        if end-first < 45:
            continue
        left = timeline[first] + .4
        right = timeline[end-1] - .4
        if np.count_nonzero((starts >= left) & (starts <= right)) < 3:
            continue
        raise ValueError(
            f"歌词时间轴与这版录音不匹配。{left:.1f} 至 {right:.1f} 秒的伴奏段标有多句歌词，"
            f"最后一条歌词时间戳 {starts[-1]:.2f} 秒之后仍有未对齐的人声。请提供与此版本匹配的 LRC。"
        )


class PhoneAligner:
    def __init__(self, folder):
        import onnxruntime as ort
        self.vocab = json.loads((folder / "vocab.json").read_text())
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        self.model = ort.InferenceSession(str(folder / "model_q4.onnx"), options,
                                          providers=["CPUExecutionProvider"])

    def sequence(self, words):
        import pyopenjtalk
        seq = [s.lower() if s in ("I", "U") else s for s in pyopenjtalk.g2p(words).split()
               if s not in ("sil", "pau")]
        if not seq or any(s not in self.vocab for s in seq):
            raise ValueError("歌词包含日语模型无法对齐的读音。")
        return seq

    def posterior(self, audio, rate):
        wave = pm.Sound(audio, rate).resample(16000).values[0].astype(np.float32)
        wave = np.pad(wave, (3200, 3200))
        logits = self.model.run(None, {"input_values": wave[None]})[0][0]
        post = logits - np.logaddexp.reduce(logits, axis=1, keepdims=True)
        for upper, lower in [("I", "i"), ("U", "u")]:
            i, j = self.vocab[upper], self.vocab[lower]
            post[:, j] = np.logaddexp(post[:, i], post[:, j])
            post[:, i] = -np.inf
        blank = self.vocab["PAD"]
        post[:, blank] = np.logaddexp.reduce(post[:, [blank, self.vocab["sil"], self.vocab["pau"]]], axis=1)
        return post

    def decoded(self, post, begin=0, end=None):
        reverse = {i: name for name, i in self.vocab.items()}
        frames = post[begin:end].argmax(axis=1)
        return [reverse[i] for i, _ in itertools.groupby(frames)
                if reverse[i] not in ("PAD","sil","pau","SOS","EOS")]

    def align(self, post, phones, origin=0.):
        blank = self.vocab["PAD"]
        labels = np.full(2 * len(phones) + 1, blank)
        labels[1::2] = [self.vocab[p] for p in phones]
        dp = np.full(len(labels), -np.inf)
        dp[0] = 0.
        trace = np.empty((len(post), len(labels)), np.int8)
        # The legal CTC transitions depend only on the labels. Keep the
        # stay/advance/skip order, including the first-index tie break.
        choices = np.full((3, len(labels)), -np.inf)
        blocked = labels[3::2] == labels[1:-2:2]
        for i, frame in enumerate(post):
            choices[0] = dp
            choices[1, 1:] = dp[:-1]
            choices[2, 3::2] = dp[1:-2:2]
            choices[2, 3::2][blocked] = -np.inf
            trace[i] = np.argmax(choices, axis=0)
            np.max(choices, axis=0, out=dp)
            dp += frame[labels]
        state = len(labels) - 2 + int(dp[-1] > dp[-2])
        if not np.isfinite(dp[state]):
            raise ValueError("这句的音素数与可用音频时长不匹配。")
        path = np.empty(len(post), dtype=int)
        for i in range(len(post)-1, -1, -1):
            path[i] = state
            state -= int(trace[i, state])
        marks = []
        for i, label in enumerate(labels[1::2]):
            frames = np.flatnonzero(path == 2*i+1)
            f = frames[np.argmax(post[frames, label])]
            marks.append((origin - .2 + .0125 + .02*f, math.exp(post[f, label])))
        return np.asarray(marks)


def phone_errors(phones, decoded):
    # Levenshtein edit count and number of exact matches on the lowest-cost path.
    # Break ties by keeping more exact matches; deletions still count in the denominator.
    prev = [(j, 0) for j in range(len(decoded)+1)]
    for i, phone in enumerate(phones, 1):
        row = [(i, 0)]
        for j, seen in enumerate(decoded, 1):
            same = phone == seen
            cost, negative_matches = prev[j-1]
            row.append(min((cost + (not same), negative_matches - same),
                           (prev[j][0]+1, prev[j][1]), (row[-1][0]+1, row[-1][1])))
        prev = row
    return {"edits": prev[-1][0], "exact": -prev[-1][1], "decoded": len(decoded)}


def edges(wave, rate, marks):
    hop = max(1, round(.005 * rate))
    env = np.sqrt(np.mean(wave[:len(wave)//hop*hop].reshape(-1, hop)**2, axis=1))
    t = (np.arange(len(env)) + .5) * hop / rate
    floor = max(np.percentile(env, 85)*.065, .0015)
    first, last = marks[0, 0], marks[-1, 0]
    onset = t[(t >= first-.22) & (t <= first) & (env > floor)]
    # A run of silence separates the release from a later breath or phrase.
    tail = np.flatnonzero((t >= last) & (env > floor))
    if len(tail):
        gaps = np.flatnonzero(np.diff(np.r_[last, t[tail]]) > .10)
        tail = tail[:gaps[0]] if len(gaps) else tail
    return (max(0., min(first-.012, onset[0]-.009 if len(onset) else first-.045)),
            min(len(wave)/rate, max(last+.025, t[tail[-1]]+.012 if len(tail) else last+.09)))


def fit(source, target, confidence):
    step = np.diff(source)
    slopes = np.diff(np.eye(len(source)), axis=0) / step[:, None]
    bend = np.diff(slopes, axis=0)
    w = np.maximum(.025, confidence)**1.3
    w[[0,-1]] = 1e6
    result = np.linalg.solve(np.diag(w)+.012**2*bend.T@bend, w*target)
    result[[0,-1]] = target[[0,-1]]
    for _ in range(8):
        for i in range(1,len(result)-1):
            result[i] = np.clip(result[i], result[i-1]+.22*step[i-1], result[i-1]+5.*step[i-1])
        for i in range(len(result)-2,0,-1):
            result[i] = np.clip(result[i], result[i+1]-5.*step[i], result[i+1]-.22*step[i])
    return result


def _audio_key(audio, rate):
    return rate, audio.dtype.str, audio.shape, sha256(np.ascontiguousarray(audio)).digest()


_SPEECH_BYTES = 12 * 1024 * 1024


def _speech_post(rec, speech, sr):
    """Reuse only raw speech inference on this job's own acoustic model.

    A chorus may use the same take at different pitches and timings. The
    phone path, rendered audio and listening checks are always computed anew.
    Context-sensitive retry readers must see every invocation.
    """
    if not isinstance(rec, PhoneAligner) or speech.ndim != 1:
        return rec.posterior(speech, sr)
    cache = getattr(rec, "_speech_cache", None)
    if cache is None:
        cache = rec._speech_cache = OrderedDict()
    key = _audio_key(speech, sr)
    if key in cache:
        cache.move_to_end(key)
        return cache[key].copy()
    post = rec.posterior(speech, sr)
    if isinstance(post, np.ndarray) and 0 < post.nbytes <= _SPEECH_BYTES:
        while cache and (len(cache) >= 96 or sum(x.nbytes for x in cache.values()) + post.nbytes > _SPEECH_BYTES):
            cache.popitem(last=False)
        cache[key] = post.copy()
    return post


def _held_tail_map(speech, sr, floor, x, anchors, guide, reliable, residual):
    """Separate a short unvoiced attack from a sustained, periodic final vowel."""
    if (not reliable[-1] or not reliable[:-1].any() or residual[-1] > -.240
            or np.max(np.abs(residual[:-1][reliable[:-1]])) > .080):
        return None
    last = float(guide[-1, 0])
    span = x[-1] - x[-2]
    hold = anchors[-1] - last
    if (not .160 <= span <= .450 or hold < .850 or hold <= 5*span
            or not np.isclose(anchors[-1] - anchors[-2], 5*span, atol=.002)
            or last <= anchors[-3] + .080):
        return None
    track = pm.Sound(speech, sr).to_pitch_ac(time_step=.005, pitch_floor=floor, pitch_ceiling=750)
    offset = track.xs() - x[-2]
    valid = (offset >= 0.) & (offset < span)
    times = offset[valid]
    voiced = (track.selected_array["frequency"][valid] > 0)
    voiced &= track.selected_array["strength"][valid] >= .45
    if not voiced.any():
        return None
    onset = int(np.argmax(voiced))
    attack = float(times[onset])
    if (not .035 <= attack <= .145 or span-attack < .120
            or not voiced[onset:onset+6].all() or voiced[onset:].mean() < .90):
        return None
    # Preserve the attack at natural speed. The original fit and all other
    # syllables keep their bounds. Only the measured, periodic nucleus can hold.
    points = np.column_stack((x, anchors))
    points[-2, 1] = last
    points = np.insert(points, -1, [x[-2] + attack, last + attack], axis=0)
    ratios = np.diff(points[:, 1]) / np.diff(points[:, 0])
    if (not np.isfinite(points).all() or not np.isfinite(ratios).all()
            or np.min(ratios) < .22-1e-6 or np.max(ratios[:-1]) > 5.00001 or ratios[-1] > 9.):
        return None
    return points


def _pitch_cycle_extension(signal, rate, start, stop, minimum):
    """Expand a changing vowel by distributing intact cycles, never the consonants."""
    if not (8000 <= rate <= 96000 and .008 <= minimum <= .15 and 0. <= start < stop <= len(signal)/rate):
        return None
    a, b = round(start*rate), round(stop*rate)
    if (b-a)/rate < .047 or minimum > 1.85*(b-a)/rate:
        return None
    body = signal[a:b]
    if (not np.isfinite(body).all() or np.std(body) < .004
            or len(signal)/rate > 60 or signal.ndim != 1):
        return None
    # Measure periods on the original signal so the ends of the vowel are in context.
    pulse = pm.praat.call(pm.Sound(signal,rate), "To PointProcess (periodic, cc)", 100., 700.)
    begin = int(pm.praat.call(pulse, "Get high index", start))
    end = int(pm.praat.call(pulse, "Get low index", stop))
    if not 1 <= begin <= end or end-begin > 320:
        return None
    pts = [pm.praat.call(pulse,"Get time from index", j) for j in range(begin,end+1)]
    ticks = np.rint(np.asarray(pts)*rate).astype(int)
    ticks = ticks[(ticks >= a)&(ticks < b)]
    if len(ticks) < 8:
        return None
    diff = np.diff(ticks)
    if (diff.min() < rate/700 or diff.max() > rate/100 or
            np.max(np.abs(np.diff(diff))/np.minimum(diff[1:],diff[:-1])) > .16):
        return None
    matches = []
    bound = max(.004, np.std(body)*.35)
    for lo, hi in zip(ticks[1:-2],ticks[2:-1]):
        samples=hi-lo
        width = (samples//2)*2
        first = lo - width//2
        second = hi - width//2
        if first < a or second+width > b:
            continue
        left, right = signal[first:first+width],signal[second:second+width]
        strength = left@left+right@right
        if strength < 2*width*bound**2 or 2*(left@right) < .93*strength:
            continue
        blend = .5-.5*np.cos(np.linspace(0.,np.pi,width))
        cycle = np.r_[right*(1.-blend)+left*blend, signal[first+width:second]]
        matches.append((second,cycle))
    if len(matches) < 6 or len(matches) < .70*(len(ticks)-3):
        return None
    desired = math.ceil(minimum*rate)
    available = sum(len(seg) for _,seg in matches)
    if desired > 2*available:
        return None
    out, pos, extra, cumulative = [], 0, 0, 0
    for at, cycle in matches:
        cumulative += len(cycle)
        count = min(2,max(0,round((desired*cumulative/available - extra)/len(cycle))))
        if count:
            out.extend((signal[pos:at], np.tile(cycle,count)))
            pos = at
            extra += count*len(cycle)
    if extra < .90*desired or extra > 1.25*desired:
        return None
    expanded = np.concatenate([*out,signal[pos:]])
    if len(expanded) != len(signal)+extra or not np.isfinite(expanded).all():
        return None
    return expanded, extra/rate


def _vowel_extension(signal, rate, start, stop, minimum):
    """Extend only a coherent part of this vowel, joining correlated cycles."""
    if not .008 <= minimum <= .150 or not 0 <= start < stop <= len(signal)/rate:
        return None
    first, last = round(start*rate), round(stop*rate)
    width = round(.014*rate)
    lower = max(round(.013*rate), math.ceil(minimum*rate/3))
    upper = min(round(.090*rate), last-first-width)
    if not 0 <= first < last <= len(signal) or lower > upper:
        return None
    best = None
    body = signal[first:last]
    if not np.isfinite(body).all():
        return None
    energy = np.r_[0., np.cumsum(body**2)]
    bound = max(.004, .5*np.sqrt(energy[-1]/len(body)))
    for a in range(0, len(body)-width-lower+1, max(1,round(.004*rate))):
        x = body[a:a+width]
        norm = np.sqrt(x @ x)
        if norm < bound*math.sqrt(width):
            continue
        lo, hi = a+lower, min(len(body)-width, a+upper)
        strength = np.sqrt(np.maximum(0., energy[lo+width:hi+width+1]-energy[lo:hi+1]))
        # Normalized waveform agreement penalizes both phase and volume jumps.
        similarity = 2*np.correlate(body[lo:hi+width], x, 'valid')/(norm**2+strength**2)
        i = int(np.argmax(similarity))
        b = lo+i
        copies = max(1, math.ceil(minimum*rate/(b-a)))
        if similarity[i] < .90 or copies > 3:
            continue
        score = similarity[i] - .012*copies
        if best is None or score > best[0]:
            best = (score, first+a, first+b, copies)
    if best is None:
        return None
    _, a, b, copies = best
    blend = .5 - .5*np.cos(np.linspace(0., np.pi, width))
    seam = signal[b:b+width]*(1-blend) + signal[a:a+width]*blend
    one = np.r_[seam, signal[a+width:b]]
    delta = copies*len(one)/rate
    return np.concatenate([signal[:b], np.tile(one, copies), signal[b:]]), delta


def _terminal_maps(speech, sr, floor, x, target, weights, pitch, mandarin, *, clipped, nasal=False):
    """Offer only holds grounded in a single voiced stretch of the same take."""
    if (len(x) < 3 or not np.isfinite(x).all() or not np.isfinite(target).all()
            or not np.isfinite(weights).all() or np.any(np.diff(x) <= 0) or np.any(np.diff(target) <= 0)):
        return
    span = x[-1] - x[-2]
    hold = target[-1] - target[-2]
    if not .085 <= span <= .55 or not .35 <= hold <= min(3.5, 9*span):
        return
    ticks, hz = pitch
    voiced = np.isfinite(hz) & (hz > 0) & (ticks >= target[-2]) & (ticks <= target[-1])
    clock = ticks[voiced]
    # A rest, a breath or an extrapolated contour is not a vowel.
    if (len(clock) < 8 or np.any(np.diff(clock) <= 0)
            or clock[0]-target[-2] > .165 or target[-1]-clock[-1] > .100
            or np.diff(clock).max() > .085):
        return
    track = pm.Sound(speech, sr).to_pitch_ac(time_step=.005, pitch_floor=floor, pitch_ceiling=750)
    offsets = track.xs() - x[-2]
    select = (offsets >= 0.) & (offsets < span)
    offsets = offsets[select]
    freq = track.selected_array["frequency"][select]
    mask = (freq > 0.) & (track.selected_array["strength"][select] > .50)
    if np.count_nonzero(mask) < 16:
        return
    first, last = np.flatnonzero(mask)[[0, -1]]
    if not mask[first:last+1].all():
        return
    low, high = offsets[first], offsets[last]
    length = high - low
    support = min(span, high+.0025) - max(0., low-.0025)
    if low > .15 or span-high > .06 or support < .078 or support*np.min(freq[mask]) < 7:
        return
    if hold <= 5*span+.070:
        if clipped and not nasal:
            fitted = fit(x, target, weights)
            slopes = np.diff(fitted) / np.diff(x)
            if slopes.min() >= .22-1e-6 and slopes.max() <= 5.00001:
                yield np.column_stack((x, fitted)), None
        return
    # Fit the prefix independently of the cap on the final interval.
    prefix = fit(x[:-1], target[:-1], weights[:-1])
    slopes = np.diff(prefix)/np.diff(x[:-1])
    if not np.isfinite(slopes).all() or slopes.min() < .22-1e-6 or slopes.max() > 5.00001:
        return

    def controls(attack, release, delta=0.):
        anchors = list(zip(x[:-1], prefix))
        if attack:
            anchors.append((x[-2]+attack, target[-2]+attack))
        if release:
            anchors.append((x[-1]+delta-release, target[-1]-release))
        anchors.append((x[-1]+delta, target[-1]))
        result = np.asarray(anchors)
        steps = np.diff(result, axis=0)
        if not np.isfinite(steps).all() or not np.all(steps > 0) or np.max(steps[:, 1]/steps[:, 0]) > 9.:
            return None
        return result

    attack = low-.0025 if low >= .0105 else 0.
    release = span-high-.0025 if span-high >= .0105 else 0.
    if nasal:
        # Mandarin CTC uses one marker for a whole syllable. Keep the
        # measured voiced coda and release at their original speed.
        if length < .13:
            return
        release = span-high + max(.050, .34*length)
    if mandarin:
        # Syllable markers may precede a glide. Leave room for the transition.
        budget = (9*span-hold)/8 - .001 - attack - release
        if budget >= .008:
            attack += min(.048, budget)
    core = span - attack - release
    if core >= .078 and np.min(freq[mask])*core >= 7:
        plain = controls(attack, release)
        if plain is not None:
            yield plain, None

    # Last resort. Preserve more of the transition by extending correlated
    # cycles within this same vowel. Never stretch a coda, stop or rest.
    attack = low + min(.060 if mandarin else .022, length*(.26 if mandarin else .19))
    release = span-high + min(.015, length*.10)
    if nasal:
        release = span-high + max(.050, .34*length)
        attack = low + min(.026, length*.16)
    needed = (hold-attack-release)/8.7 - (span-attack-release)
    if needed < .008 or length < .078:
        return
    region = _vowel_extension(speech, sr, x[-2]+attack, x[-1]-release, needed)
    if region is None and clipped and mandarin and not nasal:
        # With a rapid F0 change there may be no two matching long windows.
        # Only retry an otherwise truncated render. Use adjacent periods
        # inside this already-verified voiced region, with the same checks.
        region = _pitch_cycle_extension(speech, sr, x[-2]+attack, x[-1]-release, needed)
    if region is not None:
        extended, delta = region
        rebuilt = controls(attack, release, delta)
        if rebuilt is not None:
            yield rebuilt, extended


def _held_pitch_matches(wave, rate, left, onset, pitch):
    """Reject cutoffs, long gaps and octave shifts in a rebuilt vowel."""
    start = onset + .175
    stop = left + len(wave)/rate - .090
    if stop-start < .075:
        return False
    signal = wave[round((start-left)*rate):round((stop-left)*rate)]
    if not signal.size or np.sqrt(np.mean(signal**2)) < .0015:
        return False
    track = pm.Sound(signal, rate).to_pitch_ac(time_step=.010, pitch_floor=65, pitch_ceiling=950)
    f0 = track.selected_array["frequency"]
    voiced = f0 > 0
    if len(f0) < 3 or voiced.mean() < .80:
        return False
    ticks = start + track.xs()[voiced]
    if np.max(np.diff(np.r_[start, ticks, stop])) > .095:
        return False
    expected = np.interp(ticks, *pitch)
    if not np.all(np.isfinite(expected) & (expected > 0)):
        return False
    cents = 1200*np.abs(np.log2(f0[voiced]/expected))
    return np.median(cents) < 100 and np.quantile(cents, .9) < 220


def _check_terminal(attempt, rec, phones, guide, guide_per, left, prior, reliable, residual):
    """New coverage must be observed on the same clock, including the end."""
    if attempt is None:
        return None
    candidate, rate, good, corrected = attempt
    score, wave, metrics = candidate
    if (not np.isfinite(score) or not np.isfinite(corrected[good]).all()
            or not acceptable(metrics, guide_per) or not good[-1] or good.sum() < 2*len(phones)/3
            or abs(corrected[-1]) > .100 or np.max(np.abs(corrected[good])) > .120
            or metrics["sung_phone_edits"] > len(phones)//6):
        return None
    if "blind_edits" in metrics:
        if metrics["blind_edits"] or metrics["blind_exact"] != len(phones):
            return None
        verifier = "blind_syllables"
    else:
        # Japanese has no Mandarin blind ASR. Require the direct decode and
        # an independent pass at a slightly different speed to agree on the end.
        probe_rate = round(rate*.96)
        post = rec.posterior(wave, probe_rate)
        decoded = rec.decoded(post)
        if (not len(decoded) or decoded[-1] != phones[-1]
                or phone_errors(phones, decoded)["edits"] > len(phones)//6):
            return None
        marks = rec.align(post, phones)
        pos = left + marks[:, 0]*(probe_rate/rate)
        if (not np.isfinite(marks[good]).all() or not (marks[good, 1] > .24).all()
                or abs(pos[-1]-guide[-1, 0]) > .100
                or np.max(np.abs(pos[good]-guide[good, 0]+corrected[good])) > .060):
            return None
        verifier = "two_speed_phones"
    if prior is not None:
        before = prior[2]
        if (not good[reliable].all() or wave.shape != prior[1].shape or score >= prior[0]
                or metrics["p90_ms"] > before["p90_ms"] or metrics["sung_phone_edits"] > before["sung_phone_edits"]
                or (reliable[-1] and abs(corrected[-1]) + .040 > abs(residual[-1]))):
            return None
        metrics.update(prior_mean_error_ms=before["mean_error_ms"], prior_p90_ms=before["p90_ms"])
        if reliable[-1]:
            metrics["prior_end_error_ms"] = round(1000*abs(residual[-1]))
        if before.get("speech_pitch_fallback"):
            metrics["speech_pitch_fallback"] = True
    metrics.update(terminal_retry="buffer" if prior is None else "periodic",
                   terminal_verifier=verifier, end_error_ms=round(1000*abs(corrected[-1])))
    return candidate


def tune_line(rec, take, phones, guide, left, right, pitch, guide_per=0., *, stable_noise=False,
              intonation_mix=0.):
    speech, sr = sf.read(take)
    post = _speech_post(rec, speech, sr)
    align_speech = getattr(type(rec), "align_speech", None)
    spoken = align_speech(rec, speech, sr, phones, post) if align_speech else rec.align(post, phones)
    spoken_errors = phone_errors(phones, rec.decoded(post))
    a, b = edges(speech, sr, spoken)
    q = np.sqrt(spoken[:, 1] * guide[:, 1])
    keep = ((q > .14) & (spoken[:, 0] > a+.006) & (spoken[:, 0] < b-.006)
            & (guide[:, 0] > left+.006) & (guide[:, 0] < right-.006))
    # Mandarin may also have a beat with independent recognition timing but
    # uncertain words. It can guide the warp; it never counts as a matched word.
    timing = keep.copy()
    timing_q = q.copy()
    if guide.shape[1] == 3:
        beat = ((guide[:, 2] > 0) & (spoken[:, 1] > .12)
                & (spoken[:, 0] > a+.006) & (spoken[:, 0] < b-.006)
                & (guide[:, 0] > left+.006) & (guide[:, 0] < right-.006))
        timing |= beat
        timing_q[beat] = np.sqrt(spoken[beat, 1])
    if timing.sum() < max(1, .42*len(phones)):
        raise ValueError("念词与原唱的可靠音素锚点不足。")
    x = np.r_[a, spoken[timing, 0], b]
    weights = np.r_[1., timing_q[timing], 1.]
    y = fit(x, np.r_[left, guide[timing, 0], right], weights)
    floor = speech_pitch_floor(speech[round(a*sr):round(b*sr)], sr)
    timing_retries = []
    endings = []

    def trial(limit, y=y):
        best = None
        if hasattr(rec, "verify_singing"):
            # Compare Mandarin takes with reproducible unvoiced PSOLA excitation.
            # Otherwise exactly the same cached WAV can cross the ASR gate on retry.
            from parselmouth.praat import run
            run("random_initializeWithSeedUnsafelyButPredictably (1)")

        def measure(y, *, tail=None, ending=None):
            anchors = np.column_stack((x, y)) if tail is None else tail[0]
            if stable_noise:
                # Praat randomizes unvoiced overlap-add pulses. Use reproducible
                # pulses when comparing candidates on the recovered high contour.
                from parselmouth.praat import run
                run("random_initializeWithSeedUnsafelyButPredictably (1)")
            if ending is None:
                wave, rate = render_phrase(take, anchors, pitch, intonation_mix=intonation_mix, speech_floor=limit)
            else:
                from parselmouth.praat import run
                run("random_initializeWithSeedUnsafelyButPredictably (1)")
                controls, extended = ending
                prepared = (extended, sr) if extended is not None else None
                wave, rate = render_phrase(take, controls, pitch, intonation_mix=intonation_mix,
                                           speech_floor=limit, reserve_stretch=True, prepared=prepared)
                if (rate != sr or wave.shape != (round((right-left)*sr),)
                        or not np.isfinite(wave).all()
                        or not _held_pitch_matches(wave, rate, left, guide[-1, 0], pitch)):
                    return None
            if tail is not None:
                original = tail[1]
                if wave.shape != original.shape or not np.isfinite(wave).all():
                    return None
                # Reuse the identical prefix. Fade between versions before
                # the penultimate marker, where the two time maps still agree.
                stop = round((anchors[-4, 1] - left - .015) * rate)
                start = stop - round(.025 * rate)
                if not 0 < start < stop < len(wave):
                    return None
                wave[:start] = original[:start]
                gain = np.linspace(0., 1., stop-start)
                wave[start:stop] = (1.-gain)*original[start:stop] + gain*wave[start:stop]
            post = rec.posterior(wave, rate)
            observed = rec.align(post, phones, left)
            heard = rec.decoded(post)
            if ending is not None and (not len(heard) or heard[-1] != phones[-1]):
                return None
            decoded = phone_errors(phones, heard)
            good = keep & (observed[:, 1] > .24)
            if not good.any():
                return None
            error = np.abs(observed[good, 0]-guide[good, 0])
            mae = float(np.average(error, weights=q[good]))
            coverage = float(good.mean())
            edits = decoded["edits"]/len(phones)
            speech_edits = spoken_errors["edits"]/len(phones)
            score = edits + .30*speech_edits + .45*(1-coverage) + 2*mae
            metrics = dict(speech_pitch_floor_hz=limit, phones=len(phones), matched=int(good.sum()), mean_error_ms=round(mae*1000),
                           p90_ms=round(float(np.quantile(error,.9))*1000),
                           speech_phone_edits=spoken_errors["edits"], speech_phone_exact=spoken_errors["exact"],
                           sung_phone_edits=decoded["edits"], sung_phone_exact=decoded["exact"],
                           speech_per=round(speech_edits,4), sung_per=round(edits,4), score=round(score,5))
            if hasattr(rec, "verify_singing"):
                blind = rec.verify_singing(wave, rate, phones)
                metrics.update(blind_edits=blind["edits"], blind_exact=blind["exact"])
                if "verifier" in blind:
                    metrics.update(blind_verifier=blind["verifier"], whisper_edits=blind["whisper_edits"])
                score = blind["edits"]/len(phones) + .28*edits + .2*(1-coverage) + 2*mae
                metrics["score"] = round(score, 5)
            return (score, wave, metrics), rate, good, guide[:, 0]-observed[:, 0]

        def retime(prior=None, reliable=None, residual=None):
            if (not keep[-1] or not np.isfinite(guide[-1, :2]).all() or not np.isfinite(spoken[-1]).all()
                    or min(spoken[-1, 1], guide[-1, 1]) <= .24 or spoken_errors["edits"]
                    or keep.sum() < 2*len(phones)/3 or pitch is None):
                return None
            mandarin = hasattr(rec, "verify_singing")
            final = str(phones[-1])
            nasal = mandarin and final.endswith(("n", "ng")) and any(v in final for v in "aeiouv")
            # A nasal needs an existing reliable onset and full syllable
            # evidence. Never infer a vowel from an isolated /n/ or /ng/.
            if nasal and (prior is None or not reliable[-1] or prior[2].get("blind_edits") != 0):
                return None
            if hasattr(phones[-1], "lexeme") or not (nasal or final.endswith(tuple("aeiouv"))):
                return None
            if not mandarin and phones[-1] not in ("a", "i", "u", "e", "o"):
                return None
            try:
                target = np.r_[left, guide[timing, 0], right]
                for ending in _terminal_maps(speech, sr, limit, x, target, weights, pitch, mandarin,
                                             clipped=prior is None, nasal=nasal):
                    attempt = measure(y, ending=ending)
                    better = _check_terminal(attempt, rec, phones, guide, guide_per, left, prior,
                                             reliable, residual)
                    if better is not None and (not nasal or better[2]["sung_phone_edits"] == 0):
                        if nasal:
                            better[2]["coda_preserved"] = True
                        better[2]["vowel_extended"] = ending[1] is not None
                        return better
                return None
            except (ValueError, pm.PraatError):
                return None

        for _ in range(2):
            try:
                measured = measure(y)
            except TruncatedSpeech:
                # No previous waveform can be recovered by padding its missing
                # samples. Render anew and require fresh acoustic confirmation.
                rebuilt = retime()
                if rebuilt is not None:
                    return rebuilt
                raise
            if measured is None:
                break
            candidate, rate, good, residual = measured
            score, wave, metrics = candidate
            if (best is None or
                    (not acceptable(metrics, guide_per), score) <
                    (not acceptable(best[2], guide_per), best[0])):
                best = candidate
                best_y, best_good, best_residual = y, good, residual
            shift = np.where(good, np.clip(.75*residual, -.08, .08), 0.)
            y = fit(x, y + np.r_[0., shift[timing], 0.], weights)
        if best is None:
            raise ValueError("重合成人声与原唱没有可靠的共同音素。")
        score, wave, metrics = best
        if (2 <= len(phones) <= 4 and metrics.get("blind_edits") == 0
                and metrics["blind_exact"] == len(phones) and metrics["speech_phone_edits"] == 0
                and metrics["matched"] >= max(2, 2*len(phones)/3) and not acceptable(metrics, guide_per)):
            timing_retries.append((score, measure, metrics, best_y, best_good, best_residual, wave))
        high_verifier = getattr(rec, "verify_high_register", None)
        # A short Mandarin line can lose one syllable in ASR at the guide's register.
        # The two additional blind recognizers must agree on every syllable.
        if (high_verifier and not acceptable(metrics, guide_per) and 2 <= len(phones) <= 4
                and metrics.get("blind_edits") == 1 and metrics["blind_exact"] == len(phones)-1
                and metrics["speech_per"] <= .55 and metrics["mean_error_ms"] <= 100):
            high_pitch = pitch[1][(pitch[0] >= left) & (pitch[0] <= right)]
            if len(high_pitch) >= 20 and np.median(high_pitch) >= 330 and high_verifier(wave, rate, phones):
                score -= 1/len(phones)
                metrics.update(blind_edits=0, blind_exact=len(phones), blind_verifier="pitch_normalized_consensus",
                               native_blind_edits=1, score=round(score, 5))
                return score, wave, metrics
        if not hasattr(rec, "verify_singing") and not acceptable(best[2], guide_per):
            from high_sung import verify_high_sung
            _, wave, metrics = best
            checked = verify_high_sung(rec, wave, rate, phones, left, guide, keep, q, metrics, guide_per)
            if checked is not None:
                return checked["score"], wave, checked
        if (keep[-1] and right - guide[-1, 0] > 5*(x[-1]-x[-2])+.070 and
                (not best_good[-1] or best_residual[-1] < -.120)):
            endings.append((best, retime, best_good, best_residual))
        return best

    result = _verified_pitch_trial(trial, floor, guide_per)
    if timing_retries and not acceptable(result[2], guide_per):
        short = _retry_short(result, timing_retries, phones, x, weights, timing,
                             speech, sr, guide, guide_per, floor)
        if short is not result:
            return short
    for prior, retime, reliable, residual in endings:
        if prior is result:
            revised = retime(prior, reliable, residual)
            if revised is not None:
                return revised
    return result


def _retry_short(result, timing_retries, phones, x, weights, timing, speech, sr, guide, guide_per, floor):
    # Both normal pitch trials failed. Move the inner anchors of the best
    # fully heard short line, never the phrase boundaries or the scoring clock.
    _, measure, prior, anchors, reliable, residual, original = min(timing_retries, key=lambda item: item[0])
    spread = np.ptp(residual[reliable])
    if spread <= .060:
        # Within three CTC frames of each other, preserve the syllable spacing.
        shift = np.full(len(phones), np.clip(.75*np.median(residual[reliable]), -.08, .08))
        mode = "common_shift"
    else:
        shift = np.where(reliable, np.clip(.75*residual, -.08, .08), 0.)
        mode = "local_fit"
    adjusted = fit(x, anchors + np.r_[0., shift[timing], 0.], weights)
    try:
        from parselmouth.praat import run
        run("random_initializeWithSeedUnsafelyButPredictably (1)")
        checked = measure(adjusted)
    except (ValueError, pm.PraatError):
        return result
    if checked is None:
        return result
    candidate, _, good, corrected = checked
    metrics = candidate[2]
    if (metrics["mean_error_ms"] > 100 and prior["mean_error_ms"] > 100
            and reliable[-1] and good[reliable].all() and corrected[-1] < -.240
            and metrics["blind_edits"] == 0 and metrics["blind_exact"] == len(phones)):
        # One additional render, no new take. Do not feed synthetic anchors
        # to the scorer or remove any of the original reliable landmarks.
        try:
            controls = _held_tail_map(speech, sr, prior["speech_pitch_floor_hz"], x,
                                      anchors, guide, reliable, residual)
            if controls is None:
                return result
            run("random_initializeWithSeedUnsafelyButPredictably (1)")
            retry = measure(anchors, tail=(controls, original))
        except (ValueError, pm.PraatError):
            return result
        if retry is None:
            return result
        candidate, _, good, corrected = retry
        metrics = candidate[2]
        if (abs(corrected[-1]) > .120 or metrics["p90_ms"] >= prior["p90_ms"]
                or metrics["sung_phone_edits"] > 1 or candidate[0] >= prior["score"]
                or np.max(np.abs(corrected[reliable][:-1])) > .100):
            return result
        mode = "held_vowel"
    # A lost landmark or a new mispronunciation must not lower the measured
    # error. Allow one CTC frame of jitter in the relative syllable spacing.
    if (not good[reliable].all() or metrics["blind_edits"] or metrics["blind_exact"] != len(phones)
            or not acceptable(metrics, guide_per) or metrics["p90_ms"] > prior["p90_ms"]
            or np.ptp(corrected[reliable]) > max(.060, spread+.020)):
        return result
    metrics.update(short_timing_retry=mode, prior_mean_error_ms=prior["mean_error_ms"],
                   prior_p90_ms=prior["p90_ms"])
    if prior["speech_pitch_floor_hz"] != floor:
        metrics["speech_pitch_fallback"] = True
    return candidate


def _verified_pitch_trial(trial, floor, guide_per):
    """Keep the old rendering available when low-register tracking obscures diction."""
    if floor == 125:
        return trial(floor)
    try:
        primary = trial(floor)
    except (ValueError, pm.PraatError):
        primary = None
    if primary is not None and acceptable(primary[2], guide_per):
        return primary
    try:
        alternate = trial(125)
    except (ValueError, pm.PraatError):
        if primary is not None:
            return primary
        raise
    if primary is None or acceptable(alternate[2], guide_per):
        alternate[2]["speech_pitch_fallback"] = True
        return alternate
    return primary


def line_readings(words, preferred):
    import pyopenjtalk
    explicit = [preferred] if isinstance(preferred, str) else list(preferred or [])
    target = explicit[0] if explicit else words
    kana = pyopenjtalk.g2p(target, kana=True)
    tokens = pyopenjtalk.run_frontend(target)
    spaced = " ".join(token["pron"] for token in tokens if token["pron"] not in ("、", "。", "？"))
    return target, list(dict.fromkeys(v.strip() for v in [words, *explicit, kana, spaced] if v.strip()))[:4]


def acceptable(metrics, guide_per):
    total = metrics["phones"]
    if "blind_edits" in metrics:
        short_blind = (
            total <= 4
            and metrics["speech_per"] <= .55
            and metrics["blind_edits"] == 0
            and metrics["blind_exact"] == total
            and metrics["matched"] >= 1
            and metrics["mean_error_ms"] <= 100
        )
        return (short_blind
                or metrics["speech_per"] <= .40 and metrics["blind_edits"] <= .25*total
                and metrics["blind_exact"] >= .75*total
                and metrics["matched"] >= max(min(2, total), .30*total)
                and metrics["mean_error_ms"] <= 100)
    return (metrics["matched"] >= .40*total and metrics["mean_error_ms"] <= 120
            and metrics["sung_per"] <= min(.78,max(.52,guide_per+.24))
            and metrics["sung_phone_exact"] >= .46*total)


def mandarin_failure_detail(attempts):
    measured = [item for item in attempts if "blind_edits" in item]
    if not measured:
        return next((item["failure"] for item in reversed(attempts) if item.get("failure")), "")
    candidate = min(measured, key=lambda item: item["score"])
    total = candidate["phones"]
    return (f"共 {total} 个音节，念词错误率 {candidate['speech_per']:.0%}，"
            f"成品盲听一致 {candidate['blind_exact']} 个，编辑率 {candidate['blind_edits']/total:.0%}，"
            f"可靠对齐点 {candidate['matched']} 个，平均偏差 {candidate['mean_error_ms']} 毫秒")


def sustained_high_pitch(pitch):
    times, hz = pitch
    if len(hz) < 30:
        return None
    center = np.median(hz)
    # A sustained high note and its subharmonics appear as widely separated
    # pitch tracks. Only use the upper track if it is itself closely clustered.
    if center < 540 or np.mean(hz < center*.45) < .15:
        return None
    keep = (hz > center*.80) & (hz < center*1.35)
    if keep.mean() < .45 or np.ptp(np.quantile(hz[keep], [.20,.80])) > .18*center:
        return None
    return times[keep], hz[keep]


def phrase_boundaries(src, origin, lines, rec, sequences):
    # LRC marks often lead the consonant by several tenths. Locate both phrases
    # jointly before looking for a quiet cut, to avoid chopping a final mora.
    rate = src.samplerate
    cuts = []
    for i, (prev, current) in enumerate(zip(lines, lines[1:])):
        onset = current[0]
        span = min(.23, .24*(current[1]-onset), .24*(onset-prev[0]))
        lo = max(origin, onset-span)
        hi = min(origin+len(src)/rate, onset+span)
        before = max(origin, prev[0]-.45)
        after = min(origin+len(src)/rate, current[1]+.55, current[0]+max(12.,len(sequences[i+1])*.45))
        if 0.3 < after-before <= 30.:
            src.seek(round((before-origin)*rate))
            pair = src.read(round((after-before)*rate), always_2d=True).mean(axis=1)
            marks = rec.align(rec.posterior(pair,rate), sequences[i]+sequences[i+1], before)
            last, first = marks[len(sequences[i])-1:len(sequences[i])+1]
            if last[1] > .12 and first[1] > .12 and last[0] < first[0]:
                anchor_lo = max(before, last[0] + min(.055, (first[0]-last[0])*.30))
                anchor_hi = min(after, first[0] - min(.035, (first[0]-last[0])*.22))
                # The pairwise CTC path can place both adjacent lines late when
                # a backing tail looks like part of the vocal. Trust it only
                # while its cut remains near the LRC onset. Otherwise keep the
                # narrow onset window and let the local energy search decide.
                if (anchor_hi-anchor_lo >= .04
                        and onset-span-.02 <= (anchor_lo+anchor_hi)/2 <= onset+span+.02):
                    lo, hi = anchor_lo, anchor_hi
        center = min(max(onset, lo), hi)
        center = min(max(center, onset-span), onset+span)
        hop = max(1, round(.010*rate))
        if hi-lo < .04:
            cuts.append(center)
            continue
        src.seek(round((lo-origin)*rate))
        y = src.read(round((hi-lo)*rate), always_2d=True).mean(axis=1)
        frames = y[:len(y)//hop*hop].reshape(-1, hop)
        energy = np.sqrt((frames**2).mean(axis=1))
        times = lo + (np.arange(len(energy))+.5)*hop/rate
        rank = energy/(np.percentile(energy,80)+1e-7) + .15*np.abs(times-center)/span
        cuts.append(float(times[np.argmin(rank)]))
    return cuts


def phrase_windows(src, origin, lines, rec, sequences, language, timing=None):
    # A marked instrumental break gives the previous release and next pickup
    # their own edges. Adjacent phrases still share the original acoustic cut.
    windows = []
    repeated = {}
    start = 0
    for end in range(1, len(lines)+1):
        if end < len(lines) and not separate_phrase(lines[end-1], lines[end]):
            continue
        run, phones = lines[start:end], sequences[start:end]
        cuts = timing.cuts(start, run) if timing is not None else None
        if cuts is None:
            cuts = phrase_boundaries(src, origin, run, rec, phones)
            if timing is not None:
                timing.remember(start, cuts)
        if language == "ja":
            found = repeated_phrase_context(src, origin, run, rec, phones, cuts)
            repeated.update((start+i, context) for i, context in found.items())
        edges = [max(origin, run[0][0]-.40), *cuts,
                 min(origin + len(src)/src.samplerate, run[-1][1]+.24)]
        windows.extend(zip(edges, edges[1:]))
        start = end
    return windows, repeated


def timing_for_guide(base, vocals, source, src, origin, lines, rec, sequences, language):
    """Reuse a verified guide's cuts across retries, keys and voice choices."""
    from line_resume import GuideCuts

    timing = GuideCuts.for_stem(base, vocals, source, origin, lines, sequences, language)
    if timing is None:
        return phrase_windows(src, origin, lines, rec, sequences, language)
    result = phrase_windows(src, origin, lines, rec, sequences, language, timing)
    timing.publish()
    return result


def aligner(base, language):
    if language == "zh":
        from mandarin import MandarinAligner
        return MandarinAligner(base / "models/zh-syllables")
    return PhoneAligner(base / "models/ja-phones")


def repeated_phrase_context(src, origin, lines, rec, sequences, cuts):
    # In a fast refrain, a pairwise alignment can place both occurrences of
    # the repeated opening in the same line. Align the whole run in order.
    references = {}
    groups = itertools.groupby(range(len(lines)), lambda i: tuple(sequences[i][:3])
                               if len(sequences[i]) >= 4 and lines[i][1]-lines[i][0] <= 1.3 else None)
    for prefix, indices in groups:
        run = list(indices)
        if not prefix or not 3 <= len(run) <= 10:
            continue
        left = max(origin, lines[run[0]][0]-.2)
        right = min(origin+len(src)/src.samplerate, lines[run[-1]][1])
        if not .3 < right-left <= 13:
            continue
        src.seek(round((left-origin)*src.samplerate))
        audio = src.read(round((right-left)*src.samplerate), always_2d=True).mean(axis=1)
        post = rec.posterior(audio, src.samplerate)
        seqs = [sequences[i] for i in run]
        try:
            marks = rec.align(post, list(itertools.chain.from_iterable(seqs)), left)
        except ValueError:
            continue
        groups_of_marks = np.split(marks, np.cumsum([len(seq) for seq in seqs[:-1]]))
        if any((part[:,1] > .12).sum() < .5*len(part) or
               abs(part[0,0]-lines[i][0]) > .18 or part[-1,0] > lines[i][1]+.08
               for i,part in zip(run,groups_of_marks)):
            continue
        for i, before, after in zip(run, groups_of_marks, groups_of_marks[1:]):
            last, first = before[-1,0], after[0,0]
            gap = first-last
            if gap > .04:
                cuts[i] = min(max(cuts[i], last+min(.065, gap/3)), first-min(.09, gap/3))
        for i, part in zip(run,groups_of_marks):
            references[i] = (left, post, part)
    return references


def recognize_high_register(rec, signal, rate, phones, post):
    # Slowing the recognition copy moves high sung vowels into speech range.
    # Require two speeds to agree on both the decoded phones and their times.
    if not 4 <= len(phones) <= 30 or not .35 <= len(signal)/rate <= 4:
        return None
    pitch = pm.Sound(signal, rate).to_pitch_ac(time_step=.01, pitch_floor=75, pitch_ceiling=900)
    pitched = pitch.selected_array["frequency"]
    pitched = pitched[pitched > 0]
    if len(pitched) < 10 or np.median(pitched) < 310:
        return None
    observations = []
    for scale in (.60, .66):
        slower = rec.posterior(signal, round(rate*scale))
        metrics = phone_errors(phones, rec.decoded(slower))
        try:
            marks = rec.align(slower, phones)
        except ValueError:
            return None
        marks[:,0] *= scale
        if (metrics["edits"] > .45*len(phones) or metrics["exact"] < .55*len(phones)
                or (marks[:,1] > .12).sum() < .55*len(phones)):
            return None
        observations.append((marks, slower, scale))
    marks, slower, chosen_scale = observations[0]
    other = observations[1][0]
    common = (marks[:,1] > .12) & (other[:,1] > .12)
    if common.sum() < .55*len(phones) or np.max(abs(marks[common,0]-other[common,0])) > .07:
        return None
    original_times = -.2+.0125+.02*np.arange(len(post))
    frames = np.rint((original_times/chosen_scale+.2-.0125)/.02).astype(int)
    return slower[np.clip(frames, 0, len(slower)-1)], marks


def _short_ja_context(rec, src, first, signal, phones):
    """Two independent time scales must locate the same phones in a short high line."""
    rate = src.samplerate
    span, total = len(signal) / rate, len(phones)
    if not (4 <= total <= 12 and .35 <= span <= 1.6):
        return None
    f0 = pm.Sound(signal, rate).to_pitch_ac(time_step=.01, pitch_floor=75, pitch_ceiling=900)
    hz = f0.selected_array["frequency"]
    if (hz > 0).sum() < 10 or np.median(hz[hz > 0]) < 310:
        return None
    checks = []
    for semitones in (-3, -4):
        sr = round(rate * 2 ** (semitones / 12))
        pad = round(.12 * sr)
        if first < pad or first + len(signal) + pad > len(src):
            return None
        src.seek(first - pad)
        context = src.read(len(signal) + 2 * pad, always_2d=True).mean(axis=1)
        # Remove the recognizer padding and context before aligning. They
        # inform recognition but cannot contribute any landmarks of their own.
        offset = .0125 + .12 - pad / sr
        count = math.ceil((len(signal) / sr - offset) / .02)
        post = rec.posterior(context, sr)[16:16+count]
        heard = rec.decoded(post)
        errors = phone_errors(phones, heard)
        if errors["edits"] > .45 * total or errors["exact"] < .55 * total:
            return None
        try:
            marks = rec.align(post, phones, origin=.2 + offset - .0125)
        except ValueError:
            return None
        marks[:, 0] *= sr / rate
        checks.append((marks, heard))
    (a, first_decode), (b, second_decode) = checks
    shared = (a[:, 1] > .12) & (b[:, 1] > .12)
    if (shared.sum() < .55 * total or not shared[:(total + 2)//3].any()
            or not shared[-((total + 2)//3):].any()
            or np.max(abs(a[shared, 0] - b[shared, 0])) > .07
            or phone_errors(first_decode, second_decode)["edits"] > .35 * total):
        return None
    marks = np.column_stack(((a[:, 0] + b[:, 0]) * .5, np.minimum(a[:, 1], b[:, 1])))
    return marks, first_decode


def _ja_stereo_views(stereo, rate):
    """Recognition-only panning masks. Do not use separated waveforms in the mix."""
    from scipy.signal import stft, istft
    left, right = stereo.T
    size = round(.040 * rate) // 2 * 2
    options = dict(nperseg=size, noverlap=size - size//4)
    lspec = stft(left, rate, **options)[2]
    rspec = stft(right, rate, **options)[2]
    pan = 20 * np.log10((1e-8 + abs(lspec)) / (1e-8 + abs(rspec)))
    for spectrum, sign in ((lspec, 1), (rspec, -1)):
        mask = 1 / (1 + np.exp(np.clip(1 - sign * pan / 1.2, -60, 60)))
        yield istft(spectrum * mask, rate, **options)[1][:len(left)]
    yield stereo.mean(axis=1)


def _ja_joint_marks(rec, views, span, phones, shift=0.):
    """Align on a common clock. Only independently supported peaks can be anchors."""
    grid = .0125 + .02 * np.arange(math.ceil((span - .0125) / .02))
    blank = rec.vocab["PAD"]
    observations = []
    for scale, post in views:
        index = np.rint((grid / scale + .1875) / .02).astype(int)
        if index.min() < 0 or index.max() >= len(post):
            return None
        # Exclude the part belonging to another phrase *before* decoding.
        # Check both clocks: nearest-frame resampling can move a peak over
        # the boundary even though the nominal grid point is still inside.
        time = (-.1875 + .02*index)*scale + shift
        outside = (time < 0) | (time >= span) | (grid + shift < 0) | (grid + shift >= span)
        evidence = np.exp(post[index])
        evidence[outside] = 0.
        evidence[outside, blank] = 1.
        observations.append(evidence)
    stack = np.stack(observations)
    # posterior() already folds silence and pauses into blank. Every phone
    # may come from either side, but a weak isolated peak cannot beat silence.
    for label in ("sil", "pau", "SOS", "EOS"):
        if label in rec.vocab:
            stack[:, :, rec.vocab[label]] = 0.
    merged = stack.max(axis=0)
    merged[:, blank] = np.maximum(.25, stack[:, :, blank].min(axis=0))
    merged /= merged.sum(axis=1, keepdims=True)
    post = np.log(np.maximum(merged, 1e-20))
    heard = rec.decoded(post)
    errors = phone_errors(phones, heard)
    total = len(phones)
    if errors["exact"] < .50 * total or errors["edits"] > .60 * total:
        return None
    try:
        marks = rec.align(post, phones, origin=.2)
    except ValueError:
        return None
    scales = np.array([scale for scale, _ in views])
    groups = [scales == s for s in np.unique(scales)]
    if len(groups) != 2:
        return None
    for i, phone in enumerate(phones):
        j = round((marks[i, 0] - .0125) / .02)
        # Preserve the weaker observation and never count a single-view peak.
        peaks = stack[:, max(0, j-2):j+3, rec.vocab[phone]].max(axis=1)
        # A channel and the downmix containing it are not independent
        # time scales. Cap confidence by the weaker rate's best evidence.
        marks[i, 1] = min(marks[i, 1], *(peaks[g].max() for g in groups))
        if marks[i, 0] + shift < 0 or marks[i, 0] + shift >= span:
            marks[i, 1] = 0.
    hit = marks[:, 1] > .12
    third = (total + 2) // 3
    if (hit.sum() < .50 * total or not hit[:third].any()
            or not hit[-third:].any() or np.ptp(marks[hit, 0]) < .60 * span):
        return None
    return marks, heard


def _repeat_ja_stereo(rec, src, first, signal, phones, initial, prior):
    """Use the earlier take as eligibility evidence, never as a timing template."""
    n, rate = len(phones), src.samplerate
    span = len(signal) / rate
    if not (6 <= n <= 24 and .5 <= span <= 3 and getattr(src, "channels", 0) == 2):
        return None
    if not any(entry.get("phones") == n and entry.get("speech_per", 1.) <= .20
               and entry.get("sung_per", 1.) <= .25 and entry.get("matched", 0) >= .65*n
               and .65*span <= entry["end"] - entry["start"] <= 1.4*span
               for entry in prior):
        return None
    src.seek(first)
    audio = src.read(len(signal), always_2d=True)
    if audio.shape != (len(signal), 2) or not np.isfinite(audio).all():
        return None
    level = np.mean(audio**2)
    if level < 1e-5 or np.mean((audio[:, 0] - audio[:, 1])**2) < .08*level:
        return None
    speeds = (round(rate*.90), round(rate*2**(-4/12)))
    # Evaluate native frames. A short peak can fall between two rounded
    # resampling indices and change the decode after a one-sample shift.
    paths = []
    for sr in speeds:
        count = math.ceil((len(signal)/sr - .0125) / .02)
        for channel, ch in enumerate(audio.T):
            post = rec.posterior(np.ascontiguousarray(ch), sr)[10:10+count]
            try:
                marks = rec.align(post, phones, origin=.2)
            except ValueError:
                continue
            marks[:, 0] *= sr/rate
            paths.append((sr, channel, marks, rec.decoded(post)))
    for sr, channel, marks, heard in paths:
        errors = phone_errors(phones, heard)
        if errors["exact"] < .50*n or errors["edits"] > .60*n:
            continue
        candidate = marks.copy()
        checked = np.zeros(n)
        rates = np.zeros(n, dtype=bool)
        sides = np.zeros(n, dtype=bool)
        for other, side, m, _ in paths:
            if sr == other and side == channel:
                continue
            close = abs(marks[:, 0] - m[:, 0]) <= .05
            checked = np.maximum(checked, np.where(close, m[:, 1], 0.))
            if other != sr:
                rates |= close & (m[:, 1] > .12)
            if side != channel:
                sides |= close & (m[:, 1] > .12)
        candidate[:, 1] = np.minimum(checked, marks[:, 1])
        hit = candidate[:, 1] > .12
        shared = hit & (initial[:, 1] > .12)
        if (hit.sum() >= .50*n and (hit & rates).sum() >= .35*n
                and (hit & sides).sum() >= .35*n and hit[:(n+2)//3].any()
                and np.ptp(marks[hit, 0]) > .55*span and shared.sum() >= max(2, .30*n)
                and np.max(abs(marks[shared, 0]-initial[shared, 0])) <= .07):
            return candidate, heard
    return None


def _ja_stereo_witness(rec, src, origin, lo, hi, phones):
    """Pool channel probabilities twice with different amounts of acoustic context."""
    rate = src.samplerate
    hop = round(.02 * rate)
    start, stop = round((lo - origin)*rate), round((hi - origin)*rate)
    if hop * 50 != rate or start < 8*hop or stop + 5*hop > len(src):
        return None
    frames = math.ceil(((stop-start)/rate - .0125) / .02)
    n = len(phones)
    paths = []
    for before in (8, 3):
        size = stop - start + (before + 5)*hop
        src.seek(start-before*hop)
        stereo = src.read(size, always_2d=True)
        if stereo.shape != (size, 2) or not np.isfinite(stereo).all():
            return None
        idx = 10 + before
        left, right = [rec.posterior(np.ascontiguousarray(y), rate)[idx:idx+frames]
                       for y in stereo.T]
        try:
            paths.append(rec.align(np.logaddexp(left, right) - np.log(2), phones, origin=.2))
        except ValueError:
            return None
    a, b = paths
    joint = np.minimum(a[:, 1], b[:, 1])
    joint[abs(a[:, 0]-b[:, 0]) > .040001] = 0
    hit = joint > .12
    vowels = np.array([p in ("a", "e", "i", "o", "u") for p in phones])
    half = n // 2
    if (hit.sum() < .45*n or min(hit[:half].sum(), hit[-half:].sum()) < 2
            or min((hit & vowels).sum(), (hit & ~vowels).sum()) < 2
            or np.ptp(a[hit, 0]) < .50 * (hi-lo)):
        return None
    # Avoid matching only a shared suffix, or only one half of a short repeat.
    geo = np.exp(np.log(np.maximum(1e-20, np.stack((a[:, 1], b[:, 1])))).mean())
    if not np.isfinite(geo) or geo < (.06 if n >= 14 else .04):
        return None
    if n < 14:
        if n % 2 or phones[:half] != phones[half:]:
            return None
        pairs = hit[:half] & hit[half:]
        if not (pairs & vowels[:half]).any() or not (pairs & ~vowels[:half]).any():
            return None
        period = (a[half:, 0] - a[:half, 0])[pairs]
        if np.ptp(period) > .07 or not .22 <= np.median(period) <= .8:
            return None
    return np.column_stack(((a[:, 0]+b[:, 0])*.5, joint))


def _late_ja_stereo(rec, src, origin, phones, begin, end, t0, t1, limit, initial, last_lag):
    """Recover a panned late entry only after the normal downmix was rejected."""
    span, rate = end - begin, src.samplerate
    if not (8 <= len(phones) <= 24 and .70 <= span <= 2. and getattr(src, "channels", 0) == 2):
        return None
    active = (initial[:, 1] > .12) & (initial[:, 0] >= 0) & (initial[:, 0] < t1-t0)
    delays = []
    if last_lag:
        delays.append(last_lag)
    if active.sum() >= 3:
        delta = initial[:, 0] + (t0 - begin) - (np.arange(len(phones))+.5)*span/len(phones)
        lag = round(np.average(delta[active], weights=initial[active, 1])/.02)
        delays.extend(s * .02 for s in (lag, lag-1, lag+1) if 6 <= s <= 18)
    for lag in dict.fromkeys(delays):
        lo, hi = begin + lag, end + lag
        if lo + 1e-6 < t0 or hi > min(t1 + .4, limit) or lo > end - .3:
            continue
        src.seek(round((lo-origin)*rate))
        audio = src.read(round(span*rate), always_2d=True)
        if len(audio) != round(span*rate) or not np.isfinite(audio).all():
            continue
        level = np.mean(audio ** 2)
        if level < 1e-5 or np.mean((audio[:, 0] - audio[:, 1]) ** 2) < .08 * level:
            continue
        witness = _ja_stereo_witness(rec, src, origin, lo, hi, phones)
        if witness is None:
            continue
        for shift in (-.08, .04):
            first = round((lo + shift - origin)*rate)
            if first < 0 or first + len(audio) > len(src):
                continue
            src.seek(first)
            context = src.read(len(audio), always_2d=True)
            try:
                waves = list(_ja_stereo_views(context, rate))
            except ImportError:
                return None
            speeds = (rate, round(rate * 2 ** (-4/12)))
            views = [(sr/rate, rec.posterior(wave, sr)) for sr in speeds for wave in waves]
            result = _ja_joint_marks(rec, views, span, phones, shift)
            if result is None:
                continue
            marks, heard = result
            marks[:, 0] += shift
            marks[(marks[:, 0] < 0) | (marks[:, 0] >= span), 1] = 0.
            same = abs(witness[:, 0] - marks[:, 0]) <= .06
            shared = same & (marks[:, 1] > .12) & (witness[:, 1] > .12)
            if shared.sum() < .25 * len(phones):
                continue
            # Keep the independently confirmed, monotonic timing path. Add an
            # anchor only when both time estimates agree and it fits the cut.
            # A zero refers to contradictory time estimates, not weak evidence.
            good = same & (marks[:, 1] > .12) & (witness[:, 1] > 0)
            witness[good, 1] = np.maximum(witness[good, 1], marks[good, 1])
            return lo, hi, audio.mean(axis=1), witness, heard, lag
    return None


def _ja_upper_contour(signal, rate, f0):
    """Resolve subharmonics only where a higher track has real spectral support."""
    time = f0.xs()
    raw = f0.selected_array["frequency"]
    live = raw > 0
    if live.sum() < 20 or (raw >= 310).sum() < .18 * live.sum():
        return None
    high = pm.Sound(signal, rate).to_pitch_ac(time_step=.005, pitch_floor=265, pitch_ceiling=900)
    j = np.clip(np.rint((time - high.x1) / high.dx).astype(int), 0, high.n_frames - 1)
    top = high.selected_array["frequency"][j]
    confidence = high.selected_array["strength"][j]
    ratio = np.rint(top / np.maximum(raw, 1))
    agree = np.abs(12 * np.log2(np.maximum(top, 1) / np.maximum(raw * ratio, 1)))
    test = live & (ratio >= 2) & (ratio <= 4) & (top > 300) & (confidence > .55) & (agree < .75)
    if test.sum() < 3:
        return None
    # A singer with a weak fundamental can still have strong odd harmonics.
    # Require both the low fundamental and its non-shared harmonics to be weak.
    off = np.arange(-round(.021*rate), round(.021*rate))
    window = np.hanning(len(off))
    spectral = np.zeros_like(live)
    ids = np.flatnonzero(test)
    for at in range(0, len(ids), 64):
        ii = ids[at:at+64]
        centers = np.rint(time[ii]*rate).astype(int)
        frames = signal[np.clip(centers[:, None] + off, 0, len(signal)-1)] * window

        def power(freq):
            return abs(np.sum(frames * np.exp((2j*np.pi/rate)*freq[:, None]*off), axis=1))

        up = power(top[ii])
        down = power(raw[ii])
        odd = power(raw[ii] * np.where(ratio[ii] == 2, 3, 2))
        good = (up > 3 * down + 1e-5) & (up > 2 * odd)
        spectral[ii[good]] = True
    # Correct whole low runs or leave them alone. Per-frame switching
    # between competing registers can create the very cracks being fixed.
    low = live & (raw < 275)
    cleaned = raw.copy()
    fixed = 0
    for a, b in np.flatnonzero(np.diff(np.r_[0, low, 0])).reshape(-1, 2):
        if b - a < 3:
            continue
        sl = slice(a, b)
        valid = (top[sl] >= 295) & (confidence[sl] > .46)
        supported = test[sl] & spectral[sl]
        if valid.mean() < .50 or supported.mean() < .40 or supported.sum() < 3:
            continue
        if (supported.sum() < .56 * test[sl].sum() or
                np.ptp(np.percentile(np.log2(top[sl][valid]), [10,90])) > .55):
            continue
        use = valid & (ratio[sl] >= 2) & (ratio[sl] <= 4) & (agree[sl] < 1.1)
        if not use.any():
            continue
        # Preserve the original timing of high notes, ignoring brief gaps
        # rather than interpolating through a spurious subharmonic.
        if np.any(np.diff(np.r_[-1, np.flatnonzero(use), b-a]) > 20):
            continue
        cleaned[sl] = top[sl]
        live[sl] = use
        fixed += int(use.sum())
    if not fixed:
        return None
    if (np.sum(abs(np.diff(np.log2(cleaned[live]))) > .55)
            >= np.sum(abs(np.diff(np.log2(raw[raw > 0]))) > .55)):
        return None
    return (time[live], cleaned[live]), fixed


class _JaContextListener:
    """Only the recognizer hears the neutral context. Rendering reads the original take."""

    def __init__(self, rec, context, rate):
        self.rec = rec
        self.align = rec.align
        self.decoded = rec.decoded
        self.context = context[:round(rate*1.7)]
        self.vocab = rec.vocab
        self.rate = rate

    def posterior(self, waveform, rate):
        level = abs(waveform)
        active = np.flatnonzero(level > max(.002, np.percentile(level, 99)*.045))
        if not len(active):
            raise ValueError("念词中没有可复核的发音。")
        # Trim only the recognition copy's trailing silence. Retain the
        # initial time origin and a guard gap before any reference audio.
        original = waveform[:active[-1] + round(.06*self.rate)]
        probe = np.concatenate((original, np.zeros(round(.08*self.rate)), self.context))
        post = self.rec.posterior(probe, rate)
        stop = 10 + math.ceil((len(original)/rate - .0125)/.02)
        return post[:stop].copy()


def _repeat_core(phones):
    # A short kana interjection can consist entirely of long CVV repeats.
    # The duplicate vowel carries length, so preserve it in the CTC path.
    if not 9 <= len(phones) <= 21 or len(phones) % 3:
        return False
    c, v, length = phones[:3]
    return (c not in ("a", "i", "u", "e", "o", "cl", "N")
            and v == length and v in ("a", "i", "u", "e", "o")
            and all(p == phones[i % 3] for i, p in enumerate(phones)))


def _ja_contexts(rec, base, take_source, voice, previous, phones):
    used = set()
    excerpts = []
    for prior in previous:
        h = prior.get("fish_take_sha256")
        text = prior.get("fish_text")
        if (not h or h in used or not text or not 8 <= prior.get("phones", 0) <= 24
                or prior.get("speech_per", 1.) > .10 or prior.get("sung_per", 1.) > .25
                or prior.get("matched", 0) < .60 * prior["phones"]):
            continue
        try:
            spoken = rec.sequence(text)
            if any(spoken[i:i+2] == phones[:2] for i in range(len(spoken)-1)):
                continue
            path, fresh = take_source(base, text, "ja", voice_id=voice, cache_only=True)
            if fresh or file_key(path) != h:
                continue
            with sf.SoundFile(path) as src:
                if src.samplerate != RATE or src.channels != 1:
                    continue
                signal = src.read(round(1.7 * RATE))
            if len(signal) < .6*RATE or not np.isfinite(signal).all() or np.max(abs(signal)) < .01:
                continue
        except (OSError, ValueError, RuntimeError):
            continue
        if any(np.array_equal(signal, old) for old in excerpts):
            continue
        excerpts.append(signal)
        used.add(h)
        yield _JaContextListener(rec, signal, RATE)
        if len(used) >= 4:
            break


def _ja_repeat_observation(reader, audio, phones, origin):
    post = reader.posterior(audio, RATE)
    decoded = reader.decoded(post, 10)
    observed = reader.align(post[10:], phones, origin+.2)
    metrics = phone_errors(phones, decoded)
    syllables = [i for i in range(len(phones)) if i%3 != 2]
    # Check each consonant and vowel, not just an aggregate edit score.
    # The independently measured holds are checked against the current line.
    compact = [p for p, _ in itertools.groupby(decoded)]
    core = [phones[i] for i in syllables]
    return observed, metrics, compact == core


def _ja_hold_lengths(sound, starts, vowels):
    """Measure sustained voicing, including the last vowel before the release."""
    period = float(np.median(np.diff(starts)))
    needed = float(np.clip(.43*period, .085, .15))
    pitch = pm.Sound(sound, RATE).to_pitch_ac(time_step=.005, pitch_floor=75, pitch_ceiling=900)
    live = pitch.selected_array["frequency"] > 0
    t = pitch.xs()
    width = round(.005*RATE)
    rms = np.sqrt((sound[:(len(sound)//width)*width].reshape(-1, width)**2).mean(axis=1))
    if not len(rms) or not np.isfinite(rms).all() or len(vowels) != len(starts):
        return None
    energy = rms[np.minimum(len(rms)-1, (t*RATE/width).astype(int))]
    live &= energy > max(.0015, .09*np.percentile(rms, 92))
    lengths = []
    for vowel, next_onset in zip(vowels, np.r_[starts[1:], len(sound)/RATE]):
        stop = min(next_onset-.01, vowel+needed+.045)
        section = live[(t >= vowel) & (t < stop)]
        if (section.sum()*.005 < needed or section.mean() < .72
                or not np.any(section[math.floor((needed-.02)/.005):])):
            return None
        lengths.append(round(5*int(section.sum())))
    return lengths


def _verify_repeat_pair(first, other, phones, guide, left, right, speech, wave):
    # One complete unforced reading plus a second, independent context.
    # Require two time estimates for every onset and vowel, including the
    # last one. No out-of-line emission can rescue a missing syllable.
    core = np.arange(len(phones)) % 3 != 2
    checks = []
    sustained = []
    for sound, start, floor in ((speech, 0., .12), (wave, left, .24)):
        a, x, complete_a = _ja_repeat_observation(first, sound, phones, start)
        b, y, complete_b = _ja_repeat_observation(other, sound, phones, start)
        if not (complete_a or complete_b):
            return None
        if (min(x["exact"], y["exact"]) < .55*len(phones) or max(x["edits"], y["edits"]) > .45*len(phones)
                or np.min(np.minimum(a[core, 1], b[core, 1])) <= floor
                or np.max(abs(a[core, 0] - b[core, 0])) > .05):
            return None
        times = np.maximum(a[core, 0], b[core, 0])
        if np.any(times < start) or np.any(times >= start + len(sound)/RATE):
            return None
        # A missed repeat cannot hide in a single prolonged vowel.
        if np.min(np.diff(times[::2])) < .105:
            return None
        lengths = _ja_hold_lengths(sound, times[::2]-start, times[1::2]-start)
        if not lengths:
            return None
        sustained.append(lengths)
        checks.append((a, b, x, y))
    spoken, spoken2, sx, sy = checks[0]
    heard, heard2, hx, hy = checks[1]
    weights = np.sqrt(np.minimum(spoken[:, 1], spoken2[:, 1]) * guide[:, 1])
    keep = core & (weights > .14) & (guide[:, 0] > left+.006) & (guide[:, 0] < right-.006)
    if keep.sum() < .40*len(phones):
        return None
    error = np.maximum(abs(heard[keep, 0]-guide[keep, 0]), abs(heard2[keep, 0]-guide[keep, 0]))
    if np.max(error) > .12:
        return None
    return dict(speech_phone_edits=max(sx["edits"], sy["edits"]),
                speech_phone_exact=min(sx["exact"], sy["exact"]),
                sung_phone_edits=max(hx["edits"], hy["edits"]),
                sung_phone_exact=min(hx["exact"], hy["exact"]),
                matched=int(keep.sum()), mean_error_ms=round(1000*float(np.average(error, weights=weights[keep]))),
                p90_ms=round(1000*float(np.quantile(error, .90))),
                repeat_contexts=2, verified_repeats=len(phones)//3,
                shortest_voiced_hold_ms=min(sustained[1]))


def _ja_retry_repeats(rec, base, trace, voice, previous, take, phones, marks, left, right, pitch, guide_per):
    if take is None or not _repeat_core(phones) or not .45 <= right-left <= 3.:
        return None
    speech, rate = sf.read(take)
    if rate != RATE or speech.ndim != 1 or not .4 <= len(speech)/rate <= 5. or not np.isfinite(speech).all():
        return None
    contexts = list(_ja_contexts(rec, base, trace, voice, previous, phones))
    if len(contexts) < 2:
        return None
    for first in contexts:
        try:
            result = tune_line(first, take, phones, marks, left, right, pitch,
                               guide_per, stable_noise=True)
            score, wave, metrics = result
            if not acceptable(metrics, guide_per) or not np.isfinite(wave).all():
                continue
            for other in contexts:
                if other is first:
                    continue
                heard = _verify_repeat_pair(first, other, phones, marks, left, right, speech, wave)
                if heard is None:
                    continue
                fresh = dict(metrics, **heard)
                fresh.update(speech_per=round(heard["speech_phone_edits"]/len(phones), 4),
                             sung_per=round(heard["sung_phone_edits"]/len(phones), 4))
                if acceptable(fresh, guide_per):
                    return score, wave, fresh
        except (ValueError, pm.PraatError):
            continue
    return None


def _ja_extend_repeat(rec, src, origin, windows, sequences, index, lines, original_start,
                      initial, passed, base, trace, voice, transpose):
    """After all takes failed, test for a clipped release in a fast refrain."""
    if (not passed or index+1 >= len(lines) or separate_phrase(lines[index], lines[index+1])):
        return None
    phones, following = sequences[index:index+2]
    n, rate = len(phones), src.samplerate
    t0, cut = windows[index]
    next_start, next_end = windows[index+1]
    if (not 8 <= n <= 26 or not .50 <= cut-t0 <= 2.5 or next_start != cut
            or not .4 <= next_end-cut <= 8 or original_start != t0
            or (initial[-(n//3):, 1] > .12).any()):
        return None

    def read(a, b):
        src.seek(round((a-origin)*rate))
        return src.read(round((b-a)*rate), always_2d=True).mean(axis=1)

    # The next phrase must have independent evidence of a late attack.
    try:
        next_marks = rec.align(rec.posterior(read(cut, next_end), rate), following)
    except ValueError:
        return None
    next_hit = (next_marks[:, 1] > .12) & (next_marks[:, 0] >= 0)
    if next_hit.sum() < .50*len(following):
        return None
    # A weak unvoiced consonant can precede the first recognized vowel.
    # Reserve its full onset, and require two following confirmations.
    first = int(np.flatnonzero(next_hit)[0])
    if first > 1 or next_marks[first, 1] < .30:
        return None
    if first and (next_marks[1, 0]-next_marks[0, 0] > .05
                  or len(following) < 3 or next_marks[2, 1] < .30):
        return None
    room = min(.42, next_marks[0, 0] - .12, .30*(next_end-cut))
    extra = math.floor((room + 1e-6)/.02) * .02
    if extra < .18:
        return None

    # Both cuts precede the next attack. Verify that the additional
    # landmarks fall beyond the old cut at the same time in both decodes.
    checks = []
    for more in (extra-.06, extra):
        audio = read(t0, cut + more)
        post = rec.posterior(audio, rate)
        frames = math.ceil((len(audio)/rate - .0125)/.02)
        inside = post[10:10+frames]
        try:
            marks = rec.align(inside, phones, origin=.2)
        except ValueError:
            return None
        decoded = phone_errors(phones, rec.decoded(inside))
        if decoded["exact"] < .50*n or decoded["edits"] > .50*n:
            return None
        checks.append((audio, marks, decoded))
    audio, marks, errors = checks[0]
    other = checks[1][1]
    same = abs(marks[:, 0]-other[:, 0]) <= .05
    hit = (marks[:, 1] > .12) & (other[:, 1] > .12) & same
    shared = hit & (initial[:, 1] > .12)
    if (hit.sum() < max(.55*n, (initial[:, 1] > .12).sum()+2) or shared.sum() < .35*n
            or np.max(abs(marks[shared, 0]+t0-initial[shared, 0])) > .065
            or not (hit & (marks[:, 0]+t0 > cut+.005)).any()):
        return None
    # Preserve original confidence for the first fit. Only the supported
    # timing changes go into the final, separately recognized take.
    marks[~same, 1] = 0.
    a, b = edges(audio, rate, marks)
    if b+t0 <= cut or b+t0 > cut+extra:
        return None
    left, right = t0+a, t0+b
    marks[:, 0] += t0
    per = errors["edits"]/n
    f0 = pm.Sound(audio, rate).to_pitch_ac(time_step=.005, pitch_floor=75, pitch_ceiling=900)
    hz = f0.selected_array["frequency"]
    voice_on = hz > 0
    pitch = transpose_pitch((f0.xs()[voice_on] + t0, hz[voice_on]), transpose)
    chosen = None
    for entry in passed:
        if (entry.get("phones") != n or entry.get("speech_per", 1.) > .25
                or entry.get("matched", 0) < .4*n or not entry.get("fish_take_sha256")):
            continue
        text = entry["fish_text"]
        try:
            take, fresh = trace(base, text, "ja", voice_id=voice, cache_only=True)
            if fresh or file_key(take) != entry["fish_take_sha256"]:
                continue
            score, wave, metrics = tune_line(rec, take, phones, marks, left, right, pitch,
                                            per, stable_noise=True)
        except (ValueError, RuntimeError, OSError, pm.PraatError):
            continue
        if acceptable(metrics, per) and (chosen is None or score < chosen[0]):
            metrics.update(reused_take=True, confirmed_tail_phones=int(hit.sum()))
            chosen = (score, wave, metrics, text, take)
    if chosen is None:
        return None
    return chosen, left, right, errors, per


def render_scored_line(base, rec, src, origin, cue, phones, candidates, voice_id, take_source=None,
                       *, transpose_semitones=0):
    from score_guide import tune_score_line

    rate = src.samplerate
    first = max(0, round((cue["start"] - .12 - origin) * rate))
    last = min(len(src), round((cue["end"] + .16 - origin) * rate))
    src.seek(first)
    signal = src.read(last - first, always_2d=True).mean(axis=1)
    requests = 0
    attempts = []
    selected = None
    for idx, text in enumerate(candidates):
        try:
            take, fresh = (take_source or get_take)(base, text, "ja", voice_id=voice_id)
            requests += fresh
            score, wave, metrics = tune_score_line(
                rec, take, phones, cue, signal, rate, origin + first / rate,
                transpose_semitones=transpose_semitones)
        except (OSError, RuntimeError, ValueError) as err:
            attempts.append(dict(index=idx, failure=str(err)))
            continue
        attempts.append(dict(index=idx, **metrics))
        if selected is None or score < selected[0]:
            selected = score, wave, metrics, idx
    if selected is None:
        detail = attempts[-1]["failure"] if attempts else "没有可用的念词"
        raise ValueError(f"{cue['start']:.2f} 秒的谱面校验失败：{detail}")
    _, wave, metrics, idx = selected
    return wave, dict(**metrics, selected_index=idx, candidates=attempts), requests


def _expanded_rhythm(template, begin, end, origin, duration):
    """Try the full LRC span only if fitting an earlier take to local onsets failed."""
    if template is None or len(template) < 2:
        return None
    pattern = np.asarray(template, dtype=float)
    left, right = max(0., begin-origin), min(duration, end-origin)
    if (pattern.ndim != 1 or not np.isfinite(pattern).all() or pattern[-1]-pattern[0] <= .05
            or not np.all(np.diff(pattern) > 0) or right-left < max(.24, .055*len(pattern))):
        return None
    times = left + (pattern-pattern[0])/(pattern[-1]-pattern[0])*(right-left)
    times[0], times[-1] = left+.025, right-.025
    if np.min(np.diff(times)) < .035:
        return None
    return np.column_stack((times, np.full(len(times), .18), np.ones(len(times))))


class _NextGuide:
    """Use a network wait for the next cut and then this line's mix guide.

    Fish I/O stays serial on the calling thread. Never predict a future
    request, modify a trace, or run the shared recognizer concurrently.
    """

    def __init__(self):
        self.pool = None
        self.ready = None
        self.mix = {}
        self.mix_bytes = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.pool is not None:
            self.pool.shutdown(wait=True)
        self.ready = None

    def _prepare(self, done, src, rec, origin, index, window, mix):
        # A local cache hit normally completes before this grace period.
        if done.wait(.04):
            return None
        rate, pos = src.samplerate, src.tell()
        ready = None
        try:
            if window is not None:
                a, b = window
                src.seek(round((a-origin)*rate))
                audio = src.read(round((b-a)*rate), always_2d=True).mean(axis=1)
                if not done.is_set() and len(audio):
                    ready = index, _audio_key(audio, rate), rec.posterior(audio, rate)
            # The mix uses different padding. Only anticipate unchanged PCM
            # inputs and only if we're still waiting on this same Fish call.
            if mix is not None and not done.is_set() and self.mix_bytes < 8*1024*1024:
                offset, lo, hi = mix
                src.seek(round(offset*rate) + round(lo*rate))
                x = src.read(round(hi*rate) - round(lo*rate), always_2d=True).mean(axis=1)
                if len(x) and np.max(np.abs(x)) >= .0002 and not done.is_set():
                    key = _audio_key(x, rate)
                    if key not in self.mix:
                        post = rec.posterior(x, rate)
                        if self.mix_bytes + post.nbytes <= 8*1024*1024:
                            self.mix[key] = post.copy()
                            self.mix_bytes += post.nbytes
        finally:
            src.seek(pos)
        return ready

    @contextmanager
    def during_take(self, src, rec, origin, index, window, mix=None):
        if window is not None and not .10 <= window[1] - window[0] <= 6.:
            window = None
        if mix is not None and (src.samplerate != RATE or src.subtype not in ("PCM_16", "PCM_24")
                                or not .10 <= mix[2] - mix[1] <= 6.):
            mix = None
        if window is None and mix is None:
            yield
            return
        done = Event()
        try:
            if self.pool is None:
                self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="guide")
            pending = self.pool.submit(self._prepare, done, src, rec, origin, index, window, mix)
        except RuntimeError:
            # A system without a thread slot can still render in order.
            done.set()
            yield
            return
        try:
            yield
        finally:
            done.set()
            # Join even on a failed take. All other accesses to src and rec
            # take place outside this context, including retries.
            try:
                self.ready = pending.result()
            except Exception:
                # The ordinary synchronous path will check this window later.
                self.ready = None

    def posterior(self, rec, index, audio, rate):
        ready, self.ready = self.ready, None
        # Release recovery can move the boundary after the speculative read.
        if ready is not None and ready[:2] == (index, _audio_key(audio, rate)):
            return ready[2]
        return rec.posterior(audio, rate)


def _validate_lyric_scripts(lines, language, readings):
    """Do not silently drop unsupported letters before alignment or voice sampling."""
    import unicodedata

    for begin, _, words in lines:
        text = words
        if language == "ja":
            # Match line_readings' target, including an explicit kana reading.
            preferred = (readings or {}).get(words)
            if preferred:
                text = preferred if isinstance(preferred, str) else preferred[0]
        for index, char in enumerate(unicodedata.normalize("NFC", text), 1):
            if (char.isascii() or "\u3400" <= char <= "\u9fff" or "Ａ" <= char <= "Ｚ"
                    or "ａ" <= char <= "ｚ" or "０" <= char <= "９"):
                continue
            if language == "ja" and ("\u3040" <= char <= "\u30ff" or "\uff66" <= char <= "\uff9f"
                                     or char in "々〆〇〻"):
                continue
            if char.isalpha() or char.isdecimal():
                reading = "假名" if language == "ja" else "汉字"
                raise ValueError(
                    f"{begin:.2f} 秒的歌词第 {index} 个字符暂不支持对齐，"
                    f"请在 LRC 中用{reading}标注这一处的实际读音。"
                )


def sing(base, vocals, origin, lines, start, seconds, destination, readings=None, language="ja",
         progress=None, *, voice_id=DEFAULT_VOICE, score_cues=None, resume_source=None,
         transpose_semitones=0, plan_key=None, prepare_dynamics=False):
    validate_transposition(transpose_semitones)
    if plan_key is not None and (transpose_semitones or not callable(plan_key)):
        raise ValueError("请使用自动选调函数或指定固定移调量，不能同时使用两种方式。")
    _validate_lyric_scripts(lines, language, readings)
    if progress:
        progress("tuning", 0, len(lines))
    if prepare_dynamics:
        # The worker renders one order under one model lease. Reuse this
        # instance for dynamics, then clear it before the polish subprocess.
        from dynamics_marks import _model
        rec = _model(base, language)
        rec._mix_post = {}
    else:
        rec = aligner(base, language)
    out = np.zeros(round(seconds * RATE))
    requests = 0
    report = []
    passed_takes = {}
    guide_patterns = {}

    def remember_take(words, entry):
        if language == "zh" and entry.get("guide_pattern"):
            guide_patterns.setdefault(words, np.asarray(entry["guide_pattern"], dtype=float))
        if entry.get("fish_take_sha256"):
            key = (entry["fish_text"], entry.get("speech_direction"))
            passed_takes.setdefault(words, {})[key] = entry

    resume = None
    with sf.SoundFile(vocals) as src, _NextGuide() as ahead:
        rate = src.samplerate
        if language == "zh":
            choices = [(words, [words]) for _, _, words in lines]
        else:
            choices = [line_readings(words,(readings or {}).get(words)) for _,_,words in lines]
        sequences = []
        for (begin, _, _), (target, _) in zip(lines, choices):
            try:
                sequences.append(rec.sequence(target))
            except ValueError as exc:
                raise ValueError(f"{begin:.2f} 秒的歌词无法对齐。{exc}") from exc
        windows, repeated = timing_for_guide(
            base, vocals, resume_source, src, origin, lines, rec, sequences, language
        )
        if plan_key is not None:
            # Sample only after the lyrics and guide windows validate. Decide
            # once, before any cached line or scored phrase can enter the mix.
            transpose_semitones, prefetch_fish_requests = plan_key()
            validate_transposition(transpose_semitones)
            if type(prefetch_fish_requests) is not int or prefetch_fish_requests < 0:
                raise ValueError("自动选调返回的念词请求次数无效。")
            requests += prefetch_fish_requests
        if resume_source is not None:
            from line_resume import LineResume, TakeTrace
            settings = [origin, start, seconds, RATE, lines, readings, voice_id, score_cues,
                        choices, sequences, windows]
            if transpose_semitones:
                settings.append({"transpose_semitones": transpose_semitones})
            resume = LineResume.for_job(base, destination, resume_source, vocals, language,
                                        settings, repeated, len(out))
        for i, (begin, end, words) in enumerate(lines):
            if progress and i:
                progress("tuning", i, len(lines))
            prior = resume.read(i) if resume else None
            if prior is not None:
                pos, wave, entry = prior
                out[pos:pos+len(wave)] += wave
                report.append(entry)
                remember_take(words, entry)
                continue
            take_source = TakeTrace(get_take) if resume else get_take
            preferred = (readings or {}).get(words)
            _, candidates = choices[i]
            phones = sequences[i]
            cue = (score_cues or {}).get(words)
            if cue and abs(cue["start"] - begin) <= .55:
                if cue["end"] <= start or cue["start"] >= start + seconds:
                    continue
                wave, entry, fresh = render_scored_line(base, rec, src, origin, cue, phones,
                                                       candidates, voice_id, take_source,
                                                       transpose_semitones=transpose_semitones)
                requests += fresh
                pos = round((entry["start"] - start) * RATE)
                lo, hi = max(0, -pos), min(len(wave), len(out) - pos)
                if hi > lo:
                    out[pos+lo:pos+hi] += wave[lo:hi]
                    report.append(entry)
                    if resume:
                        resume.write(i, pos+lo, wave[lo:hi], entry, take_source)
                continue
            t0, t1 = windows[i]
            lag = heard_ja = None
            if (language == "ja" and report and report[-1].get("guide_timing") in
                    ("stereo_consensus", "confirmed_release")
                    and not separate_phrase(lines[i-1], lines[i])):
                # Includes a successful checkpoint replay. Protect the measured
                # release without mutating the original window or the cache key.
                t0 = max(t0, report[-1]["guide_stop"])
                lag = report[-1].get("guide_lag")
            t1 = min(t1, begin+max(15., len(phones)*.50))
            if t1 <= start or t0 >= start+seconds:
                continue
            if t1 <= t0:
                raise ValueError(f"{begin:.2f} 秒附近相邻歌词的演唱时段重叠。")
            src.seek(round((t0-origin)*rate))
            signal = src.read(round((t1-t0)*rate), always_2d=True).mean(axis=1)
            post = ahead.posterior(rec, i, signal, rate)
            align_guide = getattr(type(rec), "align_guide", None)
            guide_timing = {}
            try:
                marks = align_guide(rec, signal, rate, phones, post) if align_guide else rec.align(post, phones)
            except ValueError as exc:
                from mandarin import estimated_landmarks
                if language == "zh" and not any(str(unit).startswith("@") for unit in phones):
                    marks = estimated_landmarks(signal, rate, phones, begin, end, t0,
                                                guide_patterns.get(words))
                    if marks is None:
                        raise ValueError(f"{begin:.2f} 秒的原唱无法对齐。{exc}") from exc
                    guide_timing = {
                        "guide_timing": "reused_rhythm" if words in guide_patterns else "lrc_energy",
                        "guide_supported_syllables": len(phones),
                        "guide_estimated_syllables": len(phones),
                    }
                else:
                    raise ValueError(f"{begin:.2f} 秒的原唱无法对齐。{exc}") from exc
            supported = int((marks[:,1] > .12).sum())
            corroborated = False
            # A backing tail can pull a weak final vowel several seconds past
            # the singing even when the phrase's overall coverage is sufficient.
            weak_tail = (len(phones) >= 2 and marks[-1, 1] <= .12
                         and marks[-1, 0]-marks[-2, 0] > 2.)
            if language == "zh" and (weak_tail or supported < max(1, .45*len(phones))):
                refined = rec.blind_landmarks(signal, rate, phones, marks)
                if refined is None:
                    # A short Mandarin line can begin just before the joint phrase
                    # boundary. SenseVoice needs surrounding words to remain stable;
                    # recover from a wider context while projecting only this line.
                    context_left = max(origin, begin-2.2)
                    context_right = min(origin+len(src)/rate,
                        max(end+1.2, begin+2.6))
                    if context_right-context_left < 4.:
                        context_left = max(origin, min(context_left, context_right-4.))
                    if context_right-context_left >= 2.:
                        src.seek(round((context_left-origin)*rate))
                        context_signal = src.read(round((context_right-context_left)*rate),
                                                  always_2d=True).mean(axis=1)
                        expected_start = max(0., begin-context_left)
                        refined = rec.blind_landmarks(context_signal, rate, phones, marks,
                            expected_start=expected_start)
                        # A wider read can project the requested line onto the
                        # next similar lyric. Keep it only when the first
                        # recovered syllable remains near the LRC onset.
                        if (refined is not None
                                and abs(float(refined[0, 0])-expected_start) <= .85):
                            signal, post = context_signal, rec.posterior(context_signal, rate)
                            t0, t1 = context_left, context_right
                        else:
                            refined = None
                if refined is not None:
                    if weak_tail and marks[-1, 0]-refined[-1, 0] > 2.:
                        # Include the last sung release and a little real backing
                        # context, then ask the CTC model to locate the vowel again.
                        release = edges(signal, rate, refined)[1]
                        end_frame = round(round(release+.60, 1)*rate)
                        if end_frame < len(signal):
                            trimmed = signal[:end_frame]
                            scored = rec.posterior(trimmed, rate)
                            located = rec.align(scored, phones)
                            agreement = abs(located[:, 0]-refined[:, 0]) <= .20
                            if agreement[-1] and agreement.sum() >= .80*len(phones):
                                signal, post, refined = trimmed, scored, located
                    new = (refined[:, 1] > .12) & (marks[:, 1] <= .12)
                    if (not weak_tail and supported >= .30*len(phones) and new.any()
                            and np.max(abs(refined[new, 0]-marks[new, 0])) < .16):
                        # The extra reader confirms the existing CTC times. Keep
                        # their original fitting weights and measured confidence.
                        corroborated = True
                    else:
                        marks = refined
                    supported = int((marks[:, 1] > .12).sum())
                    guide_timing = {"guide_timing": "ctc_sensevoice_consensus"}
                    if marks.shape[1] == 3:
                        guide_timing.update(guide_timing="ctc_sensevoice_partial",
                                            guide_supported_syllables=supported,
                                            guide_timing_only=int(marks[:, 2].sum()))
            if i in repeated:
                window_start, window_post, window_marks = repeated[i]
                joint = window_marks.copy()
                joint[:,0] -= t0
                joint_supported = int((joint[:,1] > .12).sum())
                offset = round((t0-window_start)/.02)
                common = (marks[:,1] > .12) & (joint[:,1] > .12)
                if (joint_supported > supported and 0 <= joint[0,0] < joint[-1,0] < len(signal)/rate
                        and common.sum() >= 2 and np.max(abs(joint[common,0]-marks[common,0])) < .085):
                    first = max(0, -offset)
                    last = min(len(post), len(window_post)-offset)
                    post[first:last] = window_post[offset+first:offset+last]
                    marks, supported = joint, joint_supported
            if language == "ja" and supported < max(1, .45*len(phones)):
                # Supply real acoustic context to the recognizer instead of
                # changing its confidence threshold. Only score frames inside
                # the original phrase, on the same 20 ms time grid.
                hop = round(.02*rate)
                first = round((t0-origin)*rate)
                margin = min(10, first//hop, (len(src)-first-len(signal))//hop)
                if margin > 0:
                    src.seek(first-margin*hop)
                    window = src.read(len(signal)+2*margin*hop, always_2d=True).mean(axis=1)
                    context = rec.posterior(window,rate)
                    active = max(1, round(len(signal)/(.02*rate)))
                    inside = context[margin+10:margin+10+active]
                    refined = rec.align(inside, phones, origin=.2)
                    common = (marks[:,1] > .12) & (refined[:,1] > .12)
                    support = int((refined[:,1] > .12).sum())
                    if (support >= max(1, .45*len(phones)) and common.sum() >= min(2,len(phones))
                            and np.max(np.abs(refined[common,0]-marks[common,0])) < .10):
                        post = post.copy()
                        post[10:10+len(inside)] = inside[:len(post[10:10+len(inside)])]
                        marks, supported = refined, support
            if language == "ja" and supported < max(1, .45*len(phones)):
                recovered = recognize_high_register(rec, signal, rate, phones, post)
                if recovered is not None:
                    post, marks = recovered
                    supported = int((marks[:,1] > .12).sum())
            if language == "ja" and supported < max(1, .45*len(phones)):
                # These attempts are strictly after the old rejection point.
                # Keep the exact transcript and the final waveform checks.
                short = _short_ja_context(rec, src, first, signal, phones)
                if short is not None:
                    marks, heard_ja = short
                    guide_timing = {"guide_timing": "high_context_consensus"}
                if heard_ja is None and words in passed_takes:
                    repeated_ja = _repeat_ja_stereo(rec, src, first, signal, phones, marks,
                                                     passed_takes[words].values())
                    if repeated_ja is not None:
                        marks, heard_ja = repeated_ja
                        guide_timing = {"guide_timing": "repeat_stereo_consensus"}
                if heard_ja is None:
                    limit = origin + len(src)/rate
                    if i + 1 < len(windows):
                        limit = min(limit, t1 + .35 * (windows[i+1][1] - t1))
                    late = _late_ja_stereo(rec, src, origin, phones, begin, end, t0, t1,
                                           limit, marks, lag)
                    if late is not None:
                        t0, t1, signal, marks, heard_ja, lag = late
                        guide_timing = dict(guide_timing="stereo_consensus",
                                            guide_lag=lag, guide_stop=t1)
                if heard_ja is not None:
                    supported = int((marks[:, 1] > .12).sum())
                    guide_timing["guide_supported_phones"] = supported
            if supported < max(1, .45*len(phones)) and not corroborated:
                if language == "zh" and supported >= max(1, .30*len(phones)):
                    heard = rec.verify_singing(signal, rate, phones)
                    corroborated = heard["edits"] <= .25*len(phones)
                    if not corroborated:
                        checked = rec.corroborate_timing(signal, rate, phones, post, marks)
                        if checked is not None:
                            post, marks = checked
                            corroborated = True
                if not corroborated and language == "zh" and not any(
                        str(unit).startswith("@") for unit in phones):
                    from mandarin import estimated_landmarks
                    estimated = estimated_landmarks(signal, rate, phones, begin, end, t0,
                                                    guide_patterns.get(words))
                    if estimated is not None:
                        marks = estimated
                        supported = int((marks[:, 1] > .12).sum())
                        corroborated = True
                        guide_timing = {
                            "guide_timing": "reused_rhythm" if words in guide_patterns else "lrc_energy",
                            "guide_supported_syllables": supported,
                            "guide_estimated_syllables": len(phones),
                        }
                if not corroborated:
                    raise ValueError(f"{begin:.2f} 秒附近的歌词与原唱匹配不足，请检查 LRC 和读法。")
            if (language == "zh" and marks[-1, 0] > marks[0, 0] + .05
                    and words not in guide_patterns):
                guide_patterns[words] = marks[:, 0].copy()
                guide_timing["guide_pattern"] = guide_patterns[words].tolist()
            if language == "zh":
                from mandarin import pause_reading, fallback_readings
                paused = pause_reading(words, signal, rate, marks)
                alternate = [preferred] if isinstance(preferred, str) else (preferred or [])
                candidates = list(dict.fromkeys([words, paused, *alternate]))
                usual = len(candidates)
                candidates.extend(text for text in fallback_readings(words, marks, signal=signal, rate=rate)
                                  if text not in candidates)
            a, b = edges(signal, rate, marks)
            if guide_timing.get("guide_timing") in ("high_context_consensus", "repeat_stereo_consensus"):
                # Avoid stretching a re-detected pickup onto the preceding voice.
                a = max(a, marks[0, 0] - .12)
                b = min(b, marks[-1, 0] + .11)
            left, right = t0+a, t0+b
            if left >= start+seconds or right <= start:
                continue
            frame_a = max(0, round((a+.2-.0125)/.02))
            frame_b = round((b+.2-.0125)/.02)+1
            decoded_guide = heard_ja if heard_ja is not None else rec.decoded(post, frame_a, frame_b)
            guide_errors = phone_errors(phones, decoded_guide)
            guide_per = guide_errors["edits"]/len(phones)
            marks[:,0] += t0
            f0 = pm.Sound(signal, rate).to_pitch_ac(time_step=.005, pitch_floor=75, pitch_ceiling=900)
            hz = f0.selected_array["frequency"]
            voiced = hz > 0
            pitch = (f0.xs()[voiced]+t0, hz[voiced])
            if heard_ja is not None:
                corrected = _ja_upper_contour(signal, rate, f0)
                if corrected is not None:
                    (clock, hz), count = corrected
                    pitch = (clock + t0, hz)
                    guide_timing["guide_subharmonic_frames"] = count
                if guide_timing["guide_timing"] in ("high_context_consensus", "repeat_stereo_consensus"):
                    near = (pitch[0] >= marks[0, 0]-.05) & (pitch[0] <= marks[-1, 0]+.05)
                    if near.sum() >= 12 and near.mean() >= .5:
                        pitch = (pitch[0][near], pitch[1][near])
            upper = sustained_high_pitch(pitch) if language == "ja" and len(phones) <= 12 else None
            # Recover octave errors in the original register. Every take,
            # including retries and repeated lyrics, follows this same key.
            pitch = transpose_pitch(pitch, transpose_semitones)
            if upper is not None:
                upper = transpose_pitch(upper, transpose_semitones)
            attempts = []
            selected = None
            original_take = None
            original_sung_per = None
            # Reuse the raw Fish take, never the previous sung audio. The
            # current occurrence may have different notes and syllable timing.
            for previous in passed_takes.get(words, {}).values():
                text = previous["fish_text"]
                low = previous.get("speech_direction") == "low_register"
                direction = MANDARIN_LOW_REGISTER_DIRECTION if low else None
                idx = candidates.index(text) if text in candidates else len(candidates)
                try:
                    take, _ = take_source(base, text, language, voice_id=voice_id,
                                          direction=direction, cache_only=True)
                    if file_key(take) != previous["fish_take_sha256"]:
                        raise ValueError("已通过校验的 Fish 念词缓存已变化。")
                except (OSError, RuntimeError, ValueError) as err:
                    attempts.append(dict(index=idx, reused_take=True, failure=str(err)))
                    continue
                for blend in dict.fromkeys((0., previous.get("intonation_mix", 0.))):
                    try:
                        score, wave, metrics = tune_line(rec, take, phones, marks, left, right,
                                                         pitch, guide_per, intonation_mix=blend)
                    except (OSError, RuntimeError, ValueError) as err:
                        attempts.append(dict(index=idx, reused_take=True, failure=str(err)))
                        continue
                    metrics["reused_take"] = True
                    if low:
                        metrics["speech_direction"] = "low_register"
                    if blend:
                        metrics.update(pitch_contour="preserve_speech_intonation", intonation_mix=blend)
                    attempts.append(dict(index=idx, **metrics))
                    if idx == 0 and not low and not blend:
                        original_sung_per = metrics["sung_per"]
                    if acceptable(metrics, guide_per):
                        selected = (score, wave, metrics, idx, text, take)
                        break
                if (selected is None and language == "zh" and guide_timing.get("guide_timing") == "reused_rhythm"
                        and len(phones) == len(guide_patterns[words])):
                    # The singer may have a longer pickup or release than the onset
                    # detector inferred. Never reuse the earlier rendered waveform.
                    expanded = _expanded_rhythm(guide_patterns[words], begin, end, t0, len(signal)/rate)
                    if expanded is not None:
                        lo, hi = edges(signal, rate, expanded)
                        expanded[:, 0] += t0
                        first = max(0, round((lo+.2-.0125)/.02))
                        last = round((hi+.2-.0125)/.02)+1
                        errors = phone_errors(phones, rec.decoded(post, first, last))
                        per = errors["edits"]/len(phones)
                        try:
                            score, wave, metrics = tune_line(rec, take, phones, expanded, t0+lo, t0+hi, pitch, per)
                        except (OSError, RuntimeError, ValueError) as exc:
                            attempts.append(dict(index=idx, reused_take=True, expanded_span=True, failure=str(exc)))
                        else:
                            metrics.update(reused_take=True, expanded_span=True)
                            if low:
                                metrics["speech_direction"] = "low_register"
                            attempts.append(dict(index=idx, **metrics))
                            if acceptable(metrics, per):
                                left, right = t0+lo, t0+hi
                                guide_errors, guide_per = errors, per
                                guide_timing["guide_timing"] = "expanded_repeated_rhythm"
                                selected = (score, wave, metrics, idx, text, take)
                if selected is not None:
                    break
            for idx, text in enumerate(candidates if selected is None else ()):
                if language == "zh" and idx >= usual and selected is not None:
                    break
                try:
                    upcoming = None
                    if (idx == 0 and resume is not None and isinstance(rec, PhoneAligner)
                            and i + 1 < len(lines) and lines[i+1][2] not in (score_cues or {})):
                        a, b = windows[i+1]
                        if b > start and a < start + seconds:
                            upcoming = (a, b)
                    mix = None
                    if prepare_dynamics and idx == 0 and resume is not None:
                        mix = (start-origin, max(0., begin-start-.20), min(seconds, end-start+.20))
                    with ahead.during_take(src, rec, origin, i+1, upcoming, mix):
                        take, fresh = take_source(base, text, language, voice_id=voice_id)
                except (OSError, RuntimeError, ValueError) as err:
                    if selected is None:
                        raise
                    attempts.append(dict(index=idx, failure=f"获取备选念词失败（{type(err).__name__}）"))
                    continue
                requests += fresh
                if idx == 0:
                    original_take = take
                result = None
                truncated_only = True
                for contour in ((pitch, upper) if upper is not None else (pitch,)):
                    try:
                        trial = tune_line(rec,take,phones,marks,left,right,contour,guide_per,
                                          stable_noise=contour is upper)
                        if contour is upper:
                            trial[2]["pitch_contour"] = "sustained_high"
                        if result is None or trial[0] < result[0] or acceptable(trial[2], guide_per):
                            result = trial
                        if acceptable(trial[2], guide_per):
                            break
                    except ValueError as err:
                        failure = str(err)
                        truncated_only &= isinstance(err, TruncatedSpeech)
                if result is None:
                    if truncated_only:
                        attempts.append(dict(index=idx, failure="时长扩展未通过复核", truncated=True))
                    else:
                        attempts.append(dict(index=idx, failure=failure))
                    continue
                score, wave, metrics = result
                attempts.append(dict(index=idx, **metrics))
                if idx == 0:
                    original_sung_per = metrics["sung_per"]
                if not acceptable(metrics, guide_per):
                    continue
                if selected is None or score < selected[0]:
                    selected = (score, wave, metrics, idx, text, take)
                if language == "zh" and metrics["blind_edits"] == 0 and metrics["mean_error_ms"] <= 45:
                    break
                if (not preferred and metrics["matched"] >= .75*len(phones)
                        and metrics["mean_error_ms"] <= 45 and metrics["sung_per"] <= .18
                        and metrics["speech_per"] <= .20):
                    break
            speech_rates = [item.get("speech_per", 1.) for item in attempts
                            if isinstance(item.get("speech_per"), (int, float))]
            if (selected is None and language == "zh" and original_take is not None and speech_rates
                    and min(speech_rates) <= .40):
                try:
                    take, fresh = take_source(base, words, language, voice_id=voice_id,
                                              direction=MANDARIN_LOW_REGISTER_DIRECTION)
                    requests += fresh
                    score, wave, metrics = tune_line(rec, take, phones, marks, left, right,
                                                     pitch, guide_per)
                    metrics["speech_direction"] = "low_register"
                    attempts.append(dict(index=0, **metrics))
                    if acceptable(metrics, guide_per):
                        selected = (score, wave, metrics, 0, words, take)
                except (OSError, RuntimeError, ValueError) as err:
                    attempts.append(dict(index=0, failure=str(err), speech_direction="low_register"))
                for intonation_mix in (.30, .60):
                    if selected is not None:
                        break
                    try:
                        score, wave, metrics = tune_line(rec, original_take, phones, marks, left, right,
                                                         pitch, guide_per, intonation_mix=intonation_mix)
                        metrics.update(pitch_contour="preserve_speech_intonation", intonation_mix=intonation_mix)
                        attempts.append(dict(index=0, **metrics))
                        if acceptable(metrics, guide_per):
                            selected = (score, wave, metrics, 0, words, original_take)
                    except ValueError as err:
                        attempts.append(dict(index=0, failure=str(err), intonation_mix=intonation_mix))
            if selected is None and language == "ja":
                # The preceding branches have rejected every reading. Extra
                # evidence is cache-only; never request another paid take.
                retry = _ja_retry_repeats(rec, base, take_source, voice_id, report, original_take,
                                           phones, marks, left, right, pitch, guide_per)
                if retry is not None:
                    score, wave, metrics = retry
                    attempts.append(dict(index=0, **metrics))
                    selected = (score, wave, metrics, 0, candidates[0], original_take)
                elif words in passed_takes and "guide_stop" not in guide_timing:
                    release = _ja_extend_repeat(rec, src, origin, windows, sequences, i, lines, t0,
                                                marks, passed_takes[words].values(), base,
                                                take_source, voice_id, transpose_semitones)
                    if release is not None:
                        chosen, left, right, guide_errors, guide_per = release
                        score, wave, metrics, text, take = chosen
                        idx = candidates.index(text) if text in candidates else len(candidates)
                        attempts.append(dict(index=idx, **metrics))
                        guide_timing = dict(guide_timing="confirmed_release", guide_stop=right)
                        selected = (score, wave, metrics, idx, text, take)
            if selected is None:
                if attempts and all(t.get("truncated") for t in attempts):
                    raise ValueError(f"{begin:.2f} 秒附近的念词拉长后音频不完整，"
                                     "没能安全保留完整尾音，已停止合成。")
                if language == "zh":
                    verified = [t for t in attempts if t.get("blind_edits") == 0
                                and t.get("speech_phone_edits") == 0
                                and t.get("blind_exact") == t.get("phones") and t.get("matched", 0) >= 2
                                and t.get("mean_error_ms", 0) > 100]
                    if verified:
                        gap = min(t["mean_error_ms"] for t in verified)
                        raise ValueError(f"{begin:.2f} 秒附近读音复核通过，但演唱与原唱的平均时间偏差"
                                         f"为 {gap} 毫秒，超过 100 毫秒，已停止合成。")
                    reason = mandarin_failure_detail(attempts)
                    detail = f"（{reason}）" if reason else ""
                else:
                    rates = [entry["sung_per"] for entry in attempts if "sung_per" in entry]
                    if not rates:
                        raise ValueError(f"{begin:.2f} 秒附近缺少能同时对应念词和原唱的可靠发音位置，换读法后仍未对齐。")
                    detail = f"（最低音素编辑率 {min(rates):.0%}）"
                raise ValueError(f"{begin:.2f} 秒的 {len(attempts)} 种念法都未通过咬字检查{detail}，请校对原词与读音。")
            _, wave, metrics, idx, text, take = selected
            pos = round((left-start)*RATE)
            n0, n1 = max(0,-pos), min(len(wave),len(out)-pos)
            if n1 > n0:
                out[pos+n0:pos+n1] += wave[n0:n1]
                report.append(dict(start=round(left,3), end=round(right,3), **metrics,
                                   **guide_timing,
                                   original_sung_per=original_sung_per, best_sung_per=metrics["sung_per"],
                                   fish_text=text,
                                   selected_index=idx, guide_phone_edits=guide_errors["edits"],
                                   guide_phone_exact=guide_errors["exact"], guide_per=round(guide_per,4),
                                   candidates=attempts))
                try:
                    report[-1]["fish_take_sha256"] = file_key(take)
                except OSError:
                    pass
                remember_take(words, report[-1])
                if resume:
                    resume.write(i, pos+n0, wave[n0:n1], report[-1], take_source)
    if not report or not np.isfinite(out).all() or abs(out).max() < .001:
        raise ValueError("此选段没有可合成的歌词，请选择有人声的时间段。")
    sf.write(destination, out / max(1, abs(out).max()/.95), RATE, subtype="PCM_24")
    if prepare_dynamics:
        rec.__dict__.pop("_speech_cache", None)
        rec._mix_post = ahead.mix
    if progress:
        progress("tuning", len(lines), len(lines))
    return dict(language=language, alignment_unit="syllable" if language == "zh" else "phone",
                resumed_lines=resume.hits if resume else 0,
                fish_voice_id=voice_id, fish_requests=requests, lines=report,
                **({"transpose_semitones": transpose_semitones} if transpose_semitones else {}))
