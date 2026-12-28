# FastApply Phase 2 (V1 — Assisted Apply, Referral Engine & Inbox Triage) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Extend the open-source FastApply Phase 1 MVP with (1) open-source CI & deferred minor polish, (2) DPDP/GDPR/UWG-compliant referral discovery & verification waterfall, (3) deliverability-safe Gmail outreach with organic ramp, company cooldowns, and `>3%` bounce breaker, (4) deterministic-then-LLM Gmail inbox polling/triage + P0–P3 Telegram/Pushover alerting, and (5) strictly local, CAPTCHA-safe assisted-apply pre-fill contracts.

**Architecture:** Extends the existing hexagonal Python 3.12 package (`src/fastapply/`) and portable SQLite CRM (`contacts`, `outreach_events`, `activity_events`, `bot_state`) with three new cohesive packages: `fastapply.referral`, `fastapply.inbox`, and `fastapply.apply`, plus `fastapply.notify.router` / `pushover`. Every external provider (Apollo, Hunter, MillionVerifier, Gmail API, Pushover, LLM triage, Playwright/Stagehand) sits behind a clean protocol with offline `--dry-run` defaults and mocked HTTP tests so contributors can run 100% of CI with zero API keys.

**Tech Stack:** Python 3.12, existing MVP dependencies (`pydantic>=2.7`, `pyyaml>=6.0`, `httpx>=0.27`, `beautifulsoup4>=4.12`, `typer>=0.12`, `sqlite3`, `zoneinfo`), stdlib `email`/`re`/`hashlib` (no heavy mandatory deps), optional extras `gmail` (`google-api-python-client`, `google-auth-oauthlib`) and `assist` (`playwright>=1.48`), GitHub Actions CI (`pytest`), `respx>=0.21`.

**Spec:** Approved FastApply Phase 1–3 Architecture Blueprint (Dec 28, 2026)

## Global Constraints

- **Git Delivery Policy:** Public open-source repo `Ishank2301/fastapply` (`main`). Every tracked file created or modified MUST be committed individually with a descriptive Conventional Commit message and pushed directly to `main` (NO squash commits, NO PR, NO secrets, NO local VM paths).
- **Zero CAPTCHA / Anti-Bot Bypass:** Never add CAPTCHA solvers, stealth plugins, proxy rotation, fingerprint spoofing, or automated final `Submit` clicks. Halt cleanly at `AWAITING_HUMAN_SUBMIT`.
- **Zero Warm-Up Pools & Zero DIY SMTP Probing:** Never implement synthetic warm-up exchanges or direct `RCPT TO`/`VRFY` socket probes. Verify emails exclusively via API (`Hunter` / `MillionVerifier`).
- **Strict Legal & Deliverability Guardrails:**
  - Block automated cold email when `country_code == "DE"` (Germany `UWG § 7`).
  - Record `source_type` provenance per contact (`self_published_github`, `company_team_page`, `hn`, `apollo`, `hunter`, `manual`) for India DPDP Act 2023 `Sec. 3(c)(ii)` and GDPR `Art. 14` compliance.
  - Hard-gate sends on `verification == "valid"` (`catch_all`/`invalid`/`unverified` are blocked from auto-send).
  - Plain-text (`text/plain`), zero tracking pixels, zero URL shorteners, max 2 links, max 2 follow-ups (`+4 bd`, `+10 bd`), instant dynamic suppression on ANY reply, bounce, OOO (`+2 bd` reschedule), opt-out, or company referral/interview.
  - Organic 4-week ramp cap (`Wk 1: 5/d`, `Wk 2: 10/d`, `Wk 3: 20/d`, `Wk 4+: min(30, cfg)`), `8–18 min` randomized jitter, max `1–2` concurrent contacts/company, rolling 7-day `>3.0%` hard-bounce circuit breaker (`n >= 15`).
