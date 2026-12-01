"""Shared pytest fixtures for offline unit tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from src.cache import default_cache

FIXTURES_DIR = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _isolate_default_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate process-wide TTLCache per test so offline fixtures never pollute .cache/."""
    monkeypatch.setattr(default_cache, "cache_dir", tmp_path / "cache")
    monkeypatch.setattr(default_cache, "_memory", {})


@pytest.fixture
def fixtures_dir() -> Path:
    """Return the path to the test fixtures directory."""
    return FIXTURES_DIR


def load_json_fixture(filename: str) -> Any:
    """Load a JSON fixture file from tests/fixtures/."""
    path = FIXTURES_DIR / filename
    return json.loads(path.read_text(encoding="utf-8"))
