from __future__ import annotations

from appart_scraper.domain.models import FilterDecision, NormalizedListing, SearchCriteria
from appart_scraper.domain.parsing import haversine_km, normalize_commune


def evaluate_listing(
    listing: NormalizedListing, criteria: SearchCriteria
) -> FilterDecision:
    """Evaluate a normalized listing against user search criteria."""
    reasons: list[str] = []
    warnings: list[str] = []

    # 1. Lease type check
    if listing.lease_type not in criteria.allowed_lease_types:
        reasons.append(f"lease_type={listing.lease_type.value} excluded")

    # 2. Furnished check
    if listing.is_furnished and not criteria.allow_furnished:
        reasons.append("furnished excluded")

    # 3. Zone check (postcode OR commune OR geo radius)
    allowed_communes = {normalize_commune(c) for c in criteria.allowed_communes}
    allowed_postcodes = {p.strip() for p in criteria.allowed_postcodes}

    postcode_ok = bool(listing.postcode and listing.postcode.strip() in allowed_postcodes)
    commune_norm = normalize_commune(listing.commune)
    commune_ok = bool(commune_norm and commune_norm in allowed_communes)

    distance_km: float | None = None
    geo_ok = False
    if listing.latitude is not None and listing.longitude is not None:
        distance_km = haversine_km(
            criteria.center_lat,
            criteria.center_lon,
            listing.latitude,
            listing.longitude,
        )
        geo_ok = distance_km <= criteria.max_distance_km

    if not (postcode_ok or commune_ok or geo_ok):
        reasons.append(
            f"outside zone (postcode={listing.postcode}, commune={listing.commune}, dist={distance_km})"
        )

    # 4. Price check (charges comprises)
    if listing.rent_total_cc is not None:
        if listing.rent_total_cc > criteria.max_price_cc:
            reasons.append(
                f"rent_total_cc={listing.rent_total_cc} > {criteria.max_price_cc}"
            )
    elif listing.rent_net is not None:
        if listing.rent_net > criteria.max_price_cc:
            reasons.append(f"rent_net={listing.rent_net} > {criteria.max_price_cc}")
        else:
            warnings.append("charges_unknown")
    else:
        reasons.append("price_missing")

    # 5. Rooms check
    if listing.rooms is None:
        reasons.append("rooms_missing")
    elif listing.rooms < criteria.min_rooms:
        reasons.append(f"rooms={listing.rooms} < {criteria.min_rooms}")

    # 6. Surface check
    if listing.surface_m2 is None:
        if listing.tier >= 2 and criteria.allow_missing_surface_for_tier2:
            warnings.append("surface_unknown")
        else:
            reasons.append("surface_missing")
    elif listing.surface_m2 < criteria.min_surface_m2:
        reasons.append(f"surface={listing.surface_m2} < {criteria.min_surface_m2}")

    return FilterDecision(
        matched=(len(reasons) == 0),
        reasons=reasons,
        warnings=warnings,
        distance_km=round(distance_km, 2) if distance_km is not None else None,
    )
