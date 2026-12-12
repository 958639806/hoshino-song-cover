"""Align Mandarin sung and spoken lyrics by shared CTC syllable evidence on CPU."""
import itertools
import json
import math
import re
from difflib import SequenceMatcher
from functools import lru_cache
from types import SimpleNamespace

import numpy as np
import onnxruntime as ort
import parselmouth as pm
from pypinyin import lazy_pinyin

from mandarin_numbers import FULLWIDTH, digit_reading, spoken_numbers
from sung_japanese import PhoneAligner


HAN = re.compile(r"[\u3400-\u9fff]")
LATIN = re.compile(r"[A-Za-z0-9]+")
# The Mandarin CTC vocabulary has no English phonemes or final /v/.
# Use one landmark for each sung English syllable. Fish receives the original text.
LATIN_SYLLABLES = {"rainie": ("lei", "ni"), "rainy": ("lei", "ni"), "love": ("la",),
                   "ready": ("lei", "di")}
# English letter names usually have one vowel nucleus, even when Mandarin
# spelling would introduce an extra vowel to carry the final consonant.
LETTER_NAMES = dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", (
    ("ei",), ("bi",), ("xi",), ("di",), ("yi",), ("ai",), ("ji",), ("ei",), ("ai",),
    ("jie",), ("ke",), ("ai",), ("ai", "mu"), ("en",), ("ou",), ("pi",), ("qiu",), ("a",),
    ("ai",), ("ti",), ("you",), ("wei",), ("da", "bu", "you"), ("ai",), ("wai",), ("zei",),
)))
FULLWIDTH_LATIN = str.maketrans(
    "ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ",
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
)
FOREIGN = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)*|[0-9]+")
LYRIC_TOKEN = re.compile(HAN.pattern + r"|[A-Za-z0-9]+(?:['’][A-Za-z]+)*")
INITIALS = re.compile(r"[bcdfghjklmnpqrstvwxyz]{2,}", re.I)


class ForeignSyllable(str):
    """A landmark with its exact spelling and optional Mandarin acoustic proxies."""

    def __new__(cls, syllable, lexeme, ordinal=0, alternatives=()):
        unit = super().__new__(cls, syllable)
        unit.lexeme = lexeme
        unit.ordinal = ordinal
        unit.alternatives = alternatives
        return unit


def foreign_syllables(token):
    if token.isascii() and token.isdigit():
        return lazy_pinyin(digit_reading(token))
    known = LATIN_SYLLABLES.get(token.casefold())
    if known:
        return known
    if token.isascii() and token.isalpha() and (len(token) == 1 or len(token) <= 3 and token.isupper()
                                                or INITIALS.fullmatch(token)):
        return tuple(ForeignSyllable(unit, ch, i, ("zhi", "ji") if ch == "J" else ())
                     for ch in token.upper() for i, unit in enumerate(LETTER_NAMES[ch]))
    # The Mandarin CTC has no English word phonemes. An independent reader
    # must hear this exact word and time it; arbitrary spelling is not a proxy.
    word = token.casefold().replace("’", "'")
    return (ForeignSyllable("@" + word, word),)


def normalized_words(words):
    return spoken_numbers(words.translate(FULLWIDTH_LATIN))


def lyric_tokens(words):
    # Translation preserves offsets. Fish uses the original characters.
    translated = words.translate(FULLWIDTH_LATIN).translate(FULLWIDTH)
    return list(LYRIC_TOKEN.finditer(translated))


