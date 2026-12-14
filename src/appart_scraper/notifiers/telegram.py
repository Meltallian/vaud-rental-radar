from __future__ import annotations

import hmac
import html
import logging
from datetime import datetime
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

import httpx

from appart_scraper.config import AppConfig, EnvSettings
from appart_scraper.domain.models import (
    ApplicantProfile,
    FilterDecision,
    LeaseType,
    NormalizedListing,
    SubscriberConfig,
)
from appart_scraper.domain.parsing import sanitize_url
from appart_scraper.notifiers.drafts import build_visit_request_draft
from appart_scraper.notifiers.email_service import EmailService, render_digest_content
from appart_scraper.storage.db import Database

logger = logging.getLogger(__name__)


def format_listing_caption(
    listing: NormalizedListing, decision: FilterDecision | None = None
) -> str:
    """Format an HTML-escaped Telegram alert caption for a matched listing."""
    lease_badge = (
        "🔑 <b>Reprise de bail</b>"
        if listing.lease_type == LeaseType.REPRISE_DE_BAIL
        else "🏠 <b>Bail standard</b>"
    )
    if listing.is_furnished:
        lease_badge += " · 🪑 Meublé"

    loc_parts = [
        p for p in [listing.postcode or "", listing.commune or ""] if p.strip()
    ]
    loc_line = " ".join(loc_parts)
    if listing.address:
        loc_line = f"{loc_line}, {listing.address}" if loc_line else listing.address

    if listing.rent_total_cc is not None:
        price_line = f"💰 <b>CHF {listing.rent_total_cc}/mois CC</b>"
        if listing.rent_net is not None and listing.rent_charges is not None:
            price_line += f" ({listing.rent_net} + {listing.rent_charges} charges)"
    elif listing.rent_net is not None:
        price_line = (
            f"💰 <b>CHF {listing.rent_net}/mois net</b> ⚠️ <i>charges non précisées</i>"
        )
    else:
        price_line = "💰 Prix non précisé"

    rooms_str = f"{listing.rooms:g} pcs" if listing.rooms is not None else "? pcs"
    surf_str = (
        f"{listing.surface_m2:g} m²"
        if listing.surface_m2 is not None
        else "m² non précisé"
    )

    lines = [
        lease_badge,
        f"<b>{html.escape(listing.title)}</b>",
    ]
    if loc_line:
        lines.append(f"📍 {html.escape(loc_line)}")
    lines.append(price_line)
    lines.append(f"📐 {html.escape(rooms_str)} · {html.escape(surf_str)}")

    if listing.available_from:
        lines.append(f"📅 Dispo : {html.escape(listing.available_from)}")
    if decision and decision.distance_km is not None:
        lines.append(f"🧭 ~{decision.distance_km:.1f} km de Renens")
    if decision and "surface_unknown" in decision.warnings:
        lines.append("⚠️ <i>Surface absente de l'email alerte</i>")

    lines.append(f"🔎 Source : <code>{html.escape(listing.source)}</code> (Tier {listing.tier})")

    safe_link = sanitize_url(listing.url)
    if safe_link:
        lines.append(f"🔗 <a href=\"{html.escape(safe_link, quote=True)}\">Voir l'annonce</a>")

    caption = "\n".join(lines)
    # Telegram photo caption limit is 1024 chars
    if len(caption) > 1000:
        caption = caption[:997] + "..."
    return caption


def build_listing_keyboard(
    listing: NormalizedListing, *, smtp_enabled: bool
) -> dict:
    """Build Telegram inline keyboard for a listing alert."""
    rows: list[list[dict]] = []
    safe_link = sanitize_url(listing.url)
    if safe_link:
        rows.append([{"text": "🔗 Ouvrir l'annonce", "url": safe_link}])

    action_row: list[dict] = []
    if listing.id is not None:
        action_row.append(
            {"text": "📝 Message de visite", "callback_data": f"draft:{listing.id}"}
        )
        if listing.contact_email and smtp_enabled:
            action_row.append(
                {
                    "text": "✉️ Approuver & Envoyer",
                    "callback_data": f"send_confirm:{listing.id}",
                }
            )
    if action_row:
        rows.append(action_row)
    return {"inline_keyboard": rows}


