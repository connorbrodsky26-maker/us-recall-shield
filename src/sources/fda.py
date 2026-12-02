"""openFDA Enforcement Recall connector (food, drug, and medical device)."""

from __future__ import annotations

import asyncio
import os
import re
import time
from typing import Any, Optional

import httpx

from src.models import (
    ActorInput,
    HazardSeverity,
    SourceDiagnostic,
    UnifiedRecallRecord,
    make_uid,
)
from src.sources.base import BaseRecallSource
from src.utils import (
    infer_severity_from_text,
    normalize_states,
    parse_date_to_iso,
    request_with_retry,
)

OPENFDA_DEFAULT_BASE_URL = "https://api.fda.gov"

_LUCENE_SPECIAL_RE = re.compile(r'([+\-&|!(){}\[\]^"~*?:\\/])')
_WHITESPACE_RE = re.compile(r"\s+")

_CLASSIFICATION_MAP: dict[str, tuple[HazardSeverity, int]] = {
    "class i": ("HIGH", 95),
    "class ii": ("MEDIUM", 65),
    "class iii": ("LOW", 35),
}


def sanitize_lucene_term(query: str) -> str:
    """Strip/sanitize Lucene special syntax characters from a user search string."""
    cleaned = _LUCENE_SPECIAL_RE.sub(" ", query)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    return cleaned


def build_openfda_search_query(query: str, date_from: Optional[str] = None) -> str:
    """Construct a safe openFDA Lucene `search` query string."""
    term = sanitize_lucene_term(query)
    if not term:
        return ""

    quoted = f'"{term}"'
    text_clause = (
        f"(recalling_firm:{quoted} OR "
        f"product_description:{quoted} OR "
        f"reason_for_recall:{quoted})"
    )

    if date_from:
        compact_date = date_from.replace("-", "")
        return f"{text_clause} AND report_date:[{compact_date} TO 20991231]"
    return text_clause


def _map_fda_severity(classification: Optional[str], reason: str) -> tuple[HazardSeverity, int]:
    if classification:
        mapped = _CLASSIFICATION_MAP.get(classification.strip().lower())
        if mapped is not None:
            return mapped
    return infer_severity_from_text(reason)


def _normalize_fda_status(raw_status: Optional[str]) -> str:
    if not raw_status:
        return "Unknown"
    lowered = raw_status.strip().lower()
    if lowered == "ongoing":
        return "Ongoing"
    if lowered in {"completed", "closed"}:
        return "Closed"
    if lowered == "terminated":
        return "Terminated"
    if lowered == "pending":
        return "Active"
    return raw_status.strip()


def normalize_whitespace(text: str) -> str:
    """Collapse repeated whitespace, tabs, and newlines into single spaces."""
    return _WHITESPACE_RE.sub(" ", text).strip()


def truncate_word_boundary(text: str, max_length: int = 300) -> str:
    """Normalize whitespace and truncate cleanly at a word boundary without mid-word cuts."""
    cleaned = normalize_whitespace(text)
    if len(cleaned) <= max_length:
        return cleaned

    budget = max(1, max_length - 1)
    cut = cleaned[:budget]
    last_space = cut.rfind(" ")
    if last_space > max_length // 2:
        cut = cut[:last_space]
    cut = cut.rstrip(" ,;:-*/\\([")
    if not cut:
        cut = cleaned[:budget].rstrip()
    return f"{cut}…"


def _effective_fda_date(record: UnifiedRecallRecord) -> Optional[str]:
    """Return the more recent of recall_date and raw_metadata['report_date']."""
    candidates = [
        d
        for d in (record.recall_date, record.raw_metadata.get("report_date"))
        if isinstance(d, str) and d
    ]
    return max(candidates) if candidates else None


def _status_priority(status: str) -> int:
    lowered = (status or "").strip().lower()
    if lowered in {"ongoing", "active"}:
        return 3
    if lowered == "unknown":
        return 2
    if lowered in {"closed", "completed"}:
        return 1
    return 0