def pause_reading(words, signal, rate, marks, *, gap_seconds=.40, silence_seconds=.19, quiet_drop_db=12.):
    """Add speaking pauses only where the guide has a sustained quiet gap between syllables."""
    tokens = lyric_tokens(words)
    counts = [len(heard_syllables(t.group())) for t in tokens]
    if not counts or not all(counts) or sum(counts) != len(marks):
        return words
    hop = max(1, round(.010 * rate))
    frames = signal[:len(signal)//hop*hop].reshape(-1, hop)
    levels = 10*np.log10((frames**2).mean(axis=1) + 1e-12)
    times = (np.arange(len(levels)) + .5) * hop / rate
    threshold = max(-45., np.percentile(levels, 85) - quiet_drop_db)
    inserts = []
    for token, following, gap in zip(tokens, tokens[1:], np.cumsum(counts)[:-1]):
        left, right = marks[gap - 1:gap + 1, 0]
        if right-left < gap_seconds:
            continue
        quiet = np.flatnonzero((times > left+.025) & (times < right-.012) & (levels < threshold))
        runs = np.split(quiet, np.flatnonzero(np.diff(quiet) > 4) + 1)
        if any(len(run) and (run[-1]-run[0]+1)*hop >= round(silence_seconds*rate) for run in runs):
            end = token.end()
            if not words[end:following.start()].strip():
                inserts.append(end)
    for end in reversed(inserts):
        words = words[:end] + "，" + words[end:]
    return words


def fallback_readings(words, marks, *, signal=None, rate=None):
    """Offer up to two clause breaks, using only the original words and guide timing."""
    tokens = lyric_tokens(words)
    if len(tokens) < 5:
        return []
    counts = [len(heard_syllables(t.group())) for t in tokens]
    if not all(counts) or sum(counts) != len(marks):
        return []
    offsets = np.cumsum(counts)
    ranked = []
    for i in range(2, len(tokens)-1):
        prev, curr = tokens[i-1], tokens[i]
        if words[prev.end():curr.start()].strip():
            continue
        n = offsets[i-1]
        gap = marks[n, 0]-marks[n-1, 0]
        # Give a predicate or a language change priority over a long held vowel.
        prefix = words[curr.start():]
        clause = prefix.startswith(("给", "让", "把", "被", "像", "却", "又", "也", "能", "一滴", "一直"))
        language_break = bool(HAN.fullmatch(prev.group()) and LATIN.fullmatch(curr.group()))
        if (LATIN.fullmatch(prev.group()) and LATIN.fullmatch(curr.group())
                or not (clause or language_break or gap >= .45)):
            continue
        ranked.append((clause, min(gap, .8), -abs(n-len(marks)/2), prev.end()))
    candidates = [words[:end]+"，"+words[end:] for *_, end in sorted(ranked, reverse=True)[:2]]
    if len(candidates) < 2 and signal is not None:
        # A rapid phrase can contain a physical rest too short for the first
        # take's pause rule. Try it only after the normal readings fail.
        shorter = pause_reading(words, signal, rate, marks, gap_seconds=.24, silence_seconds=.10, quiet_drop_db=10.)
        if shorter != words and shorter not in candidates:
            candidates.append(shorter)
    if len(candidates) < 2:
        # Existing commas are also phrasing hints. Change only the strongest
        # internal comma, leaving every sung word and its order intact.
        breaks = [(marks[n, 0]-marks[n-1, 0], tokens[i].end(), tokens[i+1].start())
                  for i, n in enumerate(offsets[:-1]) if words[tokens[i].end():tokens[i+1].start()].strip() in {"，", ","}]
        if breaks:
            _, left, right = max(breaks)
            candidates.append(words[:left]+"。"+words[right:])
    return candidates


@lru_cache(maxsize=1)
def verifier(folder):
    from faster_whisper import WhisperModel
    return WhisperModel(str(folder), device="cpu", compute_type="int8", cpu_threads=2,
                        local_files_only=True)


@lru_cache(maxsize=1)
def second_verifier(folder):
    model, tokens = folder / "model.int8.onnx", folder / "tokens.txt"
    if not model.is_file() or not tokens.is_file():
        return None
    try:
        import sherpa_onnx
    except ImportError:
        return None
    return sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(model), tokens=str(tokens), num_threads=1, language="zh", use_itn=False)


def heard_syllables(words):
    def foreign(chunk):
        units = []
        for token in FOREIGN.findall(chunk):
            units.extend(foreign_syllables(token))
        return units
    return lazy_pinyin(normalized_words(words), errors=foreign)


def acoustic_identity(unit):
    if isinstance(unit, ForeignSyllable):
        return unit.lexeme, unit.ordinal
    return unit


