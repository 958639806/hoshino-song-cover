"""Fit Fish speech to sung Japanese using CTC phone landmarks and the guide F0."""
import json
import math
import itertools

import numpy as np
import parselmouth as pm
import soundfile as sf

from cover import file_key
from cover_voices import DEFAULT_VOICE
from fish_lines import get_take, separate_phrase, MANDARIN_LOW_REGISTER_DIRECTION
from phrase_cover import render_phrase, speech_pitch_floor, transpose_pitch, validate_transposition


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
        for i, frame in enumerate(post):
            skip = np.r_[-np.inf, -np.inf, dp[:-2]]
            skip[::2] = -np.inf
            skip[2:][labels[2:] == labels[:-2]] = -np.inf
            choices = np.stack((dp, np.r_[-np.inf, dp[:-1]], skip))
            trace[i] = np.argmax(choices, axis=0)
            dp = choices.max(axis=0) + frame[labels]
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


def tune_line(rec, take, phones, guide, left, right, pitch, guide_per=0., *, stable_noise=False,
              intonation_mix=0.):
    speech, sr = sf.read(take)
    post = rec.posterior(speech, sr)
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

    def trial(limit, y=y):
        best = None
        if hasattr(rec, "verify_singing"):
            # Compare Mandarin takes with reproducible unvoiced PSOLA excitation.
            # Otherwise exactly the same cached WAV can cross the ASR gate on retry.
            from parselmouth.praat import run
            run("random_initializeWithSeedUnsafelyButPredictably (1)")

        def measure(y):
            anchors = np.column_stack((x, y))
            if stable_noise:
                # Praat randomizes unvoiced overlap-add pulses. Use reproducible
                # pulses when comparing candidates on the recovered high contour.
                from parselmouth.praat import run
                run("random_initializeWithSeedUnsafelyButPredictably (1)")
            wave, rate = render_phrase(take, anchors, pitch, intonation_mix=intonation_mix, speech_floor=limit)
            post = rec.posterior(wave, rate)
            observed = rec.align(post, phones, left)
            decoded = phone_errors(phones, rec.decoded(post))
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

        for _ in range(2):
            measured = measure(y)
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
            timing_retries.append((score, measure, metrics, best_y, best_good, best_residual))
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
        return best

    result = _verified_pitch_trial(trial, floor, guide_per)
    if not timing_retries or acceptable(result[2], guide_per):
        return result

    # Both normal pitch trials failed. Move the inner anchors of the best
    # fully heard short line, never the phrase boundaries or the scoring clock.
    _, measure, prior, anchors, reliable, residual = min(timing_retries, key=lambda item: item[0])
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


def phrase_windows(src, origin, lines, rec, sequences, language):
    # A marked instrumental break gives the previous release and next pickup
    # their own edges. Adjacent phrases still share the original acoustic cut.
    windows = []
    repeated = {}
    start = 0
    for end in range(1, len(lines)+1):
        if end < len(lines) and not separate_phrase(lines[end-1], lines[end]):
            continue
        run, phones = lines[start:end], sequences[start:end]
        cuts = phrase_boundaries(src, origin, run, rec, phones)
        if language == "ja":
            found = repeated_phrase_context(src, origin, run, rec, phones, cuts)
            repeated.update((start+i, context) for i, context in found.items())
        edges = [max(origin, run[0][0]-.40), *cuts,
                 min(origin + len(src)/src.samplerate, run[-1][1]+.24)]
        windows.extend(zip(edges, edges[1:]))
        start = end
    return windows, repeated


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


def sing(base, vocals, origin, lines, start, seconds, destination, readings=None, language="ja",
         progress=None, *, voice_id=DEFAULT_VOICE, score_cues=None, resume_source=None,
         transpose_semitones=0, plan_key=None):
    validate_transposition(transpose_semitones)
    if plan_key is not None and (transpose_semitones or not callable(plan_key)):
        raise ValueError("请使用自动选调函数或指定固定移调量，不能同时使用两种方式。")
    if progress:
        progress("tuning", 0, len(lines))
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
    with sf.SoundFile(vocals) as src:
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
        windows, repeated = phrase_windows(src, origin, lines, rec, sequences, language)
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
            t1 = min(t1, begin+max(15., len(phones)*.50))
            if t1 <= start or t0 >= start+seconds:
                continue
            src.seek(round((t0-origin)*rate))
            signal = src.read(round((t1-t0)*rate), always_2d=True).mean(axis=1)
            post = rec.posterior(signal, rate)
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
            left, right = t0+a, t0+b
            if left >= start+seconds or right <= start:
                continue
            frame_a = max(0, round((a+.2-.0125)/.02))
            frame_b = round((b+.2-.0125)/.02)+1
            guide_errors = phone_errors(phones, rec.decoded(post, frame_a, frame_b))
            guide_per = guide_errors["edits"]/len(phones)
            marks[:,0] += t0
            f0 = pm.Sound(signal, rate).to_pitch_ac(time_step=.005, pitch_floor=75, pitch_ceiling=900)
            hz = f0.selected_array["frequency"]
            voiced = hz > 0
            pitch = (f0.xs()[voiced]+t0, hz[voiced])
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
                if result is None:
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
            if selected is None:
                if language == "zh":
                    reason = mandarin_failure_detail(attempts)
                    detail = f"（{reason}）" if reason else ""
                else:
                    rates = [entry["sung_per"] for entry in attempts if "sung_per" in entry]
                    detail = f"（最低音素编辑率 {min(rates):.0%}）" if rates else ""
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
    if progress:
        progress("tuning", len(lines), len(lines))
    return dict(language=language, alignment_unit="syllable" if language == "zh" else "phone",
                resumed_lines=resume.hits if resume else 0,
                fish_voice_id=voice_id, fish_requests=requests, lines=report,
                **({"transpose_semitones": transpose_semitones} if transpose_semitones else {}))
