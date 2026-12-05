from __future__ import annotations

from datetime import datetime
from urllib.parse import urlencode

import httpx

from appart_scraper.domain.models import RawListing, SearchCriteria
from appart_scraper.domain.parsing import sanitize_url
from appart_scraper.sources.base import SourceAdapter, safe_get_json

_FLATFOX_BASE = "https://flatfox.ch"


class FlatfoxAdapter(SourceAdapter):
    """Tier 1 adapter for Flatfox public pin & listing JSON endpoints."""

    name = "flatfox"
    tier = 1

    # Bounding box generously covering Renens, Ouest lausannois, and west Lausanne
    NORTH = 46.585
    SOUTH = 46.500
    EAST = 6.645
    WEST = 6.525

    async def fetch(
        self, client: httpx.AsyncClient, criteria: SearchCriteria
    ) -> list[RawListing]:
        pin_params = urlencode(
            {
                "offer_type": "RENT",
                "object_category": "APARTMENT",
                "north": self.NORTH,
                "south": self.SOUTH,
                "east": self.EAST,
                "west": self.WEST,
                "max_price": criteria.max_price_cc + 350,
                "min_rooms": criteria.min_rooms,
            }
        )
        pins_data = await safe_get_json(
            client, f"{_FLATFOX_BASE}/api/v1/pin/?{pin_params}"
        )
        if not isinstance(pins_data, list):
            return []

        candidate_pks: list[int] = []
        for pin in pins_data:
            if not isinstance(pin, dict) or "pk" not in pin:
                continue
            price = pin.get("price_display")
            if price is not None and isinstance(price, (int, float)):
                if price > criteria.max_price_cc + 350:
                    continue
            candidate_pks.append(int(pin["pk"]))

        listings: list[RawListing] = []
        # Fetch expanded details in batches of 50
        for idx in range(0, len(candidate_pks), 50):
            batch = candidate_pks[idx : idx + 50]
            pk_query = "&".join(f"pk={pk}" for pk in batch)
            detail_url = (
                f"{_FLATFOX_BASE}/api/v1/public-listing/?{pk_query}&expand=cover_image"
            )
            payload = await safe_get_json(client, detail_url)
            items = (
                payload
                if isinstance(payload, list)
                else payload.get("results", [])
                if isinstance(payload, dict)
                else []
            )
            for item in items:
                raw = self._parse_item(item)
                if raw is not None:
                    listings.append(raw)

        return listings

    def _parse_item(self, item: dict) -> RawListing | None:
        pk = item.get("pk")
        if pk is None:
            return None

        rel_url = item.get("url") or f"/fr/flat/{pk}/"
        full_url = sanitize_url(
            rel_url if str(rel_url).startswith("http") else f"{_FLATFOX_BASE}{rel_url}"
        )
        if not full_url:
            return None

        rent_net = _to_int(item.get("rent_net"))
        rent_charges = _to_int(item.get("rent_charges"))
        rent_gross = _to_int(item.get("rent_gross"))

        if rent_gross is not None:
            rent_total_cc: int | None = rent_gross
            charges_unknown = False
        elif rent_net is not None and rent_charges is not None:
            rent_total_cc = rent_net + rent_charges
            charges_unknown = False
        else:
            rent_total_cc = None
            charges_unknown = True

        rooms: float | None = None
        if item.get("number_of_rooms") is not None:
            try:
                rooms = float(item["number_of_rooms"])
            except (TypeError, ValueError):
                rooms = None

        surface: float | None = None
        if item.get("surface_living") is not None:
            try:
                surface = float(item["surface_living"])
            except (TypeError, ValueError):
                surface = None

        cover = item.get("cover_image")
        image_url: str | None = None
        if isinstance(cover, dict):
            raw_img = cover.get("url_listing_search") or cover.get("url")
            if raw_img:
                image_url = sanitize_url(
                    raw_img
                    if str(raw_img).startswith("http")
                    else f"{_FLATFOX_BASE}{raw_img}"
                )

        published_at: datetime | None = None
        pub_raw = item.get("published") or item.get("created")
        if isinstance(pub_raw, str):
            try:
                published_at = datetime.fromisoformat(pub_raw)
            except ValueError:
                published_at = None

        zipcode = item.get("zipcode")
        postcode = str(zipcode).strip() if zipcode else None
        city = item.get("city") or None
        street = item.get("street") or item.get("public_address") or None

        title = (
            item.get("public_title")
            or item.get("short_title")
            or f"Appartement {rooms or ''} pièces - {city or ''}".strip()
        )

        return RawListing(
            source=self.name,
            source_id=str(pk),
            tier=self.tier,
            url=full_url,
            title=str(title),
            description=str(item.get("description") or ""),
            raw_price_text=str(item.get("rent_title") or item.get("price_display") or ""),
            rent_net=rent_net,
            rent_charges=rent_charges,
            rent_total_cc=rent_total_cc,
            charges_unknown=charges_unknown,
            rooms=rooms,
            surface_m2=surface,
            postcode=postcode,
            commune=str(city) if city else None,
            address=str(street) if street else None,
            latitude=_to_float(item.get("latitude")),
            longitude=_to_float(item.get("longitude")),
            image_url=image_url,
            available_from=item.get("moving_date") or None,
            is_furnished_flag=bool(item.get("is_furnished")),
            is_temporary_flag=bool(item.get("is_temporary")),
            published_at=published_at,
        )


def _to_int(val: object) -> int | None:
    if val is None:
        return None
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return None


def _to_float(val: object) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None
