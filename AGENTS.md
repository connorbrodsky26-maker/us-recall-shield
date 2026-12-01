# AGENTS.md — Engineering Guardrails for `us-recall-shield`

All agents and contributors working in this repository MUST strictly adhere to these four non-negotiable guardrails:

1. **Git Discipline:**
   - Work exclusively on branch `auto/overnight-build`. Never touch `main`.
   - Commit each completed task from `TASKS.md` as a separate, atomic commit using conventional prefixes (`feat: ...`, `test: ...`, `docs: ...`, `chore: ...`).
   - Check off each task `[x]` in `TASKS.md` only after its implementation and tests pass.

2. **Zero Paid APIs & Sub-4s MCP Latency:**
   - Use pure async Python (`apify`, `httpx`, `pydantic`, `rapidfuzz`, `pytest`, `pytest-asyncio`, `pytest-cov`).
   - Do NOT use Playwright, Selenium, headless browsers, proxies, or paid LLM API keys.
   - Concurrent federal API queries must complete in under `4.0` seconds so Apify MCP tool calls never time out.

3. **Strict Test-Driven Loop:**
   - Never weaken, skip, or delete test assertions to make a suite pass.
   - Run `pytest -v` after every implementation milestone and verify exit code `0`.
   - If any task fails 3 consecutive fix attempts, revert uncommitted changes for that task (`git checkout -- .`), log the root cause in `BLOCKED.md`, and proceed to the next task.

4. **No Network Fragility in Unit Tests:**
   - All unit tests must run 100% offline using realistic mocked `httpx` fixtures stored in `tests/fixtures/`.
   - Keep live endpoint checks isolated in `tests/test_live_integration.py` marked with `@pytest.mark.live`.
