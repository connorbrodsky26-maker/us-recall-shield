"""Unit tests for shared HTTP utilities, retry backoff, normalization helpers, and TTL cache."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

from src.cache import TTLCache
from src.utils import (
    BROWSER_HEADERS,
    create_http_client,
    infer_severity_from_text,
    normalize_states,
    parse_date_to_iso,
    request_with_retry,
)


class TestHttpUtils:
    async def test_create_http_client_sets_browser_user_agent(self) -> None:
        async with create_http_client(timeout=2.5) as client:
            assert "Mozilla/5.0" in client.headers["user-agent"]
            assert client.headers["user-agent"] == BROWSER_HEADERS["User-Agent"]
            assert client.timeout.read == 2.5

    async def test_request_with_retry_recovers_from_429_and_503(self) -> None:
        attempts = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            attempts["count"] += 1
            if attempts["count"] == 1:
                return httpx.Response(429, json={"error": "rate limited"})
            if attempts["count"] == 2:
                return httpx.Response(503, json={"error": "service unavailable"})
            return httpx.Response(200, json={"ok": True})

        transport = httpx.MockTransport(handler)
        async with create_http_client(transport=transport) as client:
            sem = asyncio.Semaphore(2)
            resp = await request_with_retry(
                client,
                "GET",
                "https://example.gov/api",
                base_delay=0.001,
                semaphore=sem,
            )
            assert resp.status_code == 200
            assert resp.json() == {"ok": True}
            assert attempts["count"] == 3

    async def test_request_with_retry_returns_last_502_after_max_retries(self) -> None:
        attempts = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            attempts["count"] += 1
            return httpx.Response(502, text="Bad Gateway")

        transport = httpx.MockTransport(handler)
        async with create_http_client(transport=transport) as client:
            resp = await request_with_retry(
                client, "GET", "https://example.gov/api", max_retries=2, base_delay=0.001
            )
            assert resp.status_code == 502
            assert attempts["count"] == 3

    async def test_request_with_retry_raises_on_persistent_timeout(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out")

        transport = httpx.MockTransport(handler)
        async with create_http_client(transport=transport) as client:
            with pytest.raises(httpx.ReadTimeout):
                await request_with_retry(
                    client, "GET", "https://example.gov/api", max_retries=1, base_delay=0.001
                )


class TestNormalizationHelpers:
    def test_parse_date_to_iso_formats(self) -> None:
        assert parse_date_to_iso("20250115") == "2025-01-15"
        assert parse_date_to_iso("2025-03-14T12:00:00Z") == "2025-03-14"
        assert parse_date_to_iso("25/02/2025", dayfirst=True) == "2025-02-25"
        assert parse_date_to_iso("02/25/2025") == "2025-02-25"
        assert parse_date_to_iso("January 5, 2024") == "2024-01-05"
        assert parse_date_to_iso("") is None
        assert parse_date_to_iso("invalid-date") is None

    def test_normalize_states(self) -> None:
        assert normalize_states("Nationwide in the US") == ["NATIONWIDE"]
        assert normalize_states("California, New York, TX") == ["CA", "NY", "TX"]
        assert normalize_states("West Virginia and Virginia") == ["VA", "WV"]
        assert normalize_states(["CA", "FL", "CA"]) == ["CA", "FL"]
        assert normalize_states(None) == []

    def test_infer_severity_from_text(self) -> None:
        assert infer_severity_from_text("Fire and burn hazard to consumers") == ("HIGH", 90)
        assert infer_severity_from_text("Potential Salmonella contamination") == ("HIGH", 90)
        assert infer_severity_from_text("Laceration injury risk") == ("MEDIUM", 65)
        assert infer_severity_from_text("Minor packaging label typo") == ("LOW", 35)
        assert infer_severity_from_text("General notice") == ("UNKNOWN", 25)


class _FakeKVStore:
    def __init__(self) -> None:
        self.store: dict[str, Any] = {}

    async def get_value(self, key: str) -> Any:
        return self.store.get(key)

    async def set_value(self, key: str, value: Any) -> None:
        self.store[key] = value


class TestTTLCache:
    def test_memory_and_disk_persistence_and_expiration(self, tmp_path: Path) -> None:
        cache1 = TTLCache(cache_dir=tmp_path, default_ttl=60.0)
        cache1.set("usda_feed", [{"id": 1}], now=1000.0)

        # In-memory hit
        assert cache1.get("usda_feed", now=1030.0) == [{"id": 1}]

        # Fresh instance hits disk
        cache2 = TTLCache(cache_dir=tmp_path, default_ttl=60.0)
        assert cache2.get("usda_feed", now=1050.0) == [{"id": 1}]

        # Expired returns None
        assert cache2.get("usda_feed", now=1061.0) is None

    def test_corrupt_disk_file_handled_gracefully(self, tmp_path: Path) -> None:
        cache = TTLCache(cache_dir=tmp_path, default_ttl=60.0)
        bad_file = tmp_path / "broken.json"
        bad_file.write_text("{not valid json", encoding="utf-8")
        assert cache.get("broken") is None

    async def test_kv_store_fallback(self, tmp_path: Path) -> None:
        kv = _FakeKVStore()
        cache_writer = TTLCache(cache_dir=tmp_path / "w", default_ttl=120.0)
        await cache_writer.set_with_kv_fallback("usda_bulk", [{"r": "001"}], kv_store=kv, now=500.0)

        # Separate instance with empty local dir recovers from KV store
        cache_reader = TTLCache(cache_dir=tmp_path / "r", default_ttl=120.0)
        loaded = await cache_reader.get_with_kv_fallback("usda_bulk", kv_store=kv, now=510.0)
        assert loaded == [{"r": "001"}]

        # Clear removes key
        cache_reader.clear("usda_bulk")
        assert cache_reader.get("usda_bulk", now=515.0) is None
