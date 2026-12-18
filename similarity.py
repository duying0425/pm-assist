"""短文本相似度：字符 n-gram（1–2 字）TF-IDF 余弦，纯 Python，不依赖外部服务和分词。

对账（reconcile.py）、合并草稿（bootstrap.py）、洗盘找重复（reports.py）和待审卡上的「可能重复」提示
（ledger 各目标的 similar）共用。台账标题一般几个到几十个字，按字切最稳；IDF 只在同一个 Index 里算，条目少时
接近普通的 n-gram 余弦。分数 0–1：同一句话为 1，没有共同的字为 0。

「多像算同一件」「多像要核对」两个阈值也在这里声明（后台「资料吸收」组），各处判断重复用同一套口径：
- ``alike``：几乎一样，且字母数字也一样（A 样和 B 样不算）。
- ``closest``：一批里和它最像、且字母数字不冲突的一条，带分数和是否 alike。
- ``groups``：一批条目里互相像的分成组，给洗盘列「疑似重复」。
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Hashable, Iterable
from typing import NamedTuple

import settings

SAME = settings.define(
    "reconcile_same", group="资料吸收", label="对账：多像算同一件", kind="float", default=0.85, minimum=0.6, maximum=1,
    description="新提的待办、事项和已有条目的标题相似度到这个值就算同一件事，不再新增。基线建档和洗盘使用，"
                "待审卡上的「可能重复」提示也按它。")
NEAR = settings.define(
    "reconcile_near", group="资料吸收", label="对账：多像要核对", kind="float", default=0.55, minimum=0.3, maximum=0.95,
    description="相似度在这个值和「算同一件」之间的，交给模型判断是新的、并入已有还是重复；洗盘也按它列出疑似重复的条目。")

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


# ── 判断重复的共同口径 ─────────────────────────────────────────

_MARK = re.compile(r"[a-z0-9]+")


def marks(text: str) -> set[str]:
    """一句话里的字母数字（批次、型号、编号），比较时它们要对得上。"""
    return set(_MARK.findall(unicodedata.normalize("NFKC", str(text or "")).casefold()))


def compatible(one: str, other: str) -> bool:
    """字母数字不冲突：一样，或一边的包含另一边（「BSP」和「719 BSP」）。A 样和 B 样冲突。"""
    a, b = marks(one), marks(other)
    return a <= b or b <= a


def alike(one: str, other: str) -> bool:
    """两句话说的是同一件事：几乎一样，且里面的字母、数字也一样（A 样和 B 样不算）。"""
    return marks(one) == marks(other) and ratio(one, other) >= SAME.get()


class Near(NamedTuple):
    key: Hashable
    score: float
    same: bool      # alike：可以当同一件


def closest(text: str, entries: Iterable[tuple[Hashable, str]], *, floor: float | None = None) -> Near | None:
    """entries 里和 text 最像、相似度不低于 floor（默认 NEAR）、字母数字不冲突的一条；没有时为 None。"""
    entries = list(entries)
    titles = dict(entries)
    floor = NEAR.get() if floor is None else floor
    for hit in Index(entries).nearest(text, 5):
        if hit.score < floor:
            break
        other = titles[hit.key]
        if compatible(text, other):
            return Near(hit.key, hit.score, alike(text, other))
    return None


def groups(entries: Iterable[tuple[Hashable, str]], *, floor: float | None = None) -> list[list[Hashable]]:
    """互相像（相似度不低于 floor、字母数字不冲突）的条目连成组，只返回两条以上的组；组内和组间按原顺序。"""
    entries = list(entries)
    titles = dict(entries)
    floor = NEAR.get() if floor is None else floor
    index = Index(entries)
    parent = {key: key for key, _ in entries}

    def root(key):
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    for key, title in entries:
        for hit in index.nearest(title, 6):
            if hit.score < floor:
                break
            if hit.key != key and compatible(title, titles[hit.key]):
                parent[root(hit.key)] = root(key)
    found: dict[Hashable, list[Hashable]] = {}
    for key, _ in entries:
        if key in titles:
            found.setdefault(root(key), []).append(key)
    return [members for members in found.values() if len(members) > 1]
