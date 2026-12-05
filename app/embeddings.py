"""Pluggable embeddings.

Priority: Voyage -> OpenAI -> local deterministic fallback.

The local fallback is a hashed-trigram + token projection. It is genuinely worse than a
real model, but it is free, offline, instant, and combined with FTS5 keyword search it
keeps hybrid retrieval useful with zero extra API keys. Add VOYAGE_API_KEY later and run
`python -m app.reindex` to upgrade every note in place.
"""
from __future__ import annotations

import hashlib
import re
from typing import Optional

import httpx
import numpy as np

from . import config

LOCAL_DIM = 512
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9'-]*")


def provider() -> str:
    if config.VOYAGE_API_KEY:
        return "voyage"
    if config.OPENAI_API_KEY:
        return "openai"
    return "local"


def model_name() -> str:
    p = provider()
    if p == "voyage":
        return f"voyage:{config.VOYAGE_MODEL}"
    if p == "openai":
        return f"openai:{config.OPENAI_EMBED_MODEL}"
    return f"local:hash-{LOCAL_DIM}"


def embed(texts: list[str], input_type: str = "document") -> list[np.ndarray]:
    texts = [(t or "")[:8000] for t in texts]
    if not texts:
        return []
    p = provider()
    try:
        if p == "voyage":
            return _voyage(texts, input_type)
        if p == "openai":
            return _openai(texts)
    except Exception:
        pass  # any API hiccup -> local, capture must never fail
    return [_local(t) for t in texts]


def embed_one(text: str, input_type: str = "document") -> np.ndarray:
    return embed([text], input_type)[0]


def _voyage(texts: list[str], input_type: str) -> list[np.ndarray]:
    with httpx.Client(timeout=60) as c:
        r = c.post(
            "https://api.voyageai.com/v1/embeddings",
            headers={"Authorization": f"Bearer {config.VOYAGE_API_KEY}"},
            json={"input": texts, "model": config.VOYAGE_MODEL,
                  "input_type": "query" if input_type == "query" else "document"},
        )
        r.raise_for_status()
        data = sorted(r.json()["data"], key=lambda d: d["index"])
        return [_norm(np.asarray(d["embedding"], dtype=np.float32)) for d in data]


def _openai(texts: list[str]) -> list[np.ndarray]:
    with httpx.Client(timeout=60) as c:
        r = c.post(
            "https://api.openai.com/v1/embeddings",
            headers={"Authorization": f"Bearer {config.OPENAI_API_KEY}"},
            json={"input": texts, "model": config.OPENAI_EMBED_MODEL},
        )
        r.raise_for_status()
        data = sorted(r.json()["data"], key=lambda d: d["index"])
        return [_norm(np.asarray(d["embedding"], dtype=np.float32)) for d in data]


def _h(s: str, salt: str = "") -> int:
    return int.from_bytes(hashlib.blake2b((salt + s).encode(), digest_size=8).digest(), "big")


def _local(text: str) -> np.ndarray:
    """Hashed bag of tokens + char trigrams, sublinear tf, L2 normalised."""
    v = np.zeros(LOCAL_DIM, dtype=np.float32)
    low = (text or "").lower()
    toks = _TOKEN_RE.findall(low)
    for t in toks:
        if len(t) < 2:
            continue
        v[_h(t) % LOCAL_DIM] += 1.0
        # a little morphology so "running"/"run" partly collide
        if len(t) > 5:
            v[_h(t[:5], "stem") % LOCAL_DIM] += 0.5
    for i in range(len(low) - 2):
        tri = low[i:i + 3]
        if tri.strip():
            v[_h(tri, "tri") % LOCAL_DIM] += 0.25
    for a, b in zip(toks, toks[1:]):
        v[_h(a + "_" + b, "bg") % LOCAL_DIM] += 0.6
    v = np.sign(v) * np.sqrt(np.abs(v))     # sublinear damping
    return _norm(v)


def _norm(v: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(v))
    return (v / n).astype(np.float32) if n else v.astype(np.float32)


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    if a is None or b is None or a.shape != b.shape:
        return 0.0
    return float(np.dot(a, b))
