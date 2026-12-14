import httpx
import pytest

from appart_scraper.config import (
    AppConfig,
    EnvSettings,
    load_app_config,
    load_subscribers,
)
from appart_scraper.domain.models import (
    ApplicantProfile,
    FilterDecision,
    LeaseType,
    NormalizedListing,
    SubscriberConfig,
)
from appart_scraper.notifiers.drafts import build_visit_request_draft
from appart_scraper.notifiers.email_service import EmailService, render_digest_content
from appart_scraper.notifiers.telegram import (
    TelegramNotifier,
    build_listing_keyboard,
    format_listing_caption,
)
from appart_scraper.storage.db import Database


def _sample_listing(**overrides) -> NormalizedListing:
    data = dict(
        id=1,
        dedup_key="dedup-1",
        source="cogestim",
        source_id="c-1",
        tier=1,
        url="https://cogestim.ch/louer/appartement/renens/test/",
        title="Appartement <script>alert(1)</script> & balcon",
        description="Bel appartement.",
        rent_net=1430,
        rent_charges=160,
        rent_total_cc=1590,
        charges_unknown=False,
        rooms=3.0,
        surface_m2=63.0,
        postcode="1020",
        commune="Renens",
        address="Rue du Centre 5",
        contact_email="location@cogestim.ch",
        lease_type=LeaseType.REPRISE_DE_BAIL,
        is_furnished=True,
    )
    data.update(overrides)
    return NormalizedListing(**data)


def test_html_escaping_and_unsafe_url_filtering():
    listing = _sample_listing()
    caption = format_listing_caption(listing, FilterDecision(matched=True))
    assert "<script>" not in caption
    assert "&lt;script&gt;alert(1)&lt;/script&gt; &amp; balcon" in caption
    assert "Reprise de bail" in caption
    assert "Meublé" in caption

    _, html_digest = render_digest_content([listing], "05.12.2026")
    assert "<script>" not in html_digest
    assert "&lt;script&gt;" in html_digest

    bad_listing = _sample_listing(url="javascript:alert(1)")
    kb = build_listing_keyboard(bad_listing, smtp_enabled=True)
    # Only action row, no URL button for javascript: URI
    assert all("url" not in btn for row in kb["inline_keyboard"] for btn in row)


def test_visit_request_draft_french_variants():
    app_cfg = AppConfig()
    reprise = _sample_listing(lease_type=LeaseType.REPRISE_DE_BAIL)
    subj, body = build_visit_request_draft(reprise, app_cfg.applicant)
    assert "Reprise de bail" in subj
    assert "régie" in body

    std = _sample_listing(lease_type=LeaseType.STANDARD)
    subj2, body2 = build_visit_request_draft(std, app_cfg.applicant)
    assert "Demande de visite" in subj2
    assert "Madame, Monsieur" in body2


@pytest.mark.asyncio
async def test_telegram_fail_closed_auth_and_double_send_guard(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:secret")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "11111")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.ch")
    monkeypatch.setenv("SMTP_USER", "bot@example.ch")
    monkeypatch.setenv("SMTP_PASSWORD", "super-secret-pw")
    monkeypatch.setenv("SMTP_FROM", "bot@example.ch")

    settings = EnvSettings(_env_file=None)
    assert settings.redacted_summary()["telegram_bot_token"] == "***"
    assert "super-secret-pw" not in str(settings.redacted_summary())

    db = Database(":memory:")
    listing = _sample_listing()
    lid, _ = db.upsert_listing(listing, FilterDecision(matched=True))
    assert lid == 1

    sent_messages: list[tuple[int, str]] = []
    emailed: list[str] = []

    async with httpx.AsyncClient() as client:
        email_srv = EmailService(settings)

        async def fake_send_email(*, to_email, subject, body, reply_to=None):
            emailed.append(to_email)

        email_srv.send_visit_inquiry = fake_send_email  # type: ignore[method-assign]

        tg = TelegramNotifier(
            settings=settings,
            app_config=AppConfig(),
            db=db,
            email_service=email_srv,
            http_client=client,
        )

        async def fake_send_text(chat_id: int, text: str, **kwargs):
            sent_messages.append((chat_id, text))

        async def fake_cb(cb_id: str, text: str = ""):
            return None

        tg.send_text = fake_send_text  # type: ignore[method-assign]
        tg._answer_callback = fake_cb  # type: ignore[method-assign]

        # Unauthorized user is silently ignored for commands & rejected for callbacks
        await tg.handle_update({"message": {"chat": {"id": 99999}, "text": "/status"}})
        await tg.handle_update(
            {"callback_query": {"id": "c1", "message": {"chat": {"id": 99999}}, "data": "send_exec:1"}}
        )
        assert sent_messages == []
        assert emailed == []

        # Authorized user executes 1-click send once; second attempt is blocked
        await tg.handle_update(
            {"callback_query": {"id": "c2", "message": {"chat": {"id": 11111}}, "data": "send_exec:1"}}
        )
        await tg.handle_update(
            {"callback_query": {"id": "c3", "message": {"chat": {"id": 11111}}, "data": "send_exec:1"}}
        )
        assert emailed == ["location@cogestim.ch"]
        assert db.was_applied(1) is True

    db.close()


