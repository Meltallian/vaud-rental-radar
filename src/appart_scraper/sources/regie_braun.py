from __future__ import annotations

import json
import re

import httpx
from bs4 import BeautifulSoup

from appart_scraper.domain.models import RawListing, SearchCriteria
from appart_scraper.domain.parsing import (
    collapse_whitespace,
    extract_postcode,
    parse_rent_text,
    parse_rooms,
    parse_surface,
    sanitize_url,
)
from appart_scraper.sources.base import (
    SourceAdapter,
    extract_contact_email,
    is_candidate_in_zone,
    safe_get_text,
)

_BASE_URL = "https://www.regiebraun.ch"
_LIST_URL = f"{_BASE_URL}/louer/"


class RegieBraunAdapter(SourceAdapter):
    """Tier 1 adapter for Régie Braun rental cards + candidate detail enrichment."""

    name = "regie_braun"
    tier = 1

    async def fetch(
        self, client: httpx.AsyncClient, criteria: SearchCriteria
    ) -> list[RawListing]:
        html = await safe_get_text(client, _LIST_URL)
        listings = self.parse_list_html(html)

        for item in listings:
            if self._should_enrich_detail(item, criteria):
                await self._enrich_detail(client, item)

        return listings

    def parse_list_html(self, html: str) -> list[RawListing]:
        """Parse `a.card-location` cards from Régie Braun `/louer/`."""
        soup = BeautifulSoup(html, "html.parser")
        cards = soup.select("a.card-location")
        out: list[RawListing] = []

        for card in cards:
            href = str(card.get("href") or "").strip()
            if not href:
                continue
            full_url = sanitize_url(
                href if href.startswith("http") else f"{_BASE_URL}{href}"
            )
            if not full_url:
                continue

            source_id = str(card.get("id") or "").strip() or (
                href.rstrip("/").rsplit("_", 1)[-1]
            )

            lat: float | None = None
            lon: float | None = None
            geoloc_raw = card.get("data-geoloc")
            if geoloc_raw:
                try:
                    geo = json.loads(str(geoloc_raw))
                    if isinstance(geo, dict):
                        lat = float(geo["lat"]) if geo.get("lat") is not None else None
                        lon = float(geo["lng"]) if geo.get("lng") is not None else None
                except (json.JSONDecodeError, TypeError, ValueError):
                    pass

            img = card.select_one("img")
            image_url: str | None = None
            if img and img.get("src"):
                src = str(img["src"])
                image_url = sanitize_url(
                    src if src.startswith("http") else f"{_BASE_URL}{src}"
                )

            title_el = card.select_one(".card-title")
            loc_el = card.select_one(".__location")
            type_el = card.select_one(".__tag-type")

            street = collapse_whitespace(title_el.get_text(" ")) if title_el else None
            commune = collapse_whitespace(loc_el.get_text(" ")) if loc_el else None
            obj_type = collapse_whitespace(type_el.get_text(" ")) if type_el else "Appartement"

            # Skip non-apartment objects like parking/commercial
            if obj_type.lower() in {"place de parc", "garage", "parking", "box", "bureau", "commerce", "local"}:
                continue

            card_text = collapse_whitespace(card.get_text(" "))
            rent_net, rent_charges, rent_total_cc, charges_unknown = parse_rent_text(
                card_text
            )
            rooms = parse_rooms(card_text)
            surface = parse_surface(card_text)

            date_m = re.search(r"\b(\d{2}\.\d{2}\.\d{4})\b", card_text)
            available_from = date_m.group(1) if date_m else None

            title = f"{obj_type} - {street or commune or ''}".strip(" -")

            out.append(
                RawListing(
                    source=self.name,
                    source_id=source_id,
                    tier=self.tier,
                    url=full_url,
                    title=title,
                    description=card_text,
                    raw_price_text=card_text,
                    rent_net=rent_net,
                    rent_charges=rent_charges,
                    rent_total_cc=rent_total_cc,
                    charges_unknown=charges_unknown,
                    rooms=rooms,
                    surface_m2=surface,
                    commune=commune,
                    address=street,
                    latitude=lat,
                    longitude=lon,
                    image_url=image_url,
                    available_from=available_from,
                )
            )
        return out

    def _should_enrich_detail(
        self, listing: RawListing, criteria: SearchCriteria
    ) -> bool:
        if not is_candidate_in_zone(
            criteria,
            postcode=listing.postcode,
            commune=listing.commune,
            latitude=listing.latitude,
            longitude=listing.longitude,
        ):
            return False
        effective_price = (
            listing.rent_total_cc
            if listing.rent_total_cc is not None
            else listing.rent_net
        )
        if effective_price is not None and effective_price > criteria.max_price_cc + 150:
            return False
        if listing.rooms is not None and listing.rooms < criteria.min_rooms:
            return False
        if (
            listing.surface_m2 is not None
            and listing.surface_m2 < criteria.min_surface_m2
        ):
            return False
        return True

    async def _enrich_detail(
        self, client: httpx.AsyncClient, listing: RawListing
    ) -> None:
        try:
            html = await safe_get_text(client, listing.url)
        except Exception:
            return
        self.apply_detail_html(listing, html)

    @staticmethod
    def apply_detail_html(listing: RawListing, html: str) -> None:
        """Enrich description, postcode, rent breakdown, and contact email."""
        soup = BeautifulSoup(html, "html.parser")
        text = collapse_whitespace(soup.get_text(" "))

        if not listing.postcode:
            listing.postcode = extract_postcode(text)

        rent_net, rent_charges, rent_total_cc, charges_unknown = parse_rent_text(text)
        if rent_total_cc is not None and listing.rent_total_cc is None:
            listing.rent_total_cc = rent_total_cc
            listing.charges_unknown = charges_unknown
        if rent_net is not None and listing.rent_net is None:
            listing.rent_net = rent_net
        if rent_charges is not None and listing.rent_charges is None:
            listing.rent_charges = rent_charges

        mailto = soup.select_one("a[href^='mailto:']")
        if mailto and mailto.get("href"):
            addr = str(mailto["href"]).split(":", 1)[1].split("?", 1)[0]
            listing.contact_email = extract_contact_email(addr)
        if not listing.contact_email:
            listing.contact_email = extract_contact_email(text)

        desc_el = soup.select_one(".description, .object-description, main p")
        if desc_el:
            d = collapse_whitespace(desc_el.get_text(" "))
            if len(d) > 20:
                listing.description = d