class TelegramNotifier:
    """Async Telegram Bot API client & fail-closed interactive handler."""

    def __init__(
        self,
        *,
        settings: EnvSettings,
        app_config: AppConfig,
        db: Database,
        email_service: EmailService,
        http_client: httpx.AsyncClient,
        on_manual_scan: Callable[[], Awaitable[str]] | None = None,
        on_manual_digest: Callable[[], Awaitable[str]] | None = None,
    ) -> None:
        self.settings = settings
        self.app_config = app_config
        self.db = db
        self.email_service = email_service
        self.client = http_client
        self.on_manual_scan = on_manual_scan
        self.on_manual_digest = on_manual_digest
        self._offset = 0

    @property
    def is_configured(self) -> bool:
        return bool(self.settings.telegram_token_value)

    def _resolve_subscriber_chat_id(
        self, sub: SubscriberConfig, bindings: dict[str, int]
    ) -> int | None:
        if sub.chat_id is not None:
            return sub.chat_id
        return bindings.get(sub.id)

    def get_active_extra_subscribers(self) -> list[tuple[int, SubscriberConfig]]:
        """Return (chat_id, SubscriberConfig) for all bound extra subscribers."""
        if not self.app_config.subscribers:
            return []
        bindings = self.db.get_subscriber_bindings()
        owner_chat_id = self.settings.authorized_chat_id
        active: list[tuple[int, SubscriberConfig]] = []
        seen_chats: set[int] = set()
        for sub in self.app_config.subscribers:
            chat_id = self._resolve_subscriber_chat_id(sub, bindings)
            if chat_id is None or chat_id == owner_chat_id or chat_id in seen_chats:
                continue
            seen_chats.add(chat_id)
            active.append((chat_id, sub))
        return active

    def find_subscriber_by_chat_id(self, chat_id: int) -> SubscriberConfig | None:
        """Return matching active extra SubscriberConfig for `chat_id`, if any."""
        for sub_chat_id, sub in self.get_active_extra_subscribers():
            if sub_chat_id == chat_id:
                return sub
        return None

    def is_authorized_chat(self, chat_id: int) -> bool:
        """Fail-closed authorization: owner chat_id or a bound extra subscriber."""
        authorized = self.settings.authorized_chat_id
        if authorized is not None and chat_id == authorized:
            return True
        return self.find_subscriber_by_chat_id(chat_id) is not None

    def get_applicant_for_chat(self, chat_id: int) -> ApplicantProfile:
        """Return ApplicantProfile associated with the given authorized chat."""
        sub = self.find_subscriber_by_chat_id(chat_id)
        if sub is not None:
            return sub.applicant
        return self.app_config.applicant

    def can_direct_smtp(self, chat_id: int) -> bool:
        """Whether 1-click SMTP sending is permitted for `chat_id`."""
        authorized = self.settings.authorized_chat_id
        if authorized is not None and chat_id == authorized:
            return self.email_service.is_enabled
        sub = self.find_subscriber_by_chat_id(chat_id)
        if sub is not None:
            return sub.allow_direct_smtp and self.email_service.is_enabled
        return False

    async def _api_call(self, method: str, payload: dict) -> dict:
        token = self.settings.telegram_token_value
        if not token:
            raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")
        url = f"https://api.telegram.org/bot{token}/{method}"
        resp = await self.client.post(url, json=payload, timeout=35.0)
        resp.raise_for_status()
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram API error on {method}: {data.get('description')}")
        return data

    async def send_text(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict | None = None,
        parse_mode: str = "HTML",
    ) -> None:
        payload: dict = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        await self._api_call("sendMessage", payload)

    async def send_listing_alert_to_chat(
        self,
        chat_id: int,
        listing: NormalizedListing,
        decision: FilterDecision | None = None,
        *,
        allow_direct_smtp: bool = True,
    ) -> bool:
        """Push an instant listing card to a specific Telegram chat."""
        if not self.is_configured:
            return False

        caption = format_listing_caption(listing, decision)
        keyboard = build_listing_keyboard(
            listing,
            smtp_enabled=(allow_direct_smtp and self.email_service.is_enabled),
        )
        safe_photo = sanitize_url(listing.image_url)

        if safe_photo:
            try:
                await self._api_call(
                    "sendPhoto",
                    {
                        "chat_id": chat_id,
                        "photo": safe_photo,
                        "caption": caption,
                        "parse_mode": "HTML",
                        "reply_markup": keyboard,
                    },
                )
                return True
            except Exception as exc:
                logger.warning(
                    "sendPhoto failed (%s), falling back to sendMessage",
                    type(exc).__name__,
                )

        await self.send_text(chat_id, caption, reply_markup=keyboard)
        return True

    async def send_listing_alert(
        self,
        listing: NormalizedListing,
        decision: FilterDecision | None = None,
    ) -> bool:
        """Push an instant listing card to the owner Telegram chat."""
        chat_id = self.settings.authorized_chat_id
        if not self.is_configured or chat_id is None:
            return False
        return await self.send_listing_alert_to_chat(
            chat_id, listing, decision, allow_direct_smtp=True
        )

    async def send_system_alert(self, text: str) -> None:
        """Send an operational alert to the owner chat if configured."""
        chat_id = self.settings.authorized_chat_id
        if not self.is_configured or chat_id is None:
            return
        try:
            await self.send_text(chat_id, text)
        except Exception as exc:
            logger.warning("Failed to send system alert: %s", type(exc).__name__)

    async def poll_once(self) -> int:
        """Fetch and handle pending Telegram updates once."""
        if not self.is_configured:
            return 0
        data = await self._api_call(
            "getUpdates",
            {
                "offset": self._offset,
                "timeout": 20,
                "allowed_updates": ["message", "callback_query"],
            },
        )
        updates = data.get("result", [])
        for upd in updates:
            upd_id = upd.get("update_id")
            if isinstance(upd_id, int):
                self._offset = max(self._offset, upd_id + 1)
            await self.handle_update(upd)
        return len(updates)

    async def handle_update(self, update: dict) -> None:
        """Process a single Telegram message or callback query with strict auth."""
        if "message" in update and isinstance(update["message"], dict):
            msg = update["message"]
            chat = msg.get("chat") or {}
            chat_id = chat.get("id")
            text = (msg.get("text") or "").strip()
            if not isinstance(chat_id, int):
                return
            await self._handle_message(chat_id, text)
            return

        if "callback_query" in update and isinstance(update["callback_query"], dict):
            cb = update["callback_query"]
            cb_id = cb.get("id")
            msg = cb.get("message") or {}
            chat = msg.get("chat") or {}
            chat_id = chat.get("id")
            data = str(cb.get("data") or "")
            if not isinstance(chat_id, int):
                return
            if not self.is_authorized_chat(chat_id):
                if cb_id:
                    await self._answer_callback(str(cb_id), "Non autorisé.")
                return
            await self._handle_callback(chat_id, str(cb_id or ""), data)

    async def _answer_callback(self, callback_id: str, text: str = "") -> None:
        if not callback_id:
            return
        try:
            await self._api_call(
                "answerCallbackQuery",
                {"callback_query_id": callback_id, "text": text[:180]},
            )
        except Exception:
            pass

    async def _try_claim_subscriber(self, chat_id: int, invite_arg: str) -> bool:
        """Attempt to claim an unbound extra subscriber via one-time invite code."""
        if not invite_arg or not self.app_config.subscribers:
            return False
        bindings = self.db.get_subscriber_bindings()
        for sub in self.app_config.subscribers:
            if self._resolve_subscriber_chat_id(sub, bindings) is not None:
                continue
            if not sub.invite_code:
                continue
            if hmac.compare_digest(sub.invite_code, invite_arg):
                if not self.db.bind_subscriber_chat(sub.id, chat_id):
                    return False
                c = self.app_config.criteria
                await self.send_text(
                    chat_id,
                    (
                        f"👋 <b>Bienvenue {html.escape(sub.applicant.full_name)} !</b>\n\n"
                        "Ton accès privé à <b>Frank Immo</b> est maintenant activé.\n\n"
                        f"🎯 <b>Recherche suivie :</b> Renens &amp; Ouest lausannois (≤ {c.max_distance_km} km), "
                        f"≤ CHF {c.max_price_cc} CC, ≥ {c.min_rooms:g} pcs, ≥ {c.min_surface_m2:g} m².\n\n"
                        "Tu recevras ici les nouvelles annonces automatiquement avec le bouton "
                        "<b>📝 Message de visite</b> pré-rempli à ton nom.\n\n"
                        "Commandes disponibles :\n"
                        "/criteria — Voir les critères\n"
                        "/digest — Résumé des dernières 24h\n"
                        "/status — État des sources"
                    ),
                )
                await self.send_system_alert(
                    f"✅ Nouvel abonné activé : <b>{html.escape(sub.applicant.full_name)}</b> "
                    f"(<code>{html.escape(sub.id)}</code>)"
                )
                return True
        return False

    async def _handle_message(self, chat_id: int, text: str) -> None:
        parts = text.split(maxsplit=1)
        cmd = parts[0].lower().split("@", 1)[0] if parts else ""
        arg = parts[1].strip() if len(parts) > 1 else ""
        authorized = self.settings.authorized_chat_id

        # Bootstrap mode when TELEGRAM_CHAT_ID is not yet configured:
        # allow /start ONLY to display the numeric chat_id (no data exposed).
        if authorized is None:
            if cmd == "/start":
                await self.send_text(
                    chat_id,
                    (
                        "👋 <b>Frank Immo Bot</b>\n\n"
                        f"Ton <code>TELEGRAM_CHAT_ID</code> est : <code>{chat_id}</code>\n\n"
                        "Ajoute cette valeur dans <code>.env</code> puis redémarre le service."
                    ),
                )
            return

        if not self.is_authorized_chat(chat_id):
            if cmd == "/start" and arg and await self._try_claim_subscriber(chat_id, arg):
                return
            logger.warning("Rejected unauthorized Telegram chat_id=%s", chat_id)
            return

        if cmd in {"/start", "/help"}:
            await self.send_text(
                chat_id,
                (
                    "🏠 <b>Frank — Veille Immo Renens &amp; Ouest lausannois</b>\n\n"
                    "/scan — Lancer un scan immédiat\n"
                    "/status — État des sources\n"
                    "/criteria — Critères actifs\n"
                    "/digest — Résumé des dernières 24h"
                ),
            )
        elif cmd == "/criteria":
            c = self.app_config.criteria
            leases = ", ".join(lt.value for lt in c.allowed_lease_types)
            await self.send_text(
                chat_id,
                (
                    "🎯 <b>Critères actifs</b>\n"
                    f"• Zone : Renens &amp; rayon {c.max_distance_km} km ({html.escape(', '.join(c.allowed_postcodes))})\n"
                    f"• Loyer max CC : CHF {c.max_price_cc}\n"
                    f"• Pièces min : {c.min_rooms}\n"
                    f"• Surface min : {c.min_surface_m2} m²\n"
                    f"• Baux acceptés : {html.escape(leases)}\n"
                    f"• Meublé accepté : {'Oui' if c.allow_furnished else 'Non'}"
                ),
            )
        elif cmd == "/status":
            healths = self.db.get_all_source_health()
            if not healths:
                await self.send_text(chat_id, "Aucun scan enregistré pour l'instant.")
                return
            lines = ["📊 <b>État des sources</b>"]
            for h in healths:
                icon = "✅" if h.last_status == "ok" else "❌"
                lines.append(
                    f"{icon} <code>{html.escape(h.source)}</code> — {h.last_count} annonces "
                    f"(échecs consécutifs: {h.consecutive_failures})"
                )
            await self.send_text(chat_id, "\n".join(lines))
        elif cmd == "/scan":
            if self.on_manual_scan is None:
                await self.send_text(chat_id, "Scan manuel indisponible.")
                return
            await self.send_text(chat_id, "🔎 Scan en cours...")
            summary_msg = await self.on_manual_scan()
            await self.send_text(chat_id, summary_msg)
        elif cmd == "/digest":
            if chat_id == authorized:
                if self.on_manual_digest is None:
                    await self.send_text(chat_id, "Digest indisponible.")
                    return
                msg = await self.on_manual_digest()
                await self.send_text(chat_id, msg)
            else:
                listings = self.db.get_recent_matched_listings(since_hours=24, limit=50)
                date_label = datetime.now(
                    ZoneInfo(self.app_config.schedule.timezone)
                ).strftime("%d.%m.%Y")
                plain, _ = render_digest_content(listings, date_label)
                await self.send_text(chat_id, html.escape(plain[:3800]))

    async def _handle_callback(self, chat_id: int, cb_id: str, data: str) -> None:
        if ":" not in data:
            await self._answer_callback(cb_id)
            return
        action, raw_id = data.split(":", 1)
        try:
            listing_id = int(raw_id)
        except ValueError:
            await self._answer_callback(cb_id, "ID invalide")
            return

        listing = self.db.get_listing_by_id(listing_id)
        if not listing:
            await self._answer_callback(cb_id, "Annonce introuvable.")
            return

        applicant = self.get_applicant_for_chat(chat_id)

        if action == "draft":
            await self._answer_callback(cb_id, "Message prêt !")
            subject, body = build_visit_request_draft(listing, applicant)
            await self.send_text(
                chat_id,
                (
                    f"📝 <b>Brouillon de demande de visite</b>\n"
                    f"<b>Objet :</b> <code>{html.escape(subject)}</code>\n\n"
                    f"<pre>{html.escape(body)}</pre>"
                ),
            )
        elif action == "send_confirm":
            if not self.can_direct_smtp(chat_id):
                await self._answer_callback(cb_id, "Envoi direct non activé pour ce compte.")
                return
            if self.db.was_applied(listing_id):
                await self._answer_callback(cb_id, "Demande déjà envoyée pour cette annonce.")
                return
            if not listing.contact_email or not self.email_service.is_enabled:
                await self._answer_callback(cb_id, "Envoi email indisponible.")
                return
            await self._answer_callback(cb_id)
            subject, body = build_visit_request_draft(listing, applicant)
            await self.send_text(
                chat_id,
                (
                    f"⚠️ <b>Confirmer l'envoi par email ?</b>\n"
                    f"<b>À :</b> <code>{html.escape(listing.contact_email)}</code>\n"
                    f"<b>Objet :</b> {html.escape(subject)}\n\n"
                    f"<pre>{html.escape(body[:600])}</pre>"
                ),
                reply_markup={
                    "inline_keyboard": [
                        [
                            {
                                "text": "✅ Confirmer l'envoi",
                                "callback_data": f"send_exec:{listing_id}",
                            },
                            {
                                "text": "❌ Annuler",
                                "callback_data": f"send_cancel:{listing_id}",
                            },
                        ]
                    ]
                },
            )
        elif action == "send_exec":
            if not self.can_direct_smtp(chat_id):
                await self._answer_callback(cb_id, "Envoi direct non activé pour ce compte.")
                return
            if self.db.was_applied(listing_id):
                await self._answer_callback(cb_id, "Déjà envoyé.")
                return
            if not listing.contact_email or not self.email_service.is_enabled:
                await self._answer_callback(cb_id, "SMTP ou email contact manquant.")
                return
            subject, body = build_visit_request_draft(listing, applicant)
            try:
                await self.email_service.send_visit_inquiry(
                    to_email=listing.contact_email,
                    subject=subject,
                    body=body,
                    reply_to=applicant.email or None,
                )
                self.db.record_application(
                    listing_id=listing_id,
                    to_email=listing.contact_email,
                    subject=subject,
                    body=body,
                    status="sent",
                )
                await self._answer_callback(cb_id, "Email envoyé !")
                await self.send_text(
                    chat_id,
                    f"✅ Email envoyé à <code>{html.escape(listing.contact_email)}</code> pour <b>{html.escape(listing.title)}</b>.",
                )
            except Exception as exc:
                logger.error("Failed to send visit inquiry: %s", type(exc).__name__)
                await self._answer_callback(cb_id, "Échec de l'envoi.")
                await self.send_text(
                    chat_id,
                    f"❌ Échec de l'envoi email ({html.escape(type(exc).__name__)}).",
                )
        elif action == "send_cancel":
            await self._answer_callback(cb_id, "Envoi annulé.")
            await self.send_text(chat_id, "❎ Envoi annulé.")