@pytest.mark.asyncio
async def test_telegram_bootstrap_mode_when_chat_id_unset(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:secret")
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    settings = EnvSettings(_env_file=None)
    db = Database(":memory:")
    replies: list[str] = []

    async with httpx.AsyncClient() as client:
        tg = TelegramNotifier(
            settings=settings,
            app_config=AppConfig(),
            db=db,
            email_service=EmailService(settings),
            http_client=client,
        )

        async def fake_send_text(chat_id: int, text: str, **kwargs):
            replies.append(f"{chat_id}:{text}")

        tg.send_text = fake_send_text  # type: ignore[method-assign]

        await tg.handle_update({"message": {"chat": {"id": 555777}, "text": "/status"}})
        assert replies == []  # No data exposed before TELEGRAM_CHAT_ID is set!

        await tg.handle_update({"message": {"chat": {"id": 555777}, "text": "/start"}})
        assert len(replies) == 1
        assert "555777" in replies[0]

    db.close()


@pytest.mark.asyncio
async def test_email_header_injection_and_sqli_safety(monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.example.ch")
    monkeypatch.setenv("SMTP_USER", "bot@example.ch")
    monkeypatch.setenv("SMTP_PASSWORD", "pw")
    monkeypatch.setenv("SMTP_FROM", "bot@example.ch")
    srv = EmailService(EnvSettings(_env_file=None))

    with pytest.raises(ValueError, match="Header injection"):
        await srv.send_visit_inquiry(
            to_email="regie@example.ch",
            subject="Visite\r\nBcc: attacker@evil.com",
            body="Bonjour",
        )

    with pytest.raises(ValueError, match="Invalid recipient"):
        await srv.send_visit_inquiry(
            to_email="regie@example.ch\nBcc:evil@x.com",
            subject="Visite",
            body="Bonjour",
        )

    # Parameterized SQLite safely stores SQL-injection string as plain data
    db = Database(":memory:")
    sqli_listing = _sample_listing(
        dedup_key="sqli-key",
        title="'); DROP TABLE listings; --",
        commune="Renens'; DELETE FROM listings;--",
    )
    lid, _ = db.upsert_listing(sqli_listing, FilterDecision(matched=True))
    fetched = db.get_listing_by_id(lid)
    assert fetched is not None
    assert fetched.title == "'); DROP TABLE listings; --"
    db.close()


def test_applicant_env_overrides(monkeypatch, tmp_path):
    monkeypatch.setenv("APPLICANT_PHONE", "+41 79 000 00 00")
    monkeypatch.setenv("APPLICANT_EMAIL", "test.applicant@example.ch")
    settings = EnvSettings(_env_file=None)
    cfg = load_app_config(tmp_path / "missing.yaml", settings)
    assert cfg.applicant.phone == "+41 79 000 00 00"
    assert cfg.applicant.email == "test.applicant@example.ch"


def test_daily_digest_disabled_in_config_yaml():
    from pathlib import Path
    from appart_scraper.config import ScheduleConfig

    assert ScheduleConfig().daily_digest_enabled is True
    cfg = load_app_config(Path("config.yaml"), EnvSettings(_env_file=None))
    assert cfg.schedule.daily_digest_enabled is False


def test_load_subscribers_yaml_and_missing_fallback(monkeypatch, tmp_path):
    missing_path = tmp_path / "does_not_exist.yaml"
    assert load_subscribers(missing_path) == []

    sub_file = tmp_path / "subscribers.yaml"
    sub_file.write_text(
        """
subscribers:
  - id: friend_one
    chat_id: null
    invite_code: "token-alpha-123"
    allow_direct_smtp: false
    send_digest_email: true
    applicant:
      full_name: "Claire Example"
      phone: "+41 79 111 22 33"
      email: "claire.example@example.ch"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("SUBSCRIBERS_PATH", str(sub_file))
    settings = EnvSettings(_env_file=None)
    cfg = load_app_config(tmp_path / "missing.yaml", settings)
    assert len(cfg.subscribers) == 1
    assert cfg.subscribers[0].id == "friend_one"
    assert cfg.subscribers[0].invite_code == "token-alpha-123"
    assert cfg.subscribers[0].allow_direct_smtp is False
    assert cfg.subscribers[0].send_digest_email is True
    assert cfg.subscribers[0].applicant.full_name == "Claire Example"


@pytest.mark.asyncio
async def test_subscriber_one_time_invite_claim_and_fail_closed(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:secret")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "11111")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.ch")
    monkeypatch.setenv("SMTP_USER", "bot@example.ch")
    monkeypatch.setenv("SMTP_PASSWORD", "super-secret-pw")
    monkeypatch.setenv("SMTP_FROM", "bot@example.ch")
    settings = EnvSettings(_env_file=None)

    app_cfg = AppConfig(
        subscribers=[
            SubscriberConfig(
                id="friend_two",
                chat_id=None,
                invite_code="code1-valid-token",
                allow_direct_smtp=False,
                send_digest_email=False,
                applicant=ApplicantProfile(
                    full_name="Claire Example",
                    phone="+41 79 111 22 33",
                    email="claire.example@example.ch",
                ),
            )
        ]
    )

    db = Database(":memory:")
    lid, _ = db.upsert_listing(_sample_listing(), FilterDecision(matched=True))

    sent_messages: list[tuple[int, str]] = []
    emailed: list[str] = []
    owner_digest_calls = 0

    async def fake_owner_digest() -> str:
        nonlocal owner_digest_calls
        owner_digest_calls += 1
        return "owner-digest"

    async with httpx.AsyncClient() as client:
        email_srv = EmailService(settings)

        async def fake_send_email(*, to_email, subject, body, reply_to=None):
            emailed.append(to_email)

        email_srv.send_visit_inquiry = fake_send_email  # type: ignore[method-assign]

        tg = TelegramNotifier(
            settings=settings,
            app_config=app_cfg,
            db=db,
            email_service=email_srv,
            http_client=client,
            on_manual_digest=fake_owner_digest,
        )

        async def fake_send_text(chat_id: int, text: str, **kwargs):
            sent_messages.append((chat_id, text))

        async def fake_cb(cb_id: str, text: str = ""):
            return None

        tg.send_text = fake_send_text  # type: ignore[method-assign]
        tg._answer_callback = fake_cb  # type: ignore[method-assign]

        # Wrong invite code is rejected silently
        await tg.handle_update({"message": {"chat": {"id": 22222}, "text": "/start wrong-code"}})
        assert sent_messages == []

        # Valid one-time invite claims subscriber, welcomes her, and alerts owner
        await tg.handle_update({"message": {"chat": {"id": 22222}, "text": "/start code1-valid-token"}})
        assert db.get_subscriber_bindings() == {"friend_two": 22222}
        assert any(cid == 22222 and "Bienvenue" in msg for cid, msg in sent_messages)
        assert any(cid == 11111 and "Claire Example" in msg for cid, msg in sent_messages)

        # Second stranger trying to reuse the same invite code is rejected fail-closed
        sent_messages.clear()
        await tg.handle_update({"message": {"chat": {"id": 33333}, "text": "/start code1-valid-token"}})
        assert sent_messages == []

        # Bound subscriber can run /criteria and /digest (without calling owner's callback)
        await tg.handle_update({"message": {"chat": {"id": 22222}, "text": "/criteria"}})
        await tg.handle_update({"message": {"chat": {"id": 22222}, "text": "/digest"}})
        assert owner_digest_calls == 0
        assert any(cid == 22222 and "Critères actifs" in msg for cid, msg in sent_messages)
        assert any(cid == 22222 and "Frank Immo" in msg for cid, msg in sent_messages)

        # Draft uses subscriber's own ApplicantProfile
        sent_messages.clear()
        await tg.handle_update(
            {"callback_query": {"id": "cb1", "message": {"chat": {"id": 22222}}, "data": f"draft:{lid}"}}
        )
        assert any(cid == 22222 and "Claire Example" in msg and "+41 79 111 22 33" in msg for cid, msg in sent_messages)

        # Direct SMTP callbacks are blocked when allow_direct_smtp=False
        sent_messages.clear()
        await tg.handle_update(
            {"callback_query": {"id": "cb2", "message": {"chat": {"id": 22222}}, "data": f"send_confirm:{lid}"}}
        )
        await tg.handle_update(
            {"callback_query": {"id": "cb3", "message": {"chat": {"id": 22222}}, "data": f"send_exec:{lid}"}}
        )
        assert sent_messages == []
        assert emailed == []

    db.close()
