# FastApply Phase 3 (V2 — Live Adapters, Pub/Sub, DMARC & Conversion Analytics) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (Native inline execution + fresh independent whole-branch review at the end).

**Goal:** Complete Phase 3 (V2) of the FastApply blueprint: (1) fix all Phase 2 deferred minors & harden GitHub Actions CI, (2) add lazy-imported live Gmail API send/delta/watch adapters and a Cloud Pub/Sub push webhook processor, (3) add quiet-hours notification flushing and a 15-day conversion analytics loop, (4) add a safe DMARC `rua` XML/gzip report parser integrated with health checks, and (5) add a strictly local, route-allowlisted Playwright pre-fill driver plus a `Reactive Resume v6` JSON exporter.

**Architecture:** Builds cleanly on `src/fastapply/` with zero new mandatory dependencies (Google APIs and Playwright remain lazy-imported optional extras `gmail` and `assist`, so CI and contributor setups run 100% offline with zero secrets). Adds `src/fastapply/inbox/gmail_live.py`, `src/fastapply/inbox/pubsub.py`, `src/fastapply/analytics.py`, `src/fastapply/referral/dmarc.py`, `src/fastapply/apply/playwright_driver.py`, and `src/fastapply/tailor/reactive_export.py`.

**Tech Stack:** Python 3.12, existing MVP/V1 dependencies (`pydantic`, `pyyaml`, `httpx`, `beautifulsoup4`, `typer`, `sqlite3`, `zoneinfo`, stdlib `xml.etree.ElementTree`, `gzip`, `base64`, `email`, `json`), optional `gmail` (`google-api-python-client`, `google-auth-oauthlib`) and `assist` (`playwright>=1.48`), `pytest`, `respx`.

**Spec:** Approved FastApply Phase 1–3 Architecture Blueprint (Dec 28, 2026)

## Global Constraints

- **Git Delivery Policy:** Commit every modified/created file individually with a clean Conventional Commit message directly on `main` (NO squash, NO PR, NO secrets, NO local VM paths).
- **Zero CAPTCHA / Anti-Bot Bypass:** Live Playwright driver MUST halt on any off-allowlist request, CAPTCHA, 8-char email security code, OTP/MFA, or final `Submit` control, and refuse execution inside cloud/CI/datacenter runtimes.
- **Zero XML Bomb / Path Traversal Risk:** DMARC `.xml` / `.xml.gz` parser MUST enforce decompressed byte cap (2 MB), reject `<!DOCTYPE` / `<!ENTITY` declarations (XXE protection), and handle malformed reports cleanly without crashing.
- **Pub/Sub Auth & Rate Safety:** Verify push envelope `email` matches `gmail-api-push@system.gserviceaccount.com` (when OIDC claim dict provided) and deduplicate monotonic `historyId` <= current stored cursor before calling `sync_inbox_delta` (Gmail emits at most 1 push/sec/user).
- **Secret Redaction & Permission Hygiene:** `.env` created atomically with `os.open(..., 0o600)`; CI sets `permissions: contents: read`; never log OAuth credentials or API keys.

## Review Focus

1. **XXE / gzip bomb in untrusted DMARC `rua` XML reports:** `.xml.gz` expanding beyond 2 MB or containing `<!DOCTYPE` / `<!ENTITY` MUST raise `ValueError` safely without exhausting RAM or disclosing local files. *(Tested in Task 4)*
2. **Stale/duplicate or unauthorized Pub/Sub push notifications:** Push with `historyId <= stored_history_id` must ACK cleanly as no-op without calling Gmail API; unverified/wrong service-account claim must reject (`403` / `rejected`). *(Tested in Task 2)*
3. **Playwright driver navigating off-allowlist or touching final Submit:** Both route interception AND pre-step HTML check must block non-HTTPS, backslash/userinfo URLs, off-allowlist hosts, CAPTCHAs, email codes, OTP/MFA, and final `Submit` controls — and refuse cloud/CI runtimes. *(Tested in Task 5)*
4. **Deferred notification flush double-send & quiet-hours gating:** `flush_deferred_notifications` must refuse to send during quiet hours (unless `force=True`), mark `flushed_at` atomically so re-running never double-sends, and respect Telegram dry-run. *(Tested in Task 3)*
5. **Zero-division / missing dates in 15-day analytics & `Reactive Resume` export privacy:** Empty DB or zero replies must yield clean `0.0%` rates without `ZeroDivisionError`; `Reactive Resume` export must omit `locked_answers` (CTC, notice period, visa status) and `prohibited_claims`. *(Tested in Tasks 3 & 5)*

---

