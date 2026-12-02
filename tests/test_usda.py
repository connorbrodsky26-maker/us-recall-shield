"""Offline unit tests for the USDA FSIS connector."""

from __future__ import annotations

from pathlib import Path

import httpx

from src.cache import TTLCache
from src.models import ActorInput
from src.sources.usda import USDAFSISSource, deduplicate_usda_records, extract_allergens
from src.utils import create_http_client
from tests.conftest import load_json_fixture


class TestUSDADeduplicationAndAllergens:
    def test_deduplicates_spanish_duplicates_preferring_english(self) -> None:
        raw = load_json_fixture("usda_fsis.json")
        # Fixture has 5 entries: 004-2025 (es then en), 031-2024 (en then es), 019-2024 (en)
        deduped = deduplicate_usda_records(raw)
        assert len(deduped) == 3
        by_num = {r["field_recall_number"]: r for r in deduped}
        assert by_num["004-2025"]["langcode"] == "en"
        assert "Recalls Ready-To-Eat Chicken Strips" in by_num["004-2025"]["field_title"]
        assert by_num["031-2024"]["langcode"] == "en"
        assert "Recalls Beef Jerky" in by_num["031-2024"]["field_title"]

    def test_extract_allergens(self) -> None:
        allergens = extract_allergens("Undeclared soy, wheat, peanuts, and eggs detected.")
        assert allergens == ["egg", "peanut", "wheat", "soy"]


class TestUSDAFSISSource:
    async def test_fetches_caches_filters_and_extracts_allergens(self, tmp_path: Path) -> None:
        fixture = load_json_fixture("usda_fsis.json")
        http_calls = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            http_calls["count"] += 1
            return httpx.Response(200, json=fixture)

        transport = httpx.MockTransport(handler)
        cache = TTLCache(cache_dir=tmp_path, default_ttl=3600.0)
        source = USDAFSISSource(cache=cache)

        async with create_http_client(transport=transport) as client:
            # First query populates cache
            inp1 = ActorInput(query="salmonella", agencies=["usda"])
            records1, diag1 = await source.fetch(inp1, client)
            assert http_calls["count"] == 1
            assert diag1.agency == "USDA_FSIS"
            assert diag1.status == "ok"
            assert len(records1) == 1
            assert records1[0].recall_number == "004-2025"
            assert records1[0].hazard_severity == "HIGH"
            assert records1[0].severity_score == 95
            assert records1[0].affected_states == ["NATIONWIDE"]
            assert records1[0].source_url == (
                "https://www.fsis.usda.gov/recalls-alerts/"
                "heartland-poultry-recalls-chicken-strips-004-2025"
            )
            assert "<p>" not in records1[0].hazard_reason

            # Second query hits cache — zero extra HTTP calls!
            inp2 = ActorInput(query="beef jerky", agencies=["usda"])
            records2, diag2 = await source.fetch(inp2, client)
            assert http_calls["count"] == 1
            assert diag2.status == "ok"
            assert len(records2) == 1
            assert records2[0].recall_number == "031-2024"
            assert records2[0].status == "Closed"
            assert records2[0].affected_states == ["IL", "IN", "OH"]
            assert set(records2[0].raw_metadata["allergens"]) == {"soy", "wheat"}

            # date_from filtering
            inp3 = ActorInput(query="egg", agencies=["usda"], date_from="2025-01-01")
            records3, diag3 = await source.fetch(inp3, client)
            assert records3 == []
            assert diag3.status == "empty"

    async def test_403_degrades_gracefully(self, tmp_path: Path) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, text="Forbidden")

        transport = httpx.MockTransport(handler)
        cache = TTLCache(cache_dir=tmp_path, default_ttl=3600.0)
        source = USDAFSISSource(cache=cache)
        inp = ActorInput(query="chicken", agencies=["usda"])

        async with create_http_client(transport=transport) as client:
            records, diag = await source.fetch(inp, client)

        assert records == []
        assert diag.agency == "USDA_FSIS"
        assert diag.status == "degraded"
        assert "403" in (diag.error_detail or "")

    async def test_timeout_degrades_gracefully(self, tmp_path: Path) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("USDA FSIS timed out")

        transport = httpx.MockTransport(handler)
        cache = TTLCache(cache_dir=tmp_path, default_ttl=3600.0)
        source = USDAFSISSource(cache=cache)
        inp = ActorInput(query="chicken", agencies=["usda"])

        async with create_http_client(transport=transport) as client:
            records, diag = await source.fetch(inp, client)

        assert records == []
        assert diag.status == "degraded"
        assert "timeout" in (diag.error_detail or "")

    async def test_fallback_rss_feed_used_when_primary_403(self, tmp_path: Path) -> None:
        rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0">
          <channel>
            <title>USDA FSIS Recalls</title>
            <item>
              <title>Recall 012-2026: Valley Farms Chicken Nuggets Due to Salmonella</title>
              <description>Possible Salmonella contamination in frozen chicken nuggets.</description>
              <link>https://www.fsis.usda.gov/recalls-alerts/valley-farms-012-2026</link>
              <pubDate>Mon, 16 Feb 2026 12:00:00 GMT</pubDate>
            </item>
          </channel>
        </rss>"""

        def handler(request: httpx.Request) -> httpx.Response:
            if "fallback.example" in str(request.url):
                return httpx.Response(
                    200, text=rss_xml, headers={"content-type": "application/rss+xml"}
                )
            return httpx.Response(403, text="Akamai WAF Forbidden")

        transport = httpx.MockTransport(handler)
        cache = TTLCache(cache_dir=tmp_path, default_ttl=3600.0)
        source = USDAFSISSource(
            fallback_url="https://fallback.example/usda-recalls.xml", cache=cache
        )
        inp = ActorInput(query="salmonella", agencies=["usda"])

        async with create_http_client(transport=transport) as client:
            records, diag = await source.fetch(inp, client)

        assert diag.status == "ok"
        assert len(records) == 1
        assert records[0].recall_number == "012-2026"
        assert records[0].recall_date == "2026-02-16"
        assert records[0].hazard_severity == "HIGH"
