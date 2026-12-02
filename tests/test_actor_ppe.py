"""End-to-end Pay-Per-Event (PPE) subprocess and orchestrator tests (100% offline)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from src.main import PPE_EVENT_NAME, execute_recall_search, main as actor_main
from src.models import ActorInput, RunSummary, UnifiedRecallRecord
from src.utils import create_http_client
from tests.conftest import load_json_fixture

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _FixtureHTTPServer:
    """Offline localhost HTTP server returning realistic federal recall JSON fixtures."""

    def __init__(self) -> None:
        fda_fixture = load_json_fixture("fda_enforcement.json")
        cpsc_fixture = load_json_fixture("cpsc_recalls.json")
        usda_fixture = load_json_fixture("usda_fsis.json")
        nhtsa_vin_fixture = load_json_fixture("nhtsa_vin_decode.json")
        nhtsa_recalls_fixture = load_json_fixture("nhtsa_recalls.json")

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status: int, payload: Any) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                params = parse_qs(parsed.query)

                if parsed.path == "/fda/food/enforcement.json":
                    food = [r for r in fda_fixture["results"] if r["product_type"] == "Food"]
                    self._send_json(200, {"meta": fda_fixture["meta"], "results": food})
                    return
                if parsed.path == "/fda/drug/enforcement.json":
                    self._send_json(404, {"error": {"code": "NOT_FOUND", "message": "No matches"}})
                    return
                if parsed.path == "/fda/device/enforcement.json":
                    self._send_json(404, {"error": {"code": "NOT_FOUND", "message": "No matches"}})
                    return
                if parsed.path == "/cpsc/Recall":
                    if "ProductName" in params:
                        self._send_json(200, cpsc_fixture["by_product_name"])
                    else:
                        self._send_json(200, cpsc_fixture["by_recall_title"])
                    return
                if parsed.path == "/usda/recall/v/1":
                    self._send_json(200, usda_fixture)
                    return
                if parsed.path.startswith("/nhtsa/vpic/DecodeVinValues/"):
                    self._send_json(200, nhtsa_vin_fixture)
                    return
                if parsed.path == "/nhtsa/recalls/recallsByVehicle":
                    self._send_json(200, nhtsa_recalls_fixture)
                    return

                self._send_json(404, {"error": "unknown route"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


@pytest.fixture(scope="module")
def mock_federal_server() -> Any:
    server = _FixtureHTTPServer()
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _run_actor_subprocess(
    run_dir: Path,
    server: _FixtureHTTPServer,
    actor_input: dict[str, Any],
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    kv_dir = run_dir / "storage" / "key_value_stores" / "default"
    kv_dir.mkdir(parents=True, exist_ok=True)
    (kv_dir / "INPUT.json").write_text(json.dumps(actor_input), encoding="utf-8")

    env = os.environ.copy()
    env.update(
        {
            "PYTHONPATH": str(PROJECT_ROOT),
            "APIFY_LOCAL_STORAGE_DIR": str(run_dir / "storage"),
            "ACTOR_TEST_PAY_PER_EVENT": "true",
            "US_RECALL_SHIELD_FDA_BASE_URL": f"{server.base_url}/fda",
            "US_RECALL_SHIELD_CPSC_BASE_URL": f"{server.base_url}/cpsc/Recall",
            "US_RECALL_SHIELD_USDA_BASE_URL": f"{server.base_url}/usda/recall/v/1",
            "US_RECALL_SHIELD_NHTSA_VPIC_BASE_URL": f"{server.base_url}/nhtsa/vpic",
            "US_RECALL_SHIELD_NHTSA_RECALLS_BASE_URL": f"{server.base_url}/nhtsa/recalls",
        }
    )
    if extra_env:
        env.update(extra_env)

    return subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "src" / "main.py")],
        cwd=str(run_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _read_dataset_items(dataset_dir: Path) -> list[dict[str, Any]]:
    if not dataset_dir.exists():
        return []
    items: list[dict[str, Any]] = []
    for file_path in sorted(dataset_dir.glob("*.json")):
        if file_path.name == "__metadata__.json":
            continue
        items.append(json.loads(file_path.read_text(encoding="utf-8")))
    return items


def _read_kv_json(kv_dir: Path, key: str) -> dict[str, Any]:
    for candidate in (kv_dir / key, kv_dir / f"{key}.json"):
        if candidate.exists():
            return json.loads(candidate.read_text(encoding="utf-8"))
    raise FileNotFoundError(f"KV key {key!r} not found in {kv_dir}")


class TestActorPPESubprocess:
    def test_e2e_ppe_dataset_and_charging_log(
        self, tmp_path: Path, mock_federal_server: _FixtureHTTPServer
    ) -> None:
        run_dir = tmp_path / "run_full"
        result = _run_actor_subprocess(
            run_dir,
            mock_federal_server,
            {
                "query": "salmonella",
                "agencies": ["fda", "usda"],
                "limit": 10,
            },
        )
        assert result.returncode == 0, f"stderr:\n{result.stderr}\nstdout:\n{result.stdout}"

        dataset_items = _read_dataset_items(run_dir / "storage" / "datasets" / "default")
        assert len(dataset_items) == 2  # 1 FDA + 1 USDA matching salmonella
        validated = [UnifiedRecallRecord.model_validate(item) for item in dataset_items]
        assert {r.agency for r in validated} == {"FDA", "USDA_FSIS"}

        charging_items = _read_dataset_items(run_dir / "storage" / "datasets" / "charging-log")
        recall_events = [e for e in charging_items if e.get("event_name") == PPE_EVENT_NAME]
        assert len(recall_events) == len(dataset_items)
        for entry in recall_events:
            assert entry["event_name"] == PPE_EVENT_NAME
            assert entry["charged_count"] == 1

        kv_dir = run_dir / "storage" / "key_value_stores" / "default"
        summary = RunSummary.model_validate(_read_kv_json(kv_dir, "OUTPUT"))
        assert summary.records_returned == 2
        assert summary.records_charged == 2
        assert summary.charge_limit_reached is False
        assert len(summary.diagnostics) == 2
        fda_diag = next(d for d in summary.diagnostics if d.agency == "FDA")
        assert fda_diag.source_last_updated == "2025-02-01"

    def test_e2e_ppe_charge_limit_enforced_by_usd_cap(
        self, tmp_path: Path, mock_federal_server: _FixtureHTTPServer
    ) -> None:
        # Query "stroller" yields 3 CPSC records.
        # In Apify SDK local PPE test mode, each pushed item logs $1 synthetic dataset-item + $1 recall-record = $2/item.
        # Setting ACTOR_MAX_TOTAL_CHARGE_USD=4 caps execution cleanly at 2 records out of 3.
        run_dir = tmp_path / "run_capped_usd"
        result = _run_actor_subprocess(
            run_dir,
            mock_federal_server,
            {
                "query": "stroller",
                "agencies": ["cpsc"],
                "limit": 10,
            },
            extra_env={"ACTOR_MAX_TOTAL_CHARGE_USD": "4"},
        )
        assert result.returncode == 0, f"stderr:\n{result.stderr}"

        dataset_items = _read_dataset_items(run_dir / "storage" / "datasets" / "default")
        charging_items = _read_dataset_items(run_dir / "storage" / "datasets" / "charging-log")
        recall_events = [e for e in charging_items if e.get("event_name") == PPE_EVENT_NAME]
        assert len(dataset_items) == 2
        assert len(recall_events) == 2

        summary = RunSummary.model_validate(
            _read_kv_json(run_dir / "storage" / "key_value_stores" / "default", "OUTPUT")
        )
        assert summary.records_returned == 2
        assert summary.records_charged == 2
        assert summary.charge_limit_reached is True

    def test_e2e_ppe_charge_limit_enforced_by_max_paid_dataset_items(
        self, tmp_path: Path, mock_federal_server: _FixtureHTTPServer
    ) -> None:
        run_dir = tmp_path / "run_capped_items"
        result = _run_actor_subprocess(
            run_dir,
            mock_federal_server,
            {
                "query": "stroller",
                "agencies": ["cpsc"],
                "limit": 10,
            },
            extra_env={"ACTOR_MAX_PAID_DATASET_ITEMS": "1"},
        )
        assert result.returncode == 0, f"stderr:\n{result.stderr}"

        dataset_items = _read_dataset_items(run_dir / "storage" / "datasets" / "default")
        charging_items = _read_dataset_items(run_dir / "storage" / "datasets" / "charging-log")
        recall_events = [e for e in charging_items if e.get("event_name") == PPE_EVENT_NAME]
        assert len(dataset_items) == 1
        assert len(recall_events) == 1

    def test_e2e_invalid_input_fails_before_charging(
        self, tmp_path: Path, mock_federal_server: _FixtureHTTPServer
    ) -> None:
        run_dir = tmp_path / "run_invalid"
        result = _run_actor_subprocess(run_dir, mock_federal_server, {})
        assert result.returncode != 0

        dataset_items = _read_dataset_items(run_dir / "storage" / "datasets" / "default")
        charging_items = _read_dataset_items(run_dir / "storage" / "datasets" / "charging-log")
        assert dataset_items == []
        assert charging_items == []


class TestOrchestratorInProcess:
    async def test_execute_recall_search_all_four_agencies_and_timeout_budget(
        self, monkeypatch: pytest.MonkeyPatch, mock_federal_server: _FixtureHTTPServer
    ) -> None:
        monkeypatch.setenv("US_RECALL_SHIELD_FDA_BASE_URL", f"{mock_federal_server.base_url}/fda")
        monkeypatch.setenv(
            "US_RECALL_SHIELD_CPSC_BASE_URL", f"{mock_federal_server.base_url}/cpsc/Recall"
        )
        monkeypatch.setenv(
            "US_RECALL_SHIELD_USDA_BASE_URL", f"{mock_federal_server.base_url}/usda/recall/v/1"
        )
        monkeypatch.setenv(
            "US_RECALL_SHIELD_NHTSA_VPIC_BASE_URL", f"{mock_federal_server.base_url}/nhtsa/vpic"
        )
        monkeypatch.setenv(
            "US_RECALL_SHIELD_NHTSA_RECALLS_BASE_URL",
            f"{mock_federal_server.base_url}/nhtsa/recalls",
        )

        inp = ActorInput(
            query="salmonella",
            vin="1HGCM82633A004352",
            agencies=["fda", "cpsc", "usda", "nhtsa"],
            limit=15,
        )
        ranked, diagnostics, total_candidates = await execute_recall_search(inp)
        assert total_candidates >= 4
        assert len(ranked) >= 2
        assert {d.agency for d in diagnostics} == {"FDA", "CPSC", "USDA_FSIS", "NHTSA"}

    async def test_execute_recall_search_handles_timeout_gracefully(self) -> None:
        def slow_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("simulated slow federal API")

        inp = ActorInput(query="peanut butter", agencies=["fda", "cpsc"])
        async with create_http_client(transport=httpx.MockTransport(slow_handler)) as client:
            ranked, diagnostics, total_candidates = await execute_recall_search(
                inp, client=client, per_source_timeout=1.0
            )
        assert ranked == []
        assert total_candidates == 0
        assert all(d.status == "degraded" for d in diagnostics)

    async def test_main_in_process_strict_sources_failure_and_success(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        mock_federal_server: _FixtureHTTPServer,
    ) -> None:
        # 1. Success path in-process (for accurate coverage tracking on src/main.py)
        storage_ok = tmp_path / "inproc_ok"
        kv_ok = storage_ok / "key_value_stores" / "default"
        kv_ok.mkdir(parents=True, exist_ok=True)
        (kv_ok / "INPUT.json").write_text(
            json.dumps({"query": "salmonella", "agencies": ["fda"], "limit": 5}),
            encoding="utf-8",
        )
        monkeypatch.setenv("APIFY_LOCAL_STORAGE_DIR", str(storage_ok))
        monkeypatch.setenv("ACTOR_TEST_PAY_PER_EVENT", "true")
        monkeypatch.setenv("US_RECALL_SHIELD_FDA_BASE_URL", f"{mock_federal_server.base_url}/fda")
        monkeypatch.delenv("ACTOR_MAX_PAID_DATASET_ITEMS", raising=False)
        monkeypatch.delenv("ACTOR_MAX_TOTAL_CHARGE_USD", raising=False)

        with pytest.raises(SystemExit) as exc_ok:
            await actor_main()
        assert exc_ok.value.code == 0

        out_ok = _read_kv_json(kv_ok, "OUTPUT")
        assert out_ok["records_returned"] == 1
        assert out_ok["records_charged"] == 1

        # 2. Strict mode failure when an upstream source is unreachable (subprocess avoids Actor singleton reuse)
        run_strict = tmp_path / "run_strict"
        strict_res = _run_actor_subprocess(
            run_strict,
            mock_federal_server,
            {
                "query": "stroller",
                "agencies": ["cpsc"],
                "strict_sources": True,
            },
            extra_env={"US_RECALL_SHIELD_CPSC_BASE_URL": "http://127.0.0.1:1/unreachable"},
        )
        assert strict_res.returncode != 0
        out_strict = _read_kv_json(
            run_strict / "storage" / "key_value_stores" / "default", "OUTPUT"
        )
        assert out_strict["records_charged"] == 0
        assert len(out_strict["warnings"]) >= 1
