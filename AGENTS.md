# Agent Instructions

1. **Read `AGENT_HANDOFF.md` first** before inspecting or changing code — it documents the live architecture, solved scraping pitfalls, deployment workflow, and active invariants.
2. **Keep `AGENT_HANDOFF.md` up to date** at the end of every meaningful change (new source adapters, parser/filter fixes, schema migrations, config changes, test count updates, or deployment changes).
3. **Public repository security rule:** This repository is public (`vaud-rental-radar`). **NEVER** commit `.env`, bot tokens, passwords, Telegram chat IDs, server IPs, phone numbers, or personal email addresses. Keep all personal/runtime values strictly in `.env` (`0600`) on the host/VM.
4. **Testing rule:** All network-facing changes must include offline unit tests using fixtures/`respx`. Never run tests against live portals in `pytest`.
