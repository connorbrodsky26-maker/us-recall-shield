"""Shared pytest fixtures for offline unit tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

FIXTURES_DIR = Path(__file__).parent / "fixtures"


@pytest.fixture
def fixtures_dir() -> Path:
    """Return the path to the test fixtures directory."""
    return FIXTURES_DIR


def load_json_fixture(filename: str) -> Any:
    """Load a JSON fixture file from tests/fixtures/."""
    path = FIXTURES_DIR / filename
    return json.loads(path.read_text(encoding="utf-8"))
