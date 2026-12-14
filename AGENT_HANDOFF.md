# Agent Handoff & Engineering Trace (`vaud-rental-radar` / Frank)

> **Last updated:** 2026-12-14  
> **Status:** Production live on Infomaniak VM (`systemd` service `appart-scraper.service` active)  
> **Suite:** `47 passed` (`pytest -v` verified locally and on VM)

## 1. Objective & Architecture

- **Goal:** Option A personal rental-hunting aggregator & alert engine for **Renens and Ouest lausannois (Vaud, Switzerland)**, designed cleanly with modular adapters and SQLite schema so multi-user SaaS features can be added later.
- **Cost & Philosophy:** **CHF 0/month** deterministic pipeline — no LLM calls. All parsing, lease classification, filtering, and deduplication are deterministic Python functions covered by unit tests.
- **Core criteria (`config.yaml`):**
  - Zone: Postcodes `1020, 1022, 1023, 1024, 1025, 1030, 1008` + West/Central Lausanne (`1003, 1004, 1007, 1018`), Ouest lausannois communes, or within `5.5 km` of Renens center (`46.5380, 6.5887`).
  - Price: `<= CHF 1,600/month` **charges comprises** (`rent_total_cc`). If charges are missing, allow only if `rent_net <= 1600` and attach `charges_unknown` warning.
  - Size: `>= 2.5` rooms, `>= 50 m²` (`allow_missing_surface_for_tier2: true` with `surface_unknown` warning).
  - Lease types: Allow `standard` + `reprise_de_bail`; reject `colocation` (incl. coliving), `sous_location`, and `temporary`; `meublé` is allowed and tagged.
- **Schedule:** Polls every **15 minutes** (`poll_interval_minutes: 15`); daily recap email is **disabled** (`daily_digest_enabled: false` in `config.yaml`) — real-time Telegram alerts only.

---

## 2. Module Map

- `src/appart_scraper/config.py`: `EnvSettings` (`pydantic-settings`), `load_subscribers(path)` for optional gitignored `private/subscribers.yaml`, and `load_app_config(path, settings)` loading `config.yaml` and applying private `APPLICANT_PHONE` / `APPLICANT_EMAIL` overrides. Masks secrets in `redacted_summary()`.
- `src/appart_scraper/domain/`:
  - `models.py`: `LeaseType`, `RawListing`, `NormalizedListing`, `SearchCriteria`, `FilterDecision`, `SourceHealth`, `ApplicantProfile`, `SubscriberConfig`.
  - `parsing.py`: CHF parser, multi-format rent breakdown parser (`parse_rent_text`), rooms/surface parsers, `extract_postcode`, `normalize_commune`, `haversine_km`, `sanitize_url` (`http`/`https` only), `validate_email_address` (rejects CR/LF).
  - `classifier.py`: Deterministic FR/EN classifier (`COLOCATION > SOUS_LOCATION > TEMPORARY > REPRISE_DE_BAIL > STANDARD`), including URL slug hints (`duree-determinee`) and negation handling (`pas de colocation`).
  - `filters.py`: `evaluate_listing(listing, criteria)`.
  - `dedup.py`: Cross-source `compute_dedup_key` (location + rooms + 50 CHF bucket + 5 m² bucket + normalized street or geo grid).
- `src/appart_scraper/storage/db.py`: SQLite WAL database (`listings`, `listing_sources`, `notifications`, `applications`, `source_health`, `processed_emails`, `subscriber_bindings`), 100% parameterized queries. Cross-source merges attach to `listing_sources` and avoid re-alerting; per-subscriber Telegram delivery tracks `telegram:<chat_id>` channels independently.
- `src/appart_scraper/sources/`:
  - `base.py`: `SourceAdapter` ABC, hardened `httpx.AsyncClient` (`verify=True`, 5 MB response cap), `extract_contact_email`.
  - `flatfox.py`, `immobilier_ch.py`, `cogestim.py`, `bernard_nicod.py`, `regie_rhone.py`, `burnier.py`, `regie_braun.py`, `email_alerts.py`, `registry.py`.
