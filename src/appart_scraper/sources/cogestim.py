from __future__ import annotations

import json
import re

import httpx
from bs4 import BeautifulSoup

from appart_scraper.domain.models import RawListing, SearchCriteria
from appart_scraper.domain.parsing import (
    collapse_whitespace,
    extract_postcode,
    parse_chf_amount,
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

_LIST_URL = "https://cogestim.ch/louer/"


class CogestimAdapter(SourceAdapter):
    """Tier 1 adapter for Cogestim embedded JSON map + detail enrichment."""

    name = "cogestim"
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
        """Parse embedded `cogListingMapData` JSON points from Cogestim `/louer/`."""
        soup = BeautifulSoup(html, "html.parser")
        script = soup.select_one("script#cogListingMapData")
        if not script or not script.string:
            return []
        try:
            payload = json.loads(script.string)
        except json.JSONDecodeError:
            return []

        points = payload.get("points") if isinstance(payload, dict) else None
        if not isinstance(points, list):
            return []

        out: list[RawListing] = []
        for pt in points:
            if not isinstance(pt, dict):
                continue
            url = sanitize_url(pt.get("u"))
            if not url:
                continue

            # In Cogestim's map JSON, `p` is the net rent (Loyer net)
            raw_price = str(pt.get("p") or "")
            net_val = parse_chf_amount(raw_price)

            rooms = parse_rooms(str(pt.get("pieces") or ""))
            surface = parse_surface(str(pt.get("surface") or ""))
            commune = str(pt.get("l") or "").strip() or None
            title = str(pt.get("t") or "").strip() or f"Appartement - {commune or ''}"
            image_url = sanitize_url(pt.get("img"))

            slug_id = url.rstrip("/").rsplit("/", 1)[-1] or url

            out.append(
                RawListing(
                    source=self.name,
                    source_id=slug_id,
                    tier=self.tier,
                    url=url,
                    title=title,
                    description="",
                    raw_price_text=raw_price,
                    rent_net=net_val,
                    rent_charges=None,
                    rent_total_cc=None,
                    charges_unknown=True,
                    rooms=rooms,
                    surface_m2=surface,
                    commune=commune,
                    latitude=_to_float(pt.get("lat")),
                    longitude=_to_float(pt.get("lng")),
                    image_url=image_url,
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
        if listing.rent_net is not None and listing.rent_net > criteria.max_price_cc:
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
        """Extract net, charges, brut (CC), availability, and email from Cogestim detail page."""
        soup = BeautifulSoup(html, "html.parser")
        text = collapse_whitespace(soup.get_text(" "))

        rent_net, rent_charges, rent_total_cc, charges_unknown = parse_rent_text(text)
        if rent_net is not None:
            listing.rent_net = rent_net
        if rent_charges is not None:
            listing.rent_charges = rent_charges
        if rent_total_cc is not None:
            listing.rent_total_cc = rent_total_cc
            listing.charges_unknown = charges_unknown

        if not listing.postcode:
            listing.postcode = extract_postcode(text)

        avail_m = re.search(
            r"Disponibilit[ée]\s*([^\n]{3,45}?)(?:\s+Descriptif|\s+Caract[ée]ristiques|$)",
            text,
            re.IGNORECASE,
        )
        if avail_m:
            listing.available_from = avail_m.group(1).strip()

        desc_m = re.search(
            r"Descriptif\s+(.{20,1200}?)(?:\s+Caract[ée]ristiques|\s+Votre contact|\s+Postuler|$)",
            text,
            re.IGNORECASE,
        )
        if desc_m:
            listing.description = desc_m.group(1).strip()
        elif not listing.description:
            listing.description = text[:600]

        mailto = soup.select_one("a[href^='mailto:']")
        if mailto and mailto.get("href"):
            addr = str(mailto["href"]).split(":", 1)[1].split("?", 1)[0]
            listing.contact_email = extract_contact_email(addr)
        if not listing.contact_email:
            listing.contact_email = extract_contact_email(text)


def _to_float(val: object) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None
