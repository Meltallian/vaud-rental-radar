# Frank (`appart_scraper`)

Modular, CHF 0/month deterministic Swiss rental apartment aggregator and Telegram/Email alert bot focused on **Renens & Ouest lausannois (Vaud)**.

> For coding agents and maintainers: see [`AGENT_HANDOFF.md`](AGENT_HANDOFF.md) and [`AGENTS.md`](AGENTS.md) for the live architecture trace, solved pitfalls, and deployment workflow.

## Architecture

- **Tier 1 (Direct, CHF 0):**
  - `flatfox`: Flatfox public pin & listing JSON API
  - `immobilier_ch`: `immobilier.ch` commune pages + candidate detail enrichment
  - `cogestim`: Cogestim embedded JSON map + candidate detail page (extracts net, charges, brut CC)
  - `regie_braun`: Régie Braun HTML cards + candidate detail enrichment
- **Tier 2 (CHF 0 email trick):**
  - `email_alerts`: Optional IMAP-over-TLS ingestion of free saved-search alerts from Homegate, ImmoScout24, and Comparis (automatically skipped when IMAP is not configured)
- **Tier 3 (Stub):**
  - Clean `SourceAdapter` protocol (`tier=3`) for future extensions
- **Deterministic Domain Core:**
  - Strict CHF/rooms/m² parsing, French/English lease classification (`standard`, `reprise_de_bail`, rejecting `colocation`, `sous_location`, `temporary`; `meublé` allowed & tagged), zone/radius filtering, cross-source deduplication, SQLite WAL storage with parameterized queries.
- **Notifications & 1-Click Flow:**
  - Instant Telegram alert with photo, price breakdown (`charges comprises` or `charges_unknown` warning), inline link, customized French visit-request draft button, and `[Approuver & Envoyer]` confirmation flow when `contact_email` + SMTP are available.
  - Daily HTML/text digest via SMTP TLS (currently disabled via `schedule.daily_digest_enabled: false` in `config.yaml`; Telegram real-time alerts remain active).

## Local Setup

```bash
uv venv
uv pip install -e ".[dev]"
cp .env.example .env  # fill TELEGRAM_BOT_TOKEN, etc.
.venv/bin/pytest -v
.venv/bin/appart-scraper scan-once --dry-run
```

## CLI Commands

- `appart-scraper run`: Starts Telegram long-polling bot + 15-minute periodic scanner + daily digest scheduler
- `appart-scraper scan-once [--dry-run]`: Runs all enabled adapters once and prints summary
- `appart-scraper send-digest [--dry-run]`: Sends/previews the daily digest for the last 24h matches

## Cross-Machine Sync (VM <-> Local)

GitHub repository: `https://github.com/Meltallian/vaud-rental-radar` (VM folder `~/appart_scraper` is deployed without `.git`; sync via `rsync` or clone from GitHub):

```bash
rsync -avz -e "ssh -o BatchMode=yes" \
  --exclude .venv --exclude .git --exclude *.db* --exclude .env \
  --exclude data/ --exclude __pycache__ --exclude .pytest_cache \
  ubuntu@200.234.120.139:~/appart_scraper/ ./appart_scraper/
```
