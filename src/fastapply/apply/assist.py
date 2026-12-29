from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from fastapply.models import CareerLedger, PrefillField, PrefillPlan

_CLOUD_ENV_FLAGS = (
    "CI",
    "GITHUB_ACTIONS",
    "FLY_APP_NAME",
    "K_SERVICE",
    "AWS_LAMBDA_FUNCTION_NAME",
    "CODESPACES",
    "FASTAPPLY_CLOUD_WORKER",
    "RAILWAY_ENVIRONMENT",
    "RENDER",
    "VERCEL",
    "KUBERNETES_SERVICE_HOST",
    "DYNO",
    "GOOGLE_CLOUD_PROJECT",
)

_ATS_EXTRA_HOSTS: dict[str, set[str]] = {
    "greenhouse": {"job-boards.greenhouse.io", "boards.greenhouse.io"},
    "ashby": {"jobs.ashbyhq.com"},
    "lever": {"jobs.lever.co", "jobs.eu.lever.co"},
    "rippling": {"ats.rippling.com"},
    "keka": set(),
}

_ATS_SELECTORS: dict[str, dict[str, str]] = {
    "greenhouse": {
        "full_name": "input#first_name, input[name='first_name']",
        "email": "input#email, input[name='email']",
        "linkedin_url": "input[autocomplete='url'], input[name*='linkedin' i]",
        "github_url": "input[name*='github' i]",
        "resume": "input[type='file'][id*='resume' i], input[type='file']",
    },
    "ashby": {
        "full_name": "input[name='_systemfield_name'], input[placeholder*='name' i]",
        "email": "input[name='_systemfield_email'], input[type='email']",
        "linkedin_url": "input[placeholder*='linkedin' i]",
        "github_url": "input[placeholder*='github' i]",
        "resume": "input[type='file']",
    },
    "lever": {
        "full_name": "input[name='name']",
        "email": "input[name='email']",
        "linkedin_url": "input[name='urls[LinkedIn]']",
        "github_url": "input[name='urls[GitHub]']",
        "resume": "input[name='resume'][type='file']",
    },
    "rippling": {
        "full_name": "input[name*='name' i]",
        "email": "input[type='email']",
        "linkedin_url": "input[name*='linkedin' i]",
        "github_url": "input[name*='github' i]",
        "resume": "input[type='file']",
    },
    "keka": {
        "full_name": "input[name*='name' i]",
        "email": "input[type='email']",
        "linkedin_url": "input[name*='linkedin' i]",
        "github_url": "input[name*='github' i]",
        "resume": "input[type='file']",
    },
}

_TEXT_PAUSE_PATTERNS = (
    ("captcha_detected", re.compile(r"g-recaptcha|recaptcha/api\.js|cf-turnstile|challenges\.cloudflare\.com|hcaptcha\.com|h-captcha|arkoselabs|funcaptcha|data-sitekey", re.IGNORECASE)),
    ("email_security_code_required", re.compile(r"8[- ]character\s+security\s+code|security\s+code\s+sent\s+to\s+your\s+email", re.IGNORECASE)),
    ("otp_or_2fa_required", re.compile(r"one-time-code|enter\s+(?:the\s+)?(?:otp|verification\s+code|2fa)|\bmfa\b|two-factor|authenticator\s+code", re.IGNORECASE)),
)
_SUBMIT_LABEL_RE = re.compile(r"\b(submit|apply)\b", re.IGNORECASE)


def _safe_https_host(url: str) -> str | None:
    import ipaddress

    if not url or any(ch in url for ch in ("\\", "\t", "\r", "\n")):
        return None
    parts = urlsplit(url)
    if (
        parts.scheme.lower() != "https"
        or "@" in parts.netloc
        or parts.username is not None
        or parts.password is not None
    ):
        return None
    try:
        if parts.port not in (None, 443):
            return None
    except ValueError:
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".local"):
        return None
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    return host


