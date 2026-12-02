"""NHTSA Vehicle & VIN Recall connector (vPIC VIN decoder + recallsByVehicle API)."""

from __future__ import annotations

import os
import time
from typing import Any, Mapping, Optional

import httpx

from src.models import (
    ActorInput,
    HazardSeverity,
    SourceDiagnostic,
    UnifiedRecallRecord,
    make_uid,
)
from src.sources.base import BaseRecallSource
from src.utils import infer_severity_from_text, parse_date_to_iso, request_with_retry

NHTSA_VPIC_DEFAULT_BASE_URL = "https://vpic.nhtsa.dot.gov/api/vehicles"
NHTSA_RECALLS_DEFAULT_BASE_URL = "https://api.nhtsa.gov/recalls"
DEFAULT_NHTSA_TIMEOUT_SECONDS = 9.0


def get_nhtsa_timeout_seconds() -> float:
    """Return adaptive NHTSA timeout budget (configurable via NHTSA_TIMEOUT_SECONDS)."""
    raw = os.environ.get("NHTSA_TIMEOUT_SECONDS")
    if raw is None or not raw.strip():
        return DEFAULT_NHTSA_TIMEOUT_SECONDS
    try:
        parsed = float(raw.strip())
        return max(0.1, parsed)
    except ValueError:
        return DEFAULT_NHTSA_TIMEOUT_SECONDS


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes"}
    return bool(value)


def _map_nhtsa_severity(item: Mapping[str, Any], hazard_text: str) -> tuple[HazardSeverity, int]:
    park_it = _as_bool(item.get("parkIt") or item.get("ParkIt"))
    park_outside = _as_bool(item.get("parkOutSide") or item.get("ParkOutSide"))
    if park_it:
        return "HIGH", 100
    if park_outside:
        return "HIGH", 95
    return infer_severity_from_text(hazard_text)


def _parse_nhtsa_record(
    item: Mapping[str, Any],
    *,
    make: str,
    model: str,
    model_year: str,
    vin: Optional[str] = None,
) -> Optional[UnifiedRecallRecord]:
    campaign_number = str(item.get("NHTSACampaignNumber") or "").strip()
    if not campaign_number:
        return None

    rec_make = str(item.get("Make") or make).strip()
    rec_model = str(item.get("Model") or model).strip()
    rec_year = str(item.get("ModelYear") or model_year).strip()
    component = str(item.get("Component") or "Vehicle Component").strip()

    product_title = f"{rec_year} {rec_make} {rec_model} — {component}".strip()
    summary = str(item.get("Summary") or "").strip()
    consequence = str(item.get("Consequence") or "").strip()
    if consequence and summary:
        hazard_reason = f"{consequence} ({summary[:240]})"
    else:
        hazard_reason = consequence or summary or f"NHTSA Safety Recall ({component})"

    remedy = str(item.get("Remedy") or "").strip() or None
    manufacturer = str(item.get("Manufacturer") or rec_make or "Unknown").strip()

    severity, severity_score = _map_nhtsa_severity(
        item, f"{component} {consequence} {summary}"
    )

    recall_date = parse_date_to_iso(item.get("ReportReceivedDate"), dayfirst=True)
    park_it = _as_bool(item.get("parkIt") or item.get("ParkIt"))
    park_outside = _as_bool(item.get("parkOutSide") or item.get("ParkOutSide"))

    raw_metadata: dict[str, Any] = {
        "campaign_number": campaign_number,
        "component": component,
        "make": rec_make,
        "model": rec_model,
        "model_year": rec_year,
        "park_it": park_it,
        "park_outside": park_outside,
        "vin": vin,
        "notes": item.get("Notes") or None,
    }
    raw_metadata = {k: v for k, v in raw_metadata.items() if v not in (None, "")}

    return UnifiedRecallRecord(
        uid=make_uid("NHTSA", campaign_number),
        agency="NHTSA",
        sub_category="vehicle",
        recall_number=campaign_number,
        recall_date=recall_date,
        status="Active",
        hazard_severity=severity,
        severity_score=severity_score,
        firm_or_manufacturer=manufacturer,
        product_title=product_title[:400],
        hazard_reason=hazard_reason,
        remedy_or_action=remedy,
        affected_states=["NATIONWIDE"],
        source_url=f"https://www.nhtsa.gov/recalls?nhtsaId={campaign_number}",
        raw_metadata=raw_metadata,
    )