- **Secret Redaction:** Every HTTP client (Apollo, Hunter, MillionVerifier, Gmail, Pushover, Telegram) MUST redact API keys, Bearer tokens, and query-string secrets from raised exceptions and logs.
- **No Unconsented Auto-Send:** Default `require_hitl_first_touch_email = true` and `require_hitl_submit = true`. Every send command supports `--dry-run`.
- **Timezones:** Store UTC ISO-8601 internally; render deadlines/windows in `Asia/Kolkata` (`IST`, `UTC+05:30`) and DST-aware recipient local timezones.

## Review Focus

1. **Germany (`DE`) UWG §7 & non-valid email dispatch:** Automated outbound MUST hard-block `country_code == "DE"`, `verification in {"catch_all", "invalid", "unverified"}`, and `do_not_contact == 1` even if a caller invokes `send_next_due()` directly. *(Tested in Tasks 2 & 3)*
2. **Post-reply / bounce-breaker race before `messages.send`:** Synchronous DB suppression check milliseconds before sending MUST cancel queued follow-ups if a human replied, a company referral landed, or rolling 7d hard bounces exceeded `3.0%` (`n >= 15`). *(Tested in Tasks 3 & 4)*
3. **API key leakage in query strings / error traces:** Apollo (`api_key`), Hunter (`api_key`), MillionVerifier (`api`), Pushover (`token`/`user`), and Gmail errors MUST NEVER leak credentials into exception strings or stdout. *(Tested in Tasks 2, 3, 5)*
4. **New-thread recruiter reply, `Fwd:` attribution, and relative OA deadline timezone conversion:** Replies lacking `In-Reply-To` must match active 90-day apps by corporate domain (agencies / `conf < 0.75` → P2 manual confirmation); `Fwd:` strips forwarder headers to attribute original `From:`; *"within 48 hours"* anchors to email `Date:` and converts accurately to `IST`. *(Tested in Task 4)*
5. **Assisted-apply escaping `allowed_domains` or touching CAPTCHA / final Submit:** Navigating outside the approved host allowlist, encountering CAPTCHA / 8-char Greenhouse email code / 2FA fields, or hitting the final Submit button MUST halt cleanly at `AWAITING_HUMAN_SUBMIT` without submitting or bypassing. *(Tested in Task 6)*

## File Structure

```text
fastapply/
├── .github/workflows/ci.yml               # GitHub Actions pytest CI (Python 3.12)
├── CONTRIBUTING.md                        # Open-source contribution guide & safety invariants
├── pyproject.toml                         # Add optional extras: gmail, assist; switch pdf -> rendercv[full]
├── README.md                              # Phase 2 commands + OAuth setup + 06:00/08:30 IST note
├── src/fastapply/
│   ├── env_loader.py                      # Safe stdlib .env loader (no overwrite of existing os.environ)
│   ├── db.py                              # Phase 2 helpers: contacts, outreach_events, activity_events, outbound_paused flag, busy_timeout, initial_state check
│   ├── models.py                          # Phase 2 models: ContactRecord, VerificationStatus, OutreachDraft, TriageEvent, UrgencyTier, HealthStatus, PrefillPlan
│   ├── pipeline/scorer.py                 # Deferred minor fix: seniority_track penalty/boost, comp_currency_floor, negation guard, case-sensitive Go
│   ├── discovery/ats_public.py            # Deferred minor fix: CompanySlug.token regex validated in models.py
│   ├── referral/
│   │   ├── __init__.py
│   │   ├── enrichment.py                  # Public-first waterfall: Apollo -> Hunter -> MillionVerifier (redacted HTTP errors, DPDP provenance)
│   │   ├── outreach.py                    # Company cooldown, DE UWG block, 4-week organic ramp, DST send windows, plain-text templates, +4/+10 bd thread follow-ups
│   │   └── gmail_sender.py                # Gmail API sender interface + synchronous pre-send suppression + >3% bounce circuit breaker
│   ├── inbox/
│   │   ├── __init__.py
│   │   ├── pre_filters.py                 # Deterministic zero-LLM filters: RFC 3834 OOO, DSN 5.x.x bounce, List-Unsubscribe noise, .ics->IST, ATS/referral URL regex, Fwd: strip
│   │   ├── triage.py                      # Thread/domain linking + pluggable TriageProvider returning strict Blueprint §6 JSON TriageEvent
│   │   └── gmail_poller.py                # 10-min historyId delta poller, OAuth canary, 6h silent-gap check, suppression sync
│   ├── notify/
│   │   ├── pushover.py                    # Pushover Emergency Priority 2 alarm client (token-redacted, dry-run safe)
│   │   └── router.py                      # P0-P3 urgency router, IST quiet hours (23:00-07:30), health alerts, Telegram action buttons
│   ├── apply/
│   │   ├── __init__.py
│   │   └── assist.py                      # Local residential guard, allowed_domains allowlist, GH/Ashby/Lever/Rippling/Keka field-map plans, CAPTCHA/Submit pause contract
│   └── cli.py                             # New commands: enrich, draft-referrals, send-queue, sync-inbox, prefill, resume-outbound, health
└── tests/
    ├── test_env_and_polish.py
    ├── test_enrichment.py
    ├── test_outreach_sender.py
    ├── test_inbox_triage.py
    ├── test_notify_router.py
    ├── test_apply_assist.py
    └── test_v1_e2e.py
```

