from __future__ import annotations

import re
from urllib.parse import unquote, urljoin

import httpx
from bs4 import BeautifulSoup, Tag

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

_BASE_URL = "https://burnier.ch"
_LIST_URL = "https://burnier.ch/locations"
_NON_CITY_WORDS = {
    "appartement",
    "studio",
    "villa",
    "loft",
    "duplex",
    "chambre",
    "chambres",
    "salon",
    "lumineux",
    "spacieux",
    "magnifique",
    "superbe",
    "charmant",
    "agreable",
    "agréable",
    "renove",
    "rénové",
    "meuble",
    "meublé",
    "avec",
    "sans",
    "de",
    "du",
}


def _find_card_container(link: Tag) -> Tag:
    target_href = str(link.get("href") or "")
    best: Tag = link
    cur = link.parent
    for _ in range(5):
        if not isinstance(cur, Tag) or cur.name in {"body", "html", "main"}:
            break
        hrefs = {
            str(a.get("href") or "")
            for a in cur.find_all("a", href=True)
            if "/location/" in str(a.get("href") or "")
        }
        if hrefs == {target_href}:
            best = cur
            cur = cur.parent
        else:
            break
    return best


class BurnierAdapter(SourceAdapter):
    """Tier 1 adapter for Burnier Immobilier (`burnier.ch/locations`)."""

    name = "burnier"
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
        """Parse rental cards from `https://burnier.ch/locations`."""
        soup = BeautifulSoup(html, "html.parser")
        out: list[RawListing] = []
        seen_urls: set[str] = set()

        for a in soup.find_all("a", href=True):
            href = str(a["href"]).strip()
            if "/location/" not in href:
                continue
            full_url = sanitize_url(urljoin(_BASE_URL, href))
            if not full_url or full_url in seen_urls:
                continue
            seen_urls.add(full_url)

            card = _find_card_container(a)
            card_text = collapse_whitespace(card.get_text(" ", strip=True))
            if len(card_text) > 700:
                card_text = collapse_whitespace(a.get_text(" ", strip=True))

            slug_id = full_url.rstrip("/").rsplit("/", 1)[-1] or full_url
            r_net, r_chg, r_cc, chg_unk = parse_rent_text(card_text)
            rooms = parse_rooms(card_text)
            surface = parse_surface(card_text)
            postcode = extract_postcode(card_text)

            commune: str | None = None
            matches = re.findall(
                r"\b([A-ZÀ-Ü][A-Za-zÀ-ü\-]{2,})\s+\d+(?:[.,]\d+)?\s*pi[èe]ce",
                card_text,
            )
            for cand in reversed(matches):
                if cand.lower() not in _NON_CITY_WORDS:
                    commune = cand.strip()
                    break

            avail_m = re.search(
                r"Disponible\s+(.{3,25}?)(?:\s+[\d'\s]+CHF|\s+Voir|$)",
                card_text,
                re.IGNORECASE,
            )
            available_from = avail_m.group(1).strip() if avail_m else None

            h = card.find(["h2", "h3", "h4"])
            title = collapse_whitespace(h.get_text(" ", strip=True)) if h else collapse_whitespace(a.get_text(" ", strip=True))
            if not title or "voir" in title.lower():
                title = card_text[:100]

            img = card.find("img")
            img_url: str | None = None
            if img:
                raw_img = img.get("data-src") or img.get("src")
                if raw_img and not str(raw_img).startswith("data:"):
                    img_url = sanitize_url(urljoin(_BASE_URL, str(raw_img)))

            out.append(
                RawListing(
                    source=self.name,
                    source_id=slug_id,
                    tier=self.tier,
                    url=full_url,
                    title=title or f"Appartement - {commune or ''}",
                    description="",
                    raw_price_text=card_text[:160],
                    rent_net=r_net,
                    rent_charges=r_chg,
                    rent_total_cc=r_cc,
                    charges_unknown=chg_unk,
                    rooms=rooms,
                    surface_m2=surface,
                    postcode=postcode,
                    commune=commune,
                    available_from=available_from,
                    image_url=img_url,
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
        min_known_rent = listing.rent_total_cc if listing.rent_total_cc is not None else listing.rent_net
        if min_known_rent is not None and min_known_rent > criteria.max_price_cc:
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
        """Extract Loyer, Charges, Surface, postcode, and Burnier contact email."""
        soup = BeautifulSoup(html, "html.parser")
        full_text = collapse_whitespace(soup.get_text(" "))

        main_text = re.split(
            r"\b(?:Biens\s+similaires|Ces\s+biens\s+pourraient|Autres\s+biens)\b",
            full_text,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0]

        rent_net, rent_charges, rent_total_cc, charges_unknown = parse_rent_text(main_text)
        if rent_net is not None:
            listing.rent_net = rent_net
        if rent_charges is not None:
            listing.rent_charges = rent_charges
        if rent_total_cc is not None:
            listing.rent_total_cc = rent_total_cc
            listing.charges_unknown = charges_unknown

        surf = parse_surface(main_text)
        if surf is not None:
            listing.surface_m2 = surf
        rooms = parse_rooms(main_text)
        if rooms is not None:
            listing.rooms = rooms
        pc = extract_postcode(main_text)
        if pc:
            listing.postcode = pc

        avail_m = re.search(
            r"Disponibilit[ée]\s+(?:au\s+)?([^\n]{3,40}?)(?:\s+[A-Z]|$)",
            main_text,
            re.IGNORECASE,
        )
        if avail_m and not listing.available_from:
            listing.available_from = avail_m.group(1).strip()

        if not listing.description:
            desc_m = re.search(
                r"Pr[ée]sentation\s+(.{20,1200}?)(?:\s+D[ée]tails|\s+Contact|$)",
                main_text,
                re.IGNORECASE,
            )
            listing.description = desc_m.group(1).strip() if desc_m else main_text[:600]

        if not listing.image_url:
            og = soup.select_one("meta[property='og:image']")
            if og and og.get("content"):
                listing.image_url = sanitize_url(urljoin(_BASE_URL, str(og["content"])))

        for a in soup.find_all("a", href=True):
            href = str(a["href"])
            if href.lower().startswith("mailto:"):
                addr = unquote(href.split(":", 1)[1].split("?", 1)[0]).strip()
                email = extract_contact_email(addr)
                if email:
                    listing.contact_email = email
                    break
        if not listing.contact_email:
            listing.contact_email = extract_contact_email(main_text)
