# FastApply (Phase 1 MVP + Phase 2 V1 + Phase 3 V2)

Local-first, human-in-the-loop job discovery, cross-portal deduplication, 100-point scoring, prompt-injection sanitization, zero-token fact-linted resume/outreach packet generation (`RenderCV` / Typst + `Reactive Resume v6` JSON export), DPDP/GDPR/UWG-compliant referral engine, live Gmail API & Cloud Pub/Sub delta triage, DMARC `rua` report analysis, quiet-hours Telegram + Pushover alerting, 15-day conversion analytics, local route-allowlisted Playwright pre-fill, and SQLite CRM.

> **Safety Invariants:** No CAPTCHA solvers, no stealth browsers, no `li_at` cookies, no LinkedIn/Naukri/Glassdoor/Indeed scrapers, no warm-up pools, no DIY SMTP probing, no automated `POST` application submissions, and zero hallucinated resume facts.

## Quickstart

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
# Optional extras:
# .venv/bin/pip install -e ".[pdf]"     # rendercv[full] Typst PDF compilation
# .venv/bin/pip install -e ".[gmail]"   # Google API OAuth libraries (live Gmail & watch)
# .venv/bin/pip install -e ".[assist]"  # Local residential Playwright pre-fill

.venv/bin/fastapply init
```

1. Edit `data/career_ledger.yaml` with your real verified career facts, skills, and locked answers (`notice_period_days`, `current_ctc_lpa`, `expected_ctc_lpa`, visa/relocation).
2. Edit `config/fastapply_config.yaml` (`seniority_track`, `target_roles`, keywords, `portal_email`, `resume_public_url`).
3. Add target employer ATS tokens in `config/company_slugs.yaml` (`enabled: true`). Supported keyless platforms: `greenhouse`, `ashby`, `lever` (US→EU fallback), `rippling`, `workable`, `keka`.
4. Add keys to `.env` (created atomically with mode `0600`, auto-loaded on CLI startup, never committed): `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, optional `APOLLO_API_KEY`, `HUNTER_API_KEY`, `MILLIONVERIFIER_API_KEY`, `PUSHOVER_APP_TOKEN`, `PUSHOVER_USER_KEY`, `GOOGLE_CLIENT_SECRETS`, `GOOGLE_TOKEN_PATH`, `GMAIL_PUBSUB_TOPIC`.

## Daily Commands

```bash
# Phase 1 — Discovery, tailoring & HITL digest
.venv/bin/fastapply run-daily --dry-run --no-pdf
.venv/bin/fastapply run-daily
.venv/bin/fastapply poll-bot
.venv/bin/fastapply mark-applied <APPLICATION_ID> --screenshot ./screenshots/acme.png
.venv/bin/fastapply stats

# Phase 2 — Referral enrichment, deliverability-safe outreach, inbox triage & local pre-fill
.venv/bin/fastapply enrich --domain nova.ai --country IN
.venv/bin/fastapply draft-referrals
.venv/bin/fastapply send-queue --warmup-start 2026-12-28T00:00:00Z --dry-run
.venv/bin/fastapply sync-inbox --dry-run
.venv/bin/fastapply prefill <APPLICATION_ID> --dry-run
.venv/bin/fastapply health
.venv/bin/fastapply resume-outbound

# Phase 3 — Live adapters, deferred alerts, DMARC, analytics & Reactive Resume v6 export
.venv/bin/fastapply flush-notifications --dry-run
.venv/bin/fastapply analytics --days 15 --out data/report_15d.md
.venv/bin/fastapply dmarc-check ./dmarc_report.xml.gz
.venv/bin/fastapply export-reactive --out data/reactive_resume_v6.json
.venv/bin/fastapply renew-watch --topic projects/<PROJECT>/topics/<TOPIC>
```

## Google OAuth Note (2025–2026)

- **Recommended:** Custom personal domain on **Google Workspace India** configured as an **`Internal` OAuth app** (zero 7-day token expiry, zero CASA security audit, clean sender trust).
- **Personal `@gmail.com` fallback:** External app set to **In Production** (avoid `Testing` mode's 7-day refresh-token expiry).

## Example `cron` Schedule (IST)

`run-daily` dispatches the Telegram digest immediately when executed, so schedule at `08:30 IST` (or run discovery silently earlier):

```cron
CRON_TZ=Asia/Kolkata
30 8 * * * cd /path/to/fastapply && .venv/bin/fastapply run-daily >> data/cron.log 2>&1
35 7 * * * cd /path/to/fastapply && .venv/bin/fastapply flush-notifications >> data/cron.log 2>&1
```

## Testing

```bash
.venv/bin/pytest -v
```

## Phase Status

- **Phase 1 (MVP):** Complete — zero-token discovery, dedup, scoring, sanitizer, fact linter, packet export, SQLite CRM, Telegram HITL.
- **Phase 2 (V1):** Complete — CI, `CONTRIBUTING.md`, Apollo/Hunter/MillionVerifier waterfall, Germany `UWG §7` block, organic ramp + bounce breaker, deterministic-first Gmail triage, Pushover P0 alarms, local CAPTCHA-pausing pre-fill plans.
- **Phase 3 (V2):** Complete — lazy-imported live Gmail API send/delta/watch adapters, Cloud Pub/Sub push handler with sender check and monotonic `historyId` dedupe, atomic quiet-hours notification flusher, 15-day conversion analytics loop, XXE/bomb-safe DMARC `rua` XML/gzip analyzer, local route-allowlisted Playwright driver, and privacy-filtered `Reactive Resume v6` exporter.
