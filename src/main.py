"""Apify Actor orchestrator and Pay-Per-Event (PPE) engine for us-recall-shield."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Optional

import httpx
from apify import Actor
from pydantic import ValidationError

# Support direct invocation (`python src/main.py`) in addition to `python -m src`
if __package__ in (None, ""):
    _PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
    if _PROJECT_ROOT not in sys.path:
        sys.path.insert(0, _PROJECT_ROOT)

from src.models import ActorInput, RunSummary, SourceDiagnostic, UnifiedRecallRecord
from src.scoring import deduplicate_and_rank
from src.sources.cpsc import CPSCSource
from src.sources.fda import OpenFDASource
from src.sources.nhtsa import NHTSASource, get_nhtsa_timeout_seconds
from src.sources.usda import USDAFSISSource
from src.utils import create_http_client

logger = logging.getLogger(__name__)

PPE_EVENT_NAME = "recall-record"
PER_SOURCE_BUDGET_SECONDS = 3.6


def resolve_source_timeout(
    agency_label: str,
    actor_input: ActorInput,
    *,
    default_timeout: float = PER_SOURCE_BUDGET_SECONDS,
    nhtsa_timeout: Optional[float] = None,
) -> float:
    """Use adaptive per-source timeout: 3.6s for fast keyword sources, up to 9.0s for NHTSA vehicle lookups."""
    if agency_label == "NHTSA" and (
        actor_input.has_vehicle_lookup or actor_input.agencies == ["nhtsa"]
    ):
        return nhtsa_timeout if nhtsa_timeout is not None else get_nhtsa_timeout_seconds()
    return default_timeout


def _build_connectors(actor_input: ActorInput) -> list[tuple[str, Any]]:
    """Instantiate enabled federal recall connectors in user-requested order."""
    registry: dict[str, tuple[str, Any]] = {
        "fda": ("FDA", OpenFDASource()),
        "cpsc": ("CPSC", CPSCSource()),
        "usda": ("USDA_FSIS", USDAFSISSource()),
        "nhtsa": ("NHTSA", NHTSASource()),
    }
    return [registry[key] for key in actor_input.agencies if key in registry]


async def _run_connector_with_budget(
    agency_label: str,
    connector: Any,
    actor_input: ActorInput,
    client: httpx.AsyncClient,
    *,
    kv_store: Optional[Any] = None,
    timeout_seconds: float = PER_SOURCE_BUDGET_SECONDS,
) -> tuple[list[UnifiedRecallRecord], SourceDiagnostic]:
    started = time.perf_counter()
    try:
        if isinstance(connector, USDAFSISSource):
            coro = connector.fetch(actor_input, client, kv_store=kv_store)
        elif isinstance(connector, NHTSASource):
            coro = connector.fetch(actor_input, client, request_timeout=timeout_seconds)
        else:
            coro = connector.fetch(actor_input, client)
        return await asyncio.wait_for(coro, timeout=timeout_seconds)
    except asyncio.TimeoutError:
        return [], SourceDiagnostic(
            agency=agency_label,
            status="degraded",
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
            records_fetched=0,
            error_detail=f"{agency_label} exceeded {timeout_seconds:.1f}s latency budget.",
        )
    except Exception as exc:  # noqa: BLE001
        return [], SourceDiagnostic(
            agency=agency_label,
            status="error",
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
            records_fetched=0,
            error_detail=f"{agency_label} unexpected error: {exc}",
        )


async def execute_recall_search(
    actor_input: ActorInput,
    *,
    client: Optional[httpx.AsyncClient] = None,
    kv_store: Optional[Any] = None,
    per_source_timeout: float = PER_SOURCE_BUDGET_SECONDS,
    nhtsa_timeout: Optional[float] = None,
) -> tuple[list[UnifiedRecallRecord], list[SourceDiagnostic], int]:
    """Run all enabled federal connectors concurrently, then deduplicate and rank results.

    Returns (ranked_records, diagnostics, total_candidates_before_ranking).
    """
    connectors = _build_connectors(actor_input)
    owns_client = client is None
    http_client = client or create_http_client(timeout=min(3.5, per_source_timeout))

    try:
        raw_results = await asyncio.gather(
            *[
                _run_connector_with_budget(
                    agency_label,
                    connector,
                    actor_input,
                    http_client,
                    kv_store=kv_store,
                    timeout_seconds=resolve_source_timeout(
                        agency_label,
                        actor_input,
                        default_timeout=per_source_timeout,
                        nhtsa_timeout=nhtsa_timeout,
                    ),
                )
                for agency_label, connector in connectors
            ],
            return_exceptions=True,
        )
    finally:
        if owns_client:
            await http_client.aclose()

    all_records: list[UnifiedRecallRecord] = []
    diagnostics: list[SourceDiagnostic] = []

    for (agency_label, _), result in zip(connectors, raw_results):
        if isinstance(result, BaseException):
            diagnostics.append(
                SourceDiagnostic(
                    agency=agency_label,
                    status="error",
                    latency_ms=0.0,
                    records_fetched=0,
                    error_detail=str(result),
                )
            )
            continue
        recs, diag = result
        all_records.extend(recs)
        diagnostics.append(diag)

    ranked = deduplicate_and_rank(
        all_records,
        query=actor_input.query,
        limit=actor_input.limit,
    )
    return ranked, diagnostics, len(all_records)


def _parse_max_paid_dataset_items() -> Optional[int]:
    raw = os.environ.get("ACTOR_MAX_PAID_DATASET_ITEMS")
    if raw is None or not str(raw).strip():
        return None
    try:
        parsed = int(str(raw).strip())
        return max(0, parsed)
    except ValueError:
        return None


async def main() -> None:
    """Apify Actor main entry point."""
    started = time.perf_counter()

    async with Actor:
        raw_input = await Actor.get_input() or {}

        try:
            actor_input = ActorInput.model_validate(raw_input)
        except ValidationError as exc:
            message = f"Invalid Actor input: {exc.errors()[0].get('msg', str(exc))}"
            Actor.log.error(message)
            await Actor.fail(status_message=message)
            return

        kv_store = await Actor.open_key_value_store()
        ranked_records, diagnostics, total_candidates = await execute_recall_search(
            actor_input,
            kv_store=kv_store,
        )

        warnings: list[str] = [
            f"{d.agency} ({d.status}): {d.error_detail}"
            for d in diagnostics
            if d.status in {"degraded", "error"} and d.error_detail
        ]

        vehicle_str = (
            f"{actor_input.vehicle_year} {actor_input.vehicle_make} {actor_input.vehicle_model}"
            if (actor_input.vehicle_make and actor_input.vehicle_model and actor_input.vehicle_year)
            else None
        )

        # In strict mode, fail before charging any PPE events if any agency errored or degraded
        if actor_input.strict_sources and any(
            d.status in {"degraded", "error"} for d in diagnostics
        ):
            summary = RunSummary(
                query=actor_input.query,
                vin=actor_input.vin,
                vehicle=vehicle_str,
                date_from=actor_input.date_from,
                total_candidates=total_candidates,
                records_returned=0,
                records_charged=0,
                charge_limit_reached=False,
                total_latency_ms=round((time.perf_counter() - started) * 1000, 2),
                warnings=warnings,
                diagnostics=diagnostics,
            )
            await Actor.set_value("OUTPUT", summary.model_dump())
            fail_msg = "Strict source mode failed due to upstream errors: " + "; ".join(warnings)
            Actor.log.error(fail_msg)
            await Actor.fail(status_message=fail_msg)
            return

        charging_manager = Actor.get_charging_manager()
        is_ppe = charging_manager.get_pricing_info().is_pay_per_event
        max_paid_items = _parse_max_paid_dataset_items()

        records_returned = 0
        records_charged = 0
        charge_limit_reached = False

        for record in ranked_records:
            if max_paid_items is not None and records_returned >= max_paid_items:
                charge_limit_reached = True
                Actor.log.info(
                    "Reached ACTOR_MAX_PAID_DATASET_ITEMS cap (%d); halting dataset push.",
                    max_paid_items,
                )
                break

            charge_result = await Actor.push_data(
                record.model_dump(),
                charged_event_name=PPE_EVENT_NAME,
            )

            if is_ppe:
                if charge_result.charged_count > 0:
                    records_returned += charge_result.charged_count
                    records_charged += charge_result.charged_count
                if charge_result.event_charge_limit_reached:
                    charge_limit_reached = True
                    Actor.log.info(
                        "Pay-Per-Event charge limit reached after %d charged records; halting.",
                        records_charged,
                    )
                    break
            else:
                records_returned += 1

            if max_paid_items is not None and records_returned >= max_paid_items:
                charge_limit_reached = True
                break

        total_latency_ms = round((time.perf_counter() - started) * 1000, 2)
        summary = RunSummary(
            query=actor_input.query,
            vin=actor_input.vin,
            vehicle=vehicle_str,
            date_from=actor_input.date_from,
            total_candidates=total_candidates,
            records_returned=records_returned,
            records_charged=records_charged,
            charge_limit_reached=charge_limit_reached,
            total_latency_ms=total_latency_ms,
            warnings=warnings,
            diagnostics=diagnostics,
        )
        await Actor.set_value("OUTPUT", summary.model_dump())

        Actor.log.info(
            "us-recall-shield complete: returned=%d charged=%d candidates=%d latency_ms=%.1f",
            records_returned,
            records_charged,
            total_candidates,
            total_latency_ms,
        )


if __name__ == "__main__":
    asyncio.run(main())
