from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Protocol

from fastapply.db import Database, _NON_CORPORATE_DOMAINS
from fastapply.inbox.pre_filters import (
    RawEmailMessage,
    extract_bounce_recipient,
    strip_forwarded_headers,
)
from fastapply.inbox.triage import TriageProvider, triage_message
from fastapply.models import TriageEvent

_EMAIL_RE = re.compile(r"([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})")


class GmailDeltaFetcher(Protocol):
    def fetch_since(self, history_id: str | None) -> tuple[list[RawEmailMessage], str]: ...


def _extract_email(text: str) -> str | None:
    m = _EMAIL_RE.search(text)
    return m.group(1).lower() if m else None


def _is_auth_error(exc: Exception) -> bool:
    return getattr(exc, "status_code", None) == 401 or "invalid_grant" in str(exc).lower()


def sync_inbox_delta(
    db: Database,
    fetcher: GmailDeltaFetcher,
    *,
    now_utc: datetime,
    provider: TriageProvider | None = None,
    trusted_self_emails: set[str] | None = None,
    raise_on_error: bool = False,
) -> list[TriageEvent]:
    """Poll Gmail historyId delta; advance cursor monotonically ONLY after batch succeeds cleanly."""
    history_id = db.get_bot_state("gmail_history_id")
    try:
        messages, new_hid = fetcher.fetch_since(history_id)
    except Exception as exc:
        code = getattr(exc, "status_code", None)
        if code == 404 and history_id is not None:
            try:
                messages, new_hid = fetcher.fetch_since(None)
            except Exception as retry_exc:
                if _is_auth_error(retry_exc):
                    db.set_bot_state("oauth_ok", "0")
                if raise_on_error:
                    raise
                return []
        elif _is_auth_error(exc):
            db.set_bot_state("oauth_ok", "0")
            if raise_on_error:
                raise
            return []
        else:
            if raise_on_error:
                raise
            return []

    events: list[TriageEvent] = []
    for msg in messages:
        ev = triage_message(
            msg,
            db,
            provider=provider,
            now_utc=now_utc,
            trusted_self_emails=trusted_self_emails,
        )
        orig_from, clean_body = strip_forwarded_headers(
            msg.body_text, msg.from_addr, trusted_self_emails=trusted_self_emails
        )
        sender_em = _extract_email(orig_from) or ""
        bounced_em = (
            extract_bounce_recipient(msg.headers, clean_body, self_emails=trusted_self_emails)
            if ev.category == "HARD_BOUNCE"
            else None
        )
        target_em = bounced_em or sender_em

        # Drop unknown application_id references so FK errors never break batch ingestion.
        if ev.application_id:
            try:
                db.get_application(ev.application_id)
            except KeyError:
                ev = ev.model_copy(update={"application_id": None})

        contact_row = db.get_contact_by_email(target_em) if target_em else None
        contact_id = contact_row["id"] if contact_row else None
        _, inserted = db.record_activity_event_with_status(ev, contact_id=contact_id)

        if inserted:
            # Resolve company domain from contact, matched application, or non-freemail sender domain.
            company_domain = contact_row["company_domain"] if contact_row else None
            if not company_domain and ev.application_id:
                app_row = db.get_application(ev.application_id)
                opp_row = db.get_opportunity(app_row["opportunity_id"])
                company_domain = opp_row["company_domain"]
            if not company_domain and "@" in target_em:
                cand_dom = target_em.split("@", 1)[1].lower()
                if cand_dom not in _NON_CORPORATE_DOMAINS:
                    company_domain = cand_dom

            if ev.suppression.permanent_dnc and target_em:
                db.set_contact_dnc(target_em, ev.category.lower())
                db.suppress_pending_for_contact(target_em, ev.category.lower())
                if ev.category == "HARD_BOUNCE":
                    db.mark_outreach_bounced_for_email(target_em)
            elif ev.category == "OOO" and target_em and ev.suppression.ooo_return_date_utc:
                ret_dt = datetime.fromisoformat(ev.suppression.ooo_return_date_utc)
                resched = ret_dt + timedelta(days=2)
                while resched.weekday() >= 5:
                    resched += timedelta(days=1)
                db.reschedule_ooo_followups(target_em, resched.isoformat())
            elif ev.suppression.cancel_pending_followups:
                if ev.suppression.scope == "COMPANY" and company_domain:
                    db.suppress_pending_for_company(company_domain, ev.category.lower())
                elif target_em:
                    db.suppress_pending_for_contact(target_em, ev.category.lower())

        events.append(ev)

    # Advance cursor monotonically & update health timestamps ONLY after batch succeeds.
    db.set_bot_state("oauth_ok", "1")
    db.advance_history_id(str(new_hid))
    db.set_bot_state("last_inbox_sync_utc", now_utc.isoformat())
    return events