---

### Task 1: Open-Source Polish, GitHub Actions CI & Phase 1 Deferred Minor Fixes

**Files:**
- Create: `.github/workflows/ci.yml`, `CONTRIBUTING.md`, `src/fastapply/env_loader.py`
- Modify: `pyproject.toml`, `src/fastapply/models.py`, `src/fastapply/db.py`, `src/fastapply/pipeline/scorer.py`, `src/fastapply/notify/telegram.py`, `src/fastapply/cli.py`, `README.md`
- Test: `tests/test_env_and_polish.py`

**Interfaces:**
- Produces:
  - `load_dotenv_safe(path: Path = Path(".env")) -> int` (stdlib parser skipping comments/empty lines, calling `os.environ.setdefault`, never printing values)
  - `CompanySlug.token` validator rejecting `/`, `\`, `?`, `#`, whitespace, `@`, `..`
  - `Database` now executes `PRAGMA busy_timeout = 5000;`, validates `initial_state` against `ALLOWED_TRANSITIONS` in `stage_application`, rejects naive `now_utc` in `consume_callback_token`, and preserves existing `proof_screenshot` once set (`IFNULL`/first-write-wins).
  - Phase 2 Pydantic contracts in `models.py`: `ContactRecord`, `OutreachDraft`, `TriageEvent`, `HealthStatus`, `PrefillPlan`.

- [ ] **Step 1: Write failing tests in `tests/test_env_and_polish.py`**

