"""Unit tests for Pydantic v2 models and ActorInput validation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from src.models import ActorInput, RunSummary, SourceDiagnostic, UnifiedRecallRecord, make_uid


class TestActorInput:
    def test_valid_query_only_defaults(self) -> None:
        inp = ActorInput(query="  peanut butter  ")
        assert inp.query == "peanut butter"
        assert inp.agencies == ["fda", "cpsc", "nhtsa"]
        assert inp.fda_category == "all"
        assert inp.limit == 15
        assert inp.strict_sources is False
        assert inp.deduplicate_events is True
        assert inp.has_vehicle_lookup is False

    def test_opt_in_usda_agency_and_deduplicate_events_toggle(self) -> None:
        inp = ActorInput(
            query="chicken",
            agencies=["fda", "usda"],
            deduplicate_events=False,
        )
        assert inp.agencies == ["fda", "usda"]
        assert inp.deduplicate_events is False

    def test_valid_vin_without_query(self) -> None:
        inp = ActorInput(vin=" 1hgcm82633a004352 ")
        assert inp.vin == "1HGCM82633A004352"
        assert inp.query is None
        assert inp.has_vehicle_lookup is True

    def test_valid_vehicle_triple_without_query(self) -> None:
        inp = ActorInput(vehicle_make="Toyota", vehicle_model="Camry", vehicle_year=2021)
        assert inp.vehicle_make == "Toyota"
        assert inp.vehicle_model == "Camry"
        assert inp.vehicle_year == 2021
        assert inp.has_vehicle_lookup is True

    def test_rejects_empty_input(self) -> None:
        with pytest.raises(ValidationError, match="Must supply either"):
            ActorInput()

    def test_rejects_whitespace_only_query(self) -> None:
        with pytest.raises(ValidationError, match="Must supply either"):
            ActorInput(query="    ")

    def test_rejects_partial_vehicle_fields_without_query(self) -> None:
        with pytest.raises(ValidationError, match="Must supply either"):
            ActorInput(vehicle_make="Toyota", vehicle_model="Camry")

    @pytest.mark.parametrize(
        "bad_vin",
        [
            "12345",  # too short
            "1HGCM82633A0043529",  # too long
            "1HGCM82633I004352",  # contains I
            "1HGCM82633O004352",  # contains O
            "1HGCM82633Q004352",  # contains Q
            "1HGCM82633-004352",  # invalid char
        ],
    )
    def test_rejects_invalid_vin(self, bad_vin: str) -> None:
        with pytest.raises(ValidationError, match="Invalid VIN"):
            ActorInput(vin=bad_vin)

    def test_valid_date_from(self) -> None:
        inp = ActorInput(query="salmonella", date_from="2024-02-29")
        assert inp.date_from == "2024-02-29"

    @pytest.mark.parametrize("bad_date", ["2024/01/01", "01-01-2024", "2024-02-30", "not-a-date"])
    def test_rejects_invalid_date_from(self, bad_date: str) -> None:
        with pytest.raises(ValidationError):
            ActorInput(query="salmonella", date_from=bad_date)

    def test_agencies_deduplication_and_case_normalization(self) -> None:
        inp = ActorInput(query="stroller", agencies=["FDA", "cpsc", "fda"])  # type: ignore[list-item]
        assert inp.agencies == ["fda", "cpsc"]

    def test_rejects_empty_agencies_list(self) -> None:
        with pytest.raises(ValidationError):
            ActorInput(query="stroller", agencies=[])

    def test_rejects_unknown_agency(self) -> None:
        with pytest.raises(ValidationError):
            ActorInput(query="stroller", agencies=["epa"])  # type: ignore[list-item]

    def test_limit_bounds(self) -> None:
        assert ActorInput(query="battery", limit=1).limit == 1
        assert ActorInput(query="battery", limit=100).limit == 100
        with pytest.raises(ValidationError):
            ActorInput(query="battery", limit=0)
        with pytest.raises(ValidationError):
            ActorInput(query="battery", limit=101)


class TestUnifiedRecallRecord:
    def test_deterministic_uid_generation(self) -> None:
        uid1 = make_uid("FDA", "F-0123-2025")
        uid2 = make_uid("fda", " f-0123-2025 ")
        assert uid1 == uid2
        assert len(uid1) == 16

        rec = UnifiedRecallRecord(
            agency="FDA",
            sub_category="food",
            recall_number="F-0123-2025",
            recall_date="2025-01-15",
            status="Ongoing",
            hazard_severity="HIGH",
            severity_score=95,
            relevance_score=88.5,
            firm_or_manufacturer="Acme Foods",
            product_title="Creamy Peanut Butter 16oz",
            hazard_reason="Potential Salmonella contamination",
            affected_states=["CA", "NY"],
        )
        assert rec.uid == uid1

    def test_invalid_recall_date_rejected(self) -> None:
        with pytest.raises(ValidationError, match="YYYY-MM-DD"):
            UnifiedRecallRecord(
                agency="CPSC",
                sub_category="consumer_product",
                recall_number="25-100",
                recall_date="01/15/2025",
                product_title="Baby Stroller",
            )

    def test_source_diagnostic_and_run_summary(self) -> None:
        diag = SourceDiagnostic(
            agency="FDA",
            status="ok",
            latency_ms=210.5,
            records_fetched=12,
            source_last_updated="2026-02-20",
        )
        summary = RunSummary(
            query="peanut butter",
            total_candidates=12,
            records_returned=5,
            records_charged=5,
            total_latency_ms=420.1,
            diagnostics=[diag],
        )
        dumped = summary.model_dump()
        assert dumped["diagnostics"][0]["agency"] == "FDA"
        assert dumped["diagnostics"][0]["source_last_updated"] == "2026-02-20"
        assert dumped["records_charged"] == 5

    def test_private_full_description_excluded_from_json_dump(self) -> None:
        rec = UnifiedRecallRecord(
            agency="FDA",
            sub_category="food",
            recall_number="F-9999-2026",
            product_title="Short clean title",
        )
        rec._full_product_description = "Very long full un-truncated product description text"
        dumped = rec.model_dump()
        assert "_full_product_description" not in dumped
        assert rec._full_product_description.startswith("Very long")