- `src/appart_scraper/notifiers/`:
  - `drafts.py`: French visit-request generator (`standard` vs `reprise_de_bail`).
  - `telegram.py`: Fail-closed Telegram bot (`@FrankTheScrapperOfTheRiviera_bot`), HTML-escaped photo/text alerts, `/start` (plus one-time `?start=<invite_code>` onboarding for extra subscribers using constant-time `hmac.compare_digest` stored in `subscriber_bindings`), `/scan`, `/status`, `/criteria`, `/digest`, and callbacks (`draft:<id>`, `send_confirm:<id>`, `send_exec:<id>`, `send_cancel:<id>`) using per-chat `ApplicantProfile` and per-subscriber `allow_direct_smtp` gating.
  - `email_service.py`: SMTP TLS (`465` SSL / `587` STARTTLS) daily HTML/text digest + header-injection-checked visit inquiry sender.
- `src/appart_scraper/pipeline/runner.py`: `AppartPipeline` with per-adapter fault isolation and `consecutive_failures == 3` Telegram alert.
- `src/appart_scraper/main.py`: CLI (`run`, `scan-once [--dry-run]`, `send-digest [--dry-run]`).
- `deploy/appart-scraper.service`: `systemd` unit running `appart-scraper run` with `EnvironmentFile`.

---

## 3. Source Adapter Status

| Source | Tier | Status | Notes |
| :--- | :---: | :--- | :--- |
| `flatfox` | 1 | **Active** | Public JSON `/api/v1/pin/` + `/api/v1/public-listing/?expand=cover_image` |
| `immobilier_ch` | 1 | **Active** | Vaud commune pages + candidate detail enrichment |
| `cogestim` | 1 | **Active** | Embedded `#cogListingMapData` JSON + candidate detail page |
| `bernard_nicod` | 1 | **Active** | `/fr/api/search-list/residentiel/location` paginated JSON HTML + detail page |
| `regie_rhone` | 1 | **Active** | `regierhone.ch/p3157-alouer.html?p={page}` + detail page enrichment |
| `burnier` | 1 | **Active** | `burnier.ch/locations` + detail page enrichment |
| `regie_braun` | 1 | **Disabled in default `config.yaml`** | Cloudflare JS challenge (`403`) on datacenter/VM IPs; works from residential IPs |
| `email_alerts` | 2 | **Active (IMAP TLS)** | Ingests Homegate / ImmoScout24 / Comparis alert emails; skips cleanly if IMAP unset |
| *(Tier 3)* | 3 | **Not implemented** | Reserved for future off-market/social connectors implementing `SourceAdapter` |

---

## 4. Known Pitfalls Already Solved

1. **Flatfox `rent_gross` is often `None`:** Even when `rent_net` and `rent_charges` are present. Always compute `rent_gross` -> `rent_net + rent_charges` -> else `charges_unknown=True`.
2. **Flatfox `/api/v1/pin/` 200-pin cap:** Without query params, the Renens bounding box hits the 200-pin cap and silently truncates cheaper listings. `flatfox.py` passes `max_price` and `min_rooms` server-side to `/api/v1/pin/`.
3. **Cogestim map JSON `p` is `Loyer net`, not `Loyer brut`:** `cogestim.py` pre-filters on net price and fetches the detail page to get `Charges` + `Loyer brut` (CC).
4. **Regex traps in `parsing.py`:**
   - Street numbers (`Rue de la Blancherie 29`) and `"Loyer sur demande"` (`3 pièces`) previously matched as CHF amounts. `parse_rent_text` now requires a currency/month anchor (`CHF`/`Fr.`/`/mois`) or a bare numeric string `>= 250`.
   - `ISO 9001` and copyright years (`2026`) matched as 4-digit postcodes. `extract_postcode` now requires a capitalized locality word right after the 4 digits (excluding months/headers) on long texts.