Assert:
- `load_dotenv_safe` loads `FOO="bar"` without overwriting an already-set `os.environ["FOO"]`
- `fastapply init` sets `.env` mode `0o600` (POSIX)
- `CompanySlug(token="../evil")` raises `ValidationError`
- `stage_application(..., initial_state="BOGUS")` raises `ValueError`
- `consume_callback_token(tok, datetime.now())` (naive datetime) raises `ValueError`
- `mark-applied` rejects a directory path (`screenshot.is_file()`)
- `score_opportunity` treats `"not unpaid"` without false knockout, avoids matching `"go"` in `"go-to-market"`, and penalizes `"Intern"` when `seniority_track == "mid_senior"` (or boosts when `"intern_new_grad"`).

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_env_and_polish.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'fastapply.env_loader'`).

- [ ] **Step 3: Implement `env_loader.py`, minor fixes in `models.py`/`db.py`/`scorer.py`/`cli.py`, `CONTRIBUTING.md`, `.github/workflows/ci.yml`, `pyproject.toml` extras (`rendercv[full]`, `gmail`, `assist`), and README `06:00` vs `08:30 IST` note**

- [ ] **Step 4: Run full test suite**

Run: `.venv/bin/pytest -v`
Expected: PASS (all existing 39 tests + new polish tests).

- [ ] **Step 5: Commit each changed file individually with clean Conventional Commit messages**

---

### Task 2: Referral Contact Enrichment & Verification Waterfall (`fastapply.referral.enrichment`)

**Files:**
- Create: `src/fastapply/referral/__init__.py`, `src/fastapply/referral/enrichment.py`
- Modify: `src/fastapply/db.py` (add `upsert_contact`, `list_contacts_for_company`, `set_contact_dnc`)
- Test: `tests/test_enrichment.py`

**Interfaces:**
- Consumes: `ContactRecord`, `Database`
- Produces:
  - `EnrichmentClient(apollo_api_key: str | None = None, hunter_api_key: str | None = None, millionverifier_api_key: str | None = None, client: httpx.Client | None = None)`
  - `verify_email(email: str) -> Literal["valid", "catch_all", "invalid", "unverified"]` (tries Hunter verifier first, then MillionVerifier; redacts API keys on error; never runs DIY SMTP sockets)
  - `enrich_company_contacts(company_domain: str, role_keywords: list[str], *, public_contacts: list[ContactRecord] | None = None, country_code: str | None = None) -> list[ContactRecord]` (public-first waterfall → Apollo Free → Hunter Domain Search → mandatory `verify_email` gate; drops `invalid`; tags `source_type` provenance; prioritizes `founder > hm > alumni > team_ic > recruiter` per company size)
  - `Database.upsert_contact(contact: ContactRecord) -> str`
  - `Database.set_contact_dnc(email: str, reason: str) -> None`

- [ ] **Step 1: Write failing tests in `tests/test_enrichment.py`**

Cover: (a) public-first short-circuit skips paid API calls when verified public contact exists, (b) Apollo → Hunter → MillionVerifier fallback with `invalid` dropped and `catch_all` preserved as non-auto-sendable, (c) **Review Focus #3:** HTTP 401/429 from Apollo/Hunter/MillionVerifier raises redacted `RuntimeError` containing ZERO API key characters, (d) `source_type` provenance stored cleanly in SQLite `contacts`, (e) `set_contact_dnc` persists `do_not_contact = 1`.

- [ ] **Step 2: Run test to verify RED**

Run: `.venv/bin/pytest tests/test_enrichment.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'fastapply.referral'`).

- [ ] **Step 3: Implement `src/fastapply/referral/enrichment.py` and DB contact helpers**

- [ ] **Step 4: Run test to verify GREEN**

Run: `.venv/bin/pytest tests/test_enrichment.py -v`
Expected: PASS.

- [ ] **Step 5: Commit each file individually**

---

### Task 3: Deliverability-Safe Outreach Drafter, Organic Ramp & Gmail Sender

**Files:**
- Create: `src/fastapply/referral/outreach.py`, `src/fastapply/referral/gmail_sender.py`
- Modify: `src/fastapply/db.py` (add `queue_outreach`, `claim_next_outreach_for_send`, `record_outreach_sent`, `suppress_outreach`, `count_outreach_sent_today`, `rolling_7d_bounce_rate`, `is_outbound_paused`, `set_outbound_paused`, `company_has_active_reply_or_interview`, `count_active_company_contacts`)
- Test: `tests/test_outreach_sender.py`

**Interfaces:**
- Consumes: `AppConfig`, `CareerLedger`, `ContactRecord`, `OutreachDraft`, `Database`
- Produces:
  - `organic_ramp_cap(warmup_start_utc: datetime, now_utc: datetime, cfg_cap: int) -> int` (`Wk 1: 5`, `Wk 2: 10`, `Wk 3: 20`, `Wk 4+: min(30, cfg_cap)`)
  - `compute_send_window_utc(country_code: str | None, now_utc: datetime) -> datetime` (DST-aware `ZoneInfo`: India `Asia/Kolkata` 09:30–11:30 / 14:30–16:30, US ET `America/New_York` 09:30–12:00, US PT `America/Los_Angeles` 09:30–12:00, UK `Europe/London` 09:00–11:30, EU `Europe/Berlin` 09:00–11:30 — skips weekends & Mon early/Fri late)
  - `draft_referral_sequence(contact: ContactRecord, ledger: CareerLedger, opp: dict, *, resume_public_url: str, warmup_start_utc: datetime, now_utc: datetime) -> list[OutreachDraft]` (strictly 60–100 words initial plain-text, `+4 bd` FU1 ≤45w, `+10 bd` FU2 breakup ≤35w, zero pixels, zero shorteners, honest `Subject:`, max 2 follow-ups, **raises `ValueError` if `country_code == "DE"` or `verification != "valid"`**)
  - `GmailSender(transport: EmailTransport | None = None)` with `send_due_outreach(db: Database, cfg: AppConfig, *, now_utc: datetime, warmup_start_utc: datetime, dry_run: bool = True, jitter_fn: Callable[[], int] | None = None) -> list[str]` — executes **synchronous pre-send invariant** (`!paused`, `!dnc`, `!company_reply`, `verification == 'valid'`, `country_code != 'DE'`, `daily_sent < organic_ramp_cap`, `bounce_rate <= 3.0%` for `n >= 15`) immediately before sending RFC 5322 plain-text message with `In-Reply-To`/`References` for follow-ups.
  - `check_oauth_mode_warning(oauth_mode: str) -> str | None` (warns about 7-day Testing refresh expiry vs `workspace_internal`).

- [ ] **Step 1: Write failing tests in `tests/test_outreach_sender.py`**

Cover:
- **Review Focus #1:** `DE` contact, `catch_all`, `invalid`, `unverified`, and `do_not_contact=1` ALL blocked from both drafting and direct `send_due_outreach`.
- Organic ramp returns `5`, `10`, `20`, `min(30, cfg_cap)` for weeks 1–4+.
- Company cooldown enforces max `2` concurrent contacts per company; positive reply or interview suppresses pending cold asks at that company.
- **Review Focus #2:** Rolling 7-day bounce rate `4/20` (`20% > 3%`, `n >= 15`) auto-sets `outbound_paused=1` and aborts send; `1/5` (`n < 15`) does NOT trip breaker.
- Plain-text formatting: zero `<img`, zero `http://bit.ly`, ≤2 links, honest Subject (no fake `Re:` on step 0; proper `In-Reply-To`/`References` on steps 1–2).
- DST-aware `compute_send_window_utc` produces valid UTC timestamps in recipient morning Tue–Thu.

