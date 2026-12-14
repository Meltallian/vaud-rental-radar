from __future__ import annotations

import argparse
import asyncio
import html
import logging
import signal
from datetime import datetime
from zoneinfo import ZoneInfo

from appart_scraper.config import AppConfig, EnvSettings, load_app_config
from appart_scraper.notifiers.email_service import EmailService, render_digest_content
from appart_scraper.notifiers.telegram import TelegramNotifier
from appart_scraper.pipeline.runner import AppartPipeline
from appart_scraper.sources.base import create_http_client
from appart_scraper.sources.registry import build_adapters
from appart_scraper.storage.db import Database

logger = logging.getLogger(__name__)


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    # Prevent httpx from logging full request URLs (which include Telegram bot token)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


async def _cmd_scan_once(
    settings: EnvSettings, app_config: AppConfig, *, dry_run: bool
) -> int:
    db = Database(settings.db_path)
    try:
        async with create_http_client() as client:
            email_service = EmailService(settings)
            telegram = TelegramNotifier(
                settings=settings,
                app_config=app_config,
                db=db,
                email_service=email_service,
                http_client=client,
            )
            adapters = build_adapters(app_config, settings, db)
            pipeline = AppartPipeline(
                adapters=adapters,
                db=db,
                app_config=app_config,
                http_client=client,
                telegram=None if dry_run else telegram,
            )
            summary = await pipeline.run_once(dry_run=dry_run)
            print(
                f"Scan complete (dry_run={dry_run}): "
                f"fetched={summary.total_fetched} matched={summary.total_matched} "
                f"new={summary.new_matched} alerts_sent={summary.alerts_sent}"
            )
            for s in summary.sources:
                print(
                    f"  - {s.source} (tier {s.tier}): status={s.status} "
                    f"fetched={s.fetched} matched={s.matched} new={s.new_matched}"
                    + (f" error={s.error}" if s.error else "")
                )
            if summary.matched_samples:
                print("\nMatched listings:")
                for item, decision in summary.matched_samples:
                    price = (
                        f"CHF {item.rent_total_cc} CC"
                        if item.rent_total_cc is not None
                        else f"CHF {item.rent_net} net (charges_unknown)"
                    )
                    warn = f" warnings={decision.warnings}" if decision.warnings else ""
                    print(
                        f"  * [{item.source}] {item.title} | {item.postcode or ''} {item.commune or ''} | "
                        f"{price} | {item.rooms} pcs | {item.surface_m2} m² | {item.lease_type.value}{warn}\n"
                        f"    {item.url}"
                    )
        return 0
    finally:
        db.close()


async def _cmd_send_digest(
    settings: EnvSettings, app_config: AppConfig, *, dry_run: bool
) -> int:
    del app_config
    db = Database(settings.db_path)
    try:
        listings = db.get_recent_matched_listings(since_hours=24, limit=50)
        date_label = datetime.now().strftime("%d.%m.%Y")
        plain, _ = render_digest_content(listings, date_label)
        if dry_run:
            print(plain)
            return 0
        email_service = EmailService(settings)
        sent = await email_service.send_daily_digest(listings, date_label=date_label)
        print(f"Daily digest sent={sent} count={len(listings)}")
        return 0
    finally:
        db.close()


