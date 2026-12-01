# US Recall Shield (`us-recall-shield`)

**US Recall Shield** is a real-time, zero-API-key U.S. federal product safety engine that queries **FDA, CPSC, USDA FSIS, and NHTSA** concurrently in under 4 seconds and returns a single normalized, severity-ranked JSON feed. Purpose-built for AI shopping, supply-chain compliance, legal due-diligence, and consumer-safety MCP agents, it eliminates cross-agency blind spots and charges strictly per verified recall record via Apify Pay-Per-Event (PPE).

---

## Supported Federal Agencies & Jurisdiction Coverage

Single-agency scrapers miss recalls that cross regulatory boundaries. `us-recall-shield` queries all four primary U.S. federal recall authorities in parallel and normalizes them into one strict Pydantic v2 contract:

| Agency | Input Key | Official Public Endpoint | Data Coverage & Jurisdiction Boundaries | Key Normalization Handled |
| :--- | :--- | :--- | :--- | :--- |
| **U.S. Food & Drug Administration (FDA)** | `fda` | `api.fda.gov/{food\|drug\|device}/enforcement.json` | Packaged foods, supplements, cosmetics, prescription & OTC drugs, biologics, and medical devices (excludes meat/poultry/egg products regulated by USDA). | Escaped Lucene queries, concurrent `food`/`drug`/`device` fan-out, HTTP 404 treated as zero matches, `Class I/II/III` -> `HIGH/MEDIUM/LOW`. |
| **Consumer Product Safety Commission (CPSC)** | `cpsc` | `saferproducts.gov/RestWebServices/Recall` | Consumer goods, toys, baby gear/strollers, lithium batteries, electronics, furniture, and household appliances. | Strict case-sensitive param allowlisting (`ProductName`, `RecallTitle`, `RecallDateStart`), dual-query merge & deduplication, HTTP 200 error-payload detection. |
| **USDA Food Safety & Inspection Service (FSIS)** | `usda` | `fsis.usda.gov/fsis/api/recall/v/1` | Commercial meat, poultry, Siluriformes fish, and processed egg products. | Two-tier memory/disk + KV-store TTL caching, English-preferred deduplication of Spanish duplicate notices, allergen extraction, graceful HTTP 403 degradation. |
| **National Highway Traffic Safety Administration (NHTSA)** | `nhtsa` | `vpic.nhtsa.dot.gov` + `api.nhtsa.gov/recalls/recallsByVehicle` | Motor vehicles, tires, child car seats, and automotive components. | Automatic 17-character VIN decoding -> `recallsByVehicle` chaining, direct Make/Model/Year lookup, `parkIt` / `parkOutSide` escalation to `HIGH` severity. |

---

## Input Examples

All input fields are flat primitives designed for reliable function calling by LLM and MCP agents. Provide either `query`, a 17-character `vin`, or (`vehicle_make` + `vehicle_model` + `vehicle_year`).

### 1. Cross-Agency Product / Allergen / Hazard Search

```json
{
  "query": "peanut butter",
  "agencies": ["fda", "cpsc", "usda"],
  "fda_category": "food",
  "date_from": "2024-01-01",
  "limit": 15,
  "strict_sources": false
}
```

### 2. Exact Vehicle Recall Lookup by 17-Character VIN

```json
{
  "vin": "1HGCM82633A004352",
  "agencies": ["nhtsa"],
  "limit": 15
}
```

### 3. Direct Vehicle Make / Model / Year Lookup

```json
{
  "vehicle_make": "Toyota",
  "vehicle_model": "Camry",
  "vehicle_year": 2021,
  "agencies": ["nhtsa"],
  "date_from": "2022-01-01",
  "limit": 10
}
```

---

## Normalized Output Schema

Every dataset item conforms strictly to `UnifiedRecallRecord` (`.actor/dataset_schema.json`), ranked by a composite score combining **relevance (60%)**, **hazard severity (25%)**, and **recency (15%)**:

