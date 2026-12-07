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

_ANY_HTTP_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+", re.IGNORECASE)
_SENDGRID_CLICK_RE = re.compile(
    r"https?://[^/]*sendgrid\.net/(?:uni/)?ls/click\?",
    re.IGNORECASE,
)

# Ignore generic footer/unsubscribe/settings links inside alert emails
_IGNORE_PATH_RE = re.compile(
    r"(?:unsubscribe|wf/unsubscribe|abmelden|desabonner|settings|login|account|logo|tracking|pixel|privacy|help|faq|impressum)",
    re.IGNORECASE,
)

_IGNORE_LINK_TEXT_RE = re.compile(
    r"(?:voir\s+tous|all\s+results|g[ée]rer\s+l|manage\s+alert|supprimer\s+l|delete\s+alert|"
    r"se\s+d[ée]sinscrire|d[ée]sabonner|unsubscribe|locataire\s+de\s+remplacement|"
    r"confidentialit|impressum|param[èe]tres)",
    re.IGNORECASE,
)

_TRANSACTIONAL_SENDER_RE = re.compile(
    r"(?:auth\.homegate\.ch|auth\.immoscout24\.ch|newsletter@)",
    re.IGNORECASE,
)
_TRANSACTIONAL_SUBJECT_RE = re.compile(
    r"(?:verification\s+code|code\s+de\s+v[ée]rification|activate\s+your\s+search\s+alert|"
    r"active\s+ton\s+alerte|a\s+[ée]t[ée]\s+activ[ée]e|bienvenue|welcome|inscription)",
    re.IGNORECASE,
)
_SMG_IMAGE_ID_RE = re.compile(r"/listings/v\d+/[^/]+/(\d{6,12})/image/", re.IGNORECASE)
_PRICE_HINT_RE = re.compile(r"(?:\bchf\b|\bfr\.?\b)\s*\d|\d[\d'’ ]{2,}\s*(?:chf|fr\.?)", re.IGNORECASE)
_ROOM_HINT_RE = re.compile(r"\d+(?:[.,]\d+)?\s*(?:pi[eè]ces?|pces?|pcs|rooms?|zi)", re.IGNORECASE)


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
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if any(p in host for p in ("homegate.ch", "immoscout24.ch", "comparis.ch")):
        m = re.search(r"(\d{5,})", parsed.path)
        if m:
            return m.group(1)
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:20]


def _is_transactional_email(sender: str, subject: str) -> bool:
    decoded_subj = _decode_header_str(subject)
    return bool(
        _TRANSACTIONAL_SENDER_RE.search(sender)
        or _TRANSACTIONAL_SUBJECT_RE.search(decoded_subj)
    )


def _is_known_portal_email(sender: str, subject: str) -> bool:
    return _detect_portal("", sender, _decode_header_str(subject)) != "email_alerts"


def _canonicalize_tracked_listing(
    href: str, portal: str, image_url: str | None
) -> tuple[str, str | None]:
    """Resolve SendGrid/tracked link to canonical portal URL when SMG listing ID is present."""
    if image_url:
        m = _SMG_IMAGE_ID_RE.search(image_url)
        if m:
            lid = m.group(1)
            if portal == "immoscout24_email":
                return f"https://www.immoscout24.ch/d/{lid}", lid
            if portal == "homegate_email":
                return f"https://www.homegate.ch/louer/{lid}", lid
    return href, None


def _extract_card_images(container: BeautifulSoup) -> list[str]:
    found: list[str] = []
    for img in container.select("img[src]"):
        src = sanitize_url(str(img.get("src") or ""))
        if not src:
            continue
        low = src.lower()
        if any(bad in low for bad in ("logo", "icon", "pixel", "spacer", "badge", "tracking")):
            continue
        if src not in found:
            found.append(src)
    return found


def _extract_card_image(chosen: BeautifulSoup) -> str | None:
    imgs = _extract_card_images(chosen)
    if imgs:
        return imgs[0]
    cur = chosen
    for _ in range(2):
        if cur.parent is None:
            break
        cur = cur.parent
        if len(collapse_whitespace(cur.get_text(" "))) > 1500:
            break
        imgs = _extract_card_images(cur)
        if len(imgs) == 1:
            return imgs[0]
    return None


