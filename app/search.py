"""Hybrid retrieval: FTS5 keyword + vector similarity, fused with Reciprocal Rank Fusion,
then nudged by recency, stars and tag matches.
"""
from __future__ import annotations

import datetime as dt
import math
import re
from typing import Optional

import numpy as np

from . import db, embeddings
from .config import AUTOLINK_THRESHOLD

_FTS_SPECIAL = re.compile(r'[^\w\s#-]')

# BM25 saturation constant: raw bm25 of this value maps to ~0.63 relatedness.
BM25_SCALE = 6.0


def _fts_query(text: str) -> str:
    """Turn free text into a safe FTS5 OR-query with prefix matching."""
    cleaned = _FTS_SPECIAL.sub(" ", text or "")
    toks = [t for t in cleaned.split() if len(t) > 1]
    toks = [t for t in toks if t.lower() not in {
        "what", "when", "where", "which", "that", "this", "about", "have", "with",
        "did", "was", "the", "and", "for", "you", "your", "from", "any", "all",
        "did", "does", "note", "notes", "said", "say", "tell", "find", "show", "me"}]
    if not toks:
        toks = [t for t in cleaned.split() if t]
    if not toks:
        return ""
    return " OR ".join(f'"{t}"*' for t in toks[:16])


def keyword(user_id: int, text: str, limit: int = 40, include_archived: bool = False):
    fq = _fts_query(text)
    if not fq:
        return []
    sql = """
        SELECT n.id, bm25(notes_fts, 3.0, 1.0, 2.0) AS rank
        FROM notes_fts
        JOIN fts_map m ON m.rowid = notes_fts.rowid
        JOIN notes  n ON n.id = m.note_id
        WHERE notes_fts MATCH ? AND n.user_id = ?
        """ + ("" if include_archived else "AND n.archived = 0 ") + """
        ORDER BY rank LIMIT ?
    """
    try:
        rows = db.q(sql, (fq, user_id, limit))
    except Exception:
        return []
    return [(r["id"], -float(r["rank"])) for r in rows]


def vector(user_id: int, text: str, limit: int = 40, include_archived: bool = False):
    qv = embeddings.embed_one(text, input_type="query")
    sql = "SELECT id, embedding FROM notes WHERE user_id=? AND embedding IS NOT NULL"
    if not include_archived:
        sql += " AND archived=0"
    rows = db.q(sql, (user_id,))
    if not rows:
        return []
    scored = []
    for r in rows:
        v = db.blob_to_vec(r["embedding"])
        if v is None or v.shape != qv.shape:
            continue
        scored.append((r["id"], float(np.dot(v, qv))))
    scored.sort(key=lambda x: -x[1])
    return scored[:limit]


def rrf(*rankings, k: int = 60) -> dict[int, float]:
    out: dict[int, float] = {}
    for ranking in rankings:
        for rank, (nid, _score) in enumerate(ranking):
            out[nid] = out.get(nid, 0.0) + 1.0 / (k + rank + 1)
    return out


def hybrid(user_id: int, query: str, limit: int = 12, include_archived: bool = False,
           tag: str = "", kind: str = "", since: float | None = None) -> list[dict]:
    kw = keyword(user_id, query, 60, include_archived)
    vec = vector(user_id, query, 60, include_archived) if query.strip() else []
    fused = rrf(kw, vec)

    if not fused:
        # empty / non-matching query -> most recent
        sql = "SELECT * FROM notes WHERE user_id=?"
        if not include_archived:
            sql += " AND archived=0"
        rows = db.q(sql + " ORDER BY pinned DESC, created_at DESC LIMIT ?", (user_id, limit))
        return [_pack(r, 0.0) for r in rows]

    ids = list(fused.keys())
    place = ",".join("?" * len(ids))
    rows = {r["id"]: r for r in db.q(f"SELECT * FROM notes WHERE id IN ({place})", ids)}

    now = db.now()
    results = []
    qlow = query.lower()
    for nid, base in fused.items():
        r = rows.get(nid)
        if r is None:
            continue
        if kind and r["kind"] != kind:
            continue
        if since and r["created_at"] < since:
            continue
        tags = db.note_tags(nid)
        if tag and tag.lower() not in tags:
            continue
        score = base
        age_days = max(0.0, (now - r["created_at"]) / 86400)
        score *= 1.0 + 0.18 * np.exp(-age_days / 45)      # gentle recency lift
        if r["starred"]:
            score *= 1.15
        if r["pinned"]:
            score *= 1.25
        for t in tags:
            if t and t in qlow:
                score *= 1.2
                break
        results.append(_pack(r, score, tags))
    results.sort(key=lambda d: -d["score"])
    return results[:limit]


