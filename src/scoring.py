"""Relevance ranking, cross-source deduplication, and severity/recency/status composite scoring."""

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

_STATUS_ADJUSTMENTS: dict[str, float] = {
    "ongoing": 0.0,
    "active": 0.0,
    "unknown": -3.0,
    "closed": -8.0,
    "completed": -8.0,
    "terminated": -10.0,
}


def _tokenize(text: str) -> list[str]:
    return _WORD_RE.findall(text.lower())


def stem_token(token: str) -> str:
    """Lightweight English plural/suffix normalizer (e.g., strollers -> stroller, batteries -> battery)."""
    tok = token.lower()
    if len(tok) > 4 and tok.endswith("ies"):
        return tok[:-3] + "y"
    if len(tok) > 4 and tok.endswith(("ses", "xes", "zes", "ches", "shes")):
        return tok[:-2]
    if len(tok) > 3 and tok.endswith("s") and not tok.endswith(("ss", "us", "is")):
        return tok[:-1]
    return tok


def _stem_text(text: str) -> str:
    return " ".join(stem_token(tok) for tok in _tokenize(text))


def _best_token_similarity(qt: str, doc_tokens: list[str], doc_stems: list[str]) -> float:
    qt_stem = stem_token(qt)
    best = 0.0
    for dt, dt_stem in zip(doc_tokens, doc_stems):
        if qt == dt or qt_stem == dt_stem:
            return 100.0
        if len(qt_stem) >= 4 and dt.startswith(qt_stem):
            best = max(best, 95.0)
            continue
        if len(dt_stem) >= 4 and qt.startswith(dt_stem):
            best = max(best, 95.0)
            continue
        sim = max(float(fuzz.ratio(qt, dt)), float(fuzz.ratio(qt_stem, dt_stem)))
        if sim > best:
            best = sim
    return best


def _field_similarity(q_norm: str, q_stemmed: str, field_text: str) -> float:
    if not field_text:
        return 0.0
    raw_tsr = float(fuzz.token_set_ratio(q_norm, field_text))
    stemmed_field = _stem_text(field_text)
    stem_tsr = float(fuzz.token_set_ratio(q_stemmed, stemmed_field)) if stemmed_field else 0.0
    partial = float(fuzz.partial_ratio(q_norm, field_text))
    stem_partial = float(fuzz.partial_ratio(q_stemmed, stemmed_field)) if stemmed_field else 0.0
    return max(raw_tsr, stem_tsr, partial * 0.96, stem_partial * 0.96)


def compute_relevance_score(record: UnifiedRecallRecord, query: Optional[str]) -> float:
    """Compute a 0.0–100.0 relevance score using rapidfuzz token-set, stem/prefix, and partial matching.

    Scores against full un-truncated product descriptions when available (`_full_product_description`),
    handles singular/plural forms cleanly, and preserves a false-positive noise guard.
    When `query` is None (e.g. direct VIN or Make/Model/Year vehicle lookup), returns 100.0.
    """
    if not query or not query.strip():
        return 100.0

    q_norm = query.strip().lower()
    q_stemmed = _stem_text(q_norm)

    title = (record.product_title or "").lower()
    full_desc = (record._full_product_description or "").lower()
    effective_title = full_desc if len(full_desc) > len(title) else title
    firm = (record.firm_or_manufacturer or "").lower()
    reason = (record.hazard_reason or "").lower()
    combined = f"{effective_title} {firm} {reason}".strip()

    if not combined:
        return 0.0

    # Guard against fuzzy character-level inflation on unrelated text:
    # check token-level exact/stem/prefix/fuzzy similarity against all document tokens.
    q_tokens = [t for t in _tokenize(q_norm) if len(t) >= 2]
    doc_tokens = _tokenize(combined)
    doc_stems = [stem_token(dt) for dt in doc_tokens]

    avg_token_sim = 0.0
    if q_tokens and doc_tokens:
        token_matches = [
            _best_token_similarity(qt, doc_tokens, doc_stems) for qt in q_tokens
        ]
        avg_token_sim = sum(token_matches) / len(token_matches)
        best_token_sim = max(token_matches)
        if best_token_sim < 62.0:
            # No query token closely resembles any token in the record -> low-confidence noise
            return round(min(avg_token_sim * 0.4, 24.0), 2)

    title_score = _field_similarity(q_norm, q_stemmed, effective_title)
    firm_score = _field_similarity(q_norm, q_stemmed, firm)
    reason_score = _field_similarity(q_norm, q_stemmed, reason)
    combined_score = _field_similarity(q_norm, q_stemmed, combined)

    raw_best = max(
        title_score,
        firm_score * 0.96,
        reason_score * 0.94,
        combined_score * 0.95,
        avg_token_sim * 0.96,
    )
    clamped = max(0.0, min(100.0, raw_best))
    return round(clamped, 2)


def effective_recall_date(record: UnifiedRecallRecord) -> Optional[str]:
    """Return the more recent ISO date of `recall_date` and `raw_metadata['report_date']`."""
    candidates = [
        d
        for d in (record.recall_date, record.raw_metadata.get("report_date"))
        if isinstance(d, str) and d
    ]
    return max(candidates) if candidates else None


def compute_status_adjustment(status: str) -> float:
    """Return ranking adjustment boosting Ongoing/Active recalls over Closed/Terminated ones."""
    lowered = (status or "").strip().lower()
    return _STATUS_ADJUSTMENTS.get(lowered, -3.0)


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
    """Compute weighted composite ranking score: relevance (60%), severity (25%), recency (15%), plus status boost."""
    recency = compute_recency_score(
        effective_recall_date(record), reference_date=reference_date
    )
    base = (
        RELEVANCE_WEIGHT * float(record.relevance_score)
        + SEVERITY_WEIGHT * float(record.severity_score)
        + RECENCY_WEIGHT * recency
    )
    adjusted = max(0.0, min(100.0, base + compute_status_adjustment(record.status)))
    return round(adjusted, 4)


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
        updated._full_product_description = rec._full_product_description
        composite = compute_composite_score(updated, reference_date=reference_date)
        scored.append((composite, updated))

    # 3. Deterministic sort: highest composite, then severity, then newest effective date, then recall_number
    scored.sort(
        key=lambda pair: (
            pair[0],
            pair[1].severity_score,
            effective_recall_date(pair[1]) or "",
            pair[1].recall_number,
        ),
        reverse=True,
    )

    return [rec for _, rec in scored[: max(0, limit)]]
