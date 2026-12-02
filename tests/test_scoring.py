"""Unit tests for relevance ranking, deduplication, noise filtering, and tie-breaking."""

from __future__ import annotations

from datetime import date

from src.models import UnifiedRecallRecord
from src.scoring import (
    compute_composite_score,
    compute_recency_score,
    compute_relevance_score,
    deduplicate_and_rank,
)


def _make_record(
    *,
    agency: str = "FDA",
    recall_number: str = "R-001",
    product_title: str = "Organic Creamy Peanut Butter",
    firm: str = "SunValley Nut Co.",
    hazard: str = "Potential Salmonella contamination",
    severity: str = "HIGH",
    severity_score: int = 95,
    recall_date: str | None = "2025-01-15",
) -> UnifiedRecallRecord:
    return UnifiedRecallRecord(
        agency=agency,  # type: ignore[arg-type]
        sub_category="food",
        recall_number=recall_number,
        recall_date=recall_date,
        status="Ongoing",
        hazard_severity=severity,  # type: ignore[arg-type]
        severity_score=severity_score,
        firm_or_manufacturer=firm,
        product_title=product_title,
        hazard_reason=hazard,
    )


class TestScoringEngine:
    def test_ranking_combines_relevance_severity_and_recency(self) -> None:
        ref = date(2025, 2, 1)
        high_recent = _make_record(
            recall_number="F-HIGH-NEW",
            product_title="Creamy Peanut Butter 16oz",
            severity="HIGH",
            severity_score=95,
            recall_date="2025-01-25",
        )
        low_old = _make_record(
            recall_number="F-LOW-OLD",
            product_title="Creamy Peanut Butter 16oz",
            severity="LOW",
            severity_score=35,
            recall_date="2021-01-01",
        )
        medium_recent = _make_record(
            recall_number="F-MED-NEW",
            product_title="Creamy Peanut Butter 16oz",
            severity="MEDIUM",
            severity_score=65,
            recall_date="2025-01-20",
        )

        ranked = deduplicate_and_rank(
            [low_old, medium_recent, high_recent],
            query="peanut butter",
            limit=10,
            reference_date=ref,
        )
        assert [r.recall_number for r in ranked] == [
            "F-HIGH-NEW",
            "F-MED-NEW",
            "F-LOW-OLD",
        ]
        assert ranked[0].relevance_score == 100.0

    def test_filters_low_confidence_noise_when_query_present(self) -> None:
        relevant = _make_record(
            recall_number="F-REL",
            product_title="Natural Peanut Butter Spread",
            hazard="Salmonella risk",
        )
        noise = _make_record(
            recall_number="F-NOISE",
            product_title="Stainless Steel Folding Ladder",
            firm="Acme Hardware",
            hazard="Rung collapse fall hazard",
        )

        noise_rel = compute_relevance_score(noise, "peanut butter")
        assert noise_rel < 25.0

        ranked = deduplicate_and_rank(
            [noise, relevant],
            query="peanut butter",
            limit=10,
            reference_date=date(2025, 2, 1),
        )
        assert [r.recall_number for r in ranked] == ["F-REL"]

    def test_vehicle_lookup_without_query_keeps_all_with_full_relevance(self) -> None:
        r1 = _make_record(
            agency="NHTSA",
            recall_number="23V123000",
            product_title="2021 TOYOTA CAMRY — AIR BAGS",
            severity="HIGH",
            severity_score=100,
            recall_date="2024-02-14",
        )
        r2 = _make_record(
            agency="NHTSA",
            recall_number="22V001000",
            product_title="2021 TOYOTA CAMRY — EXTERIOR LIGHTING",
            severity="LOW",
            severity_score=35,
            recall_date="2022-05-01",
        )

        ranked = deduplicate_and_rank(
            [r2, r1],
            query=None,
            limit=10,
            reference_date=date(2025, 2, 1),
        )
        assert [r.recall_number for r in ranked] == ["23V123000", "22V001000"]
        assert all(r.relevance_score == 100.0 for r in ranked)

    def test_deduplicates_by_uid_and_slices_to_limit(self) -> None:
        dup_a = _make_record(recall_number="F-100", severity="MEDIUM", severity_score=65)
        dup_b = _make_record(recall_number="F-100", severity="HIGH", severity_score=95)
        other1 = _make_record(recall_number="F-101", severity="HIGH", severity_score=90)
        other2 = _make_record(recall_number="F-102", severity="LOW", severity_score=35)

        ranked = deduplicate_and_rank(
            [dup_a, dup_b, other1, other2],
            query="peanut butter",
            limit=2,
            reference_date=date(2025, 2, 1),
        )
        assert len(ranked) == 2
        assert ranked[0].recall_number == "F-100"
        assert ranked[0].severity_score == 95  # kept higher-severity duplicate

    def test_deterministic_tie_breaking(self) -> None:
        ref = date(2025, 2, 1)
        a = _make_record(recall_number="F-001", recall_date="2025-01-20", severity_score=90)
        b = _make_record(recall_number="F-002", recall_date="2025-01-20", severity_score=90)

        ranked1 = deduplicate_and_rank([a, b], query="peanut butter", reference_date=ref)
        ranked2 = deduplicate_and_rank([b, a], query="peanut butter", reference_date=ref)
        assert [r.recall_number for r in ranked1] == ["F-002", "F-001"]
        assert [r.recall_number for r in ranked1] == [r.recall_number for r in ranked2]

    def test_recency_and_composite_math(self) -> None:
        ref = date(2025, 6, 1)
        assert compute_recency_score("2025-05-25", reference_date=ref) == 100.0
        assert compute_recency_score("2018-01-01", reference_date=ref) == 0.0
        assert compute_recency_score(None, reference_date=ref) == 20.0

        rec = _make_record(severity_score=80, recall_date="2025-05-25").model_copy(
            update={"relevance_score": 100.0}
        )
        # 0.60*100 + 0.25*80 + 0.15*100 = 60 + 20 + 15 = 95.0 (Ongoing has 0 penalty)
        assert compute_composite_score(rec, reference_date=ref) == 95.0

    def test_singular_plural_and_prefix_relevance_scoring(self) -> None:
        stroller_rec = _make_record(
            agency="CPSC",
            recall_number="25-042",
            product_title="SafeRide Recalls Compact Folding Baby Strollers Due to Fall Hazard",
            firm="SafeRide Juvenile Products LLC",
            hazard="Latch can disengage during use, posing fall hazard to infants.",
        )
        score = compute_relevance_score(stroller_rec, "stroller")
        assert score >= 95.0

        battery_rec = _make_record(
            agency="CPSC",
            recall_number="25-100",
            product_title="PowerMax Lithium-Ion Batteries Recalled Due to Fire Hazard",
            firm="PowerMax Inc.",
            hazard="Overheating risk",
        )
        assert compute_relevance_score(battery_rec, "lithium battery") >= 95.0

        # Unrelated product still rejected by false-positive guard
        unrelated = _make_record(
            agency="CPSC",
            recall_number="25-200",
            product_title="Ceramic Coffee Mugs Set of 4",
            firm="KitchenWare Co.",
            hazard="Handle can detach when hot.",
        )
        assert compute_relevance_score(unrelated, "stroller") < 25.0

    def test_long_description_fda_matching_beyond_truncated_title(self) -> None:
        long_prefix = "Assorted Gourmet Gift Basket containing " + ("premium snacks " * 25)
        full_desc = f"{long_prefix} and Organic Creamy Peanut Butter 16oz jar."
        rec = _make_record(
            recall_number="F-LONG-2026",
            product_title=long_prefix[:290] + "…",
            firm="GiftBox Distributors",
            hazard="Possible Salmonella contamination",
        )
        rec._full_product_description = full_desc

        # Query appears only past the truncated title, inside _full_product_description
        assert "peanut butter" not in rec.product_title.lower()
        score = compute_relevance_score(rec, "peanut butter")
        assert score >= 95.0

    def test_ongoing_outranks_terminated_and_report_date_boosts_recency(self) -> None:
        ref = date(2026, 2, 25)
        terminated = _make_record(
            recall_number="F-TERM",
            product_title="Creamy Peanut Butter 16oz",
            severity_score=95,
            recall_date="2026-02-20",
        ).model_copy(update={"status": "Terminated"})
        ongoing = _make_record(
            recall_number="F-ONGO",
            product_title="Creamy Peanut Butter 16oz",
            severity_score=95,
            recall_date="2026-02-20",
        ).model_copy(update={"status": "Ongoing"})

        ranked_status = deduplicate_and_rank(
            [terminated, ongoing],
            query="peanut butter",
            limit=5,
            reference_date=ref,
        )
        assert [r.recall_number for r in ranked_status] == ["F-ONGO", "F-TERM"]

        # FDA recall initiated in 2024 but reported in Feb 2026 should use report_date for recency
        newly_reported = _make_record(
            recall_number="F-NEWREP",
            product_title="Creamy Peanut Butter 16oz",
            severity_score=95,
            recall_date="2024-12-15",
        ).model_copy(update={"raw_metadata": {"report_date": "2026-02-20"}})
        old_reported = _make_record(
            recall_number="F-OLDREP",
            product_title="Creamy Peanut Butter 16oz",
            severity_score=95,
            recall_date="2025-01-15",
        ).model_copy(update={"raw_metadata": {"report_date": "2025-01-20"}})

        ranked_dates = deduplicate_and_rank(
            [old_reported, newly_reported],
            query="peanut butter",
            limit=5,
            reference_date=ref,
        )
        assert [r.recall_number for r in ranked_dates] == ["F-NEWREP", "F-OLDREP"]
