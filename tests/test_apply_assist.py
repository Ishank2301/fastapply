from __future__ import annotations

from pathlib import Path

import pytest

from fastapply.apply.assist import (
    build_allowed_domains,
    build_prefill_plan,
    execute_prefill_dry_run,
    is_local_residential_runtime,
    should_pause_step,
)
from fastapply.config import load_ledger


def test_local_residential_guard_blocks_cloud_and_ci():
    assert is_local_residential_runtime({}) is True
    for flag in ("CI", "GITHUB_ACTIONS", "FLY_APP_NAME", "K_SERVICE", "AWS_LAMBDA_FUNCTION_NAME", "CODESPACES", "FASTAPPLY_CLOUD_WORKER"):
        assert is_local_residential_runtime({flag: "true"}) is False


def test_should_pause_on_off_allowlist_captcha_email_code_otp_and_submit():
    allowed = build_allowed_domains("https://job-boards.greenhouse.io/acme/jobs/1", "greenhouse")
    assert should_pause_step("https://job-boards.greenhouse.io/acme/jobs/1", "<input name='first_name'>", allowed) is None
    assert "off_allowlist" in (should_pause_step("https://evil.example/phish", "<p>hi</p>", allowed) or "")
    assert "captcha" in (should_pause_step("https://job-boards.greenhouse.io/acme/jobs/1", "<div class='g-recaptcha'></div>", allowed) or "").lower()
    assert "captcha" in (should_pause_step("https://job-boards.greenhouse.io/acme/jobs/1", "<div class='cf-turnstile'></div>", allowed) or "").lower()
    assert "captcha" in (should_pause_step("https://job-boards.greenhouse.io/acme/jobs/1", "<iframe src='https://hcaptcha.com/x'></iframe>", allowed) or "").lower()
    assert "security_code" in (should_pause_step("https://job-boards.greenhouse.io/acme/jobs/1", "<p>Enter the 8-character security code sent to your email</p>", allowed) or "")
    assert "otp" in (should_pause_step("https://job-boards.greenhouse.io/acme/jobs/1", "<input autocomplete='one-time-code'>", allowed) or "").lower()
    assert "submit" in (should_pause_step("https://job-boards.greenhouse.io/acme/jobs/1", "<button type='submit'>Submit Application</button>", allowed) or "").lower()


@pytest.mark.parametrize("ats,url", [
    ("greenhouse", "https://job-boards.greenhouse.io/acme/jobs/1"),
    ("ashby", "https://jobs.ashbyhq.com/nova/1"),
    ("lever", "https://jobs.lever.co/lev/1"),
    ("rippling", "https://ats.rippling.com/rip/jobs/1"),
    ("keka", "https://acme.keka.com/careers/jobdetails/1"),
])
def test_build_prefill_plan_for_all_5_ats_platforms(ats: str, url: str):
    ledger = load_ledger(Path("data/career_ledger.example.yaml"))
    opp = {"ats_platform": ats, "apply_url": url, "company_name": "Acme", "title": "SWE"}
    app_row = {"id": "app-1", "resume_pdf_path": "/tmp/resume.pdf"}
    plan = build_prefill_plan(opp, app_row, ledger)
    assert plan.stop_before_submit is True
    assert plan.captcha_policy == "pause_for_human"
    assert any(f.value == ledger.email for f in plan.fields)
    assert any(f.locked and f.label == "notice_period_days" and f.value == "30" for f in plan.fields)
    dry = execute_prefill_dry_run(plan)
    assert dry["mode"] == "dry_run"
    assert dry["stops_before_submit"] is True
