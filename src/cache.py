"""Lightweight two-tier (memory + disk / optional KV-store) TTL cache for bulk recall feeds."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Optional

DEFAULT_CACHE_DIR = Path(".cache")
DEFAULT_TTL_SECONDS = 3600.0

_SAFE_KEY_RE = re.compile(r"[^a-zA-Z0-9_.-]+")


class TTLCache:
    """In-memory + disk JSON TTL cache with optional Apify Key-Value Store fallback."""

    def __init__(
        self,
        cache_dir: Path | str = DEFAULT_CACHE_DIR,
        default_ttl: float = DEFAULT_TTL_SECONDS,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.default_ttl = float(default_ttl)
        self._memory: dict[str, tuple[float, Any]] = {}

    def _safe_filename(self, key: str) -> Path:
        safe = _SAFE_KEY_RE.sub("_", key).strip("_") or "cache_entry"
        return self.cache_dir / f"{safe}.json"

    def get(self, key: str, *, now: Optional[float] = None) -> Optional[Any]:
        """Return cached JSON-serializable payload if present and unexpired, else None."""
        current = time.time() if now is None else now

        # 1. Fast in-memory lookup
        mem_entry = self._memory.get(key)
        if mem_entry is not None:
            expires_at, data = mem_entry
            if current < expires_at:
                return data
            self._memory.pop(key, None)

        # 2. Disk lookup
        path = self._safe_filename(key)
        if not path.exists():
            return None

        try:
            envelope = json.loads(path.read_text(encoding="utf-8"))
            expires_at = float(envelope.get("expires_at", 0.0))
            if current < expires_at:
                data = envelope.get("data")
                self._memory[key] = (expires_at, data)
                return data
            # Expired — best-effort cleanup
            path.unlink(missing_ok=True)
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None

        return None

    def set(
        self,
        key: str,
        data: Any,
        *,
        ttl: Optional[float] = None,
        now: Optional[float] = None,
    ) -> None:
        """Persist payload to memory and disk with TTL expiration."""
        current = time.time() if now is None else now
        effective_ttl = self.default_ttl if ttl is None else float(ttl)
        expires_at = current + effective_ttl

        self._memory[key] = (expires_at, data)

        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            path = self._safe_filename(key)
            tmp_path = path.with_suffix(".json.tmp")
            payload = json.dumps(
                {"expires_at": expires_at, "data": data},
                ensure_ascii=False,
            )
            tmp_path.write_text(payload, encoding="utf-8")
            tmp_path.replace(path)
        except OSError:
            # Disk may be read-only; keep in-memory cache intact.
            pass

    async def get_with_kv_fallback(
        self,
        key: str,
        *,
        kv_store: Optional[Any] = None,
        now: Optional[float] = None,
    ) -> Optional[Any]:
        """Check memory/disk cache first, then fall back to an Apify Key-Value Store."""
        cached = self.get(key, now=now)
        if cached is not None:
            return cached

        if kv_store is None:
            return None

        current = time.time() if now is None else now
        try:
            envelope = await kv_store.get_value(f"CACHE_{key}")
            if isinstance(envelope, dict) and current < float(envelope.get("expires_at", 0.0)):
                data = envelope.get("data")
                remaining_ttl = float(envelope["expires_at"]) - current
                self.set(key, data, ttl=remaining_ttl, now=current)
                return data
        except Exception:
            return None
        return None

    async def set_with_kv_fallback(
        self,
        key: str,
        data: Any,
        *,
        ttl: Optional[float] = None,
        kv_store: Optional[Any] = None,
        now: Optional[float] = None,
    ) -> None:
        """Store in memory/disk and optionally mirror to an Apify Key-Value Store."""
        current = time.time() if now is None else now
        effective_ttl = self.default_ttl if ttl is None else float(ttl)
        self.set(key, data, ttl=effective_ttl, now=current)

        if kv_store is not None:
            try:
                await kv_store.set_value(
                    f"CACHE_{key}",
                    {"expires_at": current + effective_ttl, "data": data},
                )
            except Exception:
                pass

    def clear(self, key: Optional[str] = None) -> None:
        """Clear a single key or all entries from memory and disk."""
        if key is not None:
            self._memory.pop(key, None)
            self._safe_filename(key).unlink(missing_ok=True)
            return

        self._memory.clear()
        if self.cache_dir.exists():
            for file_path in self.cache_dir.glob("*.json"):
                file_path.unlink(missing_ok=True)


# Process-wide default cache instance used by bulk feed connectors
default_cache = TTLCache()