def parse_alert_email(
    *,
    subject: str,
    sender: str,
    body_text: str = "",
    body_html: str = "",
    message_id: str = "",
) -> list[RawListing]:
    """Deterministically parse Homegate, ImmoScout24, and Comparis alert emails."""
    del message_id
    decoded_subject = _decode_header_str(subject)
    if _is_transactional_email(sender, decoded_subject):
        return []

    known_portal = _is_known_portal_email(sender, decoded_subject)
    listings_by_key: dict[str, RawListing] = {}
    seen_cards: set[str] = set()

    if body_html:
        soup = BeautifulSoup(body_html, "html.parser")
        for a in soup.select("a[href]"):
            href = sanitize_url(str(a["href"]))
            if not href or _IGNORE_PATH_RE.search(href):
                continue

            link_text = collapse_whitespace(a.get_text(" "))
            if link_text and _IGNORE_LINK_TEXT_RE.search(link_text):
                continue

            is_direct = bool(_PORTAL_URL_RE.match(href) and _is_listing_url(href))
            is_tracked = bool(known_portal and _SENDGRID_CLICK_RE.match(href))
            if not (is_direct or is_tracked):
                continue

            # Walk up to find enclosing listing card containing price + rooms/postcode
            container = a
            chosen = None
            for _ in range(4):
                if container.parent is None:
                    break
                parent = container.parent
                parent_text = collapse_whitespace(parent.get_text(" "))
                has_price = bool(_PRICE_HINT_RE.search(parent_text))
                has_detail = bool(
                    _ROOM_HINT_RE.search(parent_text) or extract_postcode(parent_text)
                )
                if has_price and has_detail and len(parent_text) <= 900:
                    chosen = parent
                    break
                if len(parent_text) > 900:
                    break
                container = parent

            if chosen is None:
                if is_tracked:
                    continue
                chosen = container

            block_text = collapse_whitespace(chosen.get_text(" "))
            if len(block_text) < 15:
                block_text = link_text or decoded_subject
            if is_tracked and _IGNORE_LINK_TEXT_RE.search(block_text):
                # Ensure tracked promo blocks like "Locataire de remplacement" aren't captured
                if not (_PRICE_HINT_RE.search(block_text) and _ROOM_HINT_RE.search(block_text)):
                    continue

            image_url = _extract_card_image(chosen)
            portal = _detect_portal(href, sender, decoded_subject)
            canonical_url, explicit_id = _canonicalize_tracked_listing(
                href, portal, image_url
            )

            card_sig = (
                f"{portal}:{explicit_id}"
                if explicit_id
                else f"txt:{hashlib.sha256(block_text[:200].encode('utf-8')).hexdigest()[:16]}"
            )
            if card_sig in seen_cards:
                continue
            seen_cards.add(card_sig)

            _add_candidate(
                listings_by_key,
                url=canonical_url,
                block_text=block_text,
                sender=sender,
                subject=decoded_subject,
                explicit_source_id=explicit_id,
                image_url=image_url,
            )

    if body_text and not listings_by_key:
        lines = body_text.splitlines()
        for idx, line in enumerate(lines):
            for match in _ANY_HTTP_URL_RE.findall(line):
                href = sanitize_url(match.rstrip(".,;)"))
                if not href or _IGNORE_PATH_RE.search(href):
                    continue
                is_direct = bool(_PORTAL_URL_RE.match(href) and _is_listing_url(href))
                is_tracked = bool(known_portal and _SENDGRID_CLICK_RE.match(href))
                if not (is_direct or is_tracked):
                    continue

                start = max(0, idx - 2)
                end = min(len(lines), idx + 6)
                block_text = collapse_whitespace(" ".join(lines[start:end]))
                if is_tracked:
                    if not (
                        _PRICE_HINT_RE.search(block_text)
                        and (_ROOM_HINT_RE.search(block_text) or extract_postcode(block_text))
                    ):
                        continue
                _add_candidate(
                    listings_by_key,
                    url=href,
                    block_text=block_text or decoded_subject,
                    sender=sender,
                    subject=decoded_subject,
                )

    return list(listings_by_key.values())


def _add_candidate(
    store: dict[str, RawListing],
    *,
    url: str,
    block_text: str,
    sender: str,
    subject: str,
    explicit_source_id: str | None = None,
    image_url: str | None = None,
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
    address: str | None = None
    if postcode:
        m = re.search(
            rf"\b{postcode}\s+([A-ZÀ-ÿa-z\- ]{{2,30}}?)(?=\s+(?:CHF|Fr\.?|\d)|[·,|/\n]|$)",
            block_text,
        )
        if m:
            commune = m.group(1).strip(" ,.-")
        addr_m = re.search(
            rf"([A-ZÀ-Ÿ][A-Za-zÀ-ÿ0-9'’\-.\s]{{4,60}}?)\s*,?\s*\b{postcode}\b",
            block_text,
        )
        if addr_m:
            cand_addr = addr_m.group(1).strip(" ,.-")
            if len(cand_addr) >= 5 and not any(
                skip in cand_addr.lower()
                for skip in ("pièces", "chf", "critères", "résultat", "alerte")
            ):
                address = cand_addr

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
        source_id=explicit_source_id or _extract_source_id(clean_url),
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
        address=address,
        image_url=image_url,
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
