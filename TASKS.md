# TASKS.md — `us-recall-shield` Implementation Roadmap

- [x] **Task 1: Project Architecture & Virtual Environment Setup**
  - Create directory layout (`.actor/`, `src/`, `src/sources/`, `tests/`, `tests/fixtures/`).
  - Create `requirements.txt` and `pyproject.toml` (configuring `pytest`, `asyncio_mode = "auto"`, and coverage targets).
  - Set up `.venv` and install all dependencies.

- [x] **Task 2: Apify Actor & MCP-Optimized Schemas (`.actor/`)**
  - Create `.actor/actor.json` configured for Python 3.11+, limited permissions, and dataset schema reference.
  - Create `.actor/input_schema.json` using flat, primitive, AI-agent-friendly fields with detailed descriptions and examples.
  - Create `.actor/dataset_schema.json` defining clean tabular views for Apify Console and MCP clients.

- [x] **Task 3: Unified Pydantic Data Models & Input Validator (`src/models.py`)**
  - Implement strict Pydantic v2 models: `ActorInput`, `UnifiedRecallRecord`, `SourceDiagnostic`.
  - Write unit tests in `tests/test_models.py`.

- [x] **Task 4: Shared HTTP Client, Rate-Limiter & TTL Cache (`src/utils.py`, `src/cache.py`)**
  - Build shared `httpx.AsyncClient` factory with browser-compatible `User-Agent`, exponential backoff retries (max 2 retries on `429`/`502`/`503`/`504`), and strict per-request timeouts (`3.5s`).
  - Build lightweight TTL disk/memory cache in `src/cache.py` for bulk feeds like USDA FSIS.

- [x] **Task 5: openFDA Connector (`src/sources/fda.py`)**
  - Query `https://api.fda.gov/{food|drug|device}/enforcement.json` concurrently based on `fda_category`.
  - Properly escape openFDA Lucene `search=` queries and handle `date_from`.
  - Handle HTTP `404` gracefully as zero matches (`status="empty"`), map Class I/II/III, normalize dates.
  - Write unit tests in `tests/test_fda.py`.

- [x] **Task 6: CPSC SaferProducts Connector (`src/sources/cpsc.py`)**
  - Query `https://www.saferproducts.gov/RestWebServices/Recall?format=json` with strict case-sensitive parameter allowlisting (`ProductName`, `RecallTitle`, `RecallDateStart`).
  - Run two concurrent GET requests (`ProductName` and `RecallTitle`) and merge/deduplicate by `RecallNumber`.
  - Detect HTTP 200 error payloads and gracefully degrade on HTTP 403 datacenter blocks.
  - Write unit tests in `tests/test_cpsc.py`.

- [x] **Task 7: USDA FSIS Meat/Poultry/Egg Connector (`src/sources/usda.py`)**
  - Fetch `https://www.fsis.usda.gov/fsis/api/recall/v/1` using TTL cache.
  - Deduplicate Spanish duplicate records preferring English (`langcode == "en"` or non-Spanish title).
  - Gracefully degrade on HTTP 403 / timeouts (`status="degraded"`).
  - Filter cached records in-memory by `query` and `date_from`.
  - Write unit tests in `tests/test_usda.py`.

- [x] **Task 8: NHTSA Vehicle & VIN Recall Connector (`src/sources/nhtsa.py`)**
  - Support VIN resolution via `DecodeVinValues` -> `recallsByVehicle`, and direct Make/Model/Year lookup.
  - Skip cleanly when only `query` is provided and no vehicle fields are set.
  - Map `parkIt`/`parkOutSide` to `"HIGH"` severity and normalize `ReportReceivedDate`.
  - Write unit tests in `tests/test_nhtsa.py`.

- [x] **Task 9: Relevance Ranking, Deduplication & Severity Engine (`src/scoring.py`)**
  - Deduplicate by `uid`, compute `relevance_score` (`0–100`) using `rapidfuzz`.
  - Compute composite ranking score (60% relevance, 25% severity, 15% recency).
  - Filter low-confidence noise (`relevance_score < 25.0` when `query` is used) and slice to `limit`.
  - Write unit tests in `tests/test_scoring.py`.

- [x] **Task 10: Apify Actor Orchestrator & Pay-Per-Event Charging (`src/main.py`)**
  - Implement `async def main()` wrapped in `async with Actor:`.
  - Validate `ActorInput` before charging; run connectors concurrently via `asyncio.gather(..., return_exceptions=True)`.
  - Push each record with `charged_event_name="recall-record"` and respect `event_charge_limit_reached`.
  - Save run summary with `SourceDiagnostic` statuses and total latency to KV store key `"OUTPUT"`.

- [ ] **Task 11: End-to-End Pay-Per-Event & Live Integration Tests (`tests/test_actor_ppe.py`, `tests/test_live_integration.py`)**
  - Subprocess PPE test with `ACTOR_TEST_PAY_PER_EVENT=true` and mocked HTTP server verifying dataset, charging log, and charge-limit cap.
  - `@pytest.mark.live` integration tests verifying real public endpoints and sub-4.0s total latency.
  - Verify `pytest -v --cov=src` passes with >85% coverage on `src/`.

- [ ] **Task 12: Apify Store Documentation & Agent Tool Description (`README.md`)**
  - Write high-converting `README.md` with 2-sentence value prop, federal agency coverage table, JSON input/output examples, `recall-record` PPE pricing, and MCP integration instructions.
