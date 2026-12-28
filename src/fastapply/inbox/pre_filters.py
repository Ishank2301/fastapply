from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from fastapply.models import DeadlineInfo, SuppressionDirective, TriageEvent

_IST = ZoneInfo("Asia/Kolkata")
_EMAIL_IN_TEXT_RE = re.compile(r"([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})")
_FWD_FROM_RE = re.compile(r"^\s*From:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_REL_HOURS_RE = re.compile(r"\bwithin\s+(\d{1,3})\s*(hours?|hrs?|days?)\b", re.IGNORECASE)
_OOO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_REFERRAL_URL_RE = re.compile(r"(https?://[^\s<>\"']*(?:\?[^ \s]*gh_src=|/refer/|referral=)[^\s<>\"']*)", re.IGNORECASE)
_OA_URL_RE = re.compile(r"(https?://[^\s<>\"']*(?:codesignal|hackerrank|codility|karat|mettl)[^\s<>\"']*)", re.IGNORECASE)
_ICS_DTSTART_RE = re.compile(r"DTSTART(?:;TZID=([^:;]+))?:(\d{8}T\d{6})(Z)?")
_BOUNCE_DSN_RE = re.compile(r"\b5\.\d+\.\d+\b|does not exist|user unknown|undeliverable", re.IGNORECASE)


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


def strip_forwarded_headers(body_text: str, outer_from: str) -> tuple[str, str]:
    """If forwarded email, extract original sender email and forwarded body block."""
    markers = ("---------- Forwarded message", "Begin forwarded message:")
    for marker in markers:
        if marker in body_text:
            after = body_text.split(marker, 1)[1]
            m = _FWD_FROM_RE.search(after)
            orig_from = outer_from
            if m:
                emails = _EMAIL_IN_TEXT_RE.findall(m.group(1))
                if emails:
                    orig_from = emails[0].lower()
            parts = re.split(r"\r?\n\r?\n", after, maxsplit=1)
            orig_body = parts[1].strip() if len(parts) == 2 else after.strip()
            return orig_from, orig_body
    return outer_from, body_text


def extract_relative_deadline_ist(
    text: str, email_date_utc: datetime
) -> tuple[str | None, str | None, float | None]:
    """Anchor relative deadline phrasing ('within 48 hours') to email Date header."""
    m = _REL_HOURS_RE.search(text)
    if not m:
        return None, None, None
    qty = int(m.group(1))
    unit = m.group(2).lower()
    hours = float(qty * 24 if unit.startswith("day") else qty)
    base = email_date_utc if email_date_utc.tzinfo else email_date_utc.replace(tzinfo=timezone.utc)
    due_utc = base.astimezone(timezone.utc) + timedelta(hours=hours)
    due_ist = due_utc.astimezone(_IST)
    return due_utc.isoformat(), due_ist.isoformat(), hours


def _parse_ics_event(msg: RawEmailMessage) -> TriageEvent | None:
    if not msg.ics_text:
        return None
    ics = msg.ics_text
    is_cancel = "METHOD:CANCEL" in ics.upper() or "STATUS:CANCELLED" in ics.upper()
    deadline = DeadlineInfo()
    m = _ICS_DTSTART_RE.search(ics)
    if m:
        tzid, dt_str, is_z = m.group(1), m.group(2), m.group(3)
        naive = datetime.strptime(dt_str, "%Y%m%dT%H%M%S")
        if is_z:
            dt_utc = naive.replace(tzinfo=timezone.utc)
        elif tzid:
            try:
                dt_utc = naive.replace(tzinfo=ZoneInfo(tzid)).astimezone(timezone.utc)
            except Exception:
                dt_utc = naive.replace(tzinfo=timezone.utc)
        else:
            dt_utc = naive.replace(tzinfo=timezone.utc)
        dt_ist = dt_utc.astimezone(_IST)
        hrs = round((dt_utc - msg.date_utc).total_seconds() / 3600.0, 1)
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
        edge_case_flags=["calendar_cancel"] if is_cancel else ["calendar_invite"],
    )


def apply_deterministic_pre_filters(msg: RawEmailMessage) -> TriageEvent | None:
    """Zero-LLM stage 1 classification for OOO, DSN bounces, newsletters, and .ics invites."""
    auto_sub = _hdr(msg.headers, "Auto-Submitted").lower()
    x_auto = _hdr(msg.headers, "X-Autoreply").lower()
    if "auto-replied" in auto_sub or x_auto == "yes" or "out of office" in msg.subject.lower():
        m_date = _OOO_DATE_RE.search(msg.body_text)
        ret_iso = None
        if m_date:
            ret_dt = datetime.fromisoformat(m_date.group(1)).replace(tzinfo=timezone.utc)
            ret_iso = ret_dt.isoformat()
        return TriageEvent(
            event_id=msg.gmail_message_id,
            thread_id=msg.thread_id,
            category="OOO",
            urgency="P2",
            action_required="RESCHEDULE_FOLLOWUP",
            suppression=SuppressionDirective(cancel_pending_followups=False, scope="CONTACT", ooo_return_date_utc=ret_iso),
            confidence_score=0.99,
        )

    ctype = (_hdr(msg.headers, "Content-Type") or msg.content_type).lower()
    from_l = msg.from_addr.lower()
    if (
        "mailer-daemon" in from_l
        or "postmaster@" in from_l
        or "multipart/report" in ctype
        or _BOUNCE_DSN_RE.search(msg.body_text)
        and "delivery status notification" in msg.subject.lower()
    ):
        return TriageEvent(
            event_id=msg.gmail_message_id,
            thread_id=msg.thread_id,
            category="HARD_BOUNCE",
            urgency="P2",
            action_required="SUPPRESS_CONTACT",
            suppression=SuppressionDirective(cancel_pending_followups=True, scope="CONTACT", permanent_dnc=True),
            confidence_score=0.99,
        )

    if _hdr(msg.headers, "List-Unsubscribe") or _hdr(msg.headers, "Precedence").lower() in ("bulk", "list"):
        return TriageEvent(
            event_id=msg.gmail_message_id,
            thread_id=msg.thread_id,
            category="NOISE",
            urgency="P3",
            action_required="NONE",
            confidence_score=0.97,
        )

    if msg.ics_text:
        return _parse_ics_event(msg)

    return None


def extract_referral_url(text: str) -> str | None:
    m = _REFERRAL_URL_RE.search(text)
    return m.group(1) if m else None


def extract_oa_url(text: str) -> str | None:
    m = _OA_URL_RE.search(text)
    return m.group(1) if m else None
