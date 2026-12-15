"""短文本相似度：字符 n-gram（1–2 字）TF-IDF 余弦，纯 Python，不依赖外部服务和分词。

对账（reconcile.py）和合并草稿（bootstrap.py）共用。台账标题一般几个到几十个字，按字切最稳；IDF 只在同一个
Index 里算，条目少时接近普通的 n-gram 余弦。分数 0–1：同一句话为 1，没有共同的字为 0。
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Hashable, Iterable
from typing import NamedTuple

_NOISE = re.compile(r"[\W_]+")
_SIZES = (1, 2)


class Hit(NamedTuple):
    key: Hashable
    score: float


def grams(text: str) -> Counter:
    text = _NOISE.sub("", unicodedata.normalize("NFKC", str(text or "")).casefold())
    return Counter(text[i:i + size] for size in _SIZES for i in range(len(text) - size + 1))


class Index:
    """一批 (键, 文本)；``nearest`` 按相似度从高到低给出最像的几条。"""

    def __init__(self, entries: Iterable[tuple[Hashable, str]]):
        counts = [(key, grams(text)) for key, text in entries]
        counts = [(key, count) for key, count in counts if count]
        self._total = len(counts)
        self._seen = Counter(gram for _, count in counts for gram in count)
        self._rows = [(key, *self._weigh(count)) for key, count in counts]

    def _weigh(self, count: Counter) -> tuple[dict[str, float], float]:
        # 加 1 平滑：只有一条时也有权重，到处都有的字词权重低
        weights = {gram: (1 + math.log(number)) * (math.log((1 + self._total) / (1 + self._seen[gram])) + 1)
                   for gram, number in count.items()}
        return weights, math.sqrt(sum(value * value for value in weights.values()))

    def nearest(self, text: str, k: int = 3) -> list[Hit]:
        weights, norm = self._weigh(grams(text))
        hits = []
        for key, other, other_norm in self._rows:
            small, large = (weights, other) if len(weights) < len(other) else (other, weights)
            dot = sum(value * large.get(gram, 0.0) for gram, value in small.items())
            if dot:
                hits.append(Hit(key, round(dot / (norm * other_norm), 4)))
        return sorted(hits, key=lambda hit: -hit.score)[:k]


def ratio(a: str, b: str) -> float:
    """两段文本的相似度。"""
    hits = Index([(0, a)]).nearest(b, 1)
    return hits[0].score if hits else 0.0
