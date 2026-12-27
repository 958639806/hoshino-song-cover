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

    def infer(self, audio, step=9.6, context=1.2, *, volatile=False):
        if not volatile:
            for cached, result in self.memo.values():
                if audio is cached:
                    return result
        if step <= 0 or context < 0:
            raise ValueError("无效的分析窗口。")
        spans = []
        posts = []
        window = round(step * FS)
        pad = round(context * FS)
        for lo in range(0, len(audio), window):
            hi = min(lo + window, len(audio))
            a = max(0, lo - pad)
            b = min(len(audio), hi + pad)
            post = self.block(audio[a:b])
            time = a / FS - PADDING + 0.0125 + FRAME * np.arange(len(post))
            mask = (time >= lo / FS) & (time < hi / FS)
            spans.append(time[mask])
            posts.append(post[mask])
        result = Post(np.concatenate(spans), np.concatenate(posts), self.tokens)
        if not volatile:
            if len(self.memo) >= 4:
                self.memo.pop(next(iter(self.memo)))
            self.memo[id(audio)] = (audio, result)
        return result
