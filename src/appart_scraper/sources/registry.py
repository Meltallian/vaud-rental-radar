from __future__ import annotations

from appart_scraper.config import AppConfig, EnvSettings
from appart_scraper.sources.base import SourceAdapter
from appart_scraper.sources.bernard_nicod import BernardNicodAdapter
from appart_scraper.sources.burnier import BurnierAdapter
from appart_scraper.sources.cogestim import CogestimAdapter
from appart_scraper.sources.email_alerts import EmailAlertsAdapter
from appart_scraper.sources.flatfox import FlatfoxAdapter
from appart_scraper.sources.immobilier_ch import ImmobilierChAdapter
from appart_scraper.sources.regie_braun import RegieBraunAdapter
from appart_scraper.sources.regie_rhone import RegieRhoneAdapter
from appart_scraper.storage.db import Database


def build_adapters(
    app_config: AppConfig, settings: EnvSettings, db: Database
) -> list[SourceAdapter]:
    """Instantiate enabled Tier 1 and Tier 2 adapters from config.

    Future Tier 3 adapters (e.g. off-market/social connectors) can be plugged
    into `available` implementing the `SourceAdapter` protocol (`tier=3`).
    """
    available: dict[str, SourceAdapter] = {
        "flatfox": FlatfoxAdapter(),
        "immobilier_ch": ImmobilierChAdapter(
            communes=app_config.sources.immobilier_ch_communes
        ),
        "cogestim": CogestimAdapter(),
        "bernard_nicod": BernardNicodAdapter(),
        "regie_rhone": RegieRhoneAdapter(),
        "burnier": BurnierAdapter(),
        "regie_braun": RegieBraunAdapter(),
        "email_alerts": EmailAlertsAdapter(settings=settings, db=db),
    }

    adapters: list[SourceAdapter] = []
    for name in app_config.sources.enabled:
        adapter = available.get(name)
        if adapter is not None:
            adapters.append(adapter)
    return adapters