def lexical_identity(phones):
    return [unit.lexeme for unit in phones if isinstance(unit, ForeignSyllable) and unit.startswith("@")]


def foreign_word_landmarks(phones, words):
    """Locate exact foreign units from a blind transcript's word timestamps."""
    heard = []
    locations = []
    for word in words:
        units = heard_syllables(word.word)
        timings = [None] * len(units)
        starts = [i for i, unit in enumerate(units) if isinstance(unit, ForeignSyllable) and unit.ordinal == 0]
        span = word.end - word.start
        if starts and .06 * len(starts) <= span <= 3 and word.probability >= .45:
            # If ASR emits one word for an acronym, only its first onset is
            # directly located. More letter onsets require separate ASR words.
            i = starts[0]
            timings[i] = (word.start + min(.10, span * .29), word.probability)
        heard.extend(acoustic_identity(unit) for unit in units)
        locations.extend(timings)
    expected = [acoustic_identity(unit) for unit in phones]
    return {i: locations[j] for i, j in matched_positions(expected, heard) if locations[j] is not None}


def matched_positions(expected, heard):
    """Keep exact matches that agree when repeated syllables are aligned both ways."""
    def positions(left, right):
        matcher = SequenceMatcher(None, left, right, autojunk=False)
        return {(i+k, j+k) for i, j, size in matcher.get_matching_blocks() for k in range(size)}
    forward = positions(expected, heard)
    backward = positions(expected[::-1], heard[::-1])
    return sorted(forward & {(len(expected)-1-i, len(heard)-1-j) for i, j in backward})


def consensus_landmarks(phones, original, views, duration):
    """Combine stable blind token times with independently located CTC landmarks."""
    from sung_japanese import phone_errors
    if len(views) != 3:
        return None
    estimates = [[] for _ in phones]
    for heard, times in views:
        if (len(heard) != len(times) or phone_errors(phones, heard)["edits"] > .35*len(phones)
                or not np.isfinite(times).all() or np.any(np.diff(times) <= 0)):
            return None
        for i, j in matched_positions(phones, heard):
            estimates[i].append(times[j])
    trusted = {}
    for i, samples in enumerate(estimates):
        if len(samples) != len(views) or np.ptp(samples) > .10:
            continue
        when = float(np.median(samples))
        if 0 < when < duration:
            trusted[i] = when
    if len(trusted) < max(3, .60*len(phones)):
        return None
    # CTC marks and SenseVoice tokens use different points within a vowel.
    # Require overlapping independent anchors and retain the CTC time when supported.
    common = [i for i in trusted if original[i, 1] > .12]
    agree = [i for i in common if abs(original[i, 0]-trusted[i]) <= .20]
    if len(agree) < max(2, .2*len(phones)) or len(agree) < .70*len(common):
        return None
    marks = original.copy()
    for i, when in trusted.items():
        if original[i, 1] <= .12:
            # Three unconstrained decodes heard the same syllable here. A
            # conservative fitting weight retains the distinction from CTC peaks.
            marks[i] = when, .5
    anchors = np.flatnonzero(marks[:, 1] > .12)
    if np.any(np.diff(marks[anchors, 0]) <= .02):
        return None
    for a, b in zip(anchors, anchors[1:]):
        if np.any(np.diff(marks[a:b+1, 0]) <= 0):
            marks[a+1:b, 0] = np.linspace(marks[a, 0], marks[b, 0], b-a+1)[1:-1]
    if np.any(np.diff(marks[:, 0]) <= 0):
        return None
    return marks