def _pack(row, score: float, tags: Optional[list[str]] = None) -> dict:
    d = db.note_dict(row, with_tags=False)
    d["tags"] = tags if tags is not None else db.note_tags(row["id"])
    d["score"] = round(float(score), 5)
    d["when"] = dt.datetime.fromtimestamp(row["created_at"]).strftime("%b %d, %Y")
    d["ago"] = human_ago(row["created_at"])
    return d


def attach_connection_counts(notes: list[dict]) -> list[dict]:
    """One query for the whole page — how many other thoughts each note links to."""
    ids = [n["id"] for n in notes]
    if not ids:
        return notes
    place = ",".join("?" * len(ids))
    counts: dict[int, int] = {}
    for r in db.q(f"SELECT a_id, b_id FROM connections "
                  f"WHERE a_id IN ({place}) OR b_id IN ({place})", ids + ids):
        for side in (r["a_id"], r["b_id"]):
            counts[side] = counts.get(side, 0) + 1
    for n in notes:
        n["conn_count"] = counts.get(n["id"], 0)
    return notes


def human_ago(ts: float) -> str:
    s = max(0, db.now() - ts)
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{int(s//60)}m ago"
    if s < 86400:
        return f"{int(s//3600)}h ago"
    d = int(s // 86400)
    if d < 30:
        return f"{d}d ago"
    if d < 365:
        return f"{d//30}mo ago"
    return f"{d//365}y ago"


_WORD = re.compile(r"[a-zA-Z][a-zA-Z'-]{2,}")
_COMMON = {
    "the", "and", "for", "that", "this", "with", "you", "your", "about", "from", "have",
    "has", "was", "were", "are", "not", "but", "they", "their", "them", "what", "when",
    "how", "why", "would", "could", "should", "can", "will", "just", "like", "get",
    "got", "one", "all", "any", "out", "into", "than", "then", "some", "more", "most",
    "keep", "keeps", "thing", "things", "really", "think", "thought", "know", "make",
    "made", "want", "need", "going", "still", "every", "always", "never", "because",
    "which", "there", "here", "been", "being", "does", "did", "doing", "said", "say",
}


def distinctive_terms(user_id: int, text: str, top: int = 14) -> list[str]:
    """Pull the terms that actually make this note *this* note.

    Weights each token by tf * idf against the user's own corpus, so words that are
    common in *their* writing ("product", if they write about product all day) stop
    dominating and the specific ones survive.
    """
    counts: dict[str, int] = {}
    for w in _WORD.findall((text or "").lower()):
        if len(w) < 4 or w in _COMMON:
            continue
        counts[w] = counts.get(w, 0) + 1
    if not counts:
        return []
    df = _doc_freq(user_id)
    n_docs = max(df.get("__N__", 1), 1)
    # The "appears in nearly everything" filter only makes sense once there IS an
    # everything. On a young corpus every term looks common, and filtering would
    # leave nothing to match on.
    ceiling = 0.45 if n_docs >= 25 else 1.1
    scored, unfiltered = [], []
    for w, tf in counts.items():
        d = df.get(w, 0)
        idf = math.log((n_docs + 1) / (d + 1)) + 1.0
        weight = (1 + math.log(tf)) * idf
        unfiltered.append((weight, w))
        if d and d / n_docs > ceiling:
            continue
        scored.append((weight, w))
    chosen = scored or unfiltered
    chosen.sort(reverse=True)
    return [w for _, w in chosen[:top]]


_DF_CACHE: dict[int, tuple[float, dict]] = {}


def _doc_freq(user_id: int, ttl: float = 300.0) -> dict:
    cached = _DF_CACHE.get(user_id)
    if cached and (db.now() - cached[0]) < ttl:
        return cached[1]
    df: dict[str, int] = {}
    rows = db.q("SELECT title, body FROM notes WHERE user_id=? AND archived=0", (user_id,))
    for r in rows:
        seen = set()
        for w in _WORD.findall(f"{r['title']} {r['body']}".lower()):
            if len(w) >= 4 and w not in _COMMON:
                seen.add(w)
        for w in seen:
            df[w] = df.get(w, 0) + 1
    df["__N__"] = len(rows)
    _DF_CACHE[user_id] = (db.now(), df)
    return df


def similar_to(note_id: int, user_id: int, limit: int = 6,
               min_score: float = 0.0) -> list[dict]:
    """Neighbours of an existing note, for connections and the 'related' panel.

    Evidence is combined so it degrades well:
      · BM25 over the note's *distinctive* terms  (always available, IDF-aware)
      · vector similarity                          (strong when a real embed model is set)
      · shared-tag overlap                         (cheap, high-precision)
    Scores are normalised to 0-1 so `min_score` means the same thing either way.
    """
    row = db.q1("SELECT * FROM notes WHERE id=?", (note_id,))
    if not row:
        return []

    lex: dict[int, float] = {}
    terms = distinctive_terms(user_id, f"{row['title']} {row['body']}")
    if terms:
        raw = [(i, s) for i, s in keyword(user_id, " ".join(terms), limit * 6) if i != note_id]
        # Absolute saturating scale, NOT normalise-by-max: the best match in a bag of
        # weak matches must not be promoted to 1.0, or the threshold means nothing and
        # every note gets "connected" to something.
        lex = {i: 1.0 - math.exp(-max(0.0, s) / BM25_SCALE) for i, s in raw}

    vec: dict[int, float] = {}
    qv = db.blob_to_vec(row["embedding"])
    if qv is not None and embeddings.provider() != "local":
        rows = db.q("SELECT id, embedding FROM notes WHERE user_id=? AND id!=? AND archived=0 "
                    "AND embedding IS NOT NULL", (user_id, note_id))
        for r in rows:
            v = db.blob_to_vec(r["embedding"])
            if v is not None and v.shape == qv.shape:
                vec[r["id"]] = float(np.dot(v, qv))

    my_tags = set(db.note_tags(note_id))
    candidates = set(lex) | set(sorted(vec, key=lambda i: -vec[i])[:limit * 6])
    if not candidates:
        return []

    w_vec = 0.55 if vec else 0.0
    w_lex = 1.0 - w_vec
    scored = []
    for cid in candidates:
        s = w_lex * lex.get(cid, 0.0) + w_vec * max(0.0, vec.get(cid, 0.0))
        if my_tags:
            overlap = len(my_tags & set(db.note_tags(cid))) / len(my_tags)
            s = s * (1 + 0.5 * overlap)
        scored.append((cid, min(1.0, s)))
    scored.sort(key=lambda x: -x[1])
    scored = [x for x in scored[:limit] if x[1] >= min_score]
    if not scored:
        return []
    ids = [i for i, _ in scored]
    place = ",".join("?" * len(ids))
    rows = {r["id"]: r for r in db.q(f"SELECT * FROM notes WHERE id IN ({place})", ids)}
    return [_pack(rows[i], s) for i, s in scored if i in rows]