- [ ] **Step 2: Run test to verify RED**

Run: `.venv/bin/pytest tests/test_outreach_sender.py -v`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement `outreach.py`, `gmail_sender.py`, and DB outreach helpers**

- [ ] **Step 4: Run test to verify GREEN**

Run: `.venv/bin/pytest tests/test_outreach_sender.py -v`
Expected: PASS.

- [ ] **Step 5: Commit each file individually**

---

### Task 4: Gmail 10-Min Delta Poller, Deterministic Pre-Filters & Structured LLM Triage

**Files:**
- Create: `src/fastapply/inbox/__init__.py`, `src/fastapply/inbox/pre_filters.py`, `src/fastapply/inbox/triage.py`, `src/fastapply/inbox/gmail_poller.py`
- Modify: `src/fastapply/db.py` (add `record_activity_event`, `find_application_by_thread_or_domain`, `reschedule_ooo_followups`)
- Test: `tests/test_inbox_triage.py`

**Interfaces:**
- Consumes: `Database`, `TriageEvent`
- Produces:
  - `RawEmailMessage` (Pydantic model: `gmail_message_id`, `thread_id`, `from_addr`, `subject`, `body_text`, `headers: dict[str, str]`, `date_utc: datetime`, `ics_text: str | None = None`, `content_type: str = "text/plain"`)
  - `strip_forwarded_headers(body_text: str, outer_from: str) -> tuple[str, str]` (extracts original sender & body on `Fwd:`)
  - `apply_deterministic_pre_filters(msg: RawEmailMessage) -> TriageEvent | None` (handles RFC 3834 `Auto-Submitted` OOO + return-date extraction, DSN `5.x.x` / `MAILER-DAEMON` hard bounce → `permanent_dnc`, `List-Unsubscribe` / bulk noise drop, `.ics` invite parser converting `TZID` → `Asia/Kolkata` + `METHOD:CANCEL` → `P0`, known ATS domains + Req ID + referral URL regex `?gh_src=`/`/refer/`/`hiring card`)
  - `extract_relative_deadline_ist(text: str, email_date_utc: datetime) -> tuple[str | None, str | None, float | None]` (handles `"within 48 hours"`, `"within 24 hours"`, `"within 72 hours"`, returning `(iso_utc, iso_ist, hours_remaining)`)
  - `triage_message(msg: RawEmailMessage, db: Database, provider: TriageProvider | None = None) -> TriageEvent` (deterministic first → thread/domain link against 90-day active apps → optional `TriageProvider` → heuristic fallback; routes `confidence < 0.75` or `is_agency == True` to `P2` manual review)
  - `sync_inbox_delta(db: Database, fetcher: GmailDeltaFetcher, *, now_utc: datetime, provider: TriageProvider | None = None) -> list[TriageEvent]` (persists `historyId` in `bot_state`, records `last_inbox_sync_utc`, triggers suppression on ANY human reply / referral link / bounce / opt-out, reschedules OOO follow-ups `+2 bd`, detects HTTP 401/`invalid_grant` for P0 canary, falls back cleanly on HTTP 404 stale `historyId`!)

