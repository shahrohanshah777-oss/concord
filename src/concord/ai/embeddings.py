"""Text to vectors, on the CPU.

FastEmbed runs BAAI/bge-small-en-v1.5 through ONNX Runtime, without PyTorch, so it fits the
no-GPU, small-footprint rule (docs/decisions/0013). Tests use HashingEmbedder, which needs no
download and gives the same vector for the same text everywhere.
"""

import hashlib
import math
import re
from collections.abc import Sequence
from typing import Any, Protocol

from concord.db.schema import EMBEDDING_DIMENSIONS


class Embedder(Protocol):
    """CPU-bound: call it from a thread in async code."""

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class FastEmbedder:
    def __init__(self, model: str, cache_dir: str | None = None) -> None:
        self._name = model
        self._cache_dir = cache_dir
        self._model: Any = None  # loaded on first use: the import alone takes a second

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if self._model is None:
            from fastembed import TextEmbedding

            self._model = TextEmbedding(model_name=self._name, cache_dir=self._cache_dir)
        return [[float(x) for x in vector] for vector in self._model.embed(list(texts))]


class HashingEmbedder:
    """Words and three-letter pieces of words, hashed into the vector. Only similar in spelling."""

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._one(text) for text in texts]

    def _one(self, text: str) -> list[float]:
        vector = [0.0] * EMBEDDING_DIMENSIONS
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            padded = f" {word} "
            for feature in [word, *(padded[i : i + 3] for i in range(len(padded) - 2))]:
                digest = hashlib.sha256(feature.encode()).digest()
                vector[int.from_bytes(digest[:4], "big") % EMBEDDING_DIMENSIONS] += 1.0
        norm = math.sqrt(sum(x * x for x in vector)) or 1.0
        return [x / norm for x in vector]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return sum(x * y for x, y in zip(a, b, strict=True)) / norm if norm else 0.0
