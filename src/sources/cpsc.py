"""CPSC SaferProducts.gov REST Web Services recall connector."""

from __future__ import annotations

import asyncio
import os
import time
from datetime import date, timedelta
from typing import Any, Mapping, Optional

import httpx

from src.models import (
    ActorInput,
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

CPSC_DEFAULT_BASE_URL = "https://www.saferproducts.gov/RestWebServices/Recall"
DEFAULT_CPSC_LOOKBACK_YEARS = 5
CPSC_REQUEST_TIMEOUT_SECONDS = 3.0

# CPSC silently ignores misspelled/lowercase query parameters and dumps its entire database.
ALLOWED_CPSC_PARAMS: frozenset[str] = frozenset(
    {"format", "ProductName", "RecallTitle", "RecallDateStart"}
)


def default_cpsc_date_from(*, reference_date: Optional[date] = None) -> Optional[str]:
    """Return rolling ISO RecallDateStart (default 5 years) so CPSC doesn't scan 50+ years back to 1973."""
    raw = os.environ.get("CPSC_LOOKBACK_YEARS")
    years = DEFAULT_CPSC_LOOKBACK_YEARS
    if raw is not None and raw.strip():
        try:
            years = int(raw.strip())
        except ValueError:
            years = DEFAULT_CPSC_LOOKBACK_YEARS
    if years <= 0:
        return None
    ref = reference_date or date.today()
    return (ref - timedelta(days=365 * years)).isoformat()


def build_cpsc_params(
    *,
    field_name: str,
    query: str,
    date_from: Optional[str] = None,
) -> dict[str, str]:
    """Build strictly allowlisted case-sensitive CPSC query parameters."""
    if field_name not in {"ProductName", "RecallTitle"}:
        raise ValueError(f"Unsupported CPSC query parameter: {field_name!r}")

    params: dict[str, str] = {
        "format": "json",
        field_name: query.strip(),
    }
    if date_from:
        params["RecallDateStart"] = date_from

    unknown = set(params.keys()) - ALLOWED_CPSC_PARAMS
    if unknown:
        raise ValueError(f"Non-allowlisted CPSC query parameters detected: {sorted(unknown)}")
    return params


def _extract_names(items: Any, key: str = "Name") -> list[str]:
    if not isinstance(items, list):
        return []
    out: list[str] = []
    for entry in items:
        if isinstance(entry, dict):
            val = str(entry.get(key) or "").strip()
            if val and val not in out:
                out.append(val)
    return out


def _detect_cpsc_200_error(payload: Any) -> Optional[str]:
    """Detect CPSC's quirk of returning error payloads inside HTTP 200 JSON responses."""
    if isinstance(payload, dict):
        for err_key in ("Message", "message", "Error", "error", "ExceptionMessage"):
            if err_key in payload:
                return f"CPSC HTTP 200 error payload: {payload[err_key]}"
        return f"Unexpected CPSC dict payload instead of recall list: {list(payload.keys())}"
    if isinstance(payload, str):
        return f"Unexpected CPSC string payload: {payload[:120]}"
    if not isinstance(payload, list):
        return f"Unexpected CPSC payload type: {type(payload).__name__}"
    return None


def _parse_cpsc_record(item: Mapping[str, Any]) -> Optional[UnifiedRecallRecord]:
    recall_number = str(item.get("RecallNumber") or item.get("RecallID") or "").strip()
    if not recall_number:
        return None

    title = str(item.get("Title") or "").strip()
    product_names = _extract_names(item.get("Products"), "Name")
    if title:
        product_title = title
    elif product_names:
        product_title = "; ".join(product_names[:3])
    else:
        product_title = f"CPSC Recall {recall_number}"

    hazards = _extract_names(item.get("Hazards"), "Name")
    injuries = _extract_names(item.get("Injuries"), "Name")
    description = str(item.get("Description") or "").strip()

    hazard_reason = "; ".join(hazards) if hazards else (description[:300] or "Unspecified CPSC hazard")
    severity_text = " ".join([hazard_reason, " ".join(injuries), title])
    severity, severity_score = infer_severity_from_text(severity_text)

    remedies = _extract_names(item.get("Remedies"), "Name")
    remedy = "; ".join(remedies) if remedies else None

    firms = (
        _extract_names(item.get("Manufacturers"), "Name")
        or _extract_names(item.get("Importers"), "Name")
        or _extract_names(item.get("Distributors"), "Name")
        or _extract_names(item.get("Retailers"), "Name")
    )
    firm = "; ".join(firms[:3]) if firms else "Unknown"

    recall_date = parse_date_to_iso(item.get("RecallDate"))
    source_url = str(item.get("URL") or "").strip() or None

    # Check if specific states are mentioned; CPSC recalls are nationwide by default
    retailers_text = " ".join(_extract_names(item.get("Retailers"), "Name"))
    states = normalize_states(f"{retailers_text} {description}")
    if not states:
        states = ["NATIONWIDE"]

    upcs = _extract_names(item.get("ProductUPCs"), "UPC")
    models = _extract_names(item.get("Products"), "Model")
    units = _extract_names(item.get("Products"), "NumberOfUnits")

    raw_metadata: dict[str, Any] = {
        "recall_id": item.get("RecallID"),
        "products": product_names[:5] if product_names else None,
        "models": models[:5] if models else None,
        "upcs": upcs[:10] if upcs else None,
        "units": units[:3] if units else None,
        "injuries": injuries[:3] if injuries else None,
    }
    raw_metadata = {k: v for k, v in raw_metadata.items() if v not in (None, "", [])}

    return UnifiedRecallRecord(
        uid=make_uid("CPSC", recall_number),
        agency="CPSC",
        sub_category="consumer_product",
        recall_number=recall_number,
        recall_date=recall_date,
        status="Active",
        hazard_severity=severity,
        severity_score=severity_score,
        firm_or_manufacturer=firm,
        product_title=product_title[:400],
        hazard_reason=hazard_reason,
        remedy_or_action=remedy,
        affected_states=states,
        source_url=source_url,
        raw_metadata=raw_metadata,
    )


class CPSCSource(BaseRecallSource):
    """Concurrent dual-query CPSC SaferProducts connector."""

    agency_key = "cpsc"
    agency_label = "CPSC"

    def __init__(self, base_url: Optional[str] = None) -> None:
        self.base_url = (
            base_url
            or os.environ.get("US_RECALL_SHIELD_CPSC_BASE_URL")
            or CPSC_DEFAULT_BASE_URL
        ).rstrip("/")

    async def _fetch_single(
        self,
        field_name: str,
        query: str,
        date_from: Optional[str],
        client: httpx.AsyncClient,
    ) -> tuple[list[dict[str, Any]], str, Optional[str]]:
        params = build_cpsc_params(field_name=field_name, query=query, date_from=date_from)
        try:
            resp = await request_with_retry(
                client,
                "GET",
                self.base_url,
                params=params,
                timeout=CPSC_REQUEST_TIMEOUT_SECONDS,
                max_retries=1,
            )
        except httpx.TimeoutException as exc:
            return [], "degraded", f"CPSC {field_name}: timeout ({exc})"
        except httpx.HTTPError as exc:
            return [], "error", f"CPSC {field_name}: HTTP error ({exc})"

        if resp.status_code == 403:
            return [], "degraded", f"CPSC {field_name}: HTTP 403 Forbidden (datacenter/WAF block)"

        if resp.status_code == 404:
            return [], "empty", None

        if resp.status_code >= 400:
            return [], "error", f"CPSC {field_name}: HTTP {resp.status_code}"

        try:
            payload = resp.json()
        except ValueError as exc:
            return [], "degraded", f"CPSC {field_name}: malformed JSON ({exc})"

        err_msg = _detect_cpsc_200_error(payload)
        if err_msg is not None:
            return [], "degraded", f"CPSC {field_name}: {err_msg}"

        items = [entry for entry in payload if isinstance(entry, dict)]
        return items, ("ok" if items else "empty"), None

    async def fetch(
        self,
        actor_input: ActorInput,
        client: httpx.AsyncClient,
    ) -> tuple[list[UnifiedRecallRecord], SourceDiagnostic]:
        started = time.perf_counter()

        if not actor_input.query:
            return [], SourceDiagnostic(
                agency="CPSC",
                status="empty",
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                records_fetched=0,
                error_detail=None,
            )

        effective_date_from = actor_input.date_from or default_cpsc_date_from()

        # Fire concurrent ProductName and RecallTitle searches to maximize recall coverage
        res_product, res_title = await asyncio.gather(
            self._fetch_single("ProductName", actor_input.query, effective_date_from, client),
            self._fetch_single("RecallTitle", actor_input.query, effective_date_from, client),
        )

        merged_raw: dict[str, dict[str, Any]] = {}
        statuses: list[str] = []
        errors: list[str] = []

        for items, status, err in (res_product, res_title):
            statuses.append(status)
            if err:
                errors.append(err)
            for item in items:
                key = str(item.get("RecallNumber") or item.get("RecallID") or "").strip()
                if key and key not in merged_raw:
                    merged_raw[key] = item

        records: list[UnifiedRecallRecord] = []
        for raw_item in merged_raw.values():
            rec = _parse_cpsc_record(raw_item)
            if rec is None:
                continue
            if actor_input.date_from and rec.recall_date and rec.recall_date < actor_input.date_from:
                continue
            records.append(rec)

        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        if records:
            overall_status = "degraded" if errors else "ok"
        elif all(s == "empty" for s in statuses):
            overall_status = "empty"
        elif any(s == "error" for s in statuses):
            overall_status = "error"
        else:
            overall_status = "degraded"

        return records, SourceDiagnostic(
            agency="CPSC",
            status=overall_status,  # type: ignore[arg-type]
            latency_ms=latency_ms,
            records_fetched=len(records),
            error_detail="; ".join(errors) if errors else None,
        )
