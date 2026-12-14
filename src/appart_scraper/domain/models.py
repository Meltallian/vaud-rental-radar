from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field


class LeaseType(StrEnum):
    """Normalized lease categories."""

    STANDARD = "standard"
    REPRISE_DE_BAIL = "reprise_de_bail"
    COLOCATION = "colocation"
    SOUS_LOCATION = "sous_location"
    TEMPORARY = "temporary"


class RawListing(BaseModel):
    """Raw data produced by a source adapter before classification & normalization."""

    source: str
    source_id: str
    tier: int = 1
    url: str
    title: str
    description: str = ""
    raw_price_text: str = ""
    rent_net: int | None = None
    rent_charges: int | None = None
    rent_total_cc: int | None = None
    charges_unknown: bool = False
    rooms: float | None = None
    surface_m2: float | None = None
    postcode: str | None = None
    commune: str | None = None
    address: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    image_url: str | None = None
    contact_email: str | None = None
    available_from: str | None = None
    is_furnished_flag: bool = False
    is_temporary_flag: bool = False
    published_at: datetime | None = None


class NormalizedListing(BaseModel):
    """Classified and deduplication-ready listing stored in SQLite."""

    id: int | None = None
    dedup_key: str
    source: str
    source_id: str
    tier: int = 1
    url: str
    title: str
    description: str = ""
    rent_net: int | None = None
    rent_charges: int | None = None
    rent_total_cc: int | None = None
    charges_unknown: bool = False
    rooms: float | None = None
    surface_m2: float | None = None
    postcode: str | None = None
    commune: str | None = None
    address: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    image_url: str | None = None
    contact_email: str | None = None
    available_from: str | None = None
    lease_type: LeaseType = LeaseType.STANDARD
    is_furnished: bool = False
    published_at: datetime | None = None


class SearchCriteria(BaseModel):
    """User filtering criteria for Renens and surroundings."""

    max_price_cc: int = 1600
    min_rooms: float = 2.5
    min_surface_m2: float = 50.0
    allow_furnished: bool = True
    allow_missing_surface_for_tier2: bool = True
    allowed_lease_types: list[LeaseType] = Field(
        default_factory=lambda: [LeaseType.STANDARD, LeaseType.REPRISE_DE_BAIL]
    )
    center_lat: float = 46.5380
    center_lon: float = 6.5887
    max_distance_km: float = 5.5
    allowed_postcodes: list[str] = Field(
        default_factory=lambda: [
            "1020",
            "1022",
            "1023",
            "1024",
            "1025",
            "1030",
            "1008",
            "1003",
            "1004",
            "1007",
            "1018",
        ]
    )
    allowed_communes: list[str] = Field(
        default_factory=lambda: [
            "renens",
            "renens vd",
            "chavannes-pres-renens",
            "crissier",
            "ecublens",
            "ecublens vd",
            "saint-sulpice",
            "st-sulpice",
            "st-sulpice vd",
            "bussigny",
            "bussigny-pres-lausanne",
            "prilly",
            "jouxtens-mezery",
        ]
    )


class FilterDecision(BaseModel):
    """Result of evaluating a NormalizedListing against SearchCriteria."""

    matched: bool
    reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    distance_km: float | None = None


class SourceHealth(BaseModel):
    """Health tracking record for an adapter."""

    source: str
    last_status: str = "never"
    last_run_at: datetime | None = None
    last_success_at: datetime | None = None
    consecutive_failures: int = 0
    last_error: str | None = None
    last_count: int = 0


class ApplicantProfile(BaseModel):
    """Applicant details used for French visit-request drafts."""

    full_name: str = "Jérémie Bidaux"
    phone: str = ""
    email: str = ""
    move_in_note: str = "dès que possible / selon disponibilité"
    dossier_note: str = (
        "Dossier complet et solvable prêt (fiches de salaire, "
        "attestation de l'Office des poursuites vierge, pièce d'identité)."
    )


class SubscriberConfig(BaseModel):
    """Private configuration for an extra Telegram subscriber."""

    id: str
    chat_id: int | None = None
    invite_code: str = ""
    allow_direct_smtp: bool = False
    send_digest_email: bool = False
    applicant: ApplicantProfile = Field(default_factory=ApplicantProfile)