- [ ] **Step 1: Write failing tests in `tests/test_inbox_triage.py`**

Cover:
- Deterministic RFC 3834 OOO extracts return date and reschedules follow-up `+2 bd`
- DSN `5.1.1` bounce marks contact `do_not_contact = 1` + suppresses follow-ups
- `List-Unsubscribe` newsletter returns `NOISE`/`P3` without invoking `TriageProvider`
- `.ics` invite converts UTC/US-TZ to `Asia/Kolkata` (`IST`); `METHOD:CANCEL` escalates to `P0`
- **Review Focus #4:** New-thread reply from `@acme.io` matches active 90d application; agency reply (`conf < 0.75`) flags P2 manual review; `Fwd:` extracts original sender; *"complete within 48 hours"* anchors to `email.date_utc` → exact `iso_ist`
- Referral URL `?gh_src=abc` suppresses pending cold outreach at that company and surfaces `APPLY_VIA_REFERRAL` (`P1`)
- `sync_inbox_delta` persists `historyId`, handles `404` stale-history resync, and marks OAuth canary failed on `401` / `invalid_grant`.

- [ ] **Step 2: Run test to verify RED**

Run: `.venv/bin/pytest tests/test_inbox_triage.py -v`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement `pre_filters.py`, `triage.py`, `gmail_poller.py`, and DB activity helpers**

- [ ] **Step 4: Run test to verify GREEN**

Run: `.venv/bin/pytest tests/test_inbox_triage.py -v`
Expected: PASS.

- [ ] **Step 5: Commit each file individually**

---

### Task 5: P0–P3 Notification Router, Pushover Emergency Alarm & Health Canaries

**Files:**
- Create: `src/fastapply/notify/pushover.py`, `src/fastapply/notify/router.py`
- Test: `tests/test_notify_router.py`

