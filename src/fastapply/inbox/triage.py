from __future__ import annotations

import re
from datetime import datetime
from typing import Protocol

from fastapply.db import Database
from fastapply.inbox.pre_filters import (
    RawEmailMessage,
    apply_deterministic_pre_filters,
    extract_oa_url,
    extract_referral_url,
    extract_relative_deadline_ist,
    strip_forwarded_headers,
)
from fastapply.models import CompanyMatch, DeadlineInfo, SuppressionDirective, TriageEvent

_EMAIL_RE = re.compile(r"([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})")
_EXPLICIT_OPT_OUT_PHRASES = (
    "remove me from",
    "stop emailing me",
    "please stop emailing",
    "do not contact me",
    "don't contact me",
    "please unsubscribe me",
)


class TriageProvider(Protocol):
    def classify(self, msg: RawEmailMessage, candidates: list[dict]) -> TriageEvent: ...


def _sender_domain(from_addr: str) -> str:
    emails = _EMAIL_RE.findall(from_addr)
    addr = emails[0] if emails else from_addr
    if "@" in addr:
        return addr.split("@", 1)[1].lower().strip("> ")
    return ""


def _heuristic_classify(
    msg: RawEmailMessage,
    clean_body: str,
    matched_app: dict | None,
    match_via: str,
    *,
    now_utc: datetime | None = None,
) -> TriageEvent:
    blob = f"{msg.subject}\n{clean_body}".lower()
    ref_url = extract_referral_url(clean_body)
    oa_url = extract_oa_url(clean_body)
    iso_utc, iso_ist, hrs = extract_relative_deadline_ist(clean_body, msg.date_utc, now_utc=now_utc)
    deadline = DeadlineInfo(iso_utc=iso_utc, iso_ist=iso_ist, hours_remaining=hrs)
    comp_match = CompanyMatch(
        canonical_name=matched_app.get("company_name") if matched_app else None,
        matched_via=match_via,  # type: ignore[arg-type]
        confidence=0.92 if matched_app else 0.4,
    )
    app_id = matched_app.get("application_id") if matched_app else None

    # High-priority recruiting signals checked BEFORE opt-out wording so footers never mask offers/referrals.
    if ref_url or "referral link" in blob or "referred you" in blob or "hiring card" in blob:
        return TriageEvent(
            event_id=msg.gmail_message_id,
            thread_id=msg.thread_id,
            category="REFERRAL_GRANTED",
            urgency="P1",
            company_match=comp_match,
            application_id=app_id,
            action_required="APPLY_VIA_REFERRAL",
            referral_url=ref_url,
            suppression=SuppressionDirective(cancel_pending_followups=True, scope="COMPANY"),
            confidence_score=0.93,
        )
    if oa_url or "online assessment" in blob or "coding assessment" in blob:
        urg = "P0" if (hrs is not None and hrs < 24.0) else "P1"
        return TriageEvent(
            event_id=msg.gmail_message_id,
            thread_id=msg.thread_id,
            category="OA_ASSESSMENT",
            urgency=urg,
            company_match=comp_match,
            application_id=app_id,
            action_required="COMPLETE_OA",
            deadline=deadline,
            oa_url=oa_url,
            suppression=SuppressionDirective(cancel_pending_followups=True, scope="COMPANY"),
            confidence_score=0.92,
            edge_case_flags=["time_sensitive_oa"] if urg == "P0" else [],
        )
    if "offer" in blob and ("offer letter" in blob or "compensation" in blob or "ctc" in blob):
        return TriageEvent(
            event_id=msg.gmail_message_id,
            thread_id=msg.thread_id,
            category="OFFER",
            urgency="P0",
            company_match=comp_match,
            application_id=app_id,
            action_required="REVIEW_OFFER",
            suppression=SuppressionDirective(cancel_pending_followups=True, scope="COMPANY"),
            confidence_score=0.90,
        )
    if "interview" in blob:
        return TriageEvent(
            event_id=msg.gmail_message_id,
            thread_id=msg.thread_id,
            category="INTERVIEW_INVITE",
            urgency="P1",
            company_match=comp_match,
            application_id=app_id,
            action_required="SCHEDULE_CALL",
            deadline=deadline,
            suppression=SuppressionDirective(cancel_pending_followups=True, scope="COMPANY"),
            confidence_score=0.88,
        )
    if any(k in blob for k in ("unfortunately", "not moving forward", "other candidates", "regret to inform")):
        return TriageEvent(
            event_id=msg.gmail_message_id,
            thread_id=msg.thread_id,
            category="REJECTION",
            urgency="P2",
            company_match=comp_match,
            application_id=app_id,
            action_required="UPDATE_STATUS",
            suppression=SuppressionDirective(cancel_pending_followups=True, scope="COMPANY"),
            confidence_score=0.88,
        )
    if any(p in blob for p in _EXPLICIT_OPT_OUT_PHRASES):
        return TriageEvent(
            event_id=msg.gmail_message_id,
            thread_id=msg.thread_id,
            category="OPT_OUT",
            urgency="P2",
            company_match=comp_match,
            application_id=app_id,
            action_required="SUPPRESS_CONTACT",
            suppression=SuppressionDirective(cancel_pending_followups=True, scope="CONTACT", permanent_dnc=True),
            confidence_score=0.95,
        )
    if any(k in blob for k in ("thank you for applying", "application received", "we received your application")):
        return TriageEvent(
            event_id=msg.gmail_message_id,
            thread_id=msg.thread_id,
            category="ATS_CONFIRMATION",
            urgency="P2",
            company_match=comp_match,
            application_id=app_id,
            action_required="NONE",
            confidence_score=0.90,
        )
    return TriageEvent(
        event_id=msg.gmail_message_id,
        thread_id=msg.thread_id,
        category="HUMAN_DEFERRAL",
        urgency="P1" if matched_app else "P2",
        company_match=comp_match,
        application_id=app_id,
        action_required="REPLY_DRAFT",
        suppression=SuppressionDirective(cancel_pending_followups=True, scope="CONTACT"),
        confidence_score=0.78 if matched_app else 0.5,
        edge_case_flags=[] if matched_app else ["manual_review"],
    )