def partial_syllable_landmarks(phones, original, views, duration, ctc_peaks):
    """Retain exactly heard lyric anchors when sung consonants obscure other words."""
    count = len(phones)
    # The natural recording and two distinct playback rates must agree on
    # count and positions. Ignore insertions instead of assigning them slots.
    usable = [(heard, times) for heard, times in views
              if len(heard) == len(times) == count and np.isfinite(times).all()
              and 0 < times[0] < times[-1] < duration and np.all(np.diff(times) > .04)
              and sum(x == y for x, y in zip(phones, heard)) >= count * .45]
    if len(usable) < 3:
        return None
    heard, times = zip(*usable)
    times = np.stack(times)
    median = np.median(times, axis=0)
    stable = np.ptp(times, axis=0) <= .10
    if stable.sum() < .80 * count:
        return None
    votes = (np.asarray(heard) == np.asarray(phones)).sum(axis=0)
    confirmed = stable & (votes >= max(3, math.ceil(len(usable) * .60)))
    positions = np.flatnonzero(confirmed)
    if (len(positions) < .50 * count or positions[0] > 1 or positions[-1] < count - 2
            or np.max(np.diff(positions)) > 4):
        return None
    # The first model must independently locate some of those exact syllables.
    common = (original[:, 1] > .12) & confirmed
    blind_only = (len(usable) >= 3 and confirmed.sum() >= .60*count and
        all(sum(x == y for x, y in zip(phones, heard[i])) >= .60*count
            for i in range(len(usable))))
    if ((common.sum() < 2 or np.max(abs(original[common, 0] - median[common])) > .16)
            and not blind_only):
        return None
    marks = original.copy()
    add = confirmed & (original[:, 1] <= .12)
    if not add.any():
        return None
    marks[add, 0] = median[add]
    # This weight is the observed fraction of blind views that heard the
    # target syllable here; all unsupported words keep their measured CTC score.
    marks[add, 1] = votes[add] / len(usable)
    # Some vowels have a reproducible beat even when neither model agrees on
    # their identity. Use a separate timing weight only if a blind CTC peak
    # independently corroborates the blind token time within the matched words.
    timed = np.zeros(count, dtype=bool)
    for i in range(positions[0]+1, positions[-1]):
        independent_token = stable[i] and len({heard[j][i] for j in range(len(usable))}) == 1
        if (not confirmed[i] and original[i, 1] <= .12 and stable[i]
                and ((len(ctc_peaks) and np.min(abs(ctc_peaks - median[i])) <= .13)
                     or independent_token)):
            marks[i, 0] = median[i]
            timed[i] = True
    if np.any(np.diff(marks[:, 0]) <= .015):
        return None
    return np.column_stack((marks, timed))


