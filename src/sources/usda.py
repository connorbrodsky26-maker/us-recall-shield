"""USDA FSIS Meat, Poultry, and Egg Recall connector with TTL caching and Spanish deduplication."""

from __future__ import annotations

import email.utils
import html
import os
import re
import time
import xml.etree.ElementTree as ET
from typing import Any, Mapping, Optional

import httpx

from src.cache import TTLCache, default_cache
from src.models import (
    ActorInput,
    HazardSeverity,
    SourceDiagnostic,
    UnifiedRecallRecord,
    make_uid,
)
from src.sources.base import BaseRecallSource
from src.utils import (
    infer_severity_from_text,
    normalize_states,
    parse_date_to_iso,
    request_with_retry,
)

USDA_FSIS_DEFAULT_URL = "https://www.fsis.usda.gov/fsis/api/recall/v/1"
USDA_CACHE_KEY = "usda_fsis_recalls_v1"

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")

_SPANISH_MARKERS = (
    "retira del mercado",
    "productos de carne",
    "productos de pollo",
    "alerta de salud",
    "debido a posible",
    "alérgenos no declarados",
    "alergenos no declarados",
    "contaminación con",
    "contaminacion con",
)

_KNOWN_ALLERGENS = (
    "milk",
    "eggs",
    "egg",
    "fish",
    "shellfish",
    "tree nuts",
    "peanuts",
    "peanut",
    "wheat",
    "soy",
    "soybeans",
    "sesame",
    "sulfites",
    "mustard",
)


def _strip_html(text: Any) -> str:
    if not text:
        return ""
    unescaped = html.unescape(str(text))
    no_tags = _HTML_TAG_RE.sub(" ", unescaped)
    return _WHITESPACE_RE.sub(" ", no_tags).strip()


def _is_spanish_record(item: Mapping[str, Any]) -> bool:
    lang = str(item.get("langcode") or item.get("field_langcode") or "").strip().lower()
    if lang in {"es", "es-us", "es-es", "spanish", "español"}:
        return True
    if lang in {"en", "en-us", "english"}:
        return False

    title = _strip_html(item.get("field_title") or "").lower()
    summary = _strip_html(item.get("field_summary") or "").lower()
    combined = f"{title} {summary}"
    if any(marker in combined for marker in _SPANISH_MARKERS):
        return True

    url = str(item.get("field_recall_url") or "").lower()
    if "/es/" in url or url.endswith("-es"):
        return True

    return False


