# FastApply (Phase 1 MVP — Zero-Risk Core)

Local-first, human-in-the-loop job discovery, cross-portal deduplication, 100-point scoring, prompt-injection sanitization, zero-token fact-linted resume/outreach packet generation (`RenderCV` / Typst), SQLite CRM/state machine, and Telegram morning digest (`08:30 IST`).

> **Safety Invariants:** No CAPTCHA solvers, no stealth browsers, no `li_at` cookies, no LinkedIn/Naukri/Glassdoor/Indeed scrapers, no automated `POST` application submissions, and zero hallucinated resume facts.

## Quickstart

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
# Optional PDF compilation via RenderCV (Typst):
# .venv/bin/pip install -e ".[pdf]"

.venv/bin/fastapply init
```

1. Edit `data/career_ledger.yaml` with your real verified career facts, skills, and locked answers (`notice_period_days`, `current_ctc_lpa`, `expected_ctc_lpa`, visa/relocation).
2. Edit `config/fastapply_config.yaml` (`seniority_track`, `target_roles`, keywords, `portal_email`, `resume_public_url`).
3. Add target employer ATS tokens in `config/company_slugs.yaml` (`enabled: true`). Supported Phase 1 keyless platforms: `greenhouse`, `ashby`, `lever` (US→EU fallback), `rippling`, `workable`, `keka`.
4. *(Optional)* Create a Telegram bot via `@BotFather`, send `/start`, and export `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in `.env` (never commit `.env`).

## Daily Commands

```bash
# Dry-run without Telegram network sends or PDF binary:
.venv/bin/fastapply run-daily --dry-run --no-pdf

# Live morning run (writes packets/ and sends Telegram digest + Approve/Skip cards):
.venv/bin/fastapply run-daily

# Long-poll Telegram for 1-tap Approve/Skip callbacks:
.venv/bin/fastapply poll-bot

# Record immutable confirmation screenshot after submitting locally in your real browser:
.venv/bin/fastapply mark-applied <APPLICATION_ID> --screenshot ./screenshots/acme.png

# Inspect funnel stats:
.venv/bin/fastapply stats
```

## Example `cron` Schedule (IST)

```cron
CRON_TZ=Asia/Kolkata
0 6 * * * cd /path/to/fastapply && .venv/bin/fastapply run-daily >> data/cron.log 2>&1
```

*(Ensure `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are exported in your environment or loaded before invocation.)*

## Testing

```bash
.venv/bin/pytest -v
```

## Phase 1 Exit Criteria (from Approved Blueprint §10)

- ≥100 deduplicated fresh roles scored across seeded Tier 1–2 sources.
- `0` fabricated claims across 20 generated resume/note packets (enforced by zero-token fact linter).
- Reliable morning digest arriving on Telegram (`08:30 IST`).
- ≥10 real Tier 1/2 applications submitted manually with confirmation screenshots stored via `mark-applied`.

*(Phase 2 adds Google Workspace `Internal` OAuth, local Stagehand v4 browser-assist pre-fill, Apollo/Hunter/MillionVerifier referral outreach, and 10m Gmail triage. Phase 3 adds 24/7 Pub/Sub + conversion analytics.)*
