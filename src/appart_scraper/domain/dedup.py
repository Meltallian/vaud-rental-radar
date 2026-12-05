from __future__ import annotations

import hashlib
import re

from appart_scraper.domain.models import RawListing
from appart_scraper.domain.parsing import normalize_commune


def _normalize_street(address: str | None) -> str:
    if not address:
        return ""
    s = address.lower().strip()
    # Expand common Swiss abbreviations
    s = re.sub(r"\bav\.?\b", "avenue", s)
    s = re.sub(r"\bch\.?\b", "chemin", s)
    s = re.sub(r"\brte\.?\b", "route", s)
    s = re.sub(r"\bbd\.?\b", "boulevard", s)
    s = re.sub(r"\bpl\.?\b", "place", s)
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


def compute_dedup_key(raw: RawListing) -> str:
    """Compute a deterministic cross-source deduplication key.

    Combines normalized location (postcode or commune), rounded rooms,
    rent bucket (CHF 50), surface bucket (5 m2), and either street or geo grid.
    """
    loc = (raw.postcode or "").strip() or normalize_commune(raw.commune) or "unknown"
    rooms_key = f"{round(raw.rooms * 2) / 2:.1f}" if raw.rooms is not None else "na"

    effective_price = raw.rent_total_cc if raw.rent_total_cc is not None else raw.rent_net
    price_bucket = str(round(effective_price / 50) * 50) if effective_price else "na"
    surface_bucket = str(round(raw.surface_m2 / 5) * 5) if raw.surface_m2 else "na"

    street = _normalize_street(raw.address)
    if street:
        spatial = f"addr:{street}"
    elif raw.latitude is not None and raw.longitude is not None:
        # ~300m grid bucket when street is omitted across portals
        spatial = f"geo:{raw.latitude:.3f},{raw.longitude:.3f}"
    else:
        spatial = f"src:{raw.source}:{raw.source_id}"

    canonical = "|".join([loc, rooms_key, price_bucket, surface_bucket, spatial])
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