5. **URL-slug lease hints:** `immobilier.ch` temporary leases (`duree-determinee-jusqu-...`) appear in the URL slug even when the non-JS page body lacks full details; `classify_listing` inspects normalized URL slugs too.
6. **Infomaniak Mail auth:** `mail.infomaniak.com` rejects the main web login password for IMAP (`993`) and SMTP (`587`/`465`); an Infomaniak **App/Device Password** is required.
7. **Telegram `httpx` token logging:** `main.py` sets `httpx` and `httpcore` log levels to `WARNING` so bot API URLs containing `TELEGRAM_BOT_TOKEN` are never logged.
8. **Tier 2 SendGrid click-tracking links:** ImmoScout24/Homegate notification emails wrap listing URLs in `*.ct.sendgrid.net/uni/ls/click?...` redirects rather than direct `immoscout24.ch` links. `email_alerts.py` filters out transactional/activation emails, walks up card containers for SendGrid links on known portals, extracts SMG listing IDs from `cdn.immoscout24.ch` image URLs to reconstruct canonical URLs (`https://www.immoscout24.ch/d/{id}`), and deduplicates repeated links per card.
9. **SendGrid hostname ID collision & English `CHF 1,400` comma:** `_extract_source_id` must only extract numeric IDs from paths on real portal hosts (never `u8489473` / `u38864477` in SendGrid subdomains), falling back to a URL SHA-256 hash so multi-listing alerts don't collide. `parse_chf_amount` strips English 3-digit thousands commas (`1,400`) before decimal handling.
10. **Régie detail-page sibling cards, `%40` mailtos, and date-before-CHF traps:** Bernard Nicod / Régie du Rhône / Burnier append `"Biens à proximité"` / `"Découvrir ce bien"` / `"Biens similaires"` blocks at the bottom of detail pages — all 3 adapters truncate page text before those markers so neighboring listing prices/postcodes never leak in. Bernard Nicod URL-encodes broker `mailto:` addresses (`%40`), decoded via `unquote()`. And `parse_rent_text` requires grouped thousands or unmerged digits before `CHF`/`/mois` so dates like `01.03.2027 1'390 CHF` never concatenate into `20271390`.

---

## 5. Security Invariants (Must Never Regress)

- No hardcoded secrets or PII in git (`AGENTS.md`, `.gitignore` including `private/`, `.env` `chmod 600` on VM, `private/subscribers.yaml` `chmod 600` on VM).
- All SQLite queries use `?` placeholders; never interpolate strings into SQL.
- All scraped fields are `html.escape()`d before Telegram HTML or Email HTML rendering.
- All scraped URLs pass `sanitize_url()` (`http`/`https` only).
- `EmailService.send_visit_inquiry` validates addresses and rejects `\r`/`\n` in headers.
- `TelegramNotifier` fails closed on unauthorized `chat_id`s; one-time invite codes use `hmac.compare_digest` and atomic SQLite `INSERT OR IGNORE` binding without logging invite arguments; extra subscribers default to `allow_direct_smtp: false`; `applications` table enforces `UNIQUE(listing_id)` to prevent double-sending.

---

## 6. Common Commands

```bash
# Local dev & tests (never runs network requests)
.venv/bin/pytest -v
DB_PATH=/tmp/test.db .venv/bin/appart-scraper scan-once --dry-run

# Sync code to VM (preserves remote .env, .venv, data/, private/)
rsync -avz -e "ssh -o BatchMode=yes" --delete \
  --exclude '.venv' --exclude '.git' --exclude '*.db*' --exclude '.env' \
  --exclude 'data/' --exclude 'private/' --exclude '__pycache__' --exclude '.pytest_cache' \
  ./ <VM_USER>@<VM_HOST>:~/appart_scraper/

# Remote VM checks & service restart
ssh -o BatchMode=yes <VM_USER>@<VM_HOST> 'cd ~/appart_scraper && .venv/bin/pytest -v'
ssh -o BatchMode=yes <VM_USER>@<VM_HOST> 'sudo systemctl restart appart-scraper && systemctl is-active appart-scraper'
ssh -o BatchMode=yes <VM_USER>@<VM_HOST> 'sudo journalctl -u appart-scraper -n 30 --no-pager'

# Antigravity CLI (`agy`) Remote Control on VM (systemd linger enabled)
ssh -o BatchMode=yes <VM_USER>@<VM_HOST> '~/.local/bin/agy remote-control status'
```

