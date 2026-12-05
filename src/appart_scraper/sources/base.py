from __future__ import annotations

import re
from abc import ABC, abstractmethod

import httpx

from appart_scraper.domain.models import RawListing, SearchCriteria
from appart_scraper.domain.parsing import (
    haversine_km,
    normalize_commune,
    sanitize_url,
    validate_email_address,
)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "fr-CH,fr;q=0.9,en;q=0.8",
}

MAX_RESPONSE_BYTES = 5 * 1024 * 1024  # 5 MB safety cap
_INLINE_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_IGNORED_EMAIL_PREFIXES = ("noreply", "no-reply", "donotreply", "mailer-daemon", "privacy")


def create_http_client(timeout: float = 15.0) -> httpx.AsyncClient:
    """Create a hardened async HTTP client with TLS verification enabled."""
    return httpx.AsyncClient(
        timeout=httpx.Timeout(timeout),
        follow_redirects=True,
        verify=True,
        headers=DEFAULT_HEADERS,
    )


async def safe_get_text(
    client: httpx.AsyncClient, url: str, *, max_bytes: int = MAX_RESPONSE_BYTES
) -> str:
    """Fetch text over HTTP/HTTPS after validating URL scheme and size limit."""
    safe = sanitize_url(url)
    if not safe:
        raise ValueError(f"Rejected unsafe URL: {url!r}")
    resp = await client.get(safe)
    resp.raise_for_status()
    if len(resp.content) > max_bytes:
        raise ValueError(f"Response exceeded {max_bytes} bytes for {safe}")
    return resp.text


async def safe_get_json(
    client: httpx.AsyncClient, url: str, *, max_bytes: int = MAX_RESPONSE_BYTES
) -> object:
    """Fetch JSON over HTTP/HTTPS after validating URL scheme and size limit."""
    safe = sanitize_url(url)
    if not safe:
        raise ValueError(f"Rejected unsafe URL: {url!r}")
    resp = await client.get(safe)
    resp.raise_for_status()
    if len(resp.content) > max_bytes:
        raise ValueError(f"Response exceeded {max_bytes} bytes for {safe}")
    return resp.json()


def extract_contact_email(html_or_text: str) -> str | None:
    """Extract first valid non-noreply contact email from HTML or text."""
    for match in _INLINE_EMAIL_RE.findall(html_or_text):
        lower = match.lower()
        if any(lower.startswith(p) for p in _IGNORED_EMAIL_PREFIXES):
            continue
        if lower.endswith((".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif")):
            continue
        valid = validate_email_address(match)
        if valid:
            return valid
    return None


def is_candidate_in_zone(
    criteria: SearchCriteria,
    *,
    postcode: str | None = None,
    commune: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
) -> bool:
    """Fast zone pre-filter before fetching detail pages."""
    if postcode and postcode.strip() in set(criteria.allowed_postcodes):
        return True
    comm_norm = normalize_commune(commune)
    if comm_norm and comm_norm in {normalize_commune(c) for c in criteria.allowed_communes}:
        return True
    if latitude is not None and longitude is not None:
        dist = haversine_km(
            criteria.center_lat, criteria.center_lon, latitude, longitude
        )
        if dist <= criteria.max_distance_km:
            return True
    return False


class SourceAdapter(ABC):
    """Contract for all Tier 1, Tier 2, and future Tier 3 listing sources."""

    name: str
    tier: int

    @abstractmethod
    async def fetch(
        self, client: httpx.AsyncClient, criteria: SearchCriteria
    ) -> list[RawListing]:
        """Fetch raw listings matching (or pre-filtered for) criteria."""
