"""Shared HTTP client factory, retry/rate-limit helpers, and normalization utilities."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from typing import Any, Mapping, Optional

import httpx

from src.models import HazardSeverity

DEFAULT_TIMEOUT_SECONDS = 3.5
RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})
MAX_RETRIES = 2

BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
}

US_STATE_NAME_TO_ABBR: dict[str, str] = {
    "alabama": "AL",
    "alaska": "AK",
    "arizona": "AZ",
    "arkansas": "AR",
    "california": "CA",
    "colorado": "CO",
    "connecticut": "CT",
    "delaware": "DE",
    "district of columbia": "DC",
    "washington dc": "DC",
    "washington d.c.": "DC",
    "florida": "FL",
    "georgia": "GA",
    "hawaii": "HI",
    "idaho": "ID",
    "illinois": "IL",
    "indiana": "IN",
    "iowa": "IA",
    "kansas": "KS",
    "kentucky": "KY",
    "louisiana": "LA",
    "maine": "ME",
    "maryland": "MD",
    "massachusetts": "MA",
    "michigan": "MI",
    "minnesota": "MN",
    "mississippi": "MS",
    "missouri": "MO",
    "montana": "MT",
    "nebraska": "NE",
    "nevada": "NV",
    "new hampshire": "NH",
    "new jersey": "NJ",
    "new mexico": "NM",
    "new york": "NY",
    "north carolina": "NC",
    "north dakota": "ND",
    "ohio": "OH",
    "oklahoma": "OK",
    "oregon": "OR",
    "pennsylvania": "PA",
    "puerto rico": "PR",
    "rhode island": "RI",
    "south carolina": "SC",
    "south dakota": "SD",
    "tennessee": "TN",
    "texas": "TX",
    "utah": "UT",
    "vermont": "VT",
    "virginia": "VA",
    "washington": "WA",
    "west virginia": "WV",
    "wisconsin": "WI",
    "wyoming": "WY",
}

VALID_US_STATE_ABBRS: frozenset[str] = frozenset(US_STATE_NAME_TO_ABBR.values())

_NATIONWIDE_PATTERN = re.compile(
    r"\b(nationwide|all\s+50\s+states|all\s+states|united\s+states|national|countrywide)\b",
    re.IGNORECASE,
)

_HIGH_HAZARD_KEYWORDS = (
    "death",
    "fatal",
    "fire",
    "burn",
    "explosion",
    "explode",
    "thermal",
    "choking",
    "choke",
    "suffocat",
    "strangul",
    "drown",
    "amputat",
    "electrocution",
    "salmonella",
    "listeria",
    "botulism",
    "e. coli",
    "ecoli",
    "cronobacter",
    "clostridium",
    "undeclared peanut",
    "undeclared allergen",
    "anaphylaxis",
    "lead poisoning",
    "carbon monoxide",
    "crash",
    "loss of steering",
    "brake failure",
    "air bag",
    "airbag",
    "fuel leak",
    "park outside",
    "do not drive",
)

_MEDIUM_HAZARD_KEYWORDS = (
    "injury",
    "laceration",
    "cut",
    "fall",
    "entrapment",
    "pinch",
    "tip-over",
    "tip over",
    "shock",
    "mold",
    "foreign material",
    "metal fragment",
    "plastic piece",
    "glass",
    "undeclared",
    "allergen",
    "misbrand",
    "incorrect dose",
    "potency",
    "sterility",
)

_LOW_HAZARD_KEYWORDS = (
    "label",
    "packaging",
    "cosmetic",
    "minor",
    "typographical",
    "instructions",
)


def create_http_client(
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    headers: Optional[Mapping[str, str]] = None,
) -> httpx.AsyncClient:
    """Create a shared async HTTP client with browser-compatible headers and strict timeout."""
    merged_headers = dict(BROWSER_HEADERS)
    if headers:
        merged_headers.update(headers)

    return httpx.AsyncClient(
        headers=merged_headers,
        timeout=httpx.Timeout(timeout, connect=min(2.0, timeout)),
        follow_redirects=True,
        http2=False,
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        transport=transport,
    )


async def request_with_retry(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    params: Optional[Mapping[str, Any]] = None,
    headers: Optional[Mapping[str, str]] = None,
    timeout: Optional[float] = None,
    max_retries: int = MAX_RETRIES,
    base_delay: float = 0.15,
    semaphore: Optional[asyncio.Semaphore] = None,
) -> httpx.Response:
    """Execute an HTTP request with exponential backoff on 429/502/503/504 and transient errors."""
    last_exc: Optional[BaseException] = None
    last_response: Optional[httpx.Response] = None

    for attempt in range(max_retries + 1):
        try:
            if semaphore is not None:
                async with semaphore:
                    response = await client.request(
                        method,
                        url,
                        params=params,
                        headers=headers,
                        timeout=timeout,
                    )
            else:
                response = await client.request(
                    method,
                    url,
                    params=params,
                    headers=headers,
                    timeout=timeout,
                )

            if response.status_code not in RETRYABLE_STATUS_CODES:
                return response

            last_response = response
            if attempt < max_retries:
                delay = base_delay * (2**attempt)
                await asyncio.sleep(delay)
        except (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError) as exc:
            last_exc = exc
            if attempt < max_retries:
                delay = base_delay * (2**attempt)
                await asyncio.sleep(delay)
            else:
                raise

    if last_response is not None:
        return last_response
    assert last_exc is not None
    raise last_exc


def parse_date_to_iso(value: Any, *, dayfirst: bool = False) -> Optional[str]:
    """Normalize diverse federal API date strings into ISO `YYYY-MM-DD`."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None

    # Handle ISO datetime strings like 2025-03-14T00:00:00 or 2025-03-14T12:30:00Z
    iso_prefix = re.match(r"^(\d{4}-\d{2}-\d{2})", text)
    if iso_prefix:
        candidate = iso_prefix.group(1)
        try:
            datetime.strptime(candidate, "%Y-%m-%d")
            return candidate
        except ValueError:
            pass

    # Handle compact YYYYMMDD (openFDA format)
    if re.match(r"^\d{8}$", text):
        try:
            dt = datetime.strptime(text, "%Y%m%d")
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            return None

    formats = (
        ["%d/%m/%Y", "%m/%d/%Y", "%Y/%m/%d", "%B %d, %Y", "%b %d, %Y"]
        if dayfirst
        else ["%m/%d/%Y", "%d/%m/%Y", "%Y/%m/%d", "%B %d, %Y", "%b %d, %Y"]
    )
    for fmt in formats:
        try:
            dt = datetime.strptime(text, fmt)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue

    return None


