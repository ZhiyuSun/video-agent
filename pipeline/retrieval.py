"""在句子边界建立滑动窗口，并融合词法和语义检索的排名。"""

import hashlib
import io
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from zipfile import BadZipFile

import jieba
import numpy as np
from numpy.typing import NDArray
from rank_bm25 import BM25Okapi

from pipeline.transcript import Transcript, TranscriptSegment
from toolkit.artifacts import write_atomic
from toolkit.cache import CACHE_ROOT, cache_key

EMBEDDING_MODEL = "BAAI/bge-small-zh-v1.5"
# fastembed 0.9.1 对此 BGE 模型沿用基类 query_embed，基类不会加指令。
QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："
WINDOW_SECONDS = 40
STEP_SECONDS = 20
RRF_K = 60
ROUTE_LIMIT = 20
TOP_K = 3


class Embedder(Protocol):
    def passage_embed(self, documents: Iterable[str]) -> Iterable[NDArray]: ...
    def query_embed(self, query: str) -> Iterable[NDArray]: ...


def load_embedder() -> Embedder:
    from fastembed import TextEmbedding

    return TextEmbedding(model_name=EMBEDDING_MODEL, cache_dir=str(CACHE_ROOT / "embedding-models"), threads=4)


@dataclass(frozen=True)
class Passage:
    first_id: int
    last_id: int
    start: float
    end: float
    text: str


def make_passages(segments: Sequence[TranscriptSegment]) -> list[Passage]:
    starts = [segment.start for segment in segments]
    ends = [segment.end for segment in segments]
    passages = []
    first = 0
    while first < len(segments):
        origin = starts[first]
        # 长句单独成段。切点始终在句子之间，静音时直接跳到下一句。
        stop = max(first + 1, bisect_right(ends, origin + WINDOW_SECONDS, lo=first))
        passages.append(Passage(first, stop - 1, origin, ends[stop - 1],
                                " ".join(segment.text for segment in segments[first:stop])))
        if stop == len(segments):
            break
        first = min(stop, bisect_left(starts, origin + STEP_SECONDS, lo=first + 1))
    return passages


def _words(text: str) -> list[str]:
    return [word for word in jieba.lcut(text.casefold()) if any(char.isalnum() for char in word)]


def _normalize(vectors: NDArray) -> NDArray:
    if vectors.ndim != 2 or not vectors.shape[1] or not np.isfinite(vectors).all():
        raise ValueError("向量必须是维度一致的有限数值")
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    if np.any(norms == 0):
        raise ValueError("不能用零向量计算余弦相似度")
    return vectors / norms


def _passage_vectors(
    transcript: Transcript, passages: list[Passage], embedder: Embedder, cache_root: Path,
) -> tuple[NDArray, bool]:
    key = cache_key({
        "audio_sha256": transcript.audio_sha256, "model": EMBEDDING_MODEL,
        "window": WINDOW_SECONDS, "step": STEP_SECONDS, "index_revision": 1,
        # 同一音轨可能有改过的转写，旧向量必须与旧字幕一起作废。
        "transcript_sha256": hashlib.sha256(transcript.model_dump_json().encode("utf-8")).hexdigest(),
    })
    path = cache_root / f"{key}.npy"
    try:
        raw = np.load(io.BytesIO(path.read_bytes()), allow_pickle=False)
        if isinstance(raw, np.ndarray) and raw.shape[0] == len(passages):
            return _normalize(raw), True
    except (FileNotFoundError, ValueError, EOFError, BadZipFile, IndexError, TypeError):
        pass
    vectors = np.asarray(list(embedder.passage_embed(item.text for item in passages)), dtype=np.float32)
    if vectors.shape[0] != len(passages):
        raise ValueError("段落向量数量与索引不一致")
    vectors = _normalize(vectors)
    buffer = io.BytesIO()
    np.save(buffer, vectors, allow_pickle=False)
    cache_root.mkdir(parents=True, exist_ok=True)
    write_atomic(path, buffer.getvalue())
    return vectors, False


def fuse_ranks(*routes: Sequence[int], k: int = RRF_K) -> list[int]:
    scores: Counter[int] = Counter()
    for route in routes:
        for rank, index in enumerate(route, start=1):
            scores[index] += 1 / (k + rank)
    return sorted(scores, key=lambda index: (-scores[index], index))


@dataclass(frozen=True)
class SearchResults:
    bm25: list[Passage]
    vector: list[Passage]
    hybrid: list[Passage]


class RetrievalIndex:
    def __init__(
        self, transcript: Transcript, embedder: Embedder, *, cache_root: Path = CACHE_ROOT / "retrieval",
    ) -> None:
        self.embedder = embedder
        self.passages = make_passages(transcript.segments)
        self.cache_hit = False
        self.bm25 = None
        if self.passages:
            self.vectors, self.cache_hit = _passage_vectors(transcript, self.passages, embedder, cache_root)
            documents = [_words(passage.text) for passage in self.passages]
            if any(documents):
                self.bm25 = BM25Okapi(documents)

    def search(self, query: str) -> SearchResults:
        if not query.strip():
            raise ValueError("查询主题不能为空")
        if not self.passages:
            return SearchResults([], [], [])
        sparse = []
        words = _words(query)
        if self.bm25 and words:
            scores = self.bm25.get_scores(words)
            terms = set(words)
            matched = [index for index, counts in enumerate(self.bm25.doc_freqs) if not terms.isdisjoint(counts)]
            sparse = sorted(matched, key=lambda index: (-scores[index], index))[:ROUTE_LIMIT]
        query_vectors = _normalize(np.asarray(list(self.embedder.query_embed(QUERY_PREFIX + query)), dtype=np.float32))
        if query_vectors.shape != (1, self.vectors.shape[1]):
            raise ValueError("查询向量维度与段落向量维度不一致")
        similarities = self.vectors @ query_vectors[0]
        dense = np.argsort(-similarities, kind="stable")[:ROUTE_LIMIT].tolist()
        hybrid = fuse_ranks(sparse, dense)
        return SearchResults(*([self.passages[index] for index in route[:TOP_K]]
                               for route in (sparse, dense, hybrid)))
