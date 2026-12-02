"""Offline unit tests for the CPSC SaferProducts connector."""

from __future__ import annotations

import httpx
import pytest

from src.models import ActorInput
from src.sources.cpsc import (
    ALLOWED_CPSC_PARAMS,
    CPSCSource,
    build_cpsc_params,
    default_cpsc_date_from,
)
from src.utils import create_http_client
from tests.conftest import load_json_fixture


class TestCPSCParamAllowlist:
    def test_strict_case_sensitive_param_allowlist(self) -> None:
        params = build_cpsc_params(
            field_name="ProductName", query="stroller", date_from="2024-01-01"
        )
        assert set(params.keys()).issubset(ALLOWED_CPSC_PARAMS)
        assert params == {
            "format": "json",
            "ProductName": "stroller",
            "RecallDateStart": "2024-01-01",
        }

    def test_rejects_misspelled_or_lowercase_param_name(self) -> None:
        with pytest.raises(ValueError, match="Unsupported CPSC query parameter"):
            build_cpsc_params(field_name="productname", query="stroller")


class TestCPSCSource:
    async def test_dual_query_merge_deduplication_and_normalization(self) -> None:
        fixture = load_json_fixture("cpsc_recalls.json")
        seen_params: list[dict[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            params = dict(request.url.params)
            seen_params.append(params)
            assert set(params.keys()).issubset(ALLOWED_CPSC_PARAMS)
            if "ProductName" in params:
                return httpx.Response(200, json=fixture["by_product_name"])
            if "RecallTitle" in params:
                return httpx.Response(200, json=fixture["by_recall_title"])
            raise AssertionError(f"Unexpected params: {params}")

        transport = httpx.MockTransport(handler)
        source = CPSCSource()
        inp = ActorInput(query="stroller", agencies=["cpsc"])

        async with create_http_client(transport=transport) as client:
            records, diag = await source.fetch(inp, client)

        assert len(seen_params) == 2
        assert any("ProductName" in p for p in seen_params)
        assert any("RecallTitle" in p for p in seen_params)

        # 2 from ProductName + 2 from RecallTitle with 25-042 duplicated -> 3 unique records
        assert diag.agency == "CPSC"
        assert diag.status == "ok"
        assert diag.records_fetched == 3
        assert len(records) == 3

        by_num = {r.recall_number: r for r in records}
        assert set(by_num.keys()) == {"25-042", "24-318", "25-099"}

        r1 = by_num["25-042"]
        assert r1.recall_date == "2025-01-23"
        assert r1.hazard_severity == "HIGH"  # choking
        assert r1.affected_states == ["NATIONWIDE"]
        assert r1.firm_or_manufacturer == "SafeRide Juvenile Products LLC"
        assert r1.raw_metadata["upcs"] == ["812345001122"]

        r2 = by_num["24-318"]
        assert r2.recall_date == "2024-09-12"
        assert r2.hazard_severity == "MEDIUM"  # fall and injury
        assert r2.affected_states == ["CA", "NV"]

        r3 = by_num["25-099"]
        assert r3.recall_date == "2025-02-14"
        assert r3.hazard_severity == "HIGH"  # fire and burn

    async def test_handles_http_200_error_payload_gracefully(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"Message": "An error has occurred."})

        transport = httpx.MockTransport(handler)
        source = CPSCSource()
        inp = ActorInput(query="stroller", agencies=["cpsc"])

        async with create_http_client(transport=transport) as client:
            records, diag = await source.fetch(inp, client)

        assert records == []
        assert diag.status == "degraded"
        assert diag.error_detail is not None
        assert "HTTP 200 error payload" in diag.error_detail

    async def test_handles_403_datacenter_block_gracefully(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, text="Access Denied")

        transport = httpx.MockTransport(handler)
        source = CPSCSource()
        inp = ActorInput(query="stroller", agencies=["cpsc"])

        async with create_http_client(transport=transport) as client:
            records, diag = await source.fetch(inp, client)

        assert records == []
        assert diag.status == "degraded"
        assert diag.error_detail is not None
        assert "403" in diag.error_detail

    async def test_handles_malformed_json_gracefully(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html>maintenance page</html>")

        transport = httpx.MockTransport(handler)
        source = CPSCSource()
        inp = ActorInput(query="stroller", agencies=["cpsc"])

        async with create_http_client(transport=transport) as client:
            records, diag = await source.fetch(inp, client)

        assert records == []
        assert diag.status == "degraded"
        assert "malformed JSON" in (diag.error_detail or "")

    async def test_applies_default_lookback_date_when_date_from_omitted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fixture = load_json_fixture("cpsc_recalls.json")
        seen_params: list[dict[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_params.append(dict(request.url.params))
            return httpx.Response(200, json=fixture["by_product_name"])

        monkeypatch.delenv("CPSC_LOOKBACK_YEARS", raising=False)
        expected_start = default_cpsc_date_from()
        assert expected_start is not None

        source = CPSCSource()
        inp = ActorInput(query="stroller", agencies=["cpsc"])
        async with create_http_client(transport=httpx.MockTransport(handler)) as client:
            records, diag = await source.fetch(inp, client)

        assert diag.status == "ok"
        assert len(records) == 2
        assert all(p.get("RecallDateStart") == expected_start for p in seen_params)

        # CPSC_LOOKBACK_YEARS=0 disables default lookback
        monkeypatch.setenv("CPSC_LOOKBACK_YEARS", "0")
        assert default_cpsc_date_from() is None