def deduplicate_fda_events(records: list[UnifiedRecallRecord]) -> list[UnifiedRecallRecord]:
    """Collapse FDA records sharing the same `event_id` into one representative record.

    Preserves `related_recall_numbers` and `sku_count` in `raw_metadata` and merges
    un-truncated descriptions for relevance scoring.
    """
    grouped: dict[str, list[UnifiedRecallRecord]] = {}
    ungrouped: list[UnifiedRecallRecord] = []

    for rec in records:
        event_id = str(rec.raw_metadata.get("event_id") or "").strip()
        if not event_id:
            ungrouped.append(rec)
        else:
            grouped.setdefault(event_id, []).append(rec)

    collapsed: list[UnifiedRecallRecord] = list(ungrouped)
    for group in grouped.values():
        if len(group) == 1:
            collapsed.append(group[0])
            continue

        # Choose the highest-priority representative SKU in this event
        rep = max(
            group,
            key=lambda r: (
                r.severity_score,
                _status_priority(r.status),
                _effective_fda_date(r) or "",
                r.recall_number,
            ),
        )
        related_numbers = sorted({r.recall_number for r in group})
        merged_meta = dict(rep.raw_metadata)
        merged_meta["related_recall_numbers"] = related_numbers
        merged_meta["sku_count"] = len(group)

        # Merge full descriptions across SKUs so relevance scoring sees all affected products
        full_descs: list[str] = []
        for r in group:
            desc = r._full_product_description or r.product_title
            if desc and desc not in full_descs:
                full_descs.append(desc)

        updated = rep.model_copy(update={"raw_metadata": merged_meta})
        updated._full_product_description = " | ".join(full_descs)
        collapsed.append(updated)

    return collapsed


def _parse_fda_record(item: dict[str, Any], category: str) -> Optional[UnifiedRecallRecord]:
    recall_number = str(item.get("recall_number") or item.get("event_id") or "").strip()
    if not recall_number:
        return None

    full_product_desc = normalize_whitespace(str(item.get("product_description") or ""))
    if not full_product_desc:
        full_product_desc = f"FDA {category.title()} Recall {recall_number}"

    reason = normalize_whitespace(
        str(item.get("reason_for_recall") or "Unspecified FDA recall reason")
    )
    firm = normalize_whitespace(str(item.get("recalling_firm") or "Unknown"))
    classification = item.get("classification")
    severity, severity_score = _map_fda_severity(classification, reason)

    recall_date = parse_date_to_iso(item.get("recall_initiation_date")) or parse_date_to_iso(
        item.get("report_date")
    )
    affected_states = normalize_states(item.get("distribution_pattern"))

    event_id = str(item.get("event_id") or "").strip()
    source_url = (
        f"https://www.accessdata.fda.gov/scripts/ires/?Event={event_id}"
        if event_id
        else "https://www.accessdata.fda.gov/scripts/ires/index.cfm"
    )

    remedy_parts: list[str] = []
    if item.get("voluntary_mandated"):
        remedy_parts.append(normalize_whitespace(str(item["voluntary_mandated"])))
    if item.get("initial_firm_notification"):
        remedy_parts.append(
            f"Notification: {normalize_whitespace(str(item['initial_firm_notification']))}"
        )
    remedy = "; ".join(remedy_parts) if remedy_parts else None

    raw_metadata: dict[str, Any] = {
        "event_id": event_id or None,
        "classification": classification,
        "code_info": normalize_whitespace(str(item["code_info"])) if item.get("code_info") else None,
        "product_quantity": (
            normalize_whitespace(str(item["product_quantity"]))
            if item.get("product_quantity")
            else None
        ),
        "report_date": parse_date_to_iso(item.get("report_date")),
        "product_type": item.get("product_type"),
    }
    raw_metadata = {k: v for k, v in raw_metadata.items() if v not in (None, "")}

    record = UnifiedRecallRecord(
        uid=make_uid("FDA", recall_number),
        agency="FDA",
        sub_category=category,
        recall_number=recall_number,
        recall_date=recall_date,
        status=_normalize_fda_status(item.get("status")),
        hazard_severity=severity,
        severity_score=severity_score,
        firm_or_manufacturer=firm,
        product_title=truncate_word_boundary(full_product_desc, max_length=300),
        hazard_reason=reason,
        remedy_or_action=remedy,
        affected_states=affected_states,
        source_url=source_url,
        raw_metadata=raw_metadata,
    )
    record._full_product_description = full_product_desc
    return record


