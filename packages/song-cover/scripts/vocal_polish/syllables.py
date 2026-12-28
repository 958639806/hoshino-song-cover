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
