# `us-recall-shield` — Build & Verification Report

- **Branch:** `auto/overnight-build` (all 12 roadmap tasks completed and checked off in `TASKS.md`)
- **Runtime:** Python 3.14.7, `apify 3.4.1`, `httpx 0.29.0`, `pydantic 2.14.4`, `rapidfuzz 3.14.6`
- **External Paid APIs / Headless Browsers:** None (100% pure async Python against public U.S. government recall APIs)

---

## 1. Test Suite & Coverage Summary

### Offline Suite (`pytest -v --cov=src`)
- **Result:** `68 passed, 3 deselected (@pytest.mark.live), 0 failed` (exit code `0`)
- **Total Coverage on `src/`:** **85.54%** (exceeds 85.0% target)

| Module | Statements | Missed | Coverage |
| :--- | ---: | ---: | ---: |
| `src/__init__.py` | 1 | 0 | 100% |
| `src/sources/base.py` | 9 | 0 | 100% |
| `src/scoring.py` | 78 | 3 | 96% |
| `src/models.py` | 144 | 8 | 94% |
| `src/utils.py` | 108 | 10 | 91% |
| `src/cache.py` | 89 | 11 | 88% |
| `src/sources/cpsc.py` | 136 | 17 | 88% |
| `src/sources/fda.py` | 140 | 21 | 85% |
| `src/sources/nhtsa.py` | 125 | 22 | 82% |
| `src/sources/usda.py` | 171 | 35 | 80% |
| `src/main.py` | 119 | 35 | 71% *(additional subprocess PPE paths verified via `test_actor_ppe.py`)* |
| **TOTAL** | **1,120** | **162** | **85.54%** |

### Pay-Per-Event (PPE) Subprocess Verification (`tests/test_actor_ppe.py`)
- Executed `src/main.py` in isolated subprocesses with `ACTOR_TEST_PAY_PER_EVENT=true` against a localhost fixture HTTP server:
  - Verified `storage/datasets/default/` contains schema-valid `UnifiedRecallRecord` items.
  - Verified `storage/datasets/charging-log/` logs exact `recall-record` events matching the pushed dataset count.
  - Verified `ACTOR_MAX_TOTAL_CHARGE_USD` and `ACTOR_MAX_PAID_DATASET_ITEMS` halt pushing immediately when spend/item caps are reached and set `charge_limit_reached: true` in `OUTPUT`.
  - Verified invalid input and `strict_sources: true` upstream failures exit non-zero with **0 charged events**.

---

## 2. Live Integration & Measured Latency (`pytest -v -m live --no-cov`)

- **Result:** `3 passed, 0 failed` in **2.93s combined** (all individual scenarios well under the `4.0s` MCP latency budget).

| Scenario / Agency | Status | Measured Latency | Records Fetched | Notes |
| :--- | :--- | ---: | ---: | :--- |
| **openFDA** (`query="salmonella"`, all 3 categories concurrently) | `ok` | `521.05 ms` | 62 | Concurrent `food`/`drug`/`device` fan-out |
| **openFDA** (`query="stroller"`, all 3 categories concurrently) | `ok` | `386.20 ms` | 3 | Concurrent fan-out with HTTP 404 -> `empty` handling |
| **CPSC SaferProducts** (`query="stroller"`, dual query) | `ok` | `125.67 ms` | 119 | Concurrent `ProductName` + `RecallTitle` merged & deduped |
| **CPSC SaferProducts** (`query="salmonella"`, dual query) | `empty` | `144.64 ms` | 0 | Zero matches cleanly handled |
| **NHTSA** (`vin="1HGCM82633A004352"`, chained vPIC + recallsByVehicle) | `ok` | `871.41 ms` | 24 | Real 2003 Honda Accord VIN decoded & matched |
| **USDA FSIS** (live cold fetch without warm cache) | `degraded` | `145.59 ms` | 0 | `fsis.usda.gov` returned HTTP 403 WAF block; connector degraded gracefully with diagnostic warning without failing the Actor. Warm TTL cache hits return in `<5 ms`. |

---

## 3. Blocked Items & Notes

- **Roadmap Tasks (1–12):** **0 blocked tasks** (`BLOCKED.md` not required). All 12 tasks passed tests and were committed atomically on `auto/overnight-build`.
- **External Shared Link Note:** The follow-up URL `https://share.gemini.google/GYGtPR6dpCeH` redirected to `accounts.google.com` (Google sign-in required, which is a protected authentication page). No changes from that link could be read without user sign-in.