def is_local_residential_runtime(env: Mapping[str, str] | None = None) -> bool:
    """Refuse browser pre-fill execution inside cloud/CI/datacenter workers (IPQS fraud protection)."""
    source = os.environ if env is None else env
    return not any(str(source.get(flag) or "").strip() for flag in _CLOUD_ENV_FLAGS)


def build_allowed_domains(
    apply_url: str, ats_platform: str, *, allow_custom_host: bool = False
) -> set[str]:
    host = _safe_https_host(apply_url)
    canonical = set(_ATS_EXTRA_HOSTS.get(ats_platform.lower(), set()))
    if canonical and not allow_custom_host:
        return canonical
    domains = set(canonical)
    if host:
        domains.add(host)
    return domains


def _has_final_submit_control(page_html: str) -> bool:
    soup = BeautifulSoup(page_html, "html.parser")
    for btn in soup.find_all("button"):
        btype = str(btn.get("type") or "").lower()
        label = btn.get_text(" ", strip=True)
        if btype in ("", "submit") and _SUBMIT_LABEL_RE.search(label):
            return True
    for inp in soup.find_all("input"):
        if str(inp.get("type") or "").lower() == "submit":
            val = str(inp.get("value") or "")
            if _SUBMIT_LABEL_RE.search(val) or not val:
                return True
    return False


def should_pause_step(
    current_url: str, page_html: str, allowed_domains: set[str]
) -> str | None:
    """Return pause reason on unsafe URL/off-allowlist redirects, CAPTCHA, email codes, OTP, or final Submit."""
    host = _safe_https_host(current_url)
    if not host or host not in {d.lower() for d in allowed_domains}:
        return f"off_allowlist_domain:{host or 'unsafe_or_non_https'}"
    html_text = page_html or ""
    for reason, pattern in _TEXT_PAUSE_PATTERNS:
        if pattern.search(html_text):
            return reason
    if _has_final_submit_control(html_text):
        return "final_submit_control_detected"
    return None


def build_prefill_plan(
    opp: dict[str, Any],
    app_row: dict[str, Any],
    ledger: CareerLedger,
) -> PrefillPlan:
    ats = str(opp.get("ats_platform") or "greenhouse").lower()
    apply_url = str(opp.get("apply_url") or "")
    selectors = _ATS_SELECTORS.get(ats, _ATS_SELECTORS["greenhouse"])
    fields: list[PrefillField] = [
        PrefillField(label="full_name", selector=selectors["full_name"], value=ledger.full_name),
        PrefillField(label="email", selector=selectors["email"], value=ledger.email),
    ]
    if ledger.linkedin_url:
        fields.append(PrefillField(label="linkedin_url", selector=selectors["linkedin_url"], value=ledger.linkedin_url))
    if ledger.github_url:
        fields.append(PrefillField(label="github_url", selector=selectors["github_url"], value=ledger.github_url))
    if app_row.get("resume_pdf_path"):
        fields.append(PrefillField(label="resume_pdf", selector=selectors["resume"], value=str(app_row["resume_pdf_path"])))

    for key, val in ledger.locked_answers.model_dump().items():
        fields.append(
            PrefillField(label=key, selector=f"label:has-text('{key}')", value=str(val), locked=True)
        )

    return PrefillPlan(
        application_id=str(app_row["id"]),
        ats_platform=ats,
        apply_url=apply_url,
        allowed_domains=sorted(build_allowed_domains(apply_url, ats)),
        fields=fields,
        stop_before_submit=True,
        captcha_policy="pause_for_human",
    )


def execute_prefill_dry_run(plan: PrefillPlan) -> dict[str, Any]:
    return {
        "mode": "dry_run",
        "application_id": plan.application_id,
        "ats_platform": plan.ats_platform,
        "apply_url": plan.apply_url,
        "allowed_domains": plan.allowed_domains,
        "field_count": len(plan.fields),
        "stops_before_submit": plan.stop_before_submit,
        "captcha_policy": plan.captcha_policy,
    }
