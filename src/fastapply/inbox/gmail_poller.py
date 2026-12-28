from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Protocol

from fastapply.db import Database
from fastapply.inbox.pre_filters import RawEmailMessage, strip_forwarded_headers
from fastapply.inbox.triage import TriageProvider, triage_message
from fastapply.models import TriageEvent

_EMAIL_RE = re.compile(r"([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})")


class GmailDeltaFetcher(Protocol):
    def fetch_since(self, history_id: str | None) -> tuple[list[RawEmailMessage], str]: ...


def _extract_email(text: str) -> str | None:
    m = _EMAIL_RE.search(text)
    return m.group(1).lower() if m else None


def sync_inbox_delta(
    db: Database,
    fetcher: GmailDeltaFetcher,
    *,
    now_utc: datetime,
    provider: TriageProvider | None = None,
) -> list[TriageEvent]:
    """Poll Gmail historyId delta, apply deterministic+LLM triage, and sync suppressions."""
    history_id = db.get_bot_state("gmail_history_id")
    try:
        messages, new_hid = fetcher.fetch_since(history_id)
    except Exception as exc:
        code = getattr(exc, "status_code", None)
        if code == 404 and history_id is not None:
            # Stale historyId fallback: bounded resync without prior cursor.
            try:
                messages, new_hid = fetcher.fetch_since(None)
            except Exception as retry_exc:
                db.set_bot_state("oauth_ok", "0" if getattr(retry_exc, "status_code", None) == 401 else db.get_bot_state("oauth_ok") or "1")
                return []
        elif code == 401 or "invalid_grant" in str(exc).lower():
            db.set_bot_state("oauth_ok", "0")
            return []
        else:
            return []

    db.set_bot_state("oauth_ok", "1")
    db.set_bot_state("gmail_history_id", str(new_hid))
    db.set_bot_state("last_inbox_sync_utc", now_utc.isoformat())

    events: list[TriageEvent] = []
    for msg in messages:
        ev = triage_message(msg, db, provider=provider)
        orig_from, clean_body = strip_forwarded_headers(msg.body_text, msg.from_addr)
        sender_em = _extract_email(orig_from) or ""
        bounced_em = _extract_email(clean_body) if ev.category == "HARD_BOUNCE" else None
        target_em = bounced_em or sender_em

        contact_row = db.get_contact_by_email(target_em) if target_em else None
        contact_id = contact_row["id"] if contact_row else None
        db.record_activity_event(ev, contact_id=contact_id)

        # Apply suppression / OOO / DNC actions atomically.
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
            if ev.suppression.scope == "COMPANY" and contact_row:
                db.suppress_pending_for_company(contact_row["company_domain"], ev.category.lower())
            elif target_em:
                db.suppress_pending_for_contact(target_em, ev.category.lower())

        events.append(ev)
    return events
