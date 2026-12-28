from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapply.models import CareerLedger, ContactRecord, OutreachDraft

_COUNTRY_TZ = {
    "IN": ("Asia/Kolkata", 9, 30),
    "US": ("America/New_York", 9, 30),
    "US-W": ("America/Los_Angeles", 9, 30),
    "CA": ("America/Toronto", 9, 30),
    "GB": ("Europe/London", 9, 0),
    "UK": ("Europe/London", 9, 0),
    "EU": ("Europe/Berlin", 9, 0),
    "SG": ("Asia/Singapore", 9, 30),
}
_URL_SHORTENERS = ("bit.ly", "tinyurl.com", "t.co/", "ow.ly", "rb.gy")


def organic_ramp_cap(
    warmup_start_utc: datetime, now_utc: datetime, cfg_cap: int
) -> int:
    """Enforce safe 4-week organic ramp (no third-party warm-up pools)."""
    days = max(0, (now_utc - warmup_start_utc).days)
    if days < 7:
        return min(5, cfg_cap)
    if days < 14:
        return min(10, cfg_cap)
    if days < 21:
        return min(20, cfg_cap)
    return min(30, cfg_cap)


def _add_business_days(dt: datetime, business_days: int) -> datetime:
    cur = dt
    remaining = business_days
    while remaining > 0:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            remaining -= 1
    return cur


def compute_send_window_utc(country_code: str | None, now_utc: datetime) -> datetime:
    """Schedule in recipient's local morning Tue-Thu (DST-aware via ZoneInfo)."""
    tz_name, hour, minute = _COUNTRY_TZ.get((country_code or "IN").upper(), ("Asia/Kolkata", 9, 30))
    tz = ZoneInfo(tz_name)
    local = now_utc.astimezone(tz)
    candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= local:
        candidate += timedelta(days=1)
    # Prefer Tue-Thu (1, 2, 3) to avoid Mon morning triage and Fri afternoon drop-off.
    while candidate.weekday() not in (1, 2, 3):
        candidate += timedelta(days=1)
    return candidate.astimezone(timezone.utc)


def _is_germany(country_code: str | None, email: str) -> bool:
    cc = (country_code or "").strip().upper()
    return cc in ("DE", "DEU") or email.strip().lower().endswith(".de")


def _sanitize_plain(text: str) -> str:
    cleaned = re.sub(r"<[^>]+>", "", text)
    for bad in _URL_SHORTENERS:
        if bad in cleaned.lower():
            raise ValueError(f"URL shortener forbidden in outreach email: {bad}")
    return cleaned.strip()


def _sanitize_subject(text: str) -> str:
    return re.sub(r"[\r\n\t]+", " ", _sanitize_plain(text)).strip()


def _validate_contact_sendable(contact: ContactRecord) -> None:
    if _is_germany(contact.country_code, contact.email):
        raise ValueError("Blocked: automated cold email to Germany (DE) violates UWG § 7.")
    if contact.do_not_contact:
        raise ValueError(f"Blocked: contact {contact.email} is on permanent DNC list.")
    if contact.verification != "valid":
        raise ValueError(
            f"Blocked: contact {contact.email} verification is '{contact.verification}' (requires 'valid')."
        )


def draft_referral_sequence(
    contact: ContactRecord,
    ledger: CareerLedger,
    opp: dict,
    *,
    resume_public_url: str,
    now_utc: datetime,
) -> list[OutreachDraft]:
    """Draft concise plain-text 60-100w initial email + max 2 follow-ups (+4 bd, +10 bd)."""
    _validate_contact_sendable(contact)

    first_name = contact.full_name.split()[0] if contact.full_name.strip() else "there"
    company = str(opp.get("company_name") or contact.company_domain)
    title = str(opp.get("title") or "Software Engineer")
    req_id = str(opp.get("external_req_id") or "").strip()
    req_ref = f" (#{req_id})" if req_id else ""
    highlight = (
        ledger.experiences[0].highlights[0]
        if ledger.experiences and ledger.experiences[0].highlights
        else ledger.summary
    )
    timing = str(opp.get("timing_strategy") or "apply_plus_note")
    city = ledger.location.split(",")[0].strip()

    if contact.role_persona == "founder":
        subject = f"{title}{req_ref} — relevant shipped work"
        body0 = (
            f"Hi {first_name},\n\n"
            f"I saw {company} is hiring a {title}{req_ref}.\n\n"
            f"Relevant proof: {highlight}\n\n"
            f"Open to a brief 10-minute chat this week?\n\n"
            f"Resume: {resume_public_url}\n"
            f"Best,\n{ledger.full_name} ({city}, India)"
        )
    elif timing == "referral_first":
        subject = f"Quick question on {title}{req_ref}"
        body0 = (
            f"Hi {first_name},\n\n"
            f"I am exploring the {title}{req_ref} role at {company}. "
            f"Quick snapshot: {highlight}\n\n"
            f"I haven't applied yet so I don't lock out a referral. "
            f"If my background fits, would you be comfortable referring me? Happy to send a 2-line blurb.\n\n"
            f"Resume: {resume_public_url}\n"
            f"Thanks either way,\n{ledger.full_name}"
        )
    else:
        subject = f"Application for {title}{req_ref} — quick note"
        body0 = (
            f"Hi {first_name},\n\n"
            f"I applied for {title}{req_ref} at {company} and wanted to share one concrete proof point: {highlight}\n\n"
            f"I am based in {ledger.location}. Resume: {resume_public_url}\n\n"
            f"Happy to share more context if helpful — let me know if you prefer I not follow up.\n"
            f"Best,\n{ledger.full_name}"
        )

    # Never fake "Re:" on initial touch.
    subject = re.sub(r"^(?:re|fwd)\s*:\s*", "", subject.strip(), flags=re.IGNORECASE)
    fu1_body = (
        f"Hi {first_name},\n\n"
        f"Following up once on the {title}{req_ref} role — happy to share a concise 2-line summary "
        f"or repository link if you'd like quick context.\n\n"
        f"Thanks,\n{ledger.full_name}"
    )
    fu2_body = (
        f"Hi {first_name},\n\n"
        f"Closing the loop so I don't crowd your inbox. Appreciate your time — "
        f"reply anytime if you'd prefer I not reach out again.\n\n"
        f"Best,\n{ledger.full_name}"
    )

    t0 = compute_send_window_utc(contact.country_code, now_utc)
    t1 = _add_business_days(t0, 4)
    t2 = _add_business_days(t0, 10)
    app_id = str(opp.get("id")) if opp.get("id") else None

    return [
        OutreachDraft(
            application_id=app_id,
            contact_email=contact.email.lower(),
            sequence_step=0,
            subject=_sanitize_plain(subject),
            body_plain=_sanitize_plain(body0),
            scheduled_for_utc=t0.isoformat(),
        ),
        OutreachDraft(
            application_id=app_id,
            contact_email=contact.email.lower(),
            sequence_step=1,
            subject=f"Re: {_sanitize_plain(subject)}",
            body_plain=_sanitize_plain(fu1_body),
            scheduled_for_utc=t1.isoformat(),
        ),
        OutreachDraft(
            application_id=app_id,
            contact_email=contact.email.lower(),
            sequence_step=2,
            subject=f"Re: {_sanitize_plain(subject)}",
            body_plain=_sanitize_plain(fu2_body),
            scheduled_for_utc=t2.isoformat(),
        ),
    ]
