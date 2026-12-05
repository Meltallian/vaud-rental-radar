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

_BASE_URL = "https://www.immobilier.ch"


class ImmobilierChAdapter(SourceAdapter):
    """Tier 1 adapter for immobilier.ch Vaud commune search pages."""

    name = "immobilier_ch"
    tier = 1

    def __init__(self, communes: list[str] | None = None) -> None:
        self.communes = communes or [
            "renens-vd",
            "crissier",
            "ecublens-vd",
            "chavannes-pres-renens",
            "prilly",
            "bussigny",
            "st-sulpice-vd",
            "lausanne",
        ]

    async def fetch(
        self, client: httpx.AsyncClient, criteria: SearchCriteria
    ) -> list[RawListing]:
        seen_ids: set[str] = set()
        results: list[RawListing] = []

        for slug in self.communes:
            url = f"{_BASE_URL}/fr/louer/appartement/vaud/{slug}/page-1"
            try:
                html = await safe_get_text(client, url)
            except httpx.HTTPError:
                continue

            parsed_cards = self.parse_search_html(html, default_commune=slug)
            for card in parsed_cards:
                if card.source_id in seen_ids:
                    continue
                seen_ids.add(card.source_id)

                if self._should_enrich_detail(card, criteria):
                    await self._enrich_from_detail(client, card)

                results.append(card)

        return results

    def parse_search_html(
        self, html: str, *, default_commune: str | None = None
    ) -> list[RawListing]:
        """Parse listing cards from an immobilier.ch search HTML page."""
        soup = BeautifulSoup(html, "html.parser")
        cards = soup.select("div.filter-item")
        listings: list[RawListing] = []

        for card in cards:
            source_id = str(card.get("data-id") or "").strip()
            if not source_id:
                continue

            link_el = card.select_one(f"a#link-result-item-{source_id}") or card.select_one(
                "a[href*='/fr/louer/']"
            )
            if not link_el or not link_el.get("href"):
                continue
            href = str(link_el["href"])
            full_url = sanitize_url(
                href if href.startswith("http") else f"{_BASE_URL}{href}"
            )
            if not full_url:
                continue

            lat, lon = _parse_latlng(str(card.get("data-latlng") or ""))

            # Extract cover image avoiding lazy loading placeholder
            image_url: str | None = None
            for img in card.select("img"):
                src = img.get("data-src") or img.get("src") or ""
                if not src or "loading/" in str(src):
                    continue
                image_url = sanitize_url(
                    str(src) if str(src).startswith("http") else f"{_BASE_URL}{src}"
                )
                if image_url:
                    break

            lines = [t.strip() for t in card.stripped_strings if t.strip()]
            full_text = " ".join(lines)

            # Extract price text
            price_line = next(
                (ln for ln in lines if "chf" in ln.lower() or "charges" in ln.lower()),
                full_text,
            )
            rent_net, rent_charges, rent_total_cc, charges_unknown = parse_rent_text(
                price_line
            )

            rooms = parse_rooms(full_text)
            surface = parse_surface(full_text)
            postcode = extract_postcode(full_text)

            # Typical line: "Renens VD, Avenue de la Poste 19 c"
            commune = default_commune
            address: str | None = None
            for ln in lines:
                if "," in ln and "chf" not in ln.lower():
                    parts = [p.strip() for p in ln.split(",", 1)]
                    if parts[0]:
                        commune = parts[0]
                    if len(parts) > 1 and parts[1]:
                        address = parts[1]
                    break
                if any(
                    kw in ln.lower()
                    for kw in (
                        "renens",
                        "crissier",
                        "ecublens",
                        "chavannes",
                        "prilly",
                        "bussigny",
                        "sulpice",
                        "lausanne",
                    )
                ) and "chf" not in ln.lower():
                    commune = ln
                    break

            title_parts = [
                ln
                for ln in lines
                if "appartement" in ln.lower()
                or "studio" in ln.lower()
                or "attique" in ln.lower()
                or "duplex" in ln.lower()
            ]
            title = title_parts[0] if title_parts else (
                f"Appartement {rooms or ''} pièces - {commune or ''}".strip()
            )

            listings.append(
                RawListing(
                    source=self.name,
                    source_id=source_id,
                    tier=self.tier,
                    url=full_url,
                    title=collapse_whitespace(title),
                    description=collapse_whitespace(full_text),
                    raw_price_text=collapse_whitespace(price_line),
                    rent_net=rent_net,
                    rent_charges=rent_charges,
                    rent_total_cc=rent_total_cc,
                    charges_unknown=charges_unknown,
                    rooms=rooms,
                    surface_m2=surface,
                    postcode=postcode,
                    commune=commune,
                    address=address,
                    latitude=lat,
                    longitude=lon,
                    image_url=image_url,
                )
            )

        return listings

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
            and listing.surface_m2 < criteria.min_surface_m2 - 5
        ):
            return False
        return True

    async def _enrich_from_detail(
        self, client: httpx.AsyncClient, listing: RawListing
    ) -> None:
        try:
            html = await safe_get_text(client, listing.url)
        except Exception:
            return
        self.apply_detail_html(listing, html)

    @staticmethod
    def apply_detail_html(listing: RawListing, html: str) -> None:
        """Enrich a RawListing in-place from an immobilier.ch detail page."""
        soup = BeautifulSoup(html, "html.parser")

        # Try JSON-LD description / address
        for script in soup.select('script[type="application/ld+json"]'):
            try:
                data = json.loads(script.string or "")
            except json.JSONDecodeError:
                continue
            items = data if isinstance(data, list) else [data]
            for obj in items:
                if not isinstance(obj, dict):
                    continue
                desc = obj.get("description")
                if isinstance(desc, str) and len(desc) > len(listing.description):
                    listing.description = collapse_whitespace(desc)
                addr = obj.get("address")
                if isinstance(addr, dict):
                    if not listing.postcode and addr.get("postalCode"):
                        listing.postcode = str(addr["postalCode"]).strip()
                    if not listing.address and addr.get("streetAddress"):
                        listing.address = str(addr["streetAddress"]).strip()

        # Fallback description container
        desc_el = soup.select_one(
            ".object-description, #object-description, .description, [itemprop='description']"
        )
        if desc_el:
            desc_text = collapse_whitespace(desc_el.get_text(" "))
            if len(desc_text) > 20:
                listing.description = desc_text

        page_text = collapse_whitespace(soup.get_text(" "))
        if not listing.postcode:
            listing.postcode = extract_postcode(page_text)

        # Look for mailto links first, then inline emails
        mailto = soup.select_one("a[href^='mailto:']")
        if mailto and mailto.get("href"):
            addr = str(mailto["href"]).split(":", 1)[1].split("?", 1)[0]
            listing.contact_email = extract_contact_email(addr)
        if not listing.contact_email:
            listing.contact_email = extract_contact_email(page_text)

        # Availability date if visible
        avail_m = re.search(
            r"disponibilit[ée]\s*[:\-]?\s*([^\n|]{3,45})", page_text, re.IGNORECASE
        )
        if avail_m and not listing.available_from:
            listing.available_from = avail_m.group(1).strip()


def _parse_latlng(val: str) -> tuple[float | None, float | None]:
    if "," not in val:
        return None, None
    try:
        a, b = val.split(",", 1)
        return float(a.strip()), float(b.strip())
    except ValueError:
        return None, None