async def _cmd_run(settings: EnvSettings, app_config: AppConfig) -> int:
    db = Database(settings.db_path)
    stop_event = asyncio.Event()
    scan_lock = asyncio.Lock()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    logger.info("Starting Frank (appart_scraper) config=%s", settings.redacted_summary())

    try:
        async with create_http_client() as client:
            email_service = EmailService(settings)
            adapters = build_adapters(app_config, settings, db)

            async def run_scan_guarded() -> str:
                async with scan_lock:
                    summary = await pipeline.run_once(dry_run=False)
                    return summary.format_telegram_summary()

            async def run_digest_guarded() -> str:
                listings = db.get_recent_matched_listings(since_hours=24, limit=50)
                date_label = datetime.now(
                    ZoneInfo(app_config.schedule.timezone)
                ).strftime("%d.%m.%Y")
                if email_service.is_enabled and settings.digest_to:
                    sent = await email_service.send_daily_digest(
                        listings, date_label=date_label
                    )
                    if sent:
                        return f"📧 Résumé envoyé par email ({len(listings)} annonce(s))."
                plain, _ = render_digest_content(listings, date_label)
                return html.escape(plain[:3800])

            telegram = TelegramNotifier(
                settings=settings,
                app_config=app_config,
                db=db,
                email_service=email_service,
                http_client=client,
                on_manual_scan=run_scan_guarded,
                on_manual_digest=run_digest_guarded,
            )
            pipeline = AppartPipeline(
                adapters=adapters,
                db=db,
                app_config=app_config,
                http_client=client,
                telegram=telegram,
            )

            async def scanner_loop() -> None:
                interval = app_config.schedule.poll_interval_minutes * 60
                while not stop_event.is_set():
                    try:
                        async with scan_lock:
                            summary = await pipeline.run_once(dry_run=False)
                            logger.info(
                                "Periodic scan: fetched=%d matched=%d new=%d alerts=%d",
                                summary.total_fetched,
                                summary.total_matched,
                                summary.new_matched,
                                summary.alerts_sent,
                            )
                    except Exception as exc:
                        logger.error("Scanner loop error: %s", type(exc).__name__)
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=interval)
                    except TimeoutError:
                        pass

            async def telegram_loop() -> None:
                if not telegram.is_configured:
                    logger.warning("TELEGRAM_BOT_TOKEN unset; Telegram polling disabled.")
                    await stop_event.wait()
                    return
                while not stop_event.is_set():
                    try:
                        await telegram.poll_once()
                    except Exception as exc:
                        logger.warning("Telegram poll error: %s", type(exc).__name__)
                        try:
                            await asyncio.wait_for(stop_event.wait(), timeout=5.0)
                        except TimeoutError:
                            pass

            async def digest_loop() -> None:
                if not app_config.schedule.daily_digest_enabled:
                    logger.info("Daily digest disabled via config (daily_digest_enabled=False).")
                    return
                tz = ZoneInfo(app_config.schedule.timezone)
                last_sent_date: str | None = None
                while not stop_event.is_set():
                    now = datetime.now(tz)
                    today_str = now.strftime("%Y-%m-%d")
                    target_hm = (
                        app_config.schedule.daily_digest_hour,
                        app_config.schedule.daily_digest_minute,
                    )
                    if (
                        (now.hour, now.minute) >= target_hm
                        and last_sent_date != today_str
                    ):
                        last_sent_date = today_str
                        try:
                            listings = db.get_recent_matched_listings(
                                since_hours=24, limit=50
                            )
                            date_label = now.strftime("%d.%m.%Y")
                            if email_service.is_enabled and settings.digest_to:
                                sent = await email_service.send_daily_digest(
                                    listings, date_label=date_label
                                )
                                logger.info(
                                    "Daily digest sent=%s count=%d",
                                    sent,
                                    len(listings),
                                )
                            elif telegram.is_configured and settings.authorized_chat_id:
                                plain, _ = render_digest_content(listings, date_label)
                                await telegram.send_text(
                                    settings.authorized_chat_id,
                                    html.escape(plain[:3800]),
                                    parse_mode="HTML",
                                )
                        except Exception as exc:
                            logger.warning("Daily digest error: %s", type(exc).__name__)

                        for sub in app_config.subscribers:
                            if (
                                sub.send_digest_email
                                and sub.applicant.email
                                and email_service.is_enabled
                            ):
                                try:
                                    await email_service.send_daily_digest(
                                        listings,
                                        to_email=sub.applicant.email,
                                        date_label=now.strftime("%d.%m.%Y"),
                                    )
                                except Exception as exc:
                                    logger.warning(
                                        "Subscriber digest error (%s): %s",
                                        sub.id,
                                        type(exc).__name__,
                                    )
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=60.0)
                    except TimeoutError:
                        pass

            await asyncio.gather(
                scanner_loop(),
                telegram_loop(),
                digest_loop(),
            )
        return 0
    finally:
        db.close()


def cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="appart-scraper",
        description="Frank — Modular Vaud/Renens rental aggregator & alert bot",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    scan_p = sub.add_parser("scan-once", help="Run all adapters once")
    scan_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not send Telegram alerts or failure notifications",
    )

    dig_p = sub.add_parser("send-digest", help="Send or preview the 24h digest")
    dig_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print digest to stdout without emailing",
    )

    sub.add_parser("run", help="Run daemon (Telegram polling + periodic scan + digest)")

    args = parser.parse_args(argv)
    settings = EnvSettings()
    _configure_logging(settings.log_level)
    app_config = load_app_config(settings.config_path, settings)

    if args.command == "scan-once":
        return asyncio.run(_cmd_scan_once(settings, app_config, dry_run=args.dry_run))
    if args.command == "send-digest":
        return asyncio.run(_cmd_send_digest(settings, app_config, dry_run=args.dry_run))
    if args.command == "run":
        return asyncio.run(_cmd_run(settings, app_config))
    return 1


if __name__ == "__main__":
    raise SystemExit(cli())