def estimated_landmarks(wave, rate, phones, begin, end, signal_start, template=None):
    """Place syllables inside an LRC line when acoustic word recognition fails.

    Each occurrence combines the LRC span with local energy onsets. A previous
    occurrence can guide interior syllables within these bounds. The third column
    marks these as timing-only estimates so callers can tune them while keeping
    the evidence distinction visible in their reports.
    """
    count = len(phones)
    if not count:
        return None
    duration = len(wave) / rate
    left = max(0., min(duration, begin-signal_start))
    right = max(left, min(duration, end-signal_start))
    minimum = max(.24, .055*count)
    if right-left < minimum:
        right = min(duration, left+minimum)
    if right-left < .12:
        return None

    hop = max(1, round(.005*rate))
    frames = wave[:len(wave)//hop*hop].reshape(-1, hop)
    energy = np.sqrt((frames**2).mean(axis=1))
    log_energy = np.log(energy+1e-7)
    onset = np.maximum(0., np.diff(log_energy, prepend=log_energy[0]))
    onset = np.convolve(onset, np.ones(3)/3., mode="same")
    times = (np.arange(len(energy))+.5)*hop/rate
    interval = (right-left)/count
    radius = min(.14, interval*.38)
    selected = []
    for index in range(count):
        expected = left+(index+.5)*interval
        nearby = np.flatnonzero((times >= max(left, expected-radius))
                                & (times <= min(right, expected+radius)))
        if not len(nearby):
            selected.append(expected)
            continue
        local = nearby
        score = onset[local]+.12*np.maximum(0., log_energy[local])
        score -= .55*np.abs(times[local]-expected)/max(radius, 1e-6)
        selected.append(float(times[local[np.argmax(score)]]))

    uniform = left+(np.arange(count)+.5)*interval
    estimated = .70*np.asarray(selected)+.30*uniform
    minimum_gap = min(.09, (right-left)/max(1, count*1.35))
    estimated[0] = max(left+.025, estimated[0])
    estimated[-1] = min(right-.025, estimated[-1])
    for index in range(1, count):
        estimated[index] = max(estimated[index], estimated[index-1]+minimum_gap)
    overflow = estimated[-1]-(right-.025)
    if overflow > 0:
        estimated -= overflow
    for index in range(count-2, -1, -1):
        estimated[index] = min(estimated[index], estimated[index+1]-minimum_gap)
    estimated[0] = max(left+.025, estimated[0])
    if np.any(np.diff(estimated) <= 0):
        return None
    # A syllable landmark is inside a vowel. Stretching the first and last
    # landmarks to the LRC boundaries would erase the pickup and release.
    if template is not None and count > 2:
        source = np.asarray(template, dtype=float)
        if (source.shape == (count,) and np.isfinite(source).all()
                and np.all(np.diff(source) > 0) and source[-1]-source[0] > .05):
            rhythm = (source-source[0])/(source[-1]-source[0])
            mapped = estimated[0] + rhythm*(estimated[-1]-estimated[0])
            # Reject a folded or crowded rhythm, and respect a local change of phrasing.
            if (np.all(np.diff(mapped) >= minimum_gap)
                    and np.max(np.abs(mapped-estimated)) <= min(.14, interval*.45)):
                estimated[1:-1] = mapped[1:-1]
    return np.column_stack((estimated, np.full(count, .18), np.ones(count)))



class MandarinAligner(PhoneAligner):
    def __init__(self, folder):
        # ASR predicts written characters. Sum the probabilities of homophones
        # before alignment: the sung melody replaces much of the lexical tone.
        chars = json.loads((folder / "vocab.json").read_text(encoding="utf8"))
        syllables = []
        for char, index in sorted(chars.items(), key=lambda item: item[1]):
            if index != len(syllables):
                raise ValueError("普通话模型词表索引不连续。")
            # 佛 is the model's only character for fó. Other fú characters
            # still support that reading in phrases such as 仿佛.
            if char == "佛":
                syllables.append("fo")
            else:
                syllables.append(lazy_pinyin(char)[0] if HAN.fullmatch(char) else "PAD")
        self.vocab = {s: i for i, s in enumerate(dict.fromkeys(syllables))}
        groups = np.array([self.vocab[s] for s in syllables])
        self.order = np.argsort(groups, kind="stable")
        self.starts = np.r_[0, np.flatnonzero(np.diff(groups[self.order])) + 1]
        self.reverse = {i: s for s, i in self.vocab.items()}
        opt = ort.SessionOptions()
        opt.intra_op_num_threads = 2
        opt.inter_op_num_threads = 1
        self.model = ort.InferenceSession(str(folder / "model_q4.onnx"), opt,
                                          providers=["CPUExecutionProvider"])
        self.verify_folder = folder.parent / "zh-whisper-base"

    @staticmethod
    def project_target(phones, heard, times, expected_start=None):
        """Select the target lyric from a wider recognition context."""
        count = len(phones)
        if len(times) != len(heard):
            return None
        if len(heard) == count:
            return (heard, times) if sum(a == b for a, b in zip(phones, heard)) >= .45*count else None
        if len(heard) < count:
            return None
        minimum = max(3, math.ceil(.60*count))
        candidates = []
        for start in range(len(heard)-count+1):
            part = heard[start:start+count]
            exact = sum(a == b for a, b in zip(phones, part))
            if exact < minimum:
                continue
            distance = abs(float(times[start])-expected_start) if expected_start is not None else 0.
            candidates.append((exact, -distance, start, part, times[start:start+count]))
        if not candidates:
            return None
        _, _, start, part, selected = max(candidates, key=lambda item: (item[0], item[1]))
        return part, selected

    def blind_landmarks(self, wave, rate, phones, original, expected_start=None):
        duration = len(wave)/rate
        if not 4 <= len(phones) <= 30 or not .8 <= duration <= 15:
            return None
        recognizer = second_verifier(self.verify_folder.parent / "zh-sensevoice")
        if recognizer is None:
            return None
        views = []
        rates = [(1., 0.), (.94, 0.), (1., .24), (1.06, .12)]
        if len(phones) >= 4 and duration <= 15:
            # Short context recoveries also need a third independent decoding.
            rates.extend(((1.14, .06), (.96, .06), (1.10, .12)))
        for scale, pad in rates:
            signal = pm.Sound(wave, round(rate*scale)).resample(16000).values[0].astype(np.float32)
            stream = recognizer.create_stream()
            stream.accept_waveform(16000, np.pad(signal, round(pad*16000)))
            recognizer.decode_stream(stream)
            tokens = list(stream.result.tokens)
            if not tokens or not all(HAN.fullmatch(t) for t in tokens):
                continue
            heard = heard_syllables("".join(tokens))
            times = (np.array(stream.result.timestamps)-pad)*scale
            projected = self.project_target(phones, heard, times, expected_start)
            if projected is None:
                continue
            views.append(projected)
            if 3 <= len(views) <= 4:
                # Prefer the unchanged and slower versions. A faster distinct
                # view can replace the slower one when the latter loses words.
                selected = (views[0], views[-2], views[-1])
                combined = consensus_landmarks(phones, original, selected, duration)
                if combined is not None:
                    return combined
        if len(views) < 3:
            return None
        # Blind CTC emits one peak for each nonblank run, irrespective of
        # which word the lyric expects. Only those onsets can confirm a beat.
        post = self.posterior(wave, rate)
        labels = post.argmax(axis=1)
        peaks = []
        for run in np.split(np.arange(len(post)), np.flatnonzero(np.diff(labels)) + 1):
            token = labels[run[0]]
            if token != self.vocab["PAD"]:
                frame = run[np.argmax(post[run, token])]
                peaks.append(-.2 + .0125 + .02*frame)
        peaks = np.asarray(peaks)
        initial = partial_syllable_landmarks(phones, original, views, duration, peaks)
        return initial

    def corroborate_timing(self, wave, rate, phones, post, original):
        """Recover weak sung-syllable landmarks from two independent rate views."""
        from sung_japanese import phone_errors
        count = len(phones)
        if not 6 <= count <= 30 or not 1.0 <= len(wave)/rate <= 12:
            return None
        views = []
        for scale in (1.12, 1.20):
            scores = self.posterior(wave, round(rate * scale))
            try:
                marks = self.align(scores, phones)
            except ValueError:
                return None
            marks[:, 0] *= scale
            if ((marks[:, 1] > .12).sum() < .50*count or marks[0, 0] < 0
                    or marks[-1, 0] > len(wave)/rate):
                return None
            edits = phone_errors(phones, self.decoded(scores))["edits"]
            views.append((edits, scale, scores, marks))
        edits, scale, scores, chosen = min(views, key=lambda view: view[0])
        common = (views[0][3][:, 1] > .12) & (views[1][3][:, 1] > .12)
        original_common = (original[:, 1] > .12) & (chosen[:, 1] > .12)
        if (edits > .55*count or common.sum() < .40*count
                or np.max(abs(views[0][3][common, 0]-views[1][3][common, 0])) > .065
                or original_common.sum() < .30*count
                or np.max(abs(original[original_common, 0]-chosen[original_common, 0])) > .065):
            return None
        times = -.2 + .0125 + .02*np.arange(len(post))
        frames = np.rint((times/scale + .2 - .0125)/.02).astype(int)
        return scores[np.clip(frames, 0, len(scores)-1)], chosen

    def verify_singing(self, wave, rate, expected):
        from sung_japanese import phone_errors
        signal = pm.Sound(wave, rate).resample(16000).values[0].astype(np.float32)
        segments, _ = verifier(self.verify_folder).transcribe(
            signal, language="zh", beam_size=2, temperature=0, condition_on_previous_text=False)
        words = "".join(seg.text for seg in segments)
        # The verifier never receives the lyrics. Ignore punctuation, compare
        # homophones, and count unrecognized foreign words as mismatches.
        target = [acoustic_identity(unit) for unit in expected]
        heard = heard_syllables(words)
        primary = phone_errors(target, [acoustic_identity(unit) for unit in heard])
        lexical = lexical_identity(expected)
        if lexical and lexical != lexical_identity(heard):
            raise ValueError("重合成人声的外语词未通过独立听辨。")
        count = len(expected)
        if (count >= 5 and primary["edits"] > .25*count
                or count == 4 and primary["edits"] > 0):
            recognizer = second_verifier(self.verify_folder.parent / "zh-sensevoice")
            if recognizer is not None:
                stream = recognizer.create_stream()
                stream.accept_waveform(16000, signal)
                recognizer.decode_stream(stream)
                heard = [acoustic_identity(unit) for unit in heard_syllables(stream.result.text)]
                other = phone_errors(target, heard)
                if other["edits"] <= .25*count:
                    # Require the same token positions to survive three blind decodes.
                    common = set(matched_positions(target, heard))
                    trials = [other]
                    for scale in (.94, 1.06):
                        audio = pm.Sound(wave, round(rate*scale)).resample(16000).values[0]
                        stream = recognizer.create_stream()
                        stream.accept_waveform(16000, audio.astype(np.float32))
                        recognizer.decode_stream(stream)
                        heard = [acoustic_identity(unit) for unit in heard_syllables(stream.result.text)]
                        trials.append(phone_errors(target, heard))
                        common.intersection_update(matched_positions(target, heard))
                    worst = max(trials, key=lambda trial: trial["edits"])
                    if worst["edits"] <= .25*count and len(common) >= .75*count:
                        return dict(worst, verifier="sensevoice_consensus", whisper_edits=primary["edits"],
                                    rate_edits=[trial["edits"] for trial in trials])
        return primary

    def verify_high_register(self, wave, rate, expected):
        """Recheck a sung short line in a lower register without changing the render."""
        from parselmouth.praat import call, run

        if lexical_identity(expected):
            return False
        sense = second_verifier(self.verify_folder.parent / "zh-sensevoice")
        if sense is None:
            return False
        target = [acoustic_identity(unit) for unit in expected]
        sound = pm.Sound(np.asarray(wave, dtype=np.float32), rate)

        def lower_pitch(ratio):
            manipulation = call(sound, "To Manipulation", .005, 100, 850)
            tier = call(manipulation, "Extract pitch tier")
            call(tier, "Multiply frequencies", 0, sound.duration, ratio)
            call([tier, manipulation], "Replace pitch tier")
            run("random_initializeWithSeedUnsafelyButPredictably (1)")
            return call(manipulation, "Get resynthesis (overlap-add)").values[0]

        def exact(text):
            return [acoustic_identity(unit) for unit in heard_syllables(text)] == target

        try:
            normalized = lower_pitch(.5)
            for speed in (1., .94, 1.06):
                audio = pm.Sound(normalized, round(rate*speed)).resample(16000).values[0]
                stream = sense.create_stream()
                stream.accept_waveform(16000, audio.astype(np.float32))
                sense.decode_stream(stream)
                if not exact(stream.result.text):
                    return False
            whisper = verifier(self.verify_folder)
            # The verification copy never enters the mix. A nearby ratio
            # limits sensitivity to a pitch period landing on an ASR frame edge.
            for ratio in (.5, .49):
                candidate = normalized if ratio == .5 else lower_pitch(ratio)
                audio = pm.Sound(candidate, rate).resample(16000).values[0].astype(np.float32)
                segments, _ = whisper.transcribe(
                    audio, language="zh", beam_size=2, temperature=0, condition_on_previous_text=False)
                if exact("".join(segment.text for segment in segments)):
                    return True
            return False
        except pm.PraatError:
            return False

    def sequence(self, words):
        words = normalized_words(words)
        seq = heard_syllables(words) if FOREIGN.search(words) else lazy_pinyin("".join(HAN.findall(words)))
        if not seq or any(s not in self.vocab and not isinstance(s, ForeignSyllable) for s in seq):
            raise ValueError("歌词包含普通话模型无法对齐的音节。")
        return seq

    def align(self, post, phones, origin=0.):
        columns = []
        vocab = self.vocab.copy()
        labels = []
        for unit in phones:
            alternatives = getattr(unit, "alternatives", ())
            if not alternatives and unit in self.vocab:
                labels.append(unit)
                continue
            label = (str(unit), alternatives)
            if label not in vocab:
                indices = [self.vocab[s] for s in (unit, *alternatives) if s in self.vocab]
                vocab[label] = post.shape[1] + len(columns)
                # Placeholder permits the CTC path to cross an unknown word.
                # It never supplies a usable timing/confidence measurement.
                columns.append(post[:, indices].max(axis=1) if indices else np.full(len(post), -28.))
            labels.append(label)
        if not columns:
            return super().align(post, phones, origin)
        return PhoneAligner.align(SimpleNamespace(vocab=vocab), np.column_stack((post, *columns)), labels, origin)

    def align_speech(self, wave, rate, phones, post):
        return self._align_foreign(wave, rate, phones, post, "念词")

    def align_guide(self, wave, rate, phones, post):
        return self._align_foreign(wave, rate, phones, post, "原唱", lexical_only=True)

    def _align_foreign(self, wave, rate, phones, post, stage, *, lexical_only=False):
        marks = self.align(post, phones)
        eligible = np.array([isinstance(unit, ForeignSyllable) and unit.ordinal == 0
                             and (not lexical_only or unit.startswith("@")) for unit in phones])
        if not (eligible & (marks[:, 1] <= .12)).any():
            return marks
        signal = pm.Sound(wave, rate).resample(16000).values[0].astype(np.float32)
        segments, _ = verifier(self.verify_folder).transcribe(
            signal, language="zh", beam_size=2, temperature=0, condition_on_previous_text=False,
            word_timestamps=True)
        observed = foreign_word_landmarks(phones, (word for segment in segments for word in segment.words))
        trusted = dict((i, float(marks[i, 0])) for i in np.flatnonzero(marks[:, 1] > .12))
        for i, (when, certainty) in observed.items():
            if not eligible[i] or i in trusted or not 0 < when < len(signal)/16000:
                continue
            left = max((trusted[j] for j in trusted if j < i), default=0.)
            right = min((trusted[j] for j in trusted if j > i), default=len(signal)/16000)
            if left+.02 < when < right-.02:
                trusted[i] = when
                marks[i] = when, min(.60, certainty)
        missing = [unit.lexeme for i, unit in enumerate(phones) if isinstance(unit, ForeignSyllable)
                   and unit.startswith("@") and i not in trusted]
        if missing:
            raise ValueError(f"{stage}未能独立确认外语词及其时间：{'、'.join(missing)}。")
        # Interpolated marks preserve ordering, but carry no measured support.
        if np.any(np.diff(marks[:, 0]) <= 0):
            anchors = [-1, *sorted(trusted), len(marks)]
            for first, last in zip(anchors, anchors[1:]):
                if last - first <= 1:
                    continue
                lo, hi = max(0, first), min(len(marks) - 1, last)
                if np.any(np.diff(marks[lo:hi+1, 0]) <= 0):
                    start = trusted.get(first, 0.)
                    end = trusted.get(last, len(signal)/16000)
                    marks[first+1:last, 0] = np.linspace(start, end, last-first+1)[1:-1]
        return marks

    def posterior(self, audio, rate):
        wave = pm.Sound(audio, rate).resample(16000).values[0].astype(np.float32)
        wave = np.pad(wave, (3200, 3200))
        wave = (wave - wave.mean()) / np.sqrt(wave.var() + 1e-7)
        logits = self.model.run(None, {"input_values": wave[None]})[0][0]
        probs = np.exp(logits - logits.max(axis=1, keepdims=True))
        totals = np.add.reduceat(probs[:, self.order], self.starts, axis=1)
        return np.log(np.maximum(totals / totals.sum(axis=1, keepdims=True), 1e-30))

    def decoded(self, post, begin=0, end=None):
        return [self.reverse[i] for i, _ in itertools.groupby(post[begin:end].argmax(axis=1))
                if i != self.vocab["PAD"]]