```json
{
  "uid": "ebe3f7079b2eac9b",
  "agency": "FDA",
  "sub_category": "food",
  "recall_number": "F-1042-2025",
  "recall_date": "2025-01-18",
  "status": "Ongoing",
  "hazard_severity": "HIGH",
  "severity_score": 95,
  "relevance_score": 100.0,
  "firm_or_manufacturer": "SunValley Nut Co.",
  "product_title": "Organic Creamy Peanut Butter, 16 oz glass jar, UPC 0-12345-67890-1",
  "hazard_reason": "Potential contamination with Salmonella.",
  "remedy_or_action": "Voluntary: Firm initiated; Notification: Press Release",
  "affected_states": ["NATIONWIDE"],
  "source_url": "https://www.accessdata.fda.gov/scripts/ires/?Event=94123",
  "raw_metadata": {
    "event_id": "94123",
    "classification": "Class I",
    "code_info": "Lot PB2501A, Best By 01/2026",
    "product_quantity": "14,200 jars",
    "report_date": "2025-01-29",
    "product_type": "Food"
  }
}
```

### Structured Run Diagnostics (`OUTPUT` Key-Value Store Record)

Alongside dataset records, each run writes a compact `RunSummary` JSON object to the default Key-Value Store under key `OUTPUT` so MCP clients and automated pipelines immediately see per-agency latency, counts, and any degraded-source warnings:

```json
{
  "query": "salmonella",
  "vin": null,
  "vehicle": null,
  "date_from": null,
  "total_candidates": 62,
  "records_returned": 10,
  "records_charged": 10,
  "charge_limit_reached": false,
  "total_latency_ms": 576.8,
  "warnings": [],
  "diagnostics": [
    {
      "agency": "FDA",
      "status": "ok",
      "latency_ms": 521.05,
      "records_fetched": 62,
      "error_detail": null
    }
  ]
}
```

---

## Pay-Per-Event (PPE) Pricing (`recall-record`)

`us-recall-shield` uses Apify **Pay-Per-Event** monetization with a single transparent billing unit:

- **Event name:** `recall-record`
- **When charged:** Exactly once per verified, deduplicated `UnifiedRecallRecord` pushed to the default dataset via `Actor.push_data(record, charged_event_name="recall-record")`.
- **Zero charge on bad input or zero matches:** Input validation (`ActorInput`) and `strict_sources` failure checks execute **before** any event is charged.
- **Hard budget cap enforcement:** On every push, the Actor inspects `ChargeResult.event_charge_limit_reached` (enforced by `ACTOR_MAX_TOTAL_CHARGE_USD`) and `ACTOR_MAX_PAID_DATASET_ITEMS`. When a caller's spend ceiling is reached, the loop halts immediately and writes `charge_limit_reached: true` to `OUTPUT`.

---

## Apify MCP Server Integration

`us-recall-shield` is engineered specifically for discovery and execution via the **Apify Model Context Protocol (MCP)** server:

- **Limited Permissions:** Configured with `ACTOR_PERMISSION_LEVEL=LIMITED_PERMISSIONS` in `.actor/actor.json` for safe sandboxed tool execution.
- **Sub-4s Latency Budget:** All active agencies execute concurrently via `asyncio.gather` with a strict `3.6s` per-source timeout and zero headless browsers or external LLM calls.
- **Graceful Partial Results:** With `strict_sources: false` (default), if one government portal throttles or blocks datacenter IPs (e.g., HTTP 403 from USDA FSIS WAF), the remaining agencies still return verified recalls alongside an explicit warning in `OUTPUT.warnings`.

### Example MCP Tool Configuration

Add `us-recall-shield` to your Apify MCP Server Actor allowlist (`actors=your-username/us-recall-shield`):

```json
{
  "mcpServers": {
    "apify": {
      "command": "npx",
      "args": ["-y", "@apify/actors-mcp-server", "--actors", "your-username/us-recall-shield"],
      "env": {
        "APIFY_TOKEN": "YOUR_APIFY_TOKEN"
      }
    }
  }
}
```

---

## Local Development & Verification

```bash
# Install dependencies
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt

# Run 100% offline unit + Pay-Per-Event subprocess test suite with coverage
pytest -v --cov=src

# Run isolated live federal API integration tests (< 4.0s latency check)
pytest -v -m live --no-cov
```
