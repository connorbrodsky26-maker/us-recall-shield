"""Strict Pydantic v2 data models and validators for us-recall-shield."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

AgencyInputKey = Literal["fda", "cpsc", "usda", "nhtsa"]
AgencyName = Literal["FDA", "CPSC", "USDA_FSIS", "NHTSA"]
FdaCategory = Literal["all", "food", "drug", "device"]
HazardSeverity = Literal["HIGH", "MEDIUM", "LOW", "UNKNOWN"]
DiagnosticStatus = Literal["ok", "empty", "degraded", "error"]

DEFAULT_AGENCIES: tuple[AgencyInputKey, ...] = ("fda", "cpsc", "nhtsa")

VIN_PATTERN = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
ISO_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SEVERITY_SCORE_MAP: dict[HazardSeverity, int] = {
    "HIGH": 95,
    "MEDIUM": 65,
    "LOW": 35,
    "UNKNOWN": 25,
}


def make_uid(agency: str, recall_number: str) -> str:
    """Return a deterministic 16-character SHA-256 hex digest for deduplication."""
    raw = f"{agency.strip().upper()}:{recall_number.strip().upper()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _clean_optional_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return str(value).strip() or None


class ActorInput(BaseModel):
    """Validated input schema for the us-recall-shield Apify Actor."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    query: Optional[str] = Field(
        default=None,
        description="Product name, brand, company, allergen, or hazard keyword.",
    )
    agencies: list[AgencyInputKey] = Field(
        default_factory=lambda: list(DEFAULT_AGENCIES),
        description="Federal agencies to query concurrently (usda is opt-in due to WAF blocking).",
    )
    fda_category: FdaCategory = Field(
        default="all",
        description="FDA enforcement sub-category filter.",
    )
    vin: Optional[str] = Field(
        default=None,
        description="17-character Vehicle Identification Number for NHTSA lookup.",
    )
    vehicle_make: Optional[str] = Field(
        default=None,
        description="Vehicle manufacturer name for NHTSA lookup.",
    )
    vehicle_model: Optional[str] = Field(
        default=None,
        description="Vehicle model name for NHTSA lookup.",
    )
    vehicle_year: Optional[int] = Field(
        default=None,
        ge=1966,
        le=2035,
        description="4-digit vehicle model year for NHTSA lookup.",
    )
    date_from: Optional[str] = Field(
        default=None,
        description="ISO-8601 date filter (YYYY-MM-DD). Only recalls on or after this date are returned.",
    )
    limit: int = Field(
        default=15,
        ge=1,
        le=100,
        description="Maximum unified recall records to return and bill.",
    )
    strict_sources: bool = Field(
        default=False,
        description="If True, fail the run on any upstream source error.",
    )
    deduplicate_events: bool = Field(
        default=True,
        description="If True, collapse multi-SKU FDA records sharing the same event_id into one record.",
    )

    @field_validator("query", "vehicle_make", "vehicle_model", "date_from", mode="before")
    @classmethod
    def _normalize_optional_strings(cls, value: Any) -> Optional[str]:
        return _clean_optional_str(value)

    @field_validator("vin", mode="before")
    @classmethod
    def _normalize_vin(cls, value: Any) -> Optional[str]:
        cleaned = _clean_optional_str(value)
        if cleaned is None:
            return None
        upper = cleaned.upper()
        if not VIN_PATTERN.match(upper):
            raise ValueError(
                "Invalid VIN: must be exactly 17 alphanumeric characters (excluding I, O, Q)."
            )
        return upper

    @field_validator("agencies", mode="before")
    @classmethod
    def _normalize_agencies(cls, value: Any) -> list[str]:
        if value is None:
            return list(DEFAULT_AGENCIES)
        if not isinstance(value, list):
            raise ValueError("agencies must be a list of agency identifiers.")
        seen: list[str] = []
        for item in value:
            norm = str(item).strip().lower()
            if norm not in seen:
                seen.append(norm)
        if not seen:
            raise ValueError("agencies must include at least one federal agency.")
        return seen

    @field_validator("fda_category", mode="before")
    @classmethod
    def _normalize_fda_category(cls, value: Any) -> str:
        if value is None or (isinstance(value, str) and not value.strip()):
            return "all"
        return str(value).strip().lower()

    @field_validator("date_from")
    @classmethod
    def _validate_date_from(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if not ISO_DATE_PATTERN.match(value):
            raise ValueError("date_from must be in ISO format YYYY-MM-DD.")
        try:
            datetime.strptime(value, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError(f"date_from is not a valid calendar date: {value}") from exc
        return value

    @model_validator(mode="after")
    def _validate_search_criteria(self) -> ActorInput:
        has_query = bool(self.query)
        has_vin = bool(self.vin)
        has_vehicle_triple = bool(
            self.vehicle_make and self.vehicle_model and self.vehicle_year is not None
        )
        if not (has_query or has_vin or has_vehicle_triple):
            raise ValueError(
                "Must supply either a non-empty `query`, a valid 17-character `vin`, "
                "or all three of `vehicle_make`, `vehicle_model`, and `vehicle_year`."
            )
        return self

    @property
    def has_vehicle_lookup(self) -> bool:
        """Return True if VIN or full Make/Model/Year vehicle parameters were provided."""
        return bool(
            self.vin
            or (self.vehicle_make and self.vehicle_model and self.vehicle_year is not None)
        )


class UnifiedRecallRecord(BaseModel):
    """Normalized U.S. federal recall record shared across FDA, CPSC, USDA FSIS, and NHTSA."""

    model_config = ConfigDict(str_strip_whitespace=True)

    uid: str = Field(
        default="",
        description="Deterministic SHA-256 short hash of `{agency}:{recall_number}`.",
    )
    agency: AgencyName
    sub_category: str = Field(min_length=1)
    recall_number: str = Field(min_length=1)
    recall_date: Optional[str] = Field(
        default=None,
        description="Normalized YYYY-MM-DD ISO date string.",
    )
    status: str = Field(default="Unknown")
    hazard_severity: HazardSeverity = Field(default="UNKNOWN")
    severity_score: int = Field(default=25, ge=0, le=100)
    relevance_score: float = Field(default=0.0, ge=0.0, le=100.0)
    firm_or_manufacturer: str = Field(default="Unknown")
    product_title: str = Field(min_length=1)
    hazard_reason: str = Field(default="Unspecified hazard")
    remedy_or_action: Optional[str] = Field(default=None)
    affected_states: list[str] = Field(default_factory=list)
    source_url: Optional[str] = Field(default=None)
    raw_metadata: dict[str, Any] = Field(default_factory=dict)

    # Full un-truncated description retained in-memory for relevance scoring only (omitted from JSON)
    _full_product_description: Optional[str] = PrivateAttr(default=None)

    @field_validator("recall_date")
    @classmethod
    def _validate_recall_date(cls, value: Optional[str]) -> Optional[str]:
        if value is None or value == "":
            return None
        if not ISO_DATE_PATTERN.match(value):
            raise ValueError(f"recall_date must be YYYY-MM-DD, got: {value!r}")
        datetime.strptime(value, "%Y-%m-%d")
        return value

    @model_validator(mode="after")
    def _ensure_uid(self) -> UnifiedRecallRecord:
        if not self.uid:
            self.uid = make_uid(self.agency, self.recall_number)
        return self


class SourceDiagnostic(BaseModel):
    """Per-agency execution telemetry and error/degradation diagnostics."""

    agency: str
    status: DiagnosticStatus
    latency_ms: float = Field(default=0.0, ge=0.0)
    records_fetched: int = Field(default=0, ge=0)
    source_last_updated: Optional[str] = Field(
        default=None,
        description="Upstream API dataset freshness date/timestamp (e.g., openFDA meta.last_updated).",
    )
    error_detail: Optional[str] = None


class RunSummary(BaseModel):
    """Compact summary written to the Actor Key-Value Store under key 'OUTPUT'."""

    query: Optional[str] = None
    vin: Optional[str] = None
    vehicle: Optional[str] = None
    date_from: Optional[str] = None
    total_candidates: int = 0
    records_returned: int = 0
    records_charged: int = 0
    charge_limit_reached: bool = False
    total_latency_ms: float = 0.0
    warnings: list[str] = Field(default_factory=list)
    diagnostics: list[SourceDiagnostic] = Field(default_factory=list)