def deduplicate_usda_records(raw_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate USDA FSIS records by `field_recall_number`, preferring English over Spanish."""
    by_number: dict[str, dict[str, Any]] = {}
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        recall_num = str(item.get("field_recall_number") or "").strip()
        if not recall_num:
            continue

        existing = by_number.get(recall_num)
        if existing is None:
            by_number[recall_num] = item
            continue

        # Replace existing only if existing is Spanish and incoming is English
        if _is_spanish_record(existing) and not _is_spanish_record(item):
            by_number[recall_num] = item

    return list(by_number.values())


def extract_allergens(text: str) -> list[str]:
    """Extract canonical U.S. major allergen names mentioned in recall text."""
    lowered = text.lower()
    found: list[str] = []
    for allergen in _KNOWN_ALLERGENS:
        if re.search(rf"\b{re.escape(allergen)}\b", lowered):
            canonical = "egg" if allergen == "eggs" else (
                "peanut" if allergen == "peanuts" else (
                    "soy" if allergen == "soybeans" else allergen
                )
            )
            if canonical not in found:
                found.append(canonical)
    return found


def _map_usda_severity(
    classification: Optional[str],
    risk_level: Optional[str],
    reason_text: str,
) -> tuple[HazardSeverity, int]:
    cls = (classification or "").strip().lower()
    risk = (risk_level or "").strip().lower()

    if "class i" in cls and "class ii" not in cls and "class iii" not in cls:
        return "HIGH", 95
    if "class ii" in cls and "class iii" not in cls:
        return "MEDIUM", 65
    if "class iii" in cls:
        return "LOW", 35

    if "high" in risk:
        return "HIGH", 95
    if "low" in risk:
        return "MEDIUM", 65
    if "marginal" in risk:
        return "LOW", 35

    return infer_severity_from_text(reason_text)


def _normalize_usda_url(raw_url: Any) -> Optional[str]:
    url = str(raw_url or "").strip()
    if not url:
        return None
    if url.startswith("http://") or url.startswith("https://"):
        return url
    if url.startswith("/"):
        return f"https://www.fsis.usda.gov{url}"
    return f"https://www.fsis.usda.gov/{url}"


def _matches_query(item: Mapping[str, Any], query: str) -> bool:
    tokens = [tok for tok in re.findall(r"[a-z0-9]+", query.lower()) if len(tok) >= 2]
    if not tokens:
        return True

    haystack = " ".join(
        [
            _strip_html(item.get("field_title")),
            _strip_html(item.get("field_summary")),
            _strip_html(item.get("field_establishment")),
            _strip_html(item.get("field_recall_reason")),
            _strip_html(item.get("field_product_items")),
        ]
    ).lower()

    # Exact substring match or all query tokens present
    if query.strip().lower() in haystack:
        return True
    return all(tok in haystack for tok in tokens)


def _parse_usda_record(item: Mapping[str, Any]) -> Optional[UnifiedRecallRecord]:
    recall_number = str(item.get("field_recall_number") or "").strip()
    if not recall_number:
        return None

    title = _strip_html(item.get("field_title")) or f"USDA FSIS Recall {recall_number}"
    summary = _strip_html(item.get("field_summary"))
    product_items = _strip_html(item.get("field_product_items"))
    firm = _strip_html(item.get("field_establishment")) or "Unknown"
    reason_field = _strip_html(item.get("field_recall_reason"))
    hazard_reason = (
        f"{reason_field}: {summary[:240]}"
        if reason_field and summary
        else (reason_field or summary[:300] or "Unspecified USDA FSIS recall reason")
    )

    classification = _strip_html(item.get("field_recall_classification"))
    risk_level = _strip_html(item.get("field_risk_level"))
    severity, severity_score = _map_usda_severity(classification, risk_level, hazard_reason)

    recall_date = parse_date_to_iso(item.get("field_recall_date"))
    closed_date = parse_date_to_iso(item.get("field_closed_date"))
    active_flag = str(item.get("field_active_notice") or "").strip().lower()

    if closed_date or active_flag in {"false", "0", "no"}:
        status = "Closed"
    elif active_flag in {"true", "1", "yes"}:
        status = "Active"
    else:
        status = "Active"

    states = normalize_states(item.get("field_states"))
    allergens = extract_allergens(f"{title} {reason_field} {summary}")

    raw_metadata: dict[str, Any] = {
        "classification": classification or None,
        "risk_level": risk_level or None,
        "product_items": product_items[:300] if product_items else None,
        "allergens": allergens if allergens else None,
        "closed_date": closed_date,
        "langcode": item.get("langcode"),
    }
    raw_metadata = {k: v for k, v in raw_metadata.items() if v not in (None, "", [])}

    return UnifiedRecallRecord(
        uid=make_uid("USDA_FSIS", recall_number),
        agency="USDA_FSIS",
        sub_category="meat_poultry_egg",
        recall_number=recall_number,
        recall_date=recall_date,
        status=status,
        hazard_severity=severity,
        severity_score=severity_score,
        firm_or_manufacturer=firm,
        product_title=title[:400],
        hazard_reason=hazard_reason,
        remedy_or_action=(
            "Do not consume recalled meat, poultry, or egg products; "
            "throw away or return to place of purchase."
        ),
        affected_states=states,
        source_url=_normalize_usda_url(item.get("field_recall_url")),
        raw_metadata=raw_metadata,
    )


def _parse_rss_feed(xml_text: str) -> list[dict[str, Any]]:
    """Parse an optional USDA FSIS RSS/XML fallback feed into normalized FSIS-style dicts."""
    root = ET.fromstring(xml_text)
    items: list[dict[str, Any]] = []
    for idx, node in enumerate(root.findall(".//item"), start=1):
        title = _strip_html(node.findtext("title") or "")
        desc = _strip_html(node.findtext("description") or "")
        link = (node.findtext("link") or "").strip()
        guid = (node.findtext("guid") or "").strip()
        pub_raw = (node.findtext("pubDate") or "").strip()

        iso_date = parse_date_to_iso(pub_raw)
        if not iso_date and pub_raw:
            try:
                iso_date = email.utils.parsedate_to_datetime(pub_raw).strftime("%Y-%m-%d")
            except (TypeError, ValueError):
                iso_date = None

        # Extract recall number pattern like 004-2025 from title/guid/link if present
        num_match = re.search(r"\b(\d{3}-\d{4})\b", f"{title} {guid} {link}")
        recall_num = num_match.group(1) if num_match else (guid or f"RSS-{idx:04d}")

        items.append(
            {
                "field_recall_number": recall_num,
                "langcode": "en",
                "field_title": title or f"USDA FSIS Recall {recall_num}",
                "field_summary": desc,
                "field_establishment": "Unknown",
                "field_recall_date": iso_date or "",
                "field_recall_classification": "",
                "field_risk_level": "",
                "field_recall_reason": desc[:240],
                "field_product_items": title,
                "field_states": "",
                "field_recall_url": link,
                "field_active_notice": "True",
                "field_closed_date": "",
            }
        )
    return items


class USDAFSISSource(BaseRecallSource):
    """USDA FSIS bulk recall feed connector with TTL caching, fallback URL, and graceful degradation."""

    agency_key = "usda"
    agency_label = "USDA_FSIS"

    def __init__(
        self,
        base_url: Optional[str] = None,
        fallback_url: Optional[str] = None,
        cache: Optional[TTLCache] = None,
        cache_ttl: float = 3600.0,
    ) -> None:
        self.base_url = (
            base_url
            or os.environ.get("US_RECALL_SHIELD_USDA_BASE_URL")
            or USDA_FSIS_DEFAULT_URL
        )
        raw_fallback = fallback_url or os.environ.get("US_RECALL_SHIELD_USDA_FALLBACK_URL")
        self.fallback_url = raw_fallback.strip() if raw_fallback and raw_fallback.strip() else None
        self.cache = cache if cache is not None else default_cache
        self.cache_ttl = cache_ttl

    async def _fetch_feed_url(
        self,
        url: str,
        client: httpx.AsyncClient,
    ) -> tuple[Optional[list[dict[str, Any]]], Optional[str]]:
        try:
            resp = await request_with_retry(client, "GET", url)
        except httpx.TimeoutException as exc:
            return None, f"USDA FSIS timeout ({exc})"
        except httpx.HTTPError as exc:
            return None, f"USDA FSIS HTTP error ({exc})"

        if resp.status_code == 403:
            return None, "USDA FSIS HTTP 403 Forbidden (datacenter/WAF block)"

        if resp.status_code >= 400:
            return None, f"USDA FSIS HTTP {resp.status_code}"

        content_type = (resp.headers.get("content-type") or "").lower()
        body_text = resp.text.lstrip()
        if "xml" in content_type or body_text.startswith("<"):
            try:
                parsed = _parse_rss_feed(body_text)
                return deduplicate_usda_records(parsed), None
            except ET.ParseError as exc:
                return None, f"USDA FSIS invalid XML ({exc})"

        try:
            payload = resp.json()
        except ValueError as exc:
            return None, f"USDA FSIS invalid JSON ({exc})"

        if not isinstance(payload, list):
            return None, f"USDA FSIS unexpected payload type: {type(payload).__name__}"

        return deduplicate_usda_records(payload), None

    async def _load_feed(
        self,
        client: httpx.AsyncClient,
        kv_store: Optional[Any] = None,
    ) -> tuple[Optional[list[dict[str, Any]]], Optional[str]]:
        cached = await self.cache.get_with_kv_fallback(USDA_CACHE_KEY, kv_store=kv_store)
        if isinstance(cached, list):
            return cached, None

        deduped, primary_err = await self._fetch_feed_url(self.base_url, client)
        if deduped is None and self.fallback_url:
            deduped, fallback_err = await self._fetch_feed_url(self.fallback_url, client)
            if deduped is None:
                return None, f"{primary_err}; fallback failed: {fallback_err}"

        if deduped is None:
            return None, primary_err

        await self.cache.set_with_kv_fallback(
            USDA_CACHE_KEY,
            deduped,
            ttl=self.cache_ttl,
            kv_store=kv_store,
        )
        return deduped, None

    async def fetch(
        self,
        actor_input: ActorInput,
        client: httpx.AsyncClient,
        *,
        kv_store: Optional[Any] = None,
    ) -> tuple[list[UnifiedRecallRecord], SourceDiagnostic]:
        started = time.perf_counter()

        if not actor_input.query:
            return [], SourceDiagnostic(
                agency="USDA_FSIS",
                status="empty",
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                records_fetched=0,
                error_detail=None,
            )

        feed, err = await self._load_feed(client, kv_store=kv_store)
        if feed is None:
            return [], SourceDiagnostic(
                agency="USDA_FSIS",
                status="degraded",
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
                records_fetched=0,
                error_detail=err,
            )

        records: list[UnifiedRecallRecord] = []
        for raw_item in feed:
            if not _matches_query(raw_item, actor_input.query):
                continue
            rec = _parse_usda_record(raw_item)
            if rec is None:
                continue
            if actor_input.date_from and rec.recall_date and rec.recall_date < actor_input.date_from:
                continue
            records.append(rec)

        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        status = "ok" if records else "empty"
        return records, SourceDiagnostic(
            agency="USDA_FSIS",
            status=status,
            latency_ms=latency_ms,
            records_fetched=len(records),
            error_detail=None,
        )
