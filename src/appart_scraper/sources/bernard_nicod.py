from __future__ import annotations

import json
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

_BASE_URL = "https://www.bernard-nicod.ch"
_API_URL = (
    "https://www.bernard-nicod.ch/fr/api/search-list/residentiel/location"
    "?t=apartment&map_n=46.59&map_s=46.49&map_e=6.67&map_w=6.51&page={page}"
)
_KNOWN_LOCALITY_RE = re.compile(
    r"\b(Renens(?:\s+VD)?|Chavannes-pr[èe]s-Renens|Crissier|Ecublens(?:\s+VD)?|"
    r"St-Sulpice(?:\s+VD)?|Saint-Sulpice(?:\s+VD)?|Bussigny(?:-pr[èe]s-Lausanne)?|"
    r"Prilly|Jouxtens-M[ée]zery|Lausanne|Denges|Morges|Pully|Echandens)\b",
    re.IGNORECASE,
)


def _extract_card_image(card: Tag) -> str | None:
    for img in card.find_all("img"):
        for attr in ("data-src", "data-lazy-src", "src"):
            val = img.get(attr)
            if not val:
                continue
            s = str(val).strip()
            if not s or s.startswith("data:"):
                continue
            full = urljoin(_BASE_URL, s)
            safe = sanitize_url(full)
            if safe:
                return safe
    return None


def _clean_commune(raw: str | None) -> str | None:
    if not raw:
        return None
    val = collapse_whitespace(raw)
    val = re.sub(r"\bVd\b", "VD", val)
    return val or None


class BernardNicodAdapter(SourceAdapter):
    """Tier 1 adapter for Bernard Nicod Vaud residential rentals + detail enrichment."""

    name = "bernard_nicod"
    tier = 1

    async def fetch(
        self, client: httpx.AsyncClient, criteria: SearchCriteria
    ) -> list[RawListing]:
        listings: list[RawListing] = []
        seen_urls: set[str] = set()

        for page in range(5):
            raw_json = await safe_get_text(client, _API_URL.format(page=page))
            try:
                payload = json.loads(raw_json)
            except json.JSONDecodeError:
                break
            html_fragment = payload.get("html") if isinstance(payload, dict) else None
            if not isinstance(html_fragment, str) or not html_fragment.strip():
                break

            page_items = self.parse_list_html(html_fragment)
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

    def parse_list_html(self, html_fragment: str) -> list[RawListing]:
        """Parse cards from Bernard Nicod `/fr/api/search-list/...` HTML fragment."""
        soup = BeautifulSoup(html_fragment, "html.parser")
        rows = soup.select(".views-row, article")
        if not rows:
            return []

        out: list[RawListing] = []
        seen: set[str] = set()
        for row in rows:
            link = row.find("a", href=True)
            if not link:
                continue
            href = str(link["href"]).strip()
            if "/annonces/" not in href and "/fr/" not in href:
                continue
            full_url = sanitize_url(urljoin(_BASE_URL, href))
            if not full_url or full_url in seen:
                continue
            seen.add(full_url)

            card_text = collapse_whitespace(row.get_text(" ", strip=True))
            if not card_text:
                continue

            id_m = re.search(r"-(\d+)(?:/)?$", full_url)
            source_id = id_m.group(1) if id_m else (full_url.rstrip("/").rsplit("/", 1)[-1] or full_url)

            r_net, r_chg, r_cc, chg_unk = parse_rent_text(card_text)
            if "sur demande" in card_text.lower():
                r_net, r_chg, r_cc, chg_unk = None, None, None, True

            rooms = parse_rooms(card_text)
            surface = parse_surface(card_text)
            postcode = extract_postcode(card_text)

            commune: str | None = None
            addr_m = re.search(
                r"\bAdresse\s+([A-ZÀ-Ü][A-Za-zÀ-ü\s\-']{1,35}?)(?=\s+\d+(?:[.,]\d+)?\s*pi[èe]ces?|\s+CHF|$)",
                card_text,
            )
            if addr_m:
                commune = _clean_commune(addr_m.group(1))
            if not commune:
                loc_m = _KNOWN_LOCALITY_RE.search(card_text)
                if loc_m:
                    commune = _clean_commune(loc_m.group(1))

            title = link.get_text(" ", strip=True)
            if not title or len(title) < 6 or "adresse" in title.lower():
                h = row.find(["h2", "h3", "h4"])
                title = collapse_whitespace(h.get_text(" ", strip=True)) if h else card_text[:100]
            title = collapse_whitespace(title) or f"Appartement - {commune or ''}"

            out.append(
                RawListing(
                    source=self.name,
                    source_id=source_id,
                    tier=self.tier,
                    url=full_url,
                    title=title,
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
                    image_url=_extract_card_image(row),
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
        """Extract net, charges, brut (CC), surface, postcode, and broker email."""
        soup = BeautifulSoup(html, "html.parser")
        full_text = collapse_whitespace(soup.get_text(" "))

        # Truncate before recommended/nearby listings so their prices/postcodes never leak in
        main_text = re.split(
            r"\b(?:Biens\s+[àa]\s+proximit[ée]|Biens\s+similaires|Vous\s+aimerez\s+aussi)\b",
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
        elif rent_net is not None:
            listing.charges_unknown = True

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
            r"Disponibilit[ée]\s+(?:Disponibilit[ée]\s+)?(.{3,40}?)(?:\s+R[ée]f[ée]rence|\s+Loyer|\s+Surface|$)",
            main_text,
            re.IGNORECASE,
        )
        if avail_m:
            listing.available_from = avail_m.group(1).strip()

        if not listing.description:
            desc_m = re.search(
                r"(?:Description|Pr[ée]sentation)\s+(.{20,1200}?)(?:\s+Caract[ée]ristiques|\s+Contacter|\s+Emplacement|$)",
                main_text,
                re.IGNORECASE,
            )
            listing.description = desc_m.group(1).strip() if desc_m else main_text[:600]

        if not listing.image_url:
            og = soup.select_one("meta[property='og:image']")
            if og and og.get("content"):
                listing.image_url = sanitize_url(urljoin(_BASE_URL, str(og["content"])))

        # Decode %40 broker mailto links and prefer direct broker email over info@
        fallback_email: str | None = None
        for a in soup.find_all("a", href=True):
            href = str(a["href"])
            if not href.lower().startswith("mailto:"):
                continue
            raw_addr = unquote(href.split(":", 1)[1].split("?", 1)[0]).strip()
            candidate = extract_contact_email(raw_addr)
            if not candidate:
                continue
            if candidate.lower().startswith("info@"):
                fallback_email = fallback_email or candidate
            else:
                listing.contact_email = candidate
                break
        if not listing.contact_email:
            listing.contact_email = fallback_email or extract_contact_email(main_text)
