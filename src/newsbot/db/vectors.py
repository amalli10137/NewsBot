"""Pure-Python float32 embedding serialization and cosine similarity.

Avoids heavy native C++/Rust extensions (numpy, sqlite-vec) for seamless
portability across Apple Silicon and older Intel macOS machines.
"""

from __future__ import annotations

import math
from array import array
from collections.abc import Sequence


def pack_embedding(vec: Sequence[float]) -> bytes:
    """Pack a sequence of floats into compact little-endian float32 bytes."""
    arr = array("f", vec)
    return arr.tobytes()


def unpack_embedding(blob: bytes | None) -> list[float] | None:
    """Unpack float32 bytes back into a Python list of floats."""
    if not blob:
        return None
    arr = array("f")
    arr.frombytes(blob)
    return list(arr)


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Compute cosine similarity between two equal-length float vectors."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = math.fsum(x * y for x, y in zip(a, b, strict=False))
    norm_a = math.sqrt(math.fsum(x * x for x in a))
    norm_b = math.sqrt(math.fsum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def blend_centroid(
    existing: Sequence[float] | None,
    new_vec: Sequence[float],
    existing_count: int,
) -> list[float]:
    """Incremental running mean update for a story cluster centroid."""
    if not existing or existing_count <= 0 or len(existing) != len(new_vec):
        return list(new_vec)
    total = existing_count + 1
    return [
        (old * existing_count + cur) / total
        for old, cur in zip(existing, new_vec, strict=False)
    ]