**Interfaces:**
- Consumes: `TriageEvent`, `HealthStatus`, `Database`, `TelegramClient`
- Produces:
  - `PushoverClient(app_token: str | None, user_key: str | None, client: httpx.Client | None = None)` with `send_alarm(title: str, message: str, *, priority: int = 2, retry_s: int = 300, expire_s: int = 3600) -> dict` (dry-run safe; **redacts `app_token` & `user_key` on HTTP error**)
  - `is_quiet_hours_ist(now_utc: datetime, quiet_range: list[str]) -> bool` (handles overnight wrap `23:00–07:30 IST`)
  - `evaluate_health(db: Database, *, now_utc: datetime, oauth_ok: bool, watch_expiry_utc: datetime | None = None) -> HealthStatus` (checks OAuth canary, watch TTL `<24h`, silent gap `>6h`, rolling 7d bounce `>3%` `n >= 15`)
  - `route_event(event: TriageEvent, db: Database, tg: TelegramClient, po: PushoverClient, *, now_utc: datetime, quiet_hours: list[str]) -> str` (`P0`: immediate Telegram + Pushover Priority 2 bypassing quiet hours; `P1`: immediate Telegram outside quiet hours or deferred queue during quiet hours unless `<24h` deadline; `P2`: silent batched; `P3`: digest only)

- [ ] **Step 1: Write failing tests in `tests/test_notify_router.py`**

Cover: (a) Pushover HTTP 400 redacts both `app_token` and `user_key`, (b) overnight `23:00–07:30 IST` boundary (`01:00 IST` = quiet, `08:00 IST` = active), (c) `P0` bypasses quiet hours and sends both Telegram + Pushover Priority 2, (d) `P1` with `>24h` deadline defers during quiet hours while `<24h` OA escalates, (e) `evaluate_health` fires `P0` alert on dead OAuth / watch TTL `<24h` / `>3%` bounce / `>6h` silent gap.

- [ ] **Step 2: Run test to verify RED**

Run: `.venv/bin/pytest tests/test_notify_router.py -v`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement `pushover.py` and `router.py`**

- [ ] **Step 4: Run test to verify GREEN**

Run: `.venv/bin/pytest tests/test_notify_router.py -v`
Expected: PASS.

- [ ] **Step 5: Commit each file individually**

---

### Task 6: Local Assisted-Apply Pre-Fill Engine (`fastapply.apply.assist`)

**Files:**
- Create: `src/fastapply/apply/__init__.py`, `src/fastapply/apply/assist.py`
- Test: `tests/test_apply_assist.py`

**Interfaces:**
- Consumes: `RawOpportunity`, `CareerLedger`, `PacketArtifact`, `PrefillPlan`
- Produces:
  - `is_local_residential_runtime(env: Mapping[str, str] | None = None) -> bool` (rejects known cloud/CI/datacenter flags: `CI`, `GITHUB_ACTIONS`, `FLY_APP_NAME`, `K_SERVICE`, `AWS_LAMBDA_FUNCTION_NAME`, `CODESPACES`, `FASTAPPLY_CLOUD_WORKER`)
  - `build_allowed_domains(apply_url: str, ats_platform: str) -> set[str]` (strict allowlist for canonical host + ATS static/embed origins only)
  - `build_prefill_plan(opp: dict, app_row: dict, ledger: CareerLedger) -> PrefillPlan` (deterministic CSS/label field maps for `greenhouse`, `ashby`, `lever`, `rippling`, `keka`; copies `locked_answers` verbatim; **always sets `stop_before_submit = True`** and `captcha_policy = "pause_for_human"`)
  - `should_pause_step(current_url: str, page_html: str, allowed_domains: set[str]) -> str | None` (returns pause reason on off-allowlist redirect, reCAPTCHA/Turnstile/hCaptcha/Arkose markers, 8-char Greenhouse email security code prompt, OTP/2FA input, or final Submit button!)
  - `execute_prefill_dry_run(plan: PrefillPlan) -> dict` (emits auditable step plan with zero browser launch; optional Playwright hook only invoked when `playwright` extra installed AND `is_local_residential_runtime()` is `True`).

- [ ] **Step 1: Write failing tests in `tests/test_apply_assist.py`**

