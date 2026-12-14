from __future__ import annotations

import html
import logging
from dataclasses import dataclass, field

import httpx

from appart_scraper.config import AppConfig
from appart_scraper.domain.classifier import classify_listing
from appart_scraper.domain.dedup import compute_dedup_key
from appart_scraper.domain.filters import evaluate_listing
from appart_scraper.domain.models import FilterDecision, NormalizedListing, RawListing
from appart_scraper.notifiers.telegram import TelegramNotifier
from appart_scraper.sources.base import SourceAdapter
from appart_scraper.storage.db import Database

logger = logging.getLogger(__name__)


@dataclass
class SourceRunResult:
    """Outcome for a single source adapter run."""

    source: str
    tier: int
    status: str
    fetched: int = 0
    matched: int = 0
    new_matched: int = 0
    error: str | None = None


@dataclass
class RunSummary:
    """Aggregated outcome across all adapters in a pipeline run."""

    sources: list[SourceRunResult] = field(default_factory=list)
    total_fetched: int = 0
    total_matched: int = 0
    new_matched: int = 0
    alerts_sent: int = 0
    matched_samples: list[tuple[NormalizedListing, FilterDecision]] = field(
        default_factory=list
    )

    def format_telegram_summary(self) -> str:
        lines = [
            "🔎 <b>Résultat du scan</b>",
            f"• Annonces récupérées : {self.total_fetched}",
            f"• Correspondances critères : {self.total_matched}",
            f"• Nouvelles alertes : {self.new_matched}",
        ]
        for s in self.sources:
            icon = "✅" if s.status == "ok" else "❌"
            detail = f"{s.fetched} brutes, {s.matched} OK" if s.status == "ok" else f"erreur: {s.error}"
            lines.append(f"  {icon} <code>{html.escape(s.source)}</code>: {html.escape(detail)}")
        return "\n".join(lines)


def normalize_listing(raw: RawListing) -> NormalizedListing:
    """Classify and compute dedup key for a RawListing."""
    lease_type, is_furnished = classify_listing(
        raw.title,
        raw.description,
        url=raw.url,
        is_furnished_flag=raw.is_furnished_flag,
        is_temporary_flag=raw.is_temporary_flag,
    )
    dedup_key = compute_dedup_key(raw)
    return NormalizedListing(
        dedup_key=dedup_key,
        source=raw.source,
        source_id=raw.source_id,
        tier=raw.tier,
        url=raw.url,
        title=raw.title,
        description=raw.description,
        rent_net=raw.rent_net,
        rent_charges=raw.rent_charges,
        rent_total_cc=raw.rent_total_cc,
        charges_unknown=raw.charges_unknown,
        rooms=raw.rooms,
        surface_m2=raw.surface_m2,
        postcode=raw.postcode,
        commune=raw.commune,
        address=raw.address,
        latitude=raw.latitude,
        longitude=raw.longitude,
        image_url=raw.image_url,
        contact_email=raw.contact_email,
        available_from=raw.available_from,
        lease_type=lease_type,
        is_furnished=is_furnished,
        published_at=raw.published_at,
    )


class AppartPipeline:
    """Fault-isolated pipeline running all adapters, deduplicating, and alerting."""

    def __init__(
        self,
        *,
        adapters: list[SourceAdapter],
        db: Database,
        app_config: AppConfig,
        http_client: httpx.AsyncClient,
        telegram: TelegramNotifier | None = None,
    ) -> None:
        self.adapters = adapters
        self.db = db
        self.app_config = app_config
        self.http_client = http_client
        self.telegram = telegram

    async def run_once(self, *, dry_run: bool = False) -> RunSummary:
        summary = RunSummary()
        criteria = self.app_config.criteria

        for adapter in self.adapters:
            src_res = SourceRunResult(
                source=adapter.name, tier=adapter.tier, status="ok"
            )
            try:
                raw_items = await adapter.fetch(self.http_client, criteria)
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                logger.warning("Adapter %s failed: %s", adapter.name, err_msg)
                health = self.db.update_source_health(
                    adapter.name, success=False, count=0, error=err_msg
                )
                src_res.status = "error"
                src_res.error = err_msg
                summary.sources.append(src_res)

                if (
                    not dry_run
                    and self.telegram is not None
                    and health.consecutive_failures == 3
                ):
                    await self.telegram.send_system_alert(
                        f"⚠️ Source <code>{html.escape(adapter.name)}</code> en échec 3x de suite : "
                        f"{html.escape(err_msg[:200])}\nLes autres sources continuent de fonctionner."
                    )
                continue

            self.db.update_source_health(
                adapter.name, success=True, count=len(raw_items)
            )
            src_res.fetched = len(raw_items)
            summary.total_fetched += len(raw_items)

            for raw in raw_items:
                norm = normalize_listing(raw)
                decision = evaluate_listing(norm, criteria)
                listing_id, is_new = self.db.upsert_listing(norm, decision)
                norm.id = listing_id

                if not decision.matched:
                    continue

                src_res.matched += 1
                summary.total_matched += 1
                summary.matched_samples.append((norm, decision))

                if is_new:
                    src_res.new_matched += 1
                    summary.new_matched += 1

                if not dry_run and self.telegram is not None:
                    if not self.db.was_notified(listing_id, "telegram"):
                        sent = await self.telegram.send_listing_alert(norm, decision)
                        if sent:
                            self.db.record_notification(listing_id, "telegram")
                            summary.alerts_sent += 1

                    for sub_chat_id, sub in self.telegram.get_active_extra_subscribers():
                        sub_channel = f"telegram:{sub_chat_id}"
                        if self.db.was_notified(listing_id, sub_channel):
                            continue
                        try:
                            sent_sub = await self.telegram.send_listing_alert_to_chat(
                                sub_chat_id,
                                norm,
                                decision,
                                allow_direct_smtp=sub.allow_direct_smtp,
                            )
                        except Exception as exc:
                            logger.warning(
                                "Failed to notify subscriber %s: %s",
                                sub.id,
                                type(exc).__name__,
                            )
                            sent_sub = False
                        if sent_sub:
                            self.db.record_notification(listing_id, sub_channel)
                            summary.alerts_sent += 1

            summary.sources.append(src_res)

        return summary