### Task 1: Phase 2 Deferred Minor Fixes & CI Hardening
- Files: `.github/workflows/ci.yml`, `src/fastapply/models.py`, `src/fastapply/env_loader.py`, `src/fastapply/referral/outreach.py`, `src/fastapply/referral/enrichment.py`, `src/fastapply/pipeline/scorer.py`, `src/fastapply/notify/pushover.py`, `src/fastapply/notify/router.py`, `src/fastapply/apply/assist.py`, `src/fastapply/cli.py`, `tests/test_phase2_minors.py`
- Fixes: `CompanySlug.token` `fullmatch`, `env_loader` key regex, `outreach` wire `_sanitize_subject` + drop hardcoded `"India"` + word-cap guard, `enrichment` non-JSON 200 guard + `public_contacts` domain match, `scorer` clause-local negation + `comp_currency_floor` check, `pushover` `expire >= retry`, `router` never-synced health warning, `assist` extra cloud env flags, `cli` atomic `os.open(..., 0o600)` for `.env`, CI `permissions: contents: read`.

### Task 2: Live Gmail API Adapters (`gmail` Extra) & Pub/Sub Push Processor
- Files: `src/fastapply/inbox/gmail_live.py`, `src/fastapply/inbox/pubsub.py`, `tests/test_gmail_live_pubsub.py`
- Interfaces:
  - `parse_gmail_api_message(payload: dict) -> RawEmailMessage` (extracts headers, base64url text/plain body, `.ics` attachment, RFC 2822 Date)
  - `GmailLiveFetcher(service, user_id="me")` implementing `GmailDeltaFetcher` (uses `history.list` with pagination; raises `status_code=404` / bounded 7d `messages.list` fallback)
  - `GmailLiveTransport(service, sender_email, user_id="me")` implementing `EmailTransport` (base64url RFC 5322 plain-text MIME)
  - `renew_gmail_watch(service, db, *, topic_name: str, user_id="me") -> str` (stores `watch_expiry_utc` from epoch ms)
  - `handle_pubsub_push(body: dict, db, fetcher, *, now_utc, claimed_email: str | None = None, verify_sender: bool = True, provider=None, trusted_self_emails=None) -> dict`

### Task 3: Deferred Notification Flusher & 15-Day Conversion Analytics Loop
- Files: `src/fastapply/db.py` (`mark_notification_flushed`, `analytics_rows`), `src/fastapply/notify/router.py` (`flush_deferred_notifications`), `src/fastapply/analytics.py` (`compute_conversion_report`, `format_analytics_markdown`), `tests/test_analytics_and_flush.py`
- Computes 15-day (configurable) funnel metrics by `ats_platform`, `channel_tier`, `timing_strategy`, referral-vs-cold, plus actionable re-targeting recommendations (e.g., Easy Apply low ROI warning, winning ATS double-down).

### Task 4: Safe DMARC `rua` XML/Gzip Report Analyzer
- Files: `src/fastapply/referral/dmarc.py`, `src/fastapply/notify/router.py` (optional `dmarc_fail_rate` alert in `evaluate_health`), `tests/test_dmarc.py`
- Safely parses `.xml` and `.xml.gz` (2 MB decompressed limit, rejects `<!DOCTYPE`/`<!ENTITY`), summarizes `total_messages`, `dkim_pass`, `spf_pass`, `aligned_pass`, `fail_sources`, and recommends `p=none -> quarantine -> reject` policy stage.

### Task 5: Live Local Playwright Pre-Fill Driver & `Reactive Resume v6` Exporter
- Files: `src/fastapply/apply/playwright_driver.py`, `src/fastapply/tailor/reactive_export.py`, `tests/test_playwright_and_export.py`
- `execute_prefill_playwright(plan: PrefillPlan, *, browser_launcher=None, screenshot_path: Path | None = None) -> dict`: refuses cloud/CI runtime, validates HTTPS allowlist, intercepts off-allowlist route requests, halts cleanly at `should_pause_step()`, NEVER clicks Submit, supports full unit testing via fake `browser_launcher`!
- `export_reactive_resume_json(ledger: CareerLedger) -> dict`: exports clean JSON Resume / Reactive Resume v6-compatible structure **explicitly excluding** `locked_answers` and `prohibited_claims`.

### Task 6: Phase 3 CLI Commands, V2 E2E Test & README Update
- Files: `src/fastapply/cli.py`, `README.md`, `tests/test_v2_e2e.py`
- Adds `flush-notifications`, `analytics`, `dmarc-check`, `export-reactive`, `renew-watch`.
- Full test suite green → fresh whole-branch code review → single TDD fix pass → per-file commits → push directly to `origin/main` (NO squash, NO PR).