class NHTSASource(BaseRecallSource):
    """NHTSA VIN decoding + vehicle recall lookup connector."""

    agency_key = "nhtsa"
    agency_label = "NHTSA"

    def __init__(
        self,
        vpic_base_url: Optional[str] = None,
        recalls_base_url: Optional[str] = None,
    ) -> None:
        self.vpic_base_url = (
            vpic_base_url
            or os.environ.get("US_RECALL_SHIELD_NHTSA_VPIC_BASE_URL")
            or NHTSA_VPIC_DEFAULT_BASE_URL
        ).rstrip("/")
        self.recalls_base_url = (
            recalls_base_url
            or os.environ.get("US_RECALL_SHIELD_NHTSA_RECALLS_BASE_URL")
            or NHTSA_RECALLS_DEFAULT_BASE_URL
        ).rstrip("/")

    async def _decode_vin(
        self,
        vin: str,
        client: httpx.AsyncClient,
        *,
        timeout: Optional[float] = None,
    ) -> tuple[Optional[tuple[str, str, str]], Optional[str]]:
        url = f"{self.vpic_base_url}/DecodeVinValues/{vin}"
        try:
            resp = await request_with_retry(
                client, "GET", url, params={"format": "json"}, timeout=timeout
            )
        except httpx.TimeoutException as exc:
            return None, f"NHTSA vPIC VIN decode timeout ({exc})"
        except httpx.HTTPError as exc:
            return None, f"NHTSA vPIC VIN decode HTTP error ({exc})"

        if resp.status_code >= 400:
            return None, f"NHTSA vPIC VIN decode HTTP {resp.status_code}"

        try:
            payload = resp.json()
        except ValueError as exc:
            return None, f"NHTSA vPIC invalid JSON ({exc})"

        results = payload.get("Results", []) if isinstance(payload, dict) else []
        if not results or not isinstance(results[0], dict):
            return None, f"NHTSA vPIC returned no decode results for VIN {vin}"

        decoded = results[0]
        make = str(decoded.get("Make") or "").strip()
        model = str(decoded.get("Model") or "").strip()
        year = str(decoded.get("ModelYear") or "").strip()

        if not (make and model and year):
            err_text = str(decoded.get("ErrorText") or "Could not decode Make/Model/ModelYear")
            return None, f"Invalid or undecodable VIN {vin}: {err_text}"

        return (make, model, year), None

    async def fetch(
        self,
        actor_input: ActorInput,
        client: httpx.AsyncClient,
        *,
        request_timeout: Optional[float] = None,
    ) -> tuple[list[UnifiedRecallRecord], SourceDiagnostic]:
        started = time.perf_counter()
        effective_timeout = (
            request_timeout if request_timeout is not None else get_nhtsa_timeout_seconds()
        )

        # Skip cleanly when only keyword query is supplied and no vehicle fields are set
        if not actor_input.has_vehicle_lookup:
            return [], SourceDiagnostic(
                agency="NHTSA",
                status="empty",
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                records_fetched=0,
                error_detail=None,
            )

        make: str
        model: str
        model_year: str

        if actor_input.vin:
            decoded, err = await self._decode_vin(
                actor_input.vin, client, timeout=effective_timeout
            )
            if decoded is None:
                status = "degraded" if err and "timeout" in err.lower() else "error"
                return [], SourceDiagnostic(
                    agency="NHTSA",
                    status=status,  # type: ignore[arg-type]
                    latency_ms=round((time.perf_counter() - started) * 1000, 2),
                    records_fetched=0,
                    error_detail=err,
                )
            make, model, model_year = decoded
        else:
            assert actor_input.vehicle_make is not None
            assert actor_input.vehicle_model is not None
            assert actor_input.vehicle_year is not None
            make = actor_input.vehicle_make
            model = actor_input.vehicle_model
            model_year = str(actor_input.vehicle_year)

        url = f"{self.recalls_base_url}/recallsByVehicle"
        params = {"make": make, "model": model, "modelYear": model_year}

        try:
            resp = await request_with_retry(
                client, "GET", url, params=params, timeout=effective_timeout
            )
        except httpx.TimeoutException as exc:
            return [], SourceDiagnostic(
                agency="NHTSA",
                status="degraded",
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                records_fetched=0,
                error_detail=f"NHTSA recallsByVehicle timeout ({exc})",
            )
        except httpx.HTTPError as exc:
            return [], SourceDiagnostic(
                agency="NHTSA",
                status="error",
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                records_fetched=0,
                error_detail=f"NHTSA recallsByVehicle HTTP error ({exc})",
            )

        if resp.status_code in {400, 404}:
            # NHTSA returns 400/404 when make/model/year has zero recall records
            return [], SourceDiagnostic(
                agency="NHTSA",
                status="empty",
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                records_fetched=0,
                error_detail=None,
            )

        if resp.status_code >= 400:
            return [], SourceDiagnostic(
                agency="NHTSA",
                status="error",
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                records_fetched=0,
                error_detail=f"NHTSA recallsByVehicle HTTP {resp.status_code}",
            )

        try:
            payload = resp.json()
        except ValueError as exc:
            return [], SourceDiagnostic(
                agency="NHTSA",
                status="error",
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                records_fetched=0,
                error_detail=f"NHTSA invalid JSON ({exc})",
            )

        raw_results = payload.get("results", []) if isinstance(payload, dict) else []
        records: list[UnifiedRecallRecord] = []
        seen_uids: set[str] = set()

        for raw_item in raw_results:
            if not isinstance(raw_item, dict):
                continue
            rec = _parse_nhtsa_record(
                raw_item,
                make=make,
                model=model,
                model_year=model_year,
                vin=actor_input.vin,
            )
            if rec is None or rec.uid in seen_uids:
                continue
            if actor_input.date_from and rec.recall_date and rec.recall_date < actor_input.date_from:
                continue
            seen_uids.add(rec.uid)
            records.append(rec)

        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        return records, SourceDiagnostic(
            agency="NHTSA",
            status="ok" if records else "empty",
            latency_ms=latency_ms,
            records_fetched=len(records),
            error_detail=None,
        )
