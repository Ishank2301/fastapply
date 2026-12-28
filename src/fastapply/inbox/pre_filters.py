from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from fastapply.models import DeadlineInfo, SuppressionDirective, TriageEvent

_IST = ZoneInfo("Asia/Kolkata")
_EMAIL_IN_TEXT_RE = re.compile(r"([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})")
_FWD_FROM_RE = re.compile(r"^\s*From:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_REL_HOURS_RE = re.compile(r"\bwithin\s+(\d{1,3})\s*(hours?|hrs?|days?)\b", re.IGNORECASE)
_OOO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_PLAIN_URL_RE = re.compile(r"(https?://[^\s<>\"']+)")
_OA_URL_RE = re.compile(r"(https?://[^\s<>\"']*(?:codesignal|hackerrank|codility|karat|mettl)[^\s<>\"']*)", re.IGNORECASE)
_ICS_DTSTART_RE = re.compile(r"DTSTART(?:;TZID=([^:;]+))?:(\d{8}T\d{6})(Z)?")
_PERM_BOUNCE_RE = re.compile(r"\b5\.\d+\.\d+\b|does not exist|user unknown|recipient rejected", re.IGNORECASE)
_SOFT_DELAY_RE = re.compile(r"\b4\.\d+\.\d+\b|temporary delay|temporarily deferred|will retry|delivery delayed", re.IGNORECASE)
_WINDOWS_TZ_MAP = {
    "india standard time": "Asia/Kolkata",
    "eastern standard time": "America/New_York",
    "pacific standard time": "America/Los_Angeles",
    "central standard time": "America/Chicago",
    "gmt standard time": "Europe/London",
    "w. europe standard time": "Europe/Berlin",
}


class RawEmailMessage(BaseModel):
    gmail_message_id: str
    thread_id: str
    from_addr: str
    subject: str
    body_text: str
    headers: dict[str, str] = Field(default_factory=dict)
    date_utc: datetime
    ics_text: str | None = None
    content_type: str = "text/plain"


def _hdr(headers: dict[str, str], name: str) -> str:
    nl = name.lower()
    for k, v in headers.items():
        if k.lower() == nl:
            return str(v)
    return ""


def _to_aware_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def strip_forwarded_headers(
    body_text: str,
    outer_from: str,
    *,
    trusted_self_emails: set[str] | None = None,
) -> tuple[str, str]:
    """Extract original sender ONLY when outer_from is a trusted self-forward address."""
    outer_emails = _EMAIL_IN_TEXT_RE.findall(outer_from)
    outer_em = outer_emails[0].lower() if outer_emails else outer_from.strip().lower()
    if trusted_self_emails is None or outer_em not in {e.lower() for e in trusted_self_emails}:
        return outer_from, body_text

    markers = ("---------- Forwarded message", "Begin forwarded message:")
    for marker in markers:
        if marker in body_text:
            after = body_text.split(marker, 1)[1]
            parts = re.split(r"\r?\n\r?\n", after, maxsplit=1)
            hdr_block = parts[0]
            orig_body = parts[1].strip() if len(parts) == 2 else after.strip()
            m = _FWD_FROM_RE.search(hdr_block)
            orig_from = outer_from
            if m:
                emails = _EMAIL_IN_TEXT_RE.findall(m.group(1))
                if emails:
                    orig_from = emails[0].lower()
            return orig_from, orig_body
    return outer_from, body_text


def extract_relative_deadline_ist(
    text: str,
    email_date_utc: datetime,
    *,
    now_utc: datetime | None = None,
) -> tuple[str | None, str | None, float | None]:
    """Anchor due timestamp to email Date header; compute hours_remaining against now_utc."""
    m = _REL_HOURS_RE.search(text)
    if not m:
        return None, None, None
    qty = int(m.group(1))
    unit = m.group(2).lower()
    hours = float(qty * 24 if unit.startswith("day") else qty)
    base = _to_aware_utc(email_date_utc)
    due_utc = base + timedelta(hours=hours)
    due_ist = due_utc.astimezone(_IST)
    ref_now = _to_aware_utc(now_utc) if now_utc is not None else base
    remaining = round((due_utc - ref_now).total_seconds() / 3600.0, 2)
    return due_utc.isoformat(), due_ist.isoformat(), remaining


def _parse_ics_event(msg: RawEmailMessage, *, now_utc: datetime | None = None) -> TriageEvent | None:
    if not msg.ics_text:
        return None
    ics = msg.ics_text
    is_cancel = "METHOD:CANCEL" in ics.upper() or "STATUS:CANCELLED" in ics.upper()
    flags = ["calendar_cancel"] if is_cancel else ["calendar_invite"]
    deadline = DeadlineInfo()
    ref_now = _to_aware_utc(now_utc) if now_utc is not None else _to_aware_utc(msg.date_utc)
    m = _ICS_DTSTART_RE.search(ics)
    if m:
        tzid, dt_str, is_z = m.group(1), m.group(2), m.group(3)
        naive = datetime.strptime(dt_str, "%Y%m%dT%H%M%S")
        if is_z:
            dt_utc = naive.replace(tzinfo=timezone.utc)
        elif tzid:
            mapped = _WINDOWS_TZ_MAP.get(tzid.strip().lower(), tzid.strip())
            try:
                dt_utc = naive.replace(tzinfo=ZoneInfo(mapped)).astimezone(timezone.utc)
            except Exception:
                dt_utc = naive.replace(tzinfo=timezone.utc)
                flags.append("unknown_tzid_assumed_utc")
        else:
            dt_utc = naive.replace(tzinfo=timezone.utc)
        dt_ist = dt_utc.astimezone(_IST)
        hrs = round((dt_utc - ref_now).total_seconds() / 3600.0, 1)
        deadline = DeadlineInfo(
            raw_text=dt_str, iso_utc=dt_utc.isoformat(), iso_ist=dt_ist.isoformat(), hours_remaining=hrs
        )
    urgency = "P0" if is_cancel or (deadline.hours_remaining is not None and deadline.hours_remaining <= 12) else "P1"
    return TriageEvent(
        event_id=msg.gmail_message_id,
        thread_id=msg.thread_id,
        category="INTERVIEW_INVITE",
        urgency=urgency,
        action_required="ACK_CANCEL" if is_cancel else "SCHEDULE_CALL",
        deadline=deadline,
        suppression=SuppressionDirective(cancel_pending_followups=True, scope="COMPANY"),
        confidence_score=0.98,
        edge_case_flags=flags,
    )


def apply_deterministic_pre_filters(
    msg: RawEmailMessage, *, now_utc: datetime | None = None
) -> TriageEvent | None:
    """Zero-LLM stage 1 classification (ICS and hard-bounce before bulk-noise drop)."""
    # Process calendar invites FIRST so Calendly/ATS List-Unsubscribe never drops real interviews.
    if msg.ics_text:
        return _parse_ics_event(msg, now_utc=now_utc)

    auto_sub = _hdr(msg.headers, "Auto-Submitted").lower()
    x_auto = _hdr(msg.headers, "X-Autoreply").lower()
    if "auto-replied" in auto_sub or x_auto == "yes" or "out of office" in msg.subject.lower():
        m_date = _OOO_DATE_RE.search(msg.body_text)
        ret_iso = None
        if m_date:
            ret_iso = datetime.fromisoformat(m_date.group(1)).replace(tzinfo=timezone.utc).isoformat()
        return TriageEvent(
            event_id=msg.gmail_message_id,
            thread_id=msg.thread_id,
            category="OOO",
            urgency="P2",
            action_required="RESCHEDULE_FOLLOWUP",
            suppression=SuppressionDirective(cancel_pending_followups=False, scope="CONTACT", ooo_return_date_utc=ret_iso),
            confidence_score=0.99,
        )

    blob_b = f"{msg.subject}\n{msg.body_text}"
    from_l = msg.from_addr.lower()
    is_dsn_sender = "mailer-daemon" in from_l or "postmaster@" in from_l
    if (is_dsn_sender or "delivery status notification" in msg.subject.lower()) and not _SOFT_DELAY_RE.search(blob_b):
        if _PERM_BOUNCE_RE.search(blob_b):
            return TriageEvent(
                event_id=msg.gmail_message_id,
                thread_id=msg.thread_id,
                category="HARD_BOUNCE",
                urgency="P2",
                action_required="SUPPRESS_CONTACT",
                suppression=SuppressionDirective(cancel_pending_followups=True, scope="CONTACT", permanent_dnc=True),
                confidence_score=0.99,
            )

    if _SOFT_DELAY_RE.search(blob_b) and is_dsn_sender:
        return None

    if _hdr(msg.headers, "List-Unsubscribe") or _hdr(msg.headers, "Precedence").lower() in ("bulk", "list"):
        return TriageEvent(
            event_id=msg.gmail_message_id,
            thread_id=msg.thread_id,
            category="NOISE",
            urgency="P3",
            action_required="NONE",
            confidence_score=0.97,
        )

    return None


def extract_bounce_recipient(headers: dict[str, str], body_text: str, self_emails: set[str] | None = None) -> str | None:
    skip = {e.lower() for e in (self_emails or set())}
    for key in ("X-Failed-Recipients", "Final-Recipient", "Original-Recipient"):
        val = _hdr(headers, key)
        if val:
            for em in _EMAIL_IN_TEXT_RE.findall(val):
                el = em.lower()
                if el not in skip and "mailer-daemon" not in el and "postmaster@" not in el:
                    return el
    for m in re.finditer(r"(?:Final-Recipient|Original-Recipient|Failed-Recipient)\s*:.*$", body_text, re.IGNORECASE | re.MULTILINE):
        for em in _EMAIL_IN_TEXT_RE.findall(m.group(0)):
            el = em.lower()
            if el not in skip and "mailer-daemon" not in el:
                return el
    for em in _EMAIL_IN_TEXT_RE.findall(body_text):
        el = em.lower()
        if el not in skip and "mailer-daemon" not in el and "postmaster@" not in el:
            return el
    return None


def extract_referral_url(text: str) -> str | None:
    for url in _PLAIN_URL_RE.findall(text):
        parts = urlsplit(url)
        if "/refer/" in parts.path.lower():
            return url
        qs = parse_qs(parts.query)
        if "gh_src" in qs or "referral" in qs:
            return url
    return None


def extract_oa_url(text: str) -> str | None:
    m = _OA_URL_RE.search(text)
    return m.group(1) if m else None
