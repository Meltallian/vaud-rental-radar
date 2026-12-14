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

_BASE_URL = "https://www.regierhone.ch"
_LIST_URL = "https://www.regierhone.ch/p3157-alouer.html?p={page}"
_DETAIL_HREF_RE = re.compile(r"^/(?:immo-\d+-\d+|\d+-\d+)-", re.IGNORECASE)
_NON_CITY_WORDS = {
    "appartement",
    "studio",
    "villa",
    "loft",
    "duplex",
    "de",
    "du",
    "avec",
}


def _find_card_container(link: Tag) -> Tag:
    """Walk up to the narrowest parent container holding only one unique listing href."""
    target_href = str(link.get("href") or "")
    best: Tag = link
    cur = link.parent
    for _ in range(5):
        if not isinstance(cur, Tag) or cur.name in {"body", "html", "main"}:
            break
        matching_hrefs = {
            str(a.get("href") or "")
            for a in cur.find_all("a", href=True)
            if _DETAIL_HREF_RE.search(str(a.get("href") or ""))
        }
        if matching_hrefs == {target_href}:
            best = cur
            cur = cur.parent
        else:
            break
    return best


class RegieRhoneAdapter(SourceAdapter):
    """Tier 1 adapter for Gerofinance | Régie du Rhône rental listings."""

    name = "regie_rhone"
    tier = 1

    async def fetch(
        self, client: httpx.AsyncClient, criteria: SearchCriteria
    ) -> list[RawListing]:
        listings: list[RawListing] = []
        seen_urls: set[str] = set()

        for page in range(1, 6):
            html = await safe_get_text(client, _LIST_URL.format(page=page))
            page_items = self.parse_list_html(html)
            new_items = [it for it in page_items if it.url not in seen_urls]
            if not new_items:
                break
            for it in new_items:
                seen_urls.add(it.url)
                listings.append(it)

        for item in listings:
            if self._should_enrich_detail(item, criteria):
                await self._enrich_detail(client, item)

        return listings

    def parse_list_html(self, html: str) -> list[RawListing]:
        """Parse rental apartment cards from a `regierhone.ch` search page."""
        soup = BeautifulSoup(html, "html.parser")
        out: list[RawListing] = []
        seen_urls: set[str] = set()

        for a in soup.find_all("a", href=True):
            href = str(a["href"]).strip()
            if not _DETAIL_HREF_RE.search(href):
                continue
            full_url = sanitize_url(urljoin(_BASE_URL, href))
            if not full_url or full_url in seen_urls:
                continue
            seen_urls.add(full_url)

            card = _find_card_container(a)
            card_text = collapse_whitespace(card.get_text(" ", strip=True))
            # Skip "Découvrir ce bien" cards if the container holds the whole section
            if len(card_text) > 700:
                card_text = collapse_whitespace(a.get_text(" ", strip=True))

            id_m = re.search(r"/(?:immo-\d+-(\d+)|(\d+-\d+))-", href)
            source_id = (
                (id_m.group(1) or id_m.group(2))
                if id_m
                else (full_url.rstrip("/").rsplit("/", 1)[-1] or full_url)
            )

            r_net, r_chg, r_cc, chg_unk = parse_rent_text(card_text)
            rooms = parse_rooms(card_text)
            surface = parse_surface(card_text)
            postcode = extract_postcode(card_text)

            commune: str | None = None
            slug_city_m = re.search(r"/\d+-\d+-([a-z-]+)-", href.lower())
            if slug_city_m:
                cand_city = slug_city_m.group(1).split("-appartement")[0].split("-studio")[0].replace("-", " ").strip()
                if cand_city:
                    commune = cand_city.title()
            if not commune:
                matches = re.findall(
                    r"\b([A-ZÀ-Ü][A-Za-zÀ-ü\-]{2,})\s+\d+(?:[.,]\d+)?\s*pi[èe]ce",
                    card_text,
                )
                for cand in reversed(matches):
                    if cand.lower() not in _NON_CITY_WORDS:
                        commune = cand.title()
                        break

            title = collapse_whitespace(a.get_text(" ", strip=True))
            if not title or "découvrir" in title.lower():
                h = card.find(["h2", "h3", "h4"])
                title = collapse_whitespace(h.get_text(" ", strip=True)) if h else card_text[:100]

            img = card.find("img")
            img_url: str | None = None
            if img:
                raw_img = img.get("data-src") or img.get("src")
                if raw_img and not str(raw_img).startswith("data:"):
                    img_url = sanitize_url(urljoin(_BASE_URL, str(raw_img)))

            out.append(
                RawListing(
                    source=self.name,
                    source_id=source_id,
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
        """Extract net, charges, surface, availability, and agent email from detail HTML."""
        soup = BeautifulSoup(html, "html.parser")
        full_text = collapse_whitespace(soup.get_text(" "))

        # Truncate before recommended listings at the bottom of detail pages
        main_text = re.split(
            r"\b(?:D[ée]couvrir\s+ce\s+bien|Biens\s+similaires|Ces\s+biens\s+pourraient)\b",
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
            r"Disponibilit[ée]\s*:\s*([^\n]{3,40}?)(?:\s+Ann[ée]e|\s+R[ée]f[ée]rence|\s+Contact|$)",
            main_text,
            re.IGNORECASE,
        )
        if avail_m:
            listing.available_from = avail_m.group(1).strip()

        if not listing.description:
            desc_m = re.search(
                r"(?:Description|Descriptif)\s+(.{20,1200}?)(?:\s+Caract[ée]ristiques|\s+Loyer\s+net|$)",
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
