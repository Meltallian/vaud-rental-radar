from __future__ import annotations

import asyncio
import email
import hashlib
import imaplib
import re
from email.header import decode_header
from email.message import Message
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from appart_scraper.config import EnvSettings
from appart_scraper.domain.models import RawListing, SearchCriteria
from appart_scraper.domain.parsing import (
    collapse_whitespace,
    extract_postcode,
    parse_rent_text,
    parse_rooms,
    parse_surface,
    sanitize_url,
)
from appart_scraper.sources.base import SourceAdapter
from appart_scraper.storage.db import Database

_PORTAL_URL_RE = re.compile(
    r"https?://(?:www\.)?"
    r"(?:homegate\.ch|immoscout24\.ch|comparis\.ch)"
    r"/[^\s\"'<>)\]]+",
    re.IGNORECASE,
)

# Ignore generic footer/unsubscribe/settings links inside alert emails
_IGNORE_PATH_RE = re.compile(
    r"(?:unsubscribe|abmelden|desabonner|settings|login|account|logo|tracking|pixel|privacy|help|faq|impressum)",
    re.IGNORECASE,
)


def _decode_header_str(raw: str | None) -> str:
    if not raw:
        return ""
    parts = decode_header(raw)
    out: list[str] = []
    for chunk, charset in parts:
        if isinstance(chunk, bytes):
            out.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            out.append(str(chunk))
    return "".join(out)


def _detect_portal(url: str, sender: str, subject: str) -> str:
    combined = f"{url} {sender} {subject}".lower()
    if "homegate" in combined:
        return "homegate_email"
    if "immoscout24" in combined:
        return "immoscout24_email"
    if "comparis" in combined:
        return "comparis_email"
    return "email_alerts"


def _is_listing_url(url: str) -> bool:
    if _IGNORE_PATH_RE.search(url):
        return False
    parsed = urlparse(url)
    path = parsed.path.lower()
    host = parsed.netloc.lower()
    if "homegate.ch" in host:
        return bool(
            re.search(r"/(?:louer|mieten|rent)/\d+", path)
            or re.search(r"/\d{6,}", path)
        )
    if "immoscout24.ch" in host:
        return bool(
            re.search(r"/(?:louer|mieten|rent)/.*?\d{5,}", path)
            or "/d/" in path
            or re.search(r"/\d{6,}", path)
        )
    if "comparis.ch" in host:
        return bool(
            "/immobilien/" in path
            and ("details" in path or re.search(r"\d{5,}", path))
        )
    return False


def _extract_source_id(url: str) -> str:
    m = re.search(r"(\d{5,})", url)
    if m:
        return m.group(1)
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def parse_alert_email(
    *,
    subject: str,
    sender: str,
    body_text: str = "",
    body_html: str = "",
    message_id: str = "",
) -> list[RawListing]:
    """Deterministically parse Homegate, ImmoScout24, and Comparis alert emails."""
    listings_by_url: dict[str, RawListing] = {}

    if body_html:
        soup = BeautifulSoup(body_html, "html.parser")
        for a in soup.select("a[href]"):
            href = sanitize_url(str(a["href"]))
            if not href or not _PORTAL_URL_RE.match(href) or not _is_listing_url(href):
                continue

            # Walk up slightly to capture the enclosing email card block
            container = a
            for _ in range(3):
                if container.parent is None:
                    break
                parent_text = collapse_whitespace(container.parent.get_text(" "))
                if len(parent_text) > 250 and "chf" in parent_text.lower():
                    container = container.parent
                    break
                container = container.parent

            block_text = collapse_whitespace(container.get_text(" "))
            if len(block_text) < 15:
                block_text = collapse_whitespace(a.get_text(" ")) or subject

            _add_candidate(
                listings_by_url,
                url=href,
                block_text=block_text,
                sender=sender,
                subject=subject,
            )

    if body_text:
        lines = body_text.splitlines()
        for idx, line in enumerate(lines):
            for match in _PORTAL_URL_RE.findall(line):
                href = sanitize_url(match.rstrip(".,;)"))
                if not href or not _is_listing_url(href):
                    continue
                if href in listings_by_url:
                    continue
                # Grab surrounding 4 lines of text for price/rooms/location
                start = max(0, idx - 3)
                end = min(len(lines), idx + 3)
                block_text = collapse_whitespace(" ".join(lines[start:end]))
                _add_candidate(
                    listings_by_url,
                    url=href,
                    block_text=block_text or subject,
                    sender=sender,
                    subject=subject,
                )

    return list(listings_by_url.values())


