from __future__ import annotations

import asyncio
import html
import smtplib
import ssl
from datetime import datetime
from email.message import EmailMessage

from appart_scraper.config import EnvSettings
from appart_scraper.domain.models import LeaseType, NormalizedListing
from appart_scraper.domain.parsing import sanitize_url, validate_email_address


class EmailService:
    """SMTP TLS service for daily digests and approved visit-request inquiries."""

    def __init__(self, settings: EnvSettings) -> None:
        self.settings = settings

    @property
    def is_enabled(self) -> bool:
        return self.settings.smtp_enabled

    def _send_message_sync(self, msg: EmailMessage) -> None:
        if not self.is_enabled:
            raise RuntimeError("SMTP is not configured")
        assert self.settings.smtp_host
        assert self.settings.smtp_user

        context = ssl.create_default_context()
        if self.settings.smtp_port == 465:
            with smtplib.SMTP_SSL(
                self.settings.smtp_host,
                self.settings.smtp_port,
                context=context,
                timeout=20,
            ) as server:
                server.login(self.settings.smtp_user, self.settings.smtp_password_value)
                server.send_message(msg)
        else:
            with smtplib.SMTP(
                self.settings.smtp_host,
                self.settings.smtp_port,
                timeout=20,
            ) as server:
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
                server.login(self.settings.smtp_user, self.settings.smtp_password_value)
                server.send_message(msg)

    async def send_visit_inquiry(
        self,
        *,
        to_email: str,
        subject: str,
        body: str,
        reply_to: str | None = None,
    ) -> None:
        """Validate recipient/headers and send a single French inquiry email."""
        clean_to = validate_email_address(to_email)
        if not clean_to:
            raise ValueError("Invalid recipient email address")

        if "\r" in subject or "\n" in subject:
            raise ValueError("Header injection detected in email subject")

        from_addr = validate_email_address(
            self.settings.smtp_from or self.settings.smtp_user
        )
        if not from_addr:
            raise ValueError("Invalid sender email configuration")

        msg = EmailMessage()
        msg["From"] = from_addr
        msg["To"] = clean_to
        msg["Subject"] = subject.strip()
        if reply_to:
            clean_reply = validate_email_address(reply_to)
            if not clean_reply:
                raise ValueError("Invalid Reply-To email address")
            msg["Reply-To"] = clean_reply
        msg.set_content(body)

        await asyncio.to_thread(self._send_message_sync, msg)

    async def send_daily_digest(
        self,
        listings: list[NormalizedListing],
        *,
        to_email: str | None = None,
        date_label: str | None = None,
    ) -> bool:
        """Send HTML + text digest of matched listings. Returns False if skipped."""
        target = validate_email_address(to_email or self.settings.digest_to)
        if not self.is_enabled or not target:
            return False

        from_addr = validate_email_address(
            self.settings.smtp_from or self.settings.smtp_user
        )
        if not from_addr:
            return False

        label = date_label or datetime.now().strftime("%d.%m.%Y")
        subject = f"Frank Immo — Résumé du {label} ({len(listings)} annonce(s))"
        plain, html_body = render_digest_content(listings, label)

        msg = EmailMessage()
        msg["From"] = from_addr
        msg["To"] = target
        msg["Subject"] = subject
        msg.set_content(plain)
        msg.add_alternative(html_body, subtype="html")

        await asyncio.to_thread(self._send_message_sync, msg)
        return True


def render_digest_content(
    listings: list[NormalizedListing], date_label: str
) -> tuple[str, str]:
    """Render plain-text and HTML-escaped daily digest bodies."""
    if not listings:
        plain = f"Frank Immo — Résumé du {date_label}\n\nAucun nouveau logement correspondant aux critères aujourd'hui."
        html_body = (
            f"<html><body><h2>Frank Immo — Résumé du {html.escape(date_label)}</h2>"
            "<p>Aucun nouveau logement correspondant aux critères aujourd'hui.</p>"
            "</body></html>"
        )
        return plain, html_body

    plain_lines = [f"Frank Immo — Résumé du {date_label} ({len(listings)} annonce(s))\n"]
    html_cards: list[str] = []

    for item in listings:
        safe_url = sanitize_url(item.url) or "#"
        price_str = (
            f"CHF {item.rent_total_cc}.- CC"
            if item.rent_total_cc is not None
            else f"CHF {item.rent_net}.- net (charges inconnues)"
        )
        rooms_str = f"{item.rooms:g} pcs" if item.rooms is not None else "? pcs"
        surf_str = f"{item.surface_m2:g} m²" if item.surface_m2 is not None else "? m²"
        loc_str = " ".join(
            p for p in [item.postcode or "", item.commune or "", item.address or ""] if p
        )
        lease_lbl = (
            "Reprise de bail"
            if item.lease_type == LeaseType.REPRISE_DE_BAIL
            else "Bail standard"
        )
        if item.is_furnished:
            lease_lbl += " · Meublé"

        plain_lines.append(
            f"- {item.title} | {loc_str} | {price_str} | {rooms_str} · {surf_str} | {lease_lbl} | {item.source}\n  {safe_url}"
        )

        html_cards.append(
            "<div style='border:1px solid #ddd;border-radius:8px;padding:12px;margin-bottom:12px;'>"
            f"<h3 style='margin:0 0 6px 0;'>{html.escape(item.title)}</h3>"
            f"<p style='margin:0 0 4px 0;'><strong>{html.escape(price_str)}</strong> · "
            f"{html.escape(rooms_str)} · {html.escape(surf_str)} · {html.escape(lease_lbl)}</p>"
            f"<p style='margin:0 0 6px 0;color:#555;'>{html.escape(loc_str)} (source : {html.escape(item.source)})</p>"
            f"<a href='{html.escape(safe_url, quote=True)}'>Ouvrir l'annonce</a>"
            "</div>"
        )

    plain = "\n".join(plain_lines)
    html_body = (
        "<html><body style='font-family:sans-serif;max-width:680px;margin:auto;'>"
        f"<h2>Frank Immo — Résumé du {html.escape(date_label)}</h2>"
        f"<p>{len(listings)} nouvelle(s) annonce(s) retenue(s) :</p>"
        + "".join(html_cards)
        + "</body></html>"
    )
    return plain, html_body
