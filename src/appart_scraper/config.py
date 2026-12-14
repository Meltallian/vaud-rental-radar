from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from appart_scraper.domain.models import (
    ApplicantProfile,
    LeaseType,
    SearchCriteria,
    SubscriberConfig,
)


class ScheduleConfig(BaseModel):
    """Scheduler timing settings."""

    poll_interval_minutes: int = Field(default=15, ge=1, le=1440)
    daily_digest_enabled: bool = True
    daily_digest_hour: int = Field(default=19, ge=0, le=23)
    daily_digest_minute: int = Field(default=30, ge=0, le=59)
    timezone: str = "Europe/Zurich"


class SourcesConfig(BaseModel):
    """Enabled source adapters and per-source parameters."""

    enabled: list[str] = Field(
        default_factory=lambda: [
            "flatfox",
            "immobilier_ch",
            "cogestim",
            "bernard_nicod",
            "regie_rhone",
            "burnier",
            "regie_braun",
            "email_alerts",
        ]
    )
    immobilier_ch_communes: list[str] = Field(
        default_factory=lambda: [
            "renens-vd",
            "crissier",
            "ecublens-vd",
            "chavannes-pres-renens",
            "prilly",
            "bussigny",
            "st-sulpice-vd",
            "lausanne",
        ]
    )


class AppConfig(BaseModel):
    """Non-secret application configuration loaded from config.yaml."""

    criteria: SearchCriteria = Field(default_factory=SearchCriteria)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    sources: SourcesConfig = Field(default_factory=SourcesConfig)
    applicant: ApplicantProfile = Field(default_factory=ApplicantProfile)
    subscribers: list[SubscriberConfig] = Field(default_factory=list)


class EnvSettings(BaseSettings):
    """Environment-backed secrets and runtime paths.

    TODO(security): When evolving from personal Option A to multi-user SaaS,
    load secrets from a dedicated KMS/secret manager and implement OAuth/MFA
    for user authentication rather than single-owner chat authorization.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    telegram_bot_token: SecretStr | None = None
    telegram_chat_id: str | None = None

    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: SecretStr | None = None
    smtp_from: str | None = None
    digest_to: str | None = None

    imap_host: str | None = None
    imap_port: int = 993
    imap_user: str | None = None
    imap_password: SecretStr | None = None
    imap_folder: str = "INBOX"

    applicant_phone: str | None = None
    applicant_email: str | None = None

    db_path: Path = Path("data/appart_scraper.db")
    config_path: Path = Path("config.yaml")
    subscribers_path: Path = Path("private/subscribers.yaml")
    log_level: str = "INFO"

    @property
    def telegram_token_value(self) -> str:
        """Return raw bot token or empty string when unset."""
        if self.telegram_bot_token is None:
            return ""
        return self.telegram_bot_token.get_secret_value().strip()

    @property
    def smtp_password_value(self) -> str:
        """Return raw SMTP password or empty string when unset."""
        if self.smtp_password is None:
            return ""
        return self.smtp_password.get_secret_value()

    @property
    def imap_password_value(self) -> str:
        """Return raw IMAP password or empty string when unset."""
        if self.imap_password is None:
            return ""
        return self.imap_password.get_secret_value()

    @property
    def smtp_enabled(self) -> bool:
        """Whether SMTP credentials are configured."""
        return bool(
            self.smtp_host
            and self.smtp_user
            and self.smtp_password_value
            and (self.smtp_from or self.smtp_user)
        )

    @property
    def imap_enabled(self) -> bool:
        """Whether IMAP credentials are configured."""
        return bool(self.imap_host and self.imap_user and self.imap_password_value)

    @property
    def authorized_chat_id(self) -> int | None:
        """Parsed numeric Telegram chat ID if configured."""
        if not self.telegram_chat_id or not self.telegram_chat_id.strip():
            return None
        return int(self.telegram_chat_id.strip())

    def redacted_summary(self) -> dict[str, Any]:
        """Safe diagnostic summary with secrets masked."""
        return {
            "telegram_bot_token": "***" if self.telegram_token_value else "(unset)",
            "telegram_chat_id": self.authorized_chat_id or "(unset)",
            "smtp_enabled": self.smtp_enabled,
            "smtp_host": self.smtp_host or "(unset)",
            "imap_enabled": self.imap_enabled,
            "imap_host": self.imap_host or "(unset)",
            "db_path": str(self.db_path),
            "config_path": str(self.config_path),
            "subscribers_path": str(self.subscribers_path),
        }


def load_subscribers(path: Path) -> list[SubscriberConfig]:
    """Load private extra-subscriber definitions from YAML, returning [] if absent."""
    if not path.exists():
        return []
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid subscribers YAML root type in {path}")
    items = raw.get("subscribers") or []
    if not isinstance(items, list):
        raise ValueError(f"Invalid 'subscribers' list in {path}")
    seen_ids: set[str] = set()
    subscribers: list[SubscriberConfig] = []
    for item in items:
        sub = SubscriberConfig.model_validate(item)
        sub_id = sub.id.strip()
        if not sub_id:
            raise ValueError(f"Subscriber id must be non-empty in {path}")
        if sub_id in seen_ids:
            raise ValueError(f"Duplicate subscriber id {sub_id!r} in {path}")
        seen_ids.add(sub_id)
        subscribers.append(sub.model_copy(update={"id": sub_id}))
    return subscribers


def load_app_config(
    path: Path, settings: EnvSettings | None = None
) -> AppConfig:
    """Load and validate YAML configuration, falling back to defaults if absent."""
    if not path.exists():
        cfg = AppConfig()
    else:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"Invalid config YAML root type in {path}")
        # Ensure allowed_lease_types strings convert cleanly into LeaseType enums
        criteria_raw = raw.get("criteria")
        if isinstance(criteria_raw, dict) and "allowed_lease_types" in criteria_raw:
            criteria_raw["allowed_lease_types"] = [
                LeaseType(v) for v in criteria_raw["allowed_lease_types"]
            ]
        cfg = AppConfig.model_validate(raw)

    if settings is not None:
        if settings.applicant_phone and settings.applicant_phone.strip():
            cfg.applicant.phone = settings.applicant_phone.strip()
        if settings.applicant_email and settings.applicant_email.strip():
            cfg.applicant.email = settings.applicant_email.strip()
        cfg.subscribers = load_subscribers(settings.subscribers_path)
    return cfg