---

## 7. Changelog / Decision Log

- **2026-12-05:** Initial build & deployment completed.
  - Built modular domain core, SQLite WAL storage, Tier 1 adapters (`flatfox`, `immobilier_ch`, `cogestim`, `regie_braun`), Tier 2 IMAP adapter (`email_alerts`), Telegram bot with 1-click French drafts & confirmed SMTP apply, and daily SMTP digest.
  - Disabled `regie_braun` in default `config.yaml` after live VM check hit Cloudflare `403` from datacenter IP; fixed Flatfox 200-pin truncation.
  - Added `APPLICANT_PHONE` / `APPLICANT_EMAIL` env overrides so personal contact details stay out of public git.
  - Verified `37 passed` locally & on VM, live `send-digest` (`count=11`), Telegram live alerts (`alerts=11`), and `appart-scraper.service` `active` with `smtp_enabled=True` & `imap_enabled=True`.
  - Installed Antigravity CLI (`agy 1.5.25` at `~/.local/bin/agy`) and enabled `systemd` user linger (`Linger=yes`) on the VM for 24/7 phone Remote Control via `agy remote-control start`.
- **2026-12-07:** Fixed Tier 2 SendGrid click-tracking email parsing (`email_alerts.py`) + added `Daily digest sent=...` logging (`main.py`) + 2 unit tests (`39 passed`). Note: `agy` on the VM hit Google `FAILED_PRECONDITION (400): User location is not supported` due to stale GeoIP on the VM IP block; remote workflow relies on GitHub + `AGENT_HANDOFF.md` / Claude Code on VM.
- **2026-12-07 (evening):** Fixed English `CHF 1,400` comma thousands parsing (`parsing.py`), SendGrid `u<digits>` hostname `source_id` collision & sibling-cell image lookup (`email_alerts.py`), and aligned `1003, 1004, 1007, 1018` Lausanne postcodes in `config.yaml`/`models.py` for GPS-less Tier 2 emails (`41 passed`).
- **2026-12-12:** Disabled daily recap email (`schedule.daily_digest_enabled: false` in `config.yaml`, `ScheduleConfig`, and `digest_loop()` in `main.py`). Instant Telegram notifications and manual `/digest` / `send-digest` remain intact (`42 passed`). Synced to `https://github.com/Meltallian/vaud-rental-radar`.
- **2026-12-14:** Added fail-closed multi-subscriber support (`SubscriberConfig`, gitignored `private/subscribers.yaml` + `examples/subscribers.example.yaml`, SQLite `subscriber_bindings`, one-time `/start <invite_code>` onboarding via `hmac.compare_digest`, per-subscriber `ApplicantProfile` drafts, and `allow_direct_smtp` / `send_digest_email` controls). Verified `45 passed` offline.
- **2026-12-14 (afternoon):** Added 3 Vaud régie Tier 1 adapters (`bernard_nicod`, `regie_rhone`, `burnier`) enabled in `config.yaml` + hardened `parse_rent_text` for `Loyer : ... Charges : ...`, `Loyer mensuel net ... + ... forfait de charges`, and date-before-CHF sequences. Verified `47 passed` offline.

## 8. Next Steps / Backlog

- [ ] User to point free saved-search email alerts on Homegate, ImmoScout24, and Comparis to the dedicated Tier 2 inbox, then verify real-world Tier 2 email parsing on live samples.
- [ ] Renew Infomaniak VM before **2026-12-19** (or migrate to a permanent VPS using `deploy/appart-scraper.service` + `.env`).
- [x] Add additional friendly Vaud/Ouest-Lausannois régies (`bernard_nicod`, `regie_rhone`, `burnier` added 2026-12-14; Naef/Livit/Pilet & Renaud remain optional future additions).
- [ ] Future Phase 2 (SaaS): multi-user `search_profiles`, auth/OAuth + KMS secrets (`TODO(security)` in `config.py`), web dashboard.
