"""Offline unit tests for the openFDA connector."""

from __future__ import annotations

import httpx

from src.models import ActorInput
from src.sources.fda import (
    OpenFDASource,
    build_openfda_search_query,
    normalize_whitespace,
    sanitize_lucene_term,
    truncate_word_boundary,
)
from src.utils import create_http_client
from tests.conftest import load_json_fixture


class TestOpenFDAQueryBuilder:
    def test_sanitize_lucene_special_characters(self) -> None:
        raw = 'peanut+butter (organic): [test]* ^~"bad"\\/?!'
        cleaned = sanitize_lucene_term(raw)
        assert cleaned == "peanut butter organic test bad"

    def test_build_search_query_with_and_without_date_from(self) -> None:
        q1 = build_openfda_search_query("peanut butter")
        assert 'recalling_firm:"peanut butter"' in q1
        assert 'product_description:"peanut butter"' in q1
        assert 'reason_for_recall:"peanut butter"' in q1
        assert "report_date" not in q1

        q2 = build_openfda_search_query("peanut butter", date_from="2024-06-01")
        assert "AND report_date:[20240601 TO 20991231]" in q2


class TestOpenFDASource:
    async def test_multi_category_concurrency_and_severity_mapping(self) -> None:
        fixture = load_json_fixture("fda_enforcement.json")
        food_items = [r for r in fixture["results"] if r["product_type"] == "Food"]
        drug_items = [r for r in fixture["results"] if r["product_type"] == "Drugs"]
        requested_paths: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested_paths.append(request.url.path)
            if request.url.path == "/food/enforcement.json":
                return httpx.Response(200, json={"results": food_items})
            if request.url.path == "/drug/enforcement.json":
                return httpx.Response(200, json={"results": drug_items})
            if request.url.path == "/device/enforcement.json":
                return httpx.Response(
                    404, json={"error": {"code": "NOT_FOUND", "message": "No matches found!"}}
                )
            raise AssertionError(f"Unexpected path: {request.url.path}")

        transport = httpx.MockTransport(handler)
        source = OpenFDASource()
        inp = ActorInput(query="peanut butter", agencies=["fda"], fda_category="all")

        async with create_http_client(transport=transport) as client:
            records, diag = await source.fetch(inp, client)

        assert set(requested_paths) == {
            "/food/enforcement.json",
            "/drug/enforcement.json",
            "/device/enforcement.json",
        }
        assert diag.agency == "FDA"
        assert diag.status == "ok"
        assert diag.records_fetched == 3
        assert len(records) == 3

        by_num = {r.recall_number: r for r in records}
        # Class I -> HIGH, YYYYMMDD -> YYYY-MM-DD, Nationwide
        r1 = by_num["F-1042-2025"]
        assert r1.hazard_severity == "HIGH"
        assert r1.severity_score == 95
        assert r1.recall_date == "2025-01-18"
        assert r1.status == "Ongoing"
        assert r1.affected_states == ["NATIONWIDE"]
        assert r1.sub_category == "food"
        assert "Event=94123" in (r1.source_url or "")

        # Class II -> MEDIUM, states parsed
        r2 = by_num["F-1043-2025"]
        assert r2.hazard_severity == "MEDIUM"
        assert r2.severity_score == 65
        assert r2.status == "Closed"
        assert r2.affected_states == ["CA", "OR", "WA"]

        # Class III -> LOW
        r3 = by_num["D-0211-2025"]
        assert r3.hazard_severity == "LOW"
        assert r3.severity_score == 35
        assert r3.status == "Terminated"
        assert r3.affected_states == ["FL", "NY", "TX"]

    async def test_404_handled_as_empty_not_exception(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                404, json={"error": {"code": "NOT_FOUND", "message": "No matches found!"}}
            )

        transport = httpx.MockTransport(handler)
        source = OpenFDASource()
        inp = ActorInput(query="nonexistent_xyz_product", agencies=["fda"], fda_category="food")

        async with create_http_client(transport=transport) as client:
            records, diag = await source.fetch(inp, client)

        assert records == []
        assert diag.status == "empty"
        assert diag.error_detail is None

    async def test_skips_cleanly_when_vin_only_without_query(self) -> None:
        called = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            called["count"] += 1
            return httpx.Response(200, json={"results": []})

        transport = httpx.MockTransport(handler)
        source = OpenFDASource()
        inp = ActorInput(vin="1HGCM82633A004352", agencies=["fda", "nhtsa"])

        async with create_http_client(transport=transport) as client:
            records, diag = await source.fetch(inp, client)

        assert called["count"] == 0
        assert records == []
        assert diag.status == "empty"

    async def test_partial_timeout_degrades_gracefully(self) -> None:
        fixture = load_json_fixture("fda_enforcement.json")

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/food/enforcement.json":
                return httpx.Response(200, json={"results": [fixture["results"][0]]})
            raise httpx.ReadTimeout("timed out")

        transport = httpx.MockTransport(handler)
        source = OpenFDASource()
        inp = ActorInput(query="peanut butter", agencies=["fda"], fda_category="all")

        async with create_http_client(transport=transport) as client:
            records, diag = await source.fetch(inp, client)

        assert len(records) == 1
        assert diag.status == "degraded"
        assert diag.error_detail is not None
        assert "timeout" in diag.error_detail

    def test_whitespace_normalization_and_word_boundary_truncation(self) -> None:
        messy = (
            "Acme   Foods    \n\t   Gourmet   Assorted   Snack   Pack   "
            + ("crispy almond granola bars " * 15)
            + "***MatchaFlavor"
        )
        normalized = normalize_whitespace(messy)
        assert "  " not in normalized
        assert "\n" not in normalized

        truncated = truncate_word_boundary(messy, max_length=120)
        assert len(truncated) <= 120
        assert truncated.endswith("…")
        assert "  " not in truncated
        assert not truncated.endswith("***Ma…")
        # Word right before ellipsis must be a complete word from the normalized text
        last_word = truncated[:-1].split()[-1]
        assert last_word in normalized.split()

    async def test_multi_sku_event_id_deduplication_and_meta_last_updated(self) -> None:
        multi_sku_payload = {
            "meta": {"last_updated": "2026-02-24"},
            "results": [
                {
                    "event_id": "99001",
                    "recall_number": "F-0501-2026",
                    "status": "Ongoing",
                    "classification": "Class I",
                    "product_type": "Food",
                    "recalling_firm": "NutriCorp LLC",
                    "product_description": "Peanut Butter Cups 2-Pack, SKU A",
                    "reason_for_recall": "Potential Salmonella contamination",
                    "recall_initiation_date": "20251220",
                    "report_date": "20260218",
                    "distribution_pattern": "Nationwide",
                },
                {
                    "event_id": "99001",
                    "recall_number": "F-0502-2026",
                    "status": "Ongoing",
                    "classification": "Class I",
                    "product_type": "Food",
                    "recalling_firm": "NutriCorp LLC",
                    "product_description": "Peanut Butter Cups 6-Pack, SKU B",
                    "reason_for_recall": "Potential Salmonella contamination",
                    "recall_initiation_date": "20251220",
                    "report_date": "20260218",
                    "distribution_pattern": "Nationwide",
                },
                {
                    "event_id": "99001",
                    "recall_number": "F-0503-2026",
                    "status": "Ongoing",
                    "classification": "Class I",
                    "product_type": "Food",
                    "recalling_firm": "NutriCorp LLC",
                    "product_description": "Peanut Butter Cups Family Size, SKU C",
                    "reason_for_recall": "Potential Salmonella contamination",
                    "recall_initiation_date": "20251220",
                    "report_date": "20260218",
                    "distribution_pattern": "Nationwide",
                },
            ],
        }

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=multi_sku_payload)

        transport = httpx.MockTransport(handler)
        source = OpenFDASource()

        # 1. With deduplicate_events=True and date_from="2026-01-01":
        #    initiated in Dec 2025 but reported Feb 2026 MUST survive date_from filter,
        #    and all 3 SKUs sharing event_id=99001 collapse into 1 representative record.
        inp_dedup = ActorInput(
            query="peanut butter",
            agencies=["fda"],
            fda_category="food",
            date_from="2026-01-01",
            deduplicate_events=True,
        )
        async with create_http_client(transport=transport) as client:
            recs_dedup, diag_dedup = await source.fetch(inp_dedup, client)

        assert diag_dedup.status == "ok"
        assert diag_dedup.source_last_updated == "2026-02-24"
        assert len(recs_dedup) == 1
        assert recs_dedup[0].raw_metadata["sku_count"] == 3
        assert recs_dedup[0].raw_metadata["related_recall_numbers"] == [
            "F-0501-2026",
            "F-0502-2026",
            "F-0503-2026",
        ]
        # Merged full descriptions preserve all SKU text for downstream relevance scoring
        assert "Family Size" in (recs_dedup[0]._full_product_description or "")

        # 2. With deduplicate_events=False, all 3 individual SKU records are returned
        inp_raw = ActorInput(
            query="peanut butter",
            agencies=["fda"],
            fda_category="food",
            date_from="2026-01-01",
            deduplicate_events=False,
        )
        async with create_http_client(transport=transport) as client:
            recs_raw, diag_raw = await source.fetch(inp_raw, client)

        assert diag_raw.status == "ok"
        assert len(recs_raw) == 3