class OpenFDASource(BaseRecallSource):
    """Concurrent openFDA enforcement recall connector across food, drug, and device."""

    agency_key = "fda"
    agency_label = "FDA"

    def __init__(self, base_url: Optional[str] = None) -> None:
        self.base_url = (
            base_url
            or os.environ.get("US_RECALL_SHIELD_FDA_BASE_URL")
            or OPENFDA_DEFAULT_BASE_URL
        ).rstrip("/")

    async def _fetch_category(
        self,
        category: str,
        search_expr: str,
        limit: int,
        client: httpx.AsyncClient,
    ) -> tuple[list[UnifiedRecallRecord], str, Optional[str], Optional[str]]:
        url = f"{self.base_url}/{category}/enforcement.json"
        params = {
            "search": search_expr,
            "limit": min(max(limit, 25), 100),
            "sort": "report_date:desc",
        }
        try:
            resp = await request_with_retry(client, "GET", url, params=params)
        except httpx.TimeoutException as exc:
            return [], "degraded", f"{category}: timeout ({exc})", None
        except httpx.HTTPError as exc:
            return [], "error", f"{category}: HTTP error ({exc})", None

        if resp.status_code == 404:
            return [], "empty", None, None

        if resp.status_code == 403:
            return [], "degraded", f"{category}: HTTP 403 Forbidden", None

        if resp.status_code >= 400:
            return [], "error", f"{category}: HTTP {resp.status_code}", None

        try:
            payload = resp.json()
        except ValueError as exc:
            return [], "error", f"{category}: invalid JSON ({exc})", None

        if isinstance(payload, dict) and "error" in payload:
            err_code = str(payload["error"].get("code", ""))
            if err_code.upper() == "NOT_FOUND":
                return [], "empty", None, None
            return [], "error", f"{category}: API error {payload['error']}", None

        meta = payload.get("meta") if isinstance(payload, dict) else None
        raw_last_updated = meta.get("last_updated") if isinstance(meta, dict) else None
        last_updated = parse_date_to_iso(raw_last_updated) or (
            str(raw_last_updated).strip() if raw_last_updated else None
        )

        results = payload.get("results", []) if isinstance(payload, dict) else []
        records: list[UnifiedRecallRecord] = []
        for raw_item in results:
            if isinstance(raw_item, dict):
                rec = _parse_fda_record(raw_item, category)
                if rec is not None:
                    records.append(rec)

        return records, ("ok" if records else "empty"), None, last_updated

    async def fetch(
        self,
        actor_input: ActorInput,
        client: httpx.AsyncClient,
    ) -> tuple[list[UnifiedRecallRecord], SourceDiagnostic]:
        started = time.perf_counter()

        if not actor_input.query:
            return [], SourceDiagnostic(
                agency="FDA",
                status="empty",
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                records_fetched=0,
                error_detail=None,
            )

        search_expr = build_openfda_search_query(actor_input.query, actor_input.date_from)
        if not search_expr:
            return [], SourceDiagnostic(
                agency="FDA",
                status="empty",
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                records_fetched=0,
                error_detail="Query contained no searchable tokens after Lucene sanitization.",
            )

        categories = (
            ["food", "drug", "device"]
            if actor_input.fda_category == "all"
            else [actor_input.fda_category]
        )

        cat_results = await asyncio.gather(
            *[
                self._fetch_category(cat, search_expr, actor_input.limit, client)
                for cat in categories
            ]
        )

        records: list[UnifiedRecallRecord] = []
        statuses: list[str] = []
        errors: list[str] = []
        last_updated_values: list[str] = []

        for cat_records, cat_status, cat_err, cat_last_updated in cat_results:
            records.extend(cat_records)
            statuses.append(cat_status)
            if cat_err:
                errors.append(cat_err)
            if cat_last_updated:
                last_updated_values.append(cat_last_updated)

        # Deduplicate across categories by uid & filter using max(recall_date, report_date)
        deduped: dict[str, UnifiedRecallRecord] = {}
        for rec in records:
            effective_date = _effective_fda_date(rec)
            if actor_input.date_from and effective_date and effective_date < actor_input.date_from:
                continue
            deduped.setdefault(rec.uid, rec)
        final_records = list(deduped.values())

        if actor_input.deduplicate_events:
            final_records = deduplicate_fda_events(final_records)

        source_last_updated = max(last_updated_values) if last_updated_values else None
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        if final_records:
            overall_status = "degraded" if errors else "ok"
        elif all(s == "empty" for s in statuses):
            overall_status = "empty"
        elif any(s == "error" for s in statuses):
            overall_status = "error"
        else:
            overall_status = "degraded"

        return final_records, SourceDiagnostic(
            agency="FDA",
            status=overall_status,  # type: ignore[arg-type]
            latency_ms=latency_ms,
            records_fetched=len(final_records),
            source_last_updated=source_last_updated,
            error_detail="; ".join(errors) if errors else None,
        )
