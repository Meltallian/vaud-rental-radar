import httpx
import pytest

from appart_scraper.config import AppConfig, EnvSettings
from appart_scraper.domain.models import RawListing, SearchCriteria
from appart_scraper.notifiers.email_service import EmailService
from appart_scraper.notifiers.telegram import TelegramNotifier
from appart_scraper.pipeline.runner import AppartPipeline
from appart_scraper.sources.base import SourceAdapter
from appart_scraper.storage.db import Database


class FailingTier2Adapter(SourceAdapter):
    name = "broken_tier2"
    tier = 2

    async def fetch(self, client: httpx.AsyncClient, criteria: SearchCriteria):
        raise RuntimeError("IMAP connection refused")


class HealthyTier1Adapter(SourceAdapter):
    def __init__(self, source_name: str, source_id: str, url: str) -> None:
        self.name = source_name
        self.tier = 1
        self._id = source_id
        self._url = url

    async def fetch(self, client: httpx.AsyncClient, criteria: SearchCriteria):
        return [
            RawListing(
                source=self.name,
                source_id=self._id,
                tier=1,
                url=self._url,
                title="2.5 pièces lumineux",
                description="Reprise de bail dès février.",
                rent_net=1400,
                rent_charges=120,
                rent_total_cc=1520,
                charges_unknown=False,
                rooms=2.5,
                surface_m2=55.0,
                postcode="1020",
                commune="Renens",
                address="Av. de la Poste 19c",
            )
        ]


@pytest.mark.asyncio
async def test_pipeline_fault_isolation_and_cross_source_dedup(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:test")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "99999")
    settings = EnvSettings(_env_file=None)
    app_config = AppConfig()
    db = Database(":memory:")
    sent_alerts: list[str] = []
    system_alerts: list[str] = []

    async with httpx.AsyncClient() as client:
        telegram = TelegramNotifier(
            settings=settings,
            app_config=app_config,
            db=db,
            email_service=EmailService(settings),
            http_client=client,
        )

        async def fake_send_listing(listing, decision=None):
            sent_alerts.append(f"{listing.source}:{listing.source_id}")
            return True

        async def fake_sys(text: str):
            system_alerts.append(text)

        telegram.send_listing_alert = fake_send_listing  # type: ignore[method-assign]
        telegram.send_system_alert = fake_sys  # type: ignore[method-assign]

        pipeline = AppartPipeline(
            adapters=[
                FailingTier2Adapter(),
                HealthyTier1Adapter("flatfox", "1001", "https://flatfox.ch/fr/flat/1001/"),
                # Duplicate of exact same apartment on another Tier 1 source
                HealthyTier1Adapter(
                    "immobilier_ch", "1625005", "https://www.immobilier.ch/fr/louer/1625005"
                ),
            ],
            db=db,
            app_config=app_config,
            http_client=client,
            telegram=telegram,
        )

        s1 = await pipeline.run_once(dry_run=False)
        assert s1.total_fetched == 2
        assert s1.total_matched == 2
        assert s1.new_matched == 1
        assert len(sent_alerts) == 1  # deduplicated across sources!
        assert any(s.source == "broken_tier2" and s.status == "error" for s in s1.sources)
        assert system_alerts == []

        # Run 2 more times: 3rd consecutive failure triggers system alert, no duplicate listing alert
        await pipeline.run_once(dry_run=False)
        await pipeline.run_once(dry_run=False)
        assert len(sent_alerts) == 1
        assert len(system_alerts) == 1
        assert "broken_tier2" in system_alerts[0]

    db.close()
