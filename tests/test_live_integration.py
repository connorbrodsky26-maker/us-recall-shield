"""Live integration tests against real U.S. federal recall APIs (isolated with @pytest.mark.live)."""

from __future__ import annotations

import time

import pytest

from src.main import execute_recall_search
from src.models import ActorInput

pytestmark = pytest.mark.live


async def test_live_salmonella_cross_agency_under_4s() -> None:
    inp = ActorInput(
        query="salmonella",
        agencies=["fda", "cpsc", "usda"],
        limit=10,
    )
    started = time.perf_counter()
    records, diagnostics, _ = await execute_recall_search(inp)
    elapsed = time.perf_counter() - started

    diag_map = {d.agency: d for d in diagnostics}
    assert elapsed < 4.0, f"Cross-agency salmonella search took {elapsed:.2f}s (> 4.0s): {diag_map}"
    assert len(records) >= 1, f"Expected live salmonella recalls, diagnostics={diag_map}"
    assert any(d.status == "ok" for d in diagnostics)


async def test_live_stroller_cpsc_and_fda_under_4s() -> None:
    inp = ActorInput(
        query="stroller",
        agencies=["fda", "cpsc"],
        limit=10,
    )
    started = time.perf_counter()
    records, diagnostics, _ = await execute_recall_search(inp)
    elapsed = time.perf_counter() - started

    diag_map = {d.agency: d for d in diagnostics}
    assert elapsed < 4.0, f"Stroller search took {elapsed:.2f}s (> 4.0s): {diag_map}"
    assert len(records) >= 1, f"Expected live stroller recalls, diagnostics={diag_map}"


async def test_live_nhtsa_real_vin_lookup_under_4s() -> None:
    # Real 2003 Honda Accord sample VIN (publicly documented NHTSA test VIN)
    inp = ActorInput(
        vin="1HGCM82633A004352",
        agencies=["nhtsa"],
        limit=10,
    )
    started = time.perf_counter()
    records, diagnostics, _ = await execute_recall_search(inp)
    elapsed = time.perf_counter() - started

    diag_map = {d.agency: d for d in diagnostics}
    assert elapsed < 4.0, f"NHTSA VIN lookup took {elapsed:.2f}s (> 4.0s): {diag_map}"
    assert diag_map["NHTSA"].status == "ok", f"NHTSA VIN diagnostic: {diag_map}"
    assert len(records) >= 1
    assert all(r.agency == "NHTSA" for r in records)
