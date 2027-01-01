"""Hybrid retrieval over dependency.kb_cases (D6): full-text + vector, merged by RRF.

Runs two SQL rankings over `dependency.kb_cases`, each keeping up to `candidates` rows:
1. Full text: `ts_rank` on the English `search` tsvector against an OR of query tokens.
2. Vector: pgvector cosine distance between the query embedding and stored case embedding.

Both rankings enforce:
- no future leakage (`verified_at <= cutoff`),
- no self-retrieval (exclude the query's own `run_id` or `head_sha`).

When `DATABASE_URL` is unset, the DB/table is unavailable, or the embedding model cannot load,
`retrieve_for_failure` degrades gracefully to `[]` (or FTS-only when embeddings fail).
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg

from shared.contracts import RoutedFailure
from shared.embeddings import get_embedder, reciprocal_rank_fusion

from ..config import DB_SCHEMA

logger = logging.getLogger(__name__)

_TABLE = f"{DB_SCHEMA}.kb_cases"
_DEFAULT_TOP_K = 5
_DEFAULT_CANDIDATES = 20
_VECTOR_RETRY_SECONDS = 300.0
_vector_off_until = 0.0
_WORD = re.compile(r"[A-Za-z0-9_./:-]{2,}")
_TEMPLATE_WORDS = frozenset({"error", "failed", "failure", "npm", "node", "run", "step"})


@dataclass(frozen=True)
class KbQuery:
    """What to search for, and which rows must stay excluded."""

    text: str
    cutoff: datetime | None = None
    run_id: int | None = None
    head_sha: str | None = None


@dataclass(frozen=True)
class KbHit:
    """One retrieved verified case from dependency.kb_cases."""

    case_id: str
    score: float
    similarity: float
    kind: str
    repo: str
    failure_summary: str
    fix_summary: str
    source_url: str | None = None
    fts_rank: int | None = None
    vector_rank: int | None = None


def _database_url() -> str | None:
    return os.environ.get("DATABASE_URL", "").strip() or None


def _tsquery_text(text: str) -> str:
    tokens = [
        tok.lower()
        for tok in _WORD.findall(text)
        if tok.lower() not in _TEMPLATE_WORDS and re.fullmatch(r"[a-z0-9]+", tok.lower())
    ]
    deduped = list(dict.fromkeys(tokens))[:24]
    return " | ".join(deduped)


def _vector_literal(vec: Sequence[float]) -> str:
    return "[" + ",".join(f"{float(v):.6f}" for v in vec) + "]"


def _embed_query(text: str) -> str | None:
    global _vector_off_until
    if time.monotonic() < _vector_off_until:
        return None
    try:
        embedder = get_embedder()
        vec = embedder.embed([text])[0]
        return _vector_literal(vec)
    except Exception as exc:
        _vector_off_until = time.monotonic() + _VECTOR_RETRY_SECONDS
        logger.debug("embedding unavailable (%s); falling back to FTS-only", type(exc).__name__)
        return None


def _filters(query: KbQuery) -> tuple[str, list[Any]]:
    clauses: list[str] = ["TRUE"]
    params: list[Any] = []
    if query.cutoff is not None:
        clauses.append("verified_at <= %s")
        params.append(query.cutoff)
    if query.run_id is not None:
        clauses.append("(run_id IS NULL OR run_id <> %s)")
        params.append(query.run_id)
    if query.head_sha:
        clauses.append("(head_sha IS NULL OR head_sha <> %s)")
        params.append(query.head_sha)
    return " AND ".join(clauses), params


def search(
    query: KbQuery,
    top_k: int = _DEFAULT_TOP_K,
    candidates: int = _DEFAULT_CANDIDATES,
) -> list[KbHit]:
    """Run hybrid FTS + vector RRF search against dependency.kb_cases."""
    dsn = _database_url()
    if not dsn or not query.text.strip():
        return []

    where_sql, filter_params = _filters(query)
    tsq = _tsquery_text(query.text)
    vec_lit = _embed_query(query.text)

    fts_ids: list[str] = []
    vec_ids: list[str] = []
    rows_by_id: dict[str, tuple[Any, ...]] = {}

    with psycopg.connect(dsn, connect_timeout=3) as conn:
        with conn.cursor() as cur:
            if tsq:
                cur.execute(
                    f"""
                    SELECT case_id::text, kind, repo, failure_summary, fix_summary, source_url
                    FROM {_TABLE}
                    WHERE {where_sql} AND search @@ to_tsquery('english', %s)
                    ORDER BY ts_rank(search, to_tsquery('english', %s)) DESC
                    LIMIT %s
                    """,
                    (*filter_params, tsq, tsq, candidates),
                )
                for row in cur.fetchall():
                    cid = row[0]
                    fts_ids.append(cid)
                    rows_by_id[cid] = row

            if vec_lit:
                cur.execute(
                    f"""
                    SELECT case_id::text, kind, repo, failure_summary, fix_summary, source_url
                    FROM {_TABLE}
                    WHERE {where_sql} AND embedding IS NOT NULL
                    ORDER BY embedding <=> %s::vector
                    LIMIT %s
                    """,
                    (*filter_params, vec_lit, candidates),
                )
                for row in cur.fetchall():
                    cid = row[0]
                    vec_ids.append(cid)
                    rows_by_id[cid] = row

    rankings = [r for r in (fts_ids, vec_ids) if r]
    if not rankings:
        return []

    fused = reciprocal_rank_fusion(rankings, k=60)
    max_score = sum(1.0 / (60 + 1) for _ in rankings)
    fts_rank_map = {cid: i + 1 for i, cid in enumerate(fts_ids)}
    vec_rank_map = {cid: i + 1 for i, cid in enumerate(vec_ids)}

    hits: list[KbHit] = []
    for cid, score in fused[:top_k]:
        row = rows_by_id[cid]
        hits.append(
            KbHit(
                case_id=cid,
                score=round(score, 6),
                similarity=round(min(1.0, score / max_score), 4) if max_score else 0.0,
                kind=str(row[1]),
                repo=str(row[2]),
                failure_summary=str(row[3]),
                fix_summary=str(row[4]),
                source_url=str(row[5]) if row[5] is not None else None,
                fts_rank=fts_rank_map.get(cid),
                vector_rank=vec_rank_map.get(cid),
            )
        )
    return hits


def retrieve_for_failure(
    failure: RoutedFailure,
    evidence_lines: Sequence[str],
    top_k: int = _DEFAULT_TOP_K,
) -> list[KbHit]:
    """Safe wrapper for diagnose.py: returns [] if DB/table/embeddings are unavailable."""
    query_text = " ".join(evidence_lines).strip() or failure.log_excerpt[:500]
    query = KbQuery(
        text=query_text,
        run_id=failure.run_id,
        head_sha=failure.head_sha,
    )
    try:
        return search(query, top_k=top_k)
    except Exception as exc:
        logger.info(
            "KB retrieval skipped (%s); continuing without retrieved cases",
            type(exc).__name__,
        )
        return []


def count_cases() -> int:
    """Return total rows in dependency.kb_cases, or 0 when DB/table is unavailable."""
    dsn = _database_url()
    if not dsn:
        return 0
    try:
        with psycopg.connect(dsn, connect_timeout=2) as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) FROM {_TABLE}")
                row = cur.fetchone()
                return int(row[0]) if row else 0
    except Exception:
        return 0


def record_verified_case(
    diagnosis_id: str,
    decision_id: str,
    kind: str = "other",
    repo: str = "unknown/unknown",
    failure_summary: str = "",
    fix_summary: str = "",
) -> bool:
    """Insert a verified review outcome into dependency.kb_cases if DB is available."""
    dsn = _database_url()
    if not dsn or not (failure_summary or fix_summary):
        return False
    try:
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    INSERT INTO {_TABLE}
                        (case_id, kind, repo, failure_summary, fix_summary, verified_at)
                    VALUES (%s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (case_id) DO NOTHING
                    """,
                    (decision_id, kind, repo, failure_summary[:1000], fix_summary[:1000]),
                )
            conn.commit()
        return True
    except Exception as exc:
        logger.info("KB write-back skipped (%s)", type(exc).__name__)
        return False
