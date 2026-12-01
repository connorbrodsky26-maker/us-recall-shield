"""Relevance ranking, cross-source deduplication, and severity/recency composite scoring."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Optional

from rapidfuzz import fuzz

from src.models import UnifiedRecallRecord

MIN_QUERY_RELEVANCE_SCORE = 25.0

RELEVANCE_WEIGHT = 0.60
SEVERITY_WEIGHT = 0.25
RECENCY_WEIGHT = 0.15

_RECENCY_HORIZON_DAYS = 1825.0  # 5 years
_WORD_RE = re.compile(r"[a-z0-9]+")


def _tokenize(text: str) -> list[str]:
    return _WORD_RE.findall(text.lower())


def compute_relevance_score(record: UnifiedRecallRecord, query: Optional[str]) -> float:
    """Compute a 0.0–100.0 relevance score using rapidfuzz token-set similarity.

    When `query` is None (e.g. direct VIN or Make/Model/Year vehicle lookup),
    returns 100.0 because records were matched on exact vehicle identifiers.
    """
    if not query or not query.strip():
        return 100.0

    q_norm = query.strip().lower()
    title = (record.product_title or "").lower()
    firm = (record.firm_or_manufacturer or "").lower()
    reason = (record.hazard_reason or "").lower()
    combined = f"{title} {firm} {reason}".strip()

    if not combined:
        return 0.0

    # Exact substring match gets strong baseline immediately
    title_score = float(fuzz.token_set_ratio(q_norm, title)) if title else 0.0
    firm_score = float(fuzz.token_set_ratio(q_norm, firm)) if firm else 0.0
    reason_score = float(fuzz.token_set_ratio(q_norm, reason)) if reason else 0.0
    combined_score = float(fuzz.token_set_ratio(q_norm, combined))

    # Guard against token_set_ratio character-level inflation on unrelated text:
    # verify best token-level fuzzy similarity between query tokens and record words.
    q_tokens = [t for t in _tokenize(q_norm) if len(t) >= 2]
    doc_tokens = _tokenize(combined)
    if q_tokens and doc_tokens:
        token_matches = [
            max(float(fuzz.ratio(qt, dt)) for dt in doc_tokens)
            for qt in q_tokens
        ]
        avg_token_sim = sum(token_matches) / len(token_matches)
        best_token_sim = max(token_matches)
        if best_token_sim < 62.0:
            # No query token closely resembles any token in the record -> low-confidence noise
            return round(min(avg_token_sim * 0.4, 24.0), 2)

    raw_best = max(
        title_score,
        firm_score * 0.96,
        reason_score * 0.94,
        combined_score * 0.95,
    )
    clamped = max(0.0, min(100.0, raw_best))
    return round(clamped, 2)


def compute_recency_score(
    recall_date: Optional[str],
    *,
    reference_date: Optional[date] = None,
) -> float:
    """Map ISO recall_date age onto a 0.0–100.0 recency boost score."""
    if not recall_date:
        return 20.0

    try:
        rec_dt = datetime.strptime(recall_date, "%Y-%m-%d").date()
    except ValueError:
        return 20.0

    ref = reference_date or date.today()
    days_old = (ref - rec_dt).days
    if days_old <= 30:
        return 100.0
    if days_old >= _RECENCY_HORIZON_DAYS:
        return 0.0

    score = 100.0 * (1.0 - (days_old - 30.0) / (_RECENCY_HORIZON_DAYS - 30.0))
    return round(max(0.0, min(100.0, score)), 2)


def compute_composite_score(
    record: UnifiedRecallRecord,
    *,
    reference_date: Optional[date] = None,
) -> float:
    """Compute weighted composite ranking score: 60% relevance + 25% severity + 15% recency."""
    recency = compute_recency_score(record.recall_date, reference_date=reference_date)
    composite = (
        RELEVANCE_WEIGHT * float(record.relevance_score)
        + SEVERITY_WEIGHT * float(record.severity_score)
        + RECENCY_WEIGHT * recency
    )
    return round(composite, 4)


def deduplicate_and_rank(
    records: list[UnifiedRecallRecord],
    *,
    query: Optional[str] = None,
    limit: int = 15,
    min_relevance: float = MIN_QUERY_RELEVANCE_SCORE,
    reference_date: Optional[date] = None,
) -> list[UnifiedRecallRecord]:
    """Deduplicate records by `uid`, score relevance, filter noise, rank, and slice to `limit`."""
    # 1. Deduplicate by deterministic uid (prefer higher severity_score, then richer metadata)
    deduped: dict[str, UnifiedRecallRecord] = {}
    for rec in records:
        existing = deduped.get(rec.uid)
        if existing is None:
            deduped[rec.uid] = rec
            continue
        if (rec.severity_score, len(rec.raw_metadata)) > (
            existing.severity_score,
            len(existing.raw_metadata),
        ):
            deduped[rec.uid] = rec

    # 2. Score relevance & filter low-confidence noise when keyword query is present
    scored: list[tuple[float, UnifiedRecallRecord]] = []
    has_query = bool(query and query.strip())

    for rec in deduped.values():
        rel = compute_relevance_score(rec, query)
        if has_query and rel < min_relevance:
            continue
        updated = rec.model_copy(update={"relevance_score": rel})
        composite = compute_composite_score(updated, reference_date=reference_date)
        scored.append((composite, updated))

    # 3. Deterministic sort: highest composite, then severity, then newest date, then recall_number
    scored.sort(
        key=lambda pair: (
            pair[0],
            pair[1].severity_score,
            pair[1].recall_date or "",
            pair[1].recall_number,
        ),
        reverse=True,
    )

    return [rec for _, rec in scored[: max(0, limit)]]
