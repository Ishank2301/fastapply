# Contributing to FastApply

Thanks for contributing to **FastApply**! To keep this tool safe, trustworthy, and compliant for job seekers worldwide, all PRs must preserve these non-negotiable invariants:

## Safety & Compliance Guardrails
1. **No CAPTCHA / Anti-Bot Bypass:** Do not add CAPTCHA solvers, stealth browser patches, proxy-evasion rings, fingerprint spoofing, or automated final `Submit` clicks.
2. **No Walled-Garden Scraping or Credential Storage:** Do not add LinkedIn (`li_at`), Naukri, Glassdoor, or Indeed scrapers/bots. Only consume official public APIs, RSS feeds, or user-provided alerts.
3. **Zero Resume Fabrication:** All resume/note generation MUST pass the deterministic zero-token fact linter (`src/fastapply/tailor/fact_linter.py`). Locked candidate answers (`work_auth_india`, `requires_us_sponsorship`, `notice_period_days`, CTC) must remain immutable.
4. **No Warm-Up Pools or DIY SMTP Probing:** Never implement synthetic warm-up exchanges or direct `RCPT TO`/`VRFY` probing.
5. **Legal Defaults:** Preserve Germany `UWG §7` cold-email gating (`country_code == "DE"`), DPDP Act `source_type` provenance tracking, and instant suppression on reply/bounce/opt-out.
6. **Secret Hygiene:** Redact API keys, Bearer tokens, and URL-embedded tokens from all exceptions and logs.

## Development Workflow
```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -v
```

- Write failing tests first (TDD) for new features and bug fixes.
- Keep commits small, focused, and written with Conventional Commits (`feat:`, `fix:`, `test:`, `docs:`, `chore:`).
- Ensure zero secrets, `.env` files, or personal career data are committed.