def _add_candidate(
    store: dict[str, RawListing],
    *,
    url: str,
    block_text: str,
    sender: str,
    subject: str,
) -> None:
    clean_url = url.split("#", 1)[0]
    if clean_url in store:
        return

    portal = _detect_portal(clean_url, sender, subject)
    rent_net, rent_charges, rent_total_cc, charges_unknown = parse_rent_text(block_text)
    rooms = parse_rooms(block_text)
    surface = parse_surface(block_text)
    postcode = extract_postcode(block_text)

    commune: str | None = None
    if postcode:
        m = re.search(
            rf"\b{postcode}\s+([A-ZÀ-ÿa-z\- ]{{2,30}}?)(?=\s+(?:CHF|Fr\.?|\d)|[·,|/\n]|$)",
            block_text,
        )
        if m:
            commune = m.group(1).strip(" ,.-")
    if not commune:
        for town in (
            "Renens",
            "Chavannes-près-Renens",
            "Crissier",
            "Ecublens",
            "Saint-Sulpice",
            "St-Sulpice",
            "Bussigny",
            "Prilly",
            "Lausanne",
        ):
            if town.lower() in block_text.lower():
                commune = town
                break

    title = block_text[:110] if block_text else f"Annonce {portal}"
    store[clean_url] = RawListing(
        source=portal,
        source_id=_extract_source_id(clean_url),
        tier=2,
        url=clean_url,
        title=title,
        description=block_text,
        raw_price_text=block_text,
        rent_net=rent_net,
        rent_charges=rent_charges,
        rent_total_cc=rent_total_cc,
        charges_unknown=charges_unknown,
        rooms=rooms,
        surface_m2=surface,
        postcode=postcode,
        commune=commune,
    )


class EmailAlertsAdapter(SourceAdapter):
    """Tier 2 CHF-0 adapter ingesting Homegate/ImmoScout24/Comparis alert emails via IMAP TLS."""

    name = "email_alerts"
    tier = 2

    def __init__(self, settings: EnvSettings, db: Database) -> None:
        self.settings = settings
        self.db = db

    async def fetch(
        self, client: httpx.AsyncClient, criteria: SearchCriteria
    ) -> list[RawListing]:
        del client, criteria
        if not self.settings.imap_enabled:
            return []
        return await asyncio.to_thread(self._fetch_sync)

    def _fetch_sync(self) -> list[RawListing]:
        assert self.settings.imap_host
        assert self.settings.imap_user

        out: list[RawListing] = []
        with imaplib.IMAP4_SSL(
            self.settings.imap_host, self.settings.imap_port, timeout=15
        ) as imap:
            imap.login(self.settings.imap_user, self.settings.imap_password_value)
            imap.select(self.settings.imap_folder or "INBOX")
            status, data = imap.search(None, "UNSEEN")
            if status != "OK" or not data or not data[0]:
                return []

            msg_nums = data[0].split()[-50:]  # bounded batch
            for num in msg_nums:
                st, msg_data = imap.fetch(num, "(RFC822)")
                if st != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                    continue
                raw_bytes = msg_data[0][1]
                msg = email.message_from_bytes(raw_bytes)
                msg_id = (
                    msg.get("Message-ID")
                    or hashlib.sha256(raw_bytes).hexdigest()
                ).strip()
                if self.db.is_email_processed(msg_id):
                    continue

                subject = _decode_header_str(msg.get("Subject"))
                sender = _decode_header_str(msg.get("From"))
                body_text, body_html = _extract_email_bodies(msg)

                parsed = parse_alert_email(
                    subject=subject,
                    sender=sender,
                    body_text=body_text,
                    body_html=body_html,
                    message_id=msg_id,
                )
                out.extend(parsed)
                self.db.mark_email_processed(msg_id)

        return out


def _extract_email_bodies(msg: Message) -> tuple[str, str]:
    text_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if "attachment" in disp.lower():
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if ctype == "text/plain":
                text_parts.append(decoded)
            elif ctype == "text/html":
                html_parts.append(decoded)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            decoded = payload.decode(charset, errors="replace")
            if msg.get_content_type() == "text/html":
                html_parts.append(decoded)
            else:
                text_parts.append(decoded)

    return "\n".join(text_parts), "\n".join(html_parts)