def normalize_states(raw: Any) -> list[str]:
    """Standardize state distribution text or lists to 2-letter US codes or ['NATIONWIDE']."""
    if raw is None:
        return []

    if isinstance(raw, list):
        combined = ", ".join(str(item) for item in raw if item is not None)
    else:
        combined = str(raw)

    combined = combined.strip()
    if not combined:
        return []

    if _NATIONWIDE_PATTERN.search(combined):
        return ["NATIONWIDE"]

    found: set[str] = set()
    lower_text = combined.lower()

    # First match full state names (longest first to avoid West Virginia -> Virginia collision)
    for full_name in sorted(US_STATE_NAME_TO_ABBR.keys(), key=len, reverse=True):
        pattern = re.compile(rf"\b{re.escape(full_name)}\b", re.IGNORECASE)
        if pattern.search(lower_text):
            found.add(US_STATE_NAME_TO_ABBR[full_name])
            lower_text = pattern.sub(" ", lower_text)

    # Then match uppercase 2-letter state codes delimited by non-letters
    for token in re.findall(r"\b([A-Z]{2})\b", combined):
        if token in VALID_US_STATE_ABBRS:
            found.add(token)

    return sorted(found)


def infer_severity_from_text(text: str) -> tuple[HazardSeverity, int]:
    """Infer normalized hazard severity and numeric score (0-100) from hazard text."""
    lowered = (text or "").lower()
    if not lowered.strip():
        return "UNKNOWN", 25

    if any(keyword in lowered for keyword in _HIGH_HAZARD_KEYWORDS):
        return "HIGH", 90
    if any(keyword in lowered for keyword in _MEDIUM_HAZARD_KEYWORDS):
        return "MEDIUM", 65
    if any(keyword in lowered for keyword in _LOW_HAZARD_KEYWORDS):
        return "LOW", 35
    return "UNKNOWN", 25
