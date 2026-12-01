"""Base connector contract for federal recall API sources."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    from src.models import ActorInput, SourceDiagnostic, UnifiedRecallRecord


class BaseRecallSource(ABC):
    """Abstract base class for all U.S. federal recall connectors."""

    agency_key: str
    agency_label: str

    @abstractmethod
    async def fetch(
        self,
        actor_input: ActorInput,
        client: httpx.AsyncClient,
    ) -> tuple[list[UnifiedRecallRecord], SourceDiagnostic]:
        """Fetch and normalize recalls for the given ActorInput.

        Returns a tuple of (normalized_records, diagnostic).
        """
