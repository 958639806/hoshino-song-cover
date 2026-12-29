"""Offline syllable evidence. No lyrics, time codes or account are required."""

from dataclasses import dataclass
from itertools import groupby
import json
import re

import numpy as np
import parselmouth as pm

from .media import FS

FRAME = 0.02
PADDING = 0.20
STEP = 9.6
CONTEXT = 1.2


def inference_windows(length, step=STEP, context=CONTEXT):
    """Yield each output interval and its entire acoustic input, in samples."""
    window, pad = round(step * FS), round(context * FS)
    if window < 1 or context < 0:
        raise ValueError("无效的分析窗口。")
    for lo in range(0, length, window):
        hi = min(length, lo + window)
        yield lo, hi, max(0, lo - pad), min(length, hi + pad)


@dataclass(frozen=True)
class Mark:
    phone: str
    time: float
    confidence: float


@dataclass
class Post:
    time: np.ndarray
    prob: np.ndarray
    tokens: tuple
    layout: tuple = ()

    def peaks(self, floor=0.07):
        ids = np.argmax(self.prob, axis=1)
        ret = []
        for index, g in groupby(range(len(ids)), key=lambda k: ids[k]):
            if index == 0:
                continue
            j = max(g, key=lambda k: self.prob[k, index])
            p = float(self.prob[j, index])
            if p >= floor:
                ret.append(Mark(self.tokens[index], float(self.time[j]), p))
        return ret

    def best(self, phone, lo, hi):
        if phone not in self.tokens:
            return None
        a, b = np.searchsorted(self.time, [lo, hi])
        if b <= a:
            return None
        prob = self.prob[a:b, self.tokens.index(phone)]
        i = int(prob.argmax())
        return Mark(phone, float(self.time[a + i]), float(prob[i]))


class Reader:
    """Predict a phonetic posterior by adding CTC probability for homophones."""

    def __init__(self, folder, threads=2):
        import onnxruntime as ort
        from pypinyin import lazy_pinyin

        options = ort.SessionOptions()
        options.intra_op_num_threads = int(threads)
        options.inter_op_num_threads = 1
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        options.enable_mem_pattern = False
        options.enable_cpu_mem_arena = False
        options.log_severity_level = 3
        symbols = json.loads((folder / "vocab.json").read_bytes())
        codes = {"": 0}
        ids = []
        for ch, i in sorted(symbols.items(), key=lambda item: item[1]):
            if len(ids) != i:
                raise ValueError("本地词表序号无效。")
            phone = lazy_pinyin(ch)[0] if re.fullmatch(r"[\u3400-\u9fff]", ch) else ""
            ids.append(codes.setdefault(phone, len(codes)))
        group = np.array(ids)
        self.tokens = tuple(codes)
        self.order = np.argsort(group, kind="stable")
        self.starts = np.r_[0, np.flatnonzero(np.diff(group[self.order])) + 1]
        self.model = ort.InferenceSession(
            str(folder / "model_q4.onnx"), sess_options=options, providers=["CPUExecutionProvider"]
        )
        self.memo = {}
        self.input_name = self.model.get_inputs()[0].name

    def block(self, audio):
        if audio.size == 0 or np.max(abs(audio)) < 1.0e-6:
            return np.empty((0, len(self.tokens)), dtype="f4")
        wave = pm.Sound(audio, FS).resample(16000).values[0].astype(np.float32)
        wave = np.pad(wave, (3200, 3200))
        wave = (wave - wave.mean()) / np.sqrt(wave.var() + 1.0e-7)
        out = self.model.run(None, {self.input_name: wave[None]})[0][0]
        if out.ndim != 2 or out.shape[1] != len(self.order):
            raise ValueError("声学模型与词表不匹配。")
        probs = np.exp(out - out.max(axis=1, keepdims=True))
        sums = np.add.reduceat(probs[:, self.order], self.starts, axis=1)
        return sums / sums.sum(axis=1, keepdims=True)

    def infer(self, audio, step=STEP, context=CONTEXT, *, volatile=False, reuse=()):
        layout = (len(audio), step, context)
        key = (id(audio), step, context)
        if not volatile and key in self.memo:
            return self.memo[key][1]
        spans = []
        posts = []
        # Only the current review supplies these immutable waveform/posterior
        # pairs. A change even in the padding requires a new model evaluation.
        sources = [(x, p) for x, p in reuse if p.layout == layout and p.tokens is self.tokens]
        for lo, hi, a, b in inference_windows(len(audio), step, context):
            for previous, known in sources:
                if np.array_equal(audio[a:b], previous[a:b]):
                    i, j = np.searchsorted(known.time, [lo / FS, hi / FS])
                    spans.append(known.time[i:j])
                    posts.append(known.prob[i:j])
                    break
            else:
                post = self.block(audio[a:b])
                time = a / FS - PADDING + 0.0125 + FRAME * np.arange(len(post))
                mask = (time >= lo / FS) & (time < hi / FS)
                spans.append(time[mask])
                posts.append(post[mask])
        result = Post(np.concatenate(spans), np.concatenate(posts), self.tokens, layout)
        if not volatile:
            if len(self.memo) >= 4:
                self.memo.pop(next(iter(self.memo)))
            self.memo[key] = (audio, result)
        return result


