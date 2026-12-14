from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from appart_scraper.domain.models import (
    FilterDecision,
    LeaseType,
    NormalizedListing,
    SourceHealth,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    """SQLite persistence layer with WAL mode and parameterized queries."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=15.0,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON;")
        self._conn.execute("PRAGMA journal_mode = WAL;")
        self._init_schema()

    def close(self) -> None:
        """Close the SQLite connection."""
        self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS listings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dedup_key TEXT NOT NULL UNIQUE,
                source TEXT NOT NULL,
                source_id TEXT NOT NULL,
                tier INTEGER NOT NULL DEFAULT 1,
                url TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                rent_net INTEGER,
                rent_charges INTEGER,
                rent_total_cc INTEGER,
                charges_unknown INTEGER NOT NULL DEFAULT 0,
                rooms REAL,
                surface_m2 REAL,
                postcode TEXT,
                commune TEXT,
                address TEXT,
                latitude REAL,
                longitude REAL,
                image_url TEXT,
                contact_email TEXT,
                available_from TEXT,
                lease_type TEXT NOT NULL,
                is_furnished INTEGER NOT NULL DEFAULT 0,
                matched INTEGER NOT NULL DEFAULT 0,
                filter_reasons_json TEXT NOT NULL DEFAULT '[]',
                filter_warnings_json TEXT NOT NULL DEFAULT '[]',
                published_at TEXT,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS listing_sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                listing_id INTEGER NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
                source TEXT NOT NULL,
                source_id TEXT NOT NULL,
                url TEXT NOT NULL,
                seen_at TEXT NOT NULL,
                UNIQUE (source, source_id)
            );

            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                listing_id INTEGER NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
                channel TEXT NOT NULL,
                sent_at TEXT NOT NULL,
                UNIQUE (listing_id, channel)
            );

            CREATE TABLE IF NOT EXISTS applications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                listing_id INTEGER NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
                to_email TEXT NOT NULL,
                subject TEXT NOT NULL,
                body TEXT NOT NULL,
                status TEXT NOT NULL,
                sent_at TEXT NOT NULL,
                UNIQUE (listing_id)
            );

            CREATE TABLE IF NOT EXISTS source_health (
                source TEXT PRIMARY KEY,
                last_status TEXT NOT NULL,
                last_run_at TEXT,
                last_success_at TEXT,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                last_count INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS processed_emails (
                message_id TEXT PRIMARY KEY,
                processed_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS subscriber_bindings (
                subscriber_id TEXT PRIMARY KEY,
                chat_id INTEGER NOT NULL UNIQUE,
                bound_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_listings_matched_seen
                ON listings(matched, first_seen_at DESC);
            """
        )
        self._conn.commit()

    def _row_to_listing(self, row: sqlite3.Row) -> NormalizedListing:
        pub_raw = row["published_at"]
        return NormalizedListing(
            id=row["id"],
            dedup_key=row["dedup_key"],
            source=row["source"],
            source_id=row["source_id"],
            tier=row["tier"],
            url=row["url"],
            title=row["title"],
            description=row["description"],
            rent_net=row["rent_net"],
            rent_charges=row["rent_charges"],
            rent_total_cc=row["rent_total_cc"],
            charges_unknown=bool(row["charges_unknown"]),
            rooms=row["rooms"],
            surface_m2=row["surface_m2"],
            postcode=row["postcode"],
            commune=row["commune"],
            address=row["address"],
            latitude=row["latitude"],
            longitude=row["longitude"],
            image_url=row["image_url"],
            contact_email=row["contact_email"],
            available_from=row["available_from"],
            lease_type=LeaseType(row["lease_type"]),
            is_furnished=bool(row["is_furnished"]),
            published_at=datetime.fromisoformat(pub_raw) if pub_raw else None,
        )

    def upsert_listing(
        self, listing: NormalizedListing, decision: FilterDecision
    ) -> tuple[int, bool]:
        """Insert or merge a listing by (source, source_id) or dedup_key.

        Returns (listing_id, is_brand_new).
        """
        now = _utc_now_iso()
        with self._conn:
            # 1. Existing record from same (source, source_id)
            row = self._conn.execute(
                "SELECT listing_id FROM listing_sources WHERE source = ? AND source_id = ?",
                (listing.source, listing.source_id),
            ).fetchone()
            existing_id: int | None = row["listing_id"] if row else None

            # 2. Existing record from another source via dedup_key
            if existing_id is None:
                row2 = self._conn.execute(
                    "SELECT id FROM listings WHERE dedup_key = ?",
                    (listing.dedup_key,),
                ).fetchone()
                if row2:
                    existing_id = row2["id"]

            if existing_id is not None:
                self._conn.execute(
                    """
                    UPDATE listings
                    SET last_seen_at = ?,
                        contact_email = COALESCE(contact_email, ?),
                        image_url = COALESCE(image_url, ?),
                        rent_net = COALESCE(rent_net, ?),
                        rent_charges = COALESCE(rent_charges, ?),
                        rent_total_cc = COALESCE(rent_total_cc, ?)
                    WHERE id = ?
                    """,
                    (
                        now,
                        listing.contact_email,
                        listing.image_url,
                        listing.rent_net,
                        listing.rent_charges,
                        listing.rent_total_cc,
                        existing_id,
                    ),
                )
                self._conn.execute(
                    """
                    INSERT INTO listing_sources (listing_id, source, source_id, url, seen_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(source, source_id) DO UPDATE SET
                        url = excluded.url,
                        seen_at = excluded.seen_at
                    """,
                    (existing_id, listing.source, listing.source_id, listing.url, now),
                )
                return existing_id, False

            cur = self._conn.execute(
                """
                INSERT INTO listings (
                    dedup_key, source, source_id, tier, url, title, description,
                    rent_net, rent_charges, rent_total_cc, charges_unknown,
                    rooms, surface_m2, postcode, commune, address,
                    latitude, longitude, image_url, contact_email, available_from,
                    lease_type, is_furnished, matched,
                    filter_reasons_json, filter_warnings_json,
                    published_at, first_seen_at, last_seen_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?,
                    ?, ?, ?
                )
                """,
                (
                    listing.dedup_key,
                    listing.source,
                    listing.source_id,
                    listing.tier,
                    listing.url,
                    listing.title,
                    listing.description,
                    listing.rent_net,
                    listing.rent_charges,
                    listing.rent_total_cc,
                    1 if listing.charges_unknown else 0,
                    listing.rooms,
                    listing.surface_m2,
                    listing.postcode,
                    listing.commune,
                    listing.address,
                    listing.latitude,
                    listing.longitude,
                    listing.image_url,
                    listing.contact_email,
                    listing.available_from,
                    listing.lease_type.value,
                    1 if listing.is_furnished else 0,
                    1 if decision.matched else 0,
                    json.dumps(decision.reasons),
                    json.dumps(decision.warnings),
                    listing.published_at.isoformat() if listing.published_at else None,
                    now,
                    now,
                ),
            )
            new_id = int(cur.lastrowid)
            self._conn.execute(
                """
                INSERT INTO listing_sources (listing_id, source, source_id, url, seen_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (new_id, listing.source, listing.source_id, listing.url, now),
            )
            return new_id, True

    def get_listing_by_id(self, listing_id: int) -> NormalizedListing | None:
        """Fetch a single listing by primary key."""
        row = self._conn.execute(
            "SELECT * FROM listings WHERE id = ?", (listing_id,)
        ).fetchone()
        return self._row_to_listing(row) if row else None

    def get_listing_sources(self, listing_id: int) -> list[dict[str, str]]:
        """Return all known sources/URLs attached to a listing."""
        rows = self._conn.execute(
            "SELECT source, source_id, url FROM listing_sources WHERE listing_id = ? ORDER BY id ASC",
            (listing_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_recent_matched_listings(
        self, since_hours: int = 24, limit: int = 50
    ) -> list[NormalizedListing]:
        """Return matched listings first seen within the last `since_hours`."""
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=since_hours)).isoformat()
        rows = self._conn.execute(
            """
            SELECT * FROM listings
            WHERE matched = 1 AND first_seen_at >= ?
            ORDER BY first_seen_at DESC
            LIMIT ?
            """,
            (cutoff, limit),
        ).fetchall()
        return [self._row_to_listing(r) for r in rows]

    def was_notified(self, listing_id: int, channel: str) -> bool:
        """Return True if a listing was already sent on `channel`."""
        row = self._conn.execute(
            "SELECT 1 FROM notifications WHERE listing_id = ? AND channel = ?",
            (listing_id, channel),
        ).fetchone()
        return row is not None

    def record_notification(self, listing_id: int, channel: str) -> None:
        """Mark a listing as notified on `channel`."""
        with self._conn:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO notifications (listing_id, channel, sent_at)
                VALUES (?, ?, ?)
                """,
                (listing_id, channel, _utc_now_iso()),
            )

    def was_applied(self, listing_id: int) -> bool:
        """Return True if an inquiry email was already sent for this listing."""
        row = self._conn.execute(
            "SELECT 1 FROM applications WHERE listing_id = ?",
            (listing_id,),
        ).fetchone()
        return row is not None

    def record_application(
        self,
        listing_id: int,
        to_email: str,
        subject: str,
        body: str,
        status: str = "sent",
    ) -> None:
        """Record a sent email application to prevent duplicate sends."""
        with self._conn:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO applications (
                    listing_id, to_email, subject, body, status, sent_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (listing_id, to_email, subject, body, status, _utc_now_iso()),
            )

    def update_source_health(
        self,
        source: str,
        *,
        success: bool,
        count: int = 0,
        error: str | None = None,
    ) -> SourceHealth:
        """Update adapter run health and return the new SourceHealth record."""
        now = _utc_now_iso()
        with self._conn:
            existing = self._conn.execute(
                "SELECT * FROM source_health WHERE source = ?", (source,)
            ).fetchone()
            prev_failures = int(existing["consecutive_failures"]) if existing else 0
            prev_success_at = existing["last_success_at"] if existing else None

            if success:
                status = "ok"
                failures = 0
                success_at = now
                err_val = None
            else:
                status = "error"
                failures = prev_failures + 1
                success_at = prev_success_at
                err_val = (error or "unknown error")[:500]

            self._conn.execute(
                """
                INSERT INTO source_health (
                    source, last_status, last_run_at, last_success_at,
                    consecutive_failures, last_error, last_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source) DO UPDATE SET
                    last_status = excluded.last_status,
                    last_run_at = excluded.last_run_at,
                    last_success_at = excluded.last_success_at,
                    consecutive_failures = excluded.consecutive_failures,
                    last_error = excluded.last_error,
                    last_count = excluded.last_count
                """,
                (source, status, now, success_at, failures, err_val, count),
            )
        return SourceHealth(
            source=source,
            last_status=status,
            last_run_at=datetime.fromisoformat(now),
            last_success_at=datetime.fromisoformat(success_at) if success_at else None,
            consecutive_failures=failures,
            last_error=err_val,
            last_count=count,
        )

    def get_all_source_health(self) -> list[SourceHealth]:
        """Return health rows for all recorded sources."""
        rows = self._conn.execute(
            "SELECT * FROM source_health ORDER BY source ASC"
        ).fetchall()
        out: list[SourceHealth] = []
        for r in rows:
            out.append(
                SourceHealth(
                    source=r["source"],
                    last_status=r["last_status"],
                    last_run_at=datetime.fromisoformat(r["last_run_at"])
                    if r["last_run_at"]
                    else None,
                    last_success_at=datetime.fromisoformat(r["last_success_at"])
                    if r["last_success_at"]
                    else None,
                    consecutive_failures=r["consecutive_failures"],
                    last_error=r["last_error"],
                    last_count=r["last_count"],
                )
            )
        return out

    def is_email_processed(self, message_id: str) -> bool:
        """Check whether a Tier 2 email Message-ID has already been processed."""
        row = self._conn.execute(
            "SELECT 1 FROM processed_emails WHERE message_id = ?", (message_id,)
        ).fetchone()
        return row is not None

    def mark_email_processed(self, message_id: str) -> None:
        """Record a Tier 2 email Message-ID as processed."""
        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO processed_emails (message_id, processed_at) VALUES (?, ?)",
                (message_id, _utc_now_iso()),
            )

    def get_subscriber_bindings(self) -> dict[str, int]:
        """Return mapping of subscriber_id -> bound Telegram chat_id."""
        rows = self._conn.execute(
            "SELECT subscriber_id, chat_id FROM subscriber_bindings"
        ).fetchall()
        return {str(r["subscriber_id"]): int(r["chat_id"]) for r in rows}

    def bind_subscriber_chat(self, subscriber_id: str, chat_id: int) -> bool:
        """Atomically bind a subscriber_id to a Telegram chat_id once."""
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO subscriber_bindings (subscriber_id, chat_id, bound_at)
                VALUES (?, ?, ?)
                """,
                (subscriber_id, chat_id, _utc_now_iso()),
            )
            return cur.rowcount == 1