def triage_message(
    msg: RawEmailMessage,
    db: Database,
    provider: TriageProvider | None = None,
    *,
    now_utc: datetime | None = None,
    trusted_self_emails: set[str] | None = None,
) -> TriageEvent:
    orig_from, clean_body = strip_forwarded_headers(
        msg.body_text, msg.from_addr, trusted_self_emails=trusted_self_emails
    )
    domain = _sender_domain(orig_from)
    in_reply_to = msg.headers.get("In-Reply-To") or msg.headers.get("in-reply-to")
    matched_app, match_via = db.find_application_by_thread_or_domain(
        msg.thread_id, in_reply_to, domain
    )

    det = apply_deterministic_pre_filters(msg, now_utc=now_utc)
    if det is not None:
        if matched_app and det.category != "NOISE":
            det = det.model_copy(
                update={
                    "application_id": matched_app.get("application_id"),
                    "company_match": CompanyMatch(
                        canonical_name=matched_app.get("company_name"),
                        matched_via=match_via,  # type: ignore[arg-type]
                        confidence=0.95,
                    ),
                }
            )
        return det

    if provider is not None:
        candidates = [matched_app] if matched_app else []
        event = provider.classify(
            msg.model_copy(update={"from_addr": orig_from, "body_text": clean_body}),
            candidates,
        )
        if event.confidence_score < 0.75 or event.company_match.is_agency:
            flags = list(event.edge_case_flags)
            if "manual_review" not in flags:
                flags.append("manual_review")
            event = event.model_copy(update={"urgency": "P2", "edge_case_flags": flags})
        if matched_app and not event.application_id:
            event = event.model_copy(update={"application_id": matched_app.get("application_id")})
        return event

    return _heuristic_classify(msg, clean_body, matched_app, match_via, now_utc=now_utc)