Cover:
- **Review Focus #5:** off-allowlist URL, reCAPTCHA/Turnstile/hCaptcha HTML, Greenhouse 8-char security code prompt, and OTP input all return a non-null pause reason; `stop_before_submit` is always `True`.
- Cloud/CI env flags (`GITHUB_ACTIONS=true`, `K_SERVICE=x`, `FLY_APP_NAME=x`) refuse browser launch.
- `build_prefill_plan` generates tailored field mappings for all 5 ATS adapters (`greenhouse`, `ashby`, `lever`, `rippling`, `keka`) and preserves `locked_answers` verbatim.

- [ ] **Step 2: Run test to verify RED**

Run: `.venv/bin/pytest tests/test_apply_assist.py -v`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement `src/fastapply/apply/__init__.py` and `assist.py`**

- [ ] **Step 4: Run test to verify GREEN**

Run: `.venv/bin/pytest tests/test_apply_assist.py -v`
Expected: PASS.

- [ ] **Step 5: Commit each file individually**

---

### Task 7: Phase 2 CLI Commands, End-to-End Integration Test & Docs

**Files:**
- Modify: `src/fastapply/cli.py`, `README.md`
- Test: `tests/test_v1_e2e.py`

**Interfaces:**
- Produces CLI commands (all safe offline with `--dry-run`):
  - `fastapply enrich --domain DOMAIN [--company NAME] [--country CODE] [--db PATH]`
  - `fastapply draft-referrals --config PATH --ledger PATH [--db PATH] [--warmup-start ISO]`
  - `fastapply send-queue --config PATH [--db PATH] [--warmup-start ISO] [--dry-run]`
  - `fastapply sync-inbox [--db PATH] [--dry-run]`
  - `fastapply prefill APPLICATION_ID --ledger PATH [--db PATH] [--dry-run]`
  - `fastapply resume-outbound [--db PATH]`
  - `fastapply health [--db PATH]`

- [ ] **Step 1: Write failing end-to-end test in `tests/test_v1_e2e.py`**

Chain Phase 1 → Phase 2 offline: seed Opportunity + Application → enrich verified founder contact (`Apollo` mocked) + block `DE` contact → draft 3-step sequence → `send-queue --dry-run` → simulate human reply with referral link in `sync-inbox` → assert follow-ups auto-suppressed + P1 Telegram routed → simulate 4/20 hard bounces → assert `outbound_paused == 1` + `health` reports P0 → `resume-outbound` clears breaker → `prefill --dry-run` prints auditable paused plan.

- [ ] **Step 2: Run test to verify RED**

Run: `.venv/bin/pytest tests/test_v1_e2e.py -v`
Expected: FAIL (missing CLI commands).

- [ ] **Step 3: Implement new CLI commands in `cli.py` (calling `load_dotenv_safe()` at startup) and update `README.md` with Phase 2 quickstart, Google Workspace `Internal` OAuth guide, and DPDP/UWG safety checklist**

- [ ] **Step 4: Run full test suite & CLI smoke check**

Run: `.venv/bin/pytest -v && .venv/bin/fastapply --help`
Expected: PASS (100% green across all Phase 1 + Phase 2 tests).

- [ ] **Step 5: Commit each file individually & push all commits to `origin/main` (NO PR, NO squash)**

---

## Self-Review Check (Completed)

- **Spec coverage:** Phase 2 (V1) of approved blueprint §5 Pillars 3–5, §7 deliverability/compliance/notifications, §8 circuit breakers, §10 V1 exit criteria, plus Phase 1 deferred minors (`#13–#16`) and open-source CI/`CONTRIBUTING.md` — **all covered**. (Phase 3 cloud `users.watch` Pub/Sub, DMARC `quarantine → reject`, optional `Reactive Resume v6` UI, and 15-day analytics stay cleanly deferred to Phase 3.)
- **Git constraint:** Explicit global constraint requires **1 clean Conventional Commit per file pushed directly to `main`** (no squash, no PR, no secrets, no local VM paths).
- **Review Focus:** All 5 uncovered failure modes have pinned tests in Tasks 2, 3, 4, 5, and 6.