class JapaneseReview:
    """Compare the approved and finished performance on identical sentence windows."""

    def __init__(self, folder, targets):
        self.lines = []
        if not folder or not targets:
            return
        from pathlib import Path
        from sung_japanese import PhoneAligner

        self.reader = PhoneAligner(Path(folder))
        for begin, end, phones in targets:
            if (0.3 <= end - begin <= 12 and 3 <= len(phones) <= 160
                    and all(p in self.reader.vocab for p in phones)):
                self.lines.append((round(begin * FS), round(end * FS), phones))

    def window(self, lo, hi, start, stop):
        return [(a - lo, b - lo, phones) for a, b, phones in self.lines
                if lo <= a < b <= hi and a < stop and b > start]

    def score(self, audio, phones):
        from sung_japanese import phone_errors

        post = self.reader.posterior(audio, FS)
        # The existing phone model pads 200 ms on either side. Do not give
        # credit for a neighbouring sound outside the actual line.
        t = np.arange(len(post)) * 0.02 + 0.0125 - 0.2
        post = post[(t >= 0) & (t < len(audio) / FS)]
        decoded = self.reader.decoded(post)
        match = phone_errors(phones, decoded)
        try:
            marks = self.reader.align(post, phones, origin=0.2)
            support = int((marks[:, 1] > 0.12).sum())
        except ValueError:
            marks, support = (), 0
        return match["exact"], match["edits"], support, tuple(map(tuple, marks))

    def check(self, previous, proposed, rows, edits, *, alternate, new_breaks=None):
        """Check every changed line, including neighbours affected by blends."""
        from hashlib import sha256
        from .process import restore_words

        cache = {}

        def score(y, a, b, phones):
            key = (a, b, tuple(phones), sha256(y[a:b].tobytes()).digest())
            if key not in cache:
                cache[key] = self.score(y[a:b], phones)
            return cache[key]

        def degraded(y):
            losing = []
            for a, b, phones in rows:
                if np.array_equal(previous[a:b], y[a:b]):
                    continue
                old = score(previous, a, b, phones)
                new = score(y, a, b, phones)
                if new[0] < old[0] or new[1] > old[1] or new[2] + 1 < old[2]:
                    losing.append((a, b))
            return losing

        risks = degraded(proposed)
        info = dict(checked=len(rows), initial=len(risks), protected=0)
        if not risks:
            return proposed, info

        # Retain the intonation pass alone where full processing lost phones.
        # Evaluate the actual splice even if it equals a known bad proposal.
        light = alternate()
        focus = []
        for a, b, phones in rows:
            if (a, b) not in risks:
                continue
            old = score(previous, a, b, phones)
            new = score(proposed, a, b, phones)
            if len(old) < 4 or len(new) < 4:
                continue
            for (t, confidence), (other, updated) in zip(old[3], new[3]):
                if confidence < 0.40 or updated > min(0.5, confidence * 0.58):
                    continue
                # Preserve the attack and release of the uncertain phone, not
                # a distant neighbouring word reached by a poor alignment.
                t1 = other if abs(other - t) < 0.110 else t
                start = max(a, a + round((min(t, t1) - 0.08) * FS))
                end = min(b, a + round((max(t, t1) + 0.12) * FS))
                focus.append((start, end))
        result = proposed
        if focus:
            result, spans = restore_words(light, proposed, (), edits, contexts=focus)
            risks = degraded(result)
            info["local_regions"] = len(spans)
        if risks:
            result, _ = restore_words(light, result, (), edits, contexts=risks)
        protected = set()
        for _ in range(2):
            failed = degraded(result)
            jumps = new_breaks(result) if new_breaks else []
            if not (failed or jumps):
                return result, info
            protected.update(failed)
            info["protected"] = len(protected)
            info["boundary_repairs"] = info.get("boundary_repairs", 0) + len(jumps)
            result, _ = restore_words(previous, result, jumps, edits, contexts=failed)
        if degraded(result) or (new_breaks and new_breaks(result)):
            info["rejected"] = True
            return previous, info
        return result, info
