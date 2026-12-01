"""Offline unit tests for the NHTSA Vehicle & VIN Recall connector."""

from __future__ import annotations

import httpx

from src.models import ActorInput
from src.sources.nhtsa import NHTSASource
from src.utils import create_http_client
from tests.conftest import load_json_fixture


class TestNHTSASource:
    async def test_vin_decode_chains_to_recalls_and_escalates_park_flags(self) -> None:
        vin_fixture = load_json_fixture("nhtsa_vin_decode.json")
        recalls_fixture = load_json_fixture("nhtsa_recalls.json")
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            if "/DecodeVinValues/1HGCM82633A004352" in request.url.path:
                return httpx.Response(200, json=vin_fixture)
            if request.url.path.endswith("/recallsByVehicle"):
                assert request.url.params["make"] == "HONDA"
                assert request.url.params["model"] == "Accord"
                assert request.url.params["modelYear"] == "2003"
                return httpx.Response(200, json=recalls_fixture)
            raise AssertionError(f"Unexpected URL: {request.url}")

        transport = httpx.MockTransport(handler)
        source = NHTSASource()
        inp = ActorInput(vin="1HGCM82633A004352", agencies=["nhtsa"])

        async with create_http_client(transport=transport) as client:
            records, diag = await source.fetch(inp, client)

        assert len(calls) == 2
        assert diag.agency == "NHTSA"
        assert diag.status == "ok"
        assert diag.records_fetched == 2

        by_num = {r.recall_number: r for r in records}
        r_park_it = by_num["23V123000"]
        assert r_park_it.hazard_severity == "HIGH"
        assert r_park_it.severity_score == 100
        assert r_park_it.recall_date == "2024-02-14"  # DD/MM/YYYY -> YYYY-MM-DD
        assert r_park_it.raw_metadata["park_it"] is True
        assert r_park_it.raw_metadata["vin"] == "1HGCM82633A004352"

        r_park_out = by_num["22V456000"]
        assert r_park_out.hazard_severity == "HIGH"
        assert r_park_out.severity_score == 95
        assert r_park_out.recall_date == "2023-11-05"
        assert r_park_out.raw_metadata["park_outside"] is True

    async def test_direct_make_model_year_lookup(self) -> None:
        recalls_fixture = load_json_fixture("nhtsa_recalls.json")
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            assert request.url.path.endswith("/recallsByVehicle")
            assert request.url.params["make"] == "Toyota"
            assert request.url.params["model"] == "Camry"
            assert request.url.params["modelYear"] == "2021"
            return httpx.Response(200, json=recalls_fixture)

        transport = httpx.MockTransport(handler)
        source = NHTSASource()
        inp = ActorInput(
            vehicle_make="Toyota",
            vehicle_model="Camry",
            vehicle_year=2021,
            agencies=["nhtsa"],
            date_from="2024-01-01",
        )

        async with create_http_client(transport=transport) as client:
            records, diag = await source.fetch(inp, client)

        assert len(calls) == 1
        assert diag.status == "ok"
        # Only 2024-02-14 passes date_from="2024-01-01"
        assert len(records) == 1
        assert records[0].recall_number == "23V123000"

    async def test_undecodable_vin_returns_error_diagnostic(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "Count": 1,
                    "Results": [
                        {
                            "Make": "",
                            "Model": "",
                            "ModelYear": "",
                            "ErrorCode": "7",
                            "ErrorText": "7 - Manufacturer is not registered with NHTSA.",
                        }
                    ],
                },
            )

        transport = httpx.MockTransport(handler)
        source = NHTSASource()
        inp = ActorInput(vin="ZZZZZZZZZZZZZZZZZ", agencies=["nhtsa"])

        async with create_http_client(transport=transport) as client:
            records, diag = await source.fetch(inp, client)

        assert records == []
        assert diag.status == "error"
        assert "Invalid or undecodable VIN" in (diag.error_detail or "")

    async def test_skips_cleanly_when_only_keyword_query_supplied(self) -> None:
        called = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            called["count"] += 1
            return httpx.Response(200, json={"results": []})

        transport = httpx.MockTransport(handler)
        source = NHTSASource()
        inp = ActorInput(query="peanut butter", agencies=["fda", "nhtsa"])

        async with create_http_client(transport=transport) as client:
            records, diag = await source.fetch(inp, client)

        assert called["count"] == 0
        assert records == []
        assert diag.status == "empty"
        assert diag.error_detail is None
