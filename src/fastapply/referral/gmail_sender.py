from __future__ import annotations

import email.message
import random
from collections.abc import Callable
from datetime import datetime
from typing import Any

from fastapply.config import AppConfig
from fastapply.db import Database
from fastapply.referral.outreach import organic_ramp_cap

EmailTransport = Callable[[dict[str, Any]], str]


def check_oauth_mode_warning(oauth_mode: str) -> str | None:
    if oauth_mode == "workspace_internal":
        return None
    return (
        "Using external unverified OAuth mode: ensure app is 'In Production' (Testing mode "
        "expires refresh tokens every 7 days) and expect the one-time unverified warning."
    )


def build_rfc5322_plain_message(
    sender_email: str,
    draft: dict[str, Any],
) -> email.message.EmailMessage:
    msg = email.message.EmailMessage()
    msg["From"] = sender_email
    msg["To"] = draft["contact_email"]
    msg["Subject"] = draft["subject"]
    if draft.get("in_reply_to"):
        msg["In-Reply-To"] = str(draft["in_reply_to"])
    if draft.get("references"):
        msg["References"] = str(draft["references"])
    msg.set_content(draft["body_plain"], subtype="plain", charset="utf-8")
    return msg


class GmailSender:
    """Deliverability-safe outbound sender enforcing synchronous pre-send suppression."""

    def __init__(self, transport: EmailTransport | None = None) -> None:
        self._transport = transport

    def send_due_outreach(
        self,
        db: Database,
        cfg: AppConfig,
        *,
        now_utc: datetime,
        warmup_start_utc: datetime,
        dry_run: bool = True,
        jitter_fn: Callable[[], int] | None = None,
    ) -> list[str]:
        if db.is_outbound_paused():
            return []

        bounce_rate, sample = db.rolling_7d_bounce_rate(now_utc)
        if sample >= 15 and bounce_rate > cfg.quotas.bounce_circuit_breaker_pct:
            db.set_outbound_paused(
                True,
                reason=f"bounce_circuit_breaker:{bounce_rate:.1f}% (n={sample})",
            )
            return []

        cap = organic_ramp_cap(warmup_start_utc, now_utc, cfg.quotas.max_new_referral_emails_per_day)
        sent_today = db.count_outreach_sent_today(now_utc)
        if sent_today >= cap:
            return []

        due_rows = db.list_due_outreach(now_utc)
        sent_ids: list[str] = []
        _jitter = jitter_fn or (lambda: random.randint(8, 18))

        for row in due_rows:
            if sent_today + len(sent_ids) >= cap:
                break
            if db.is_outbound_paused():
                break

            # Synchronous pre-send safety invariant.
            country = (row.get("country_code") or "").upper()
            if country == "DE":
                db.suppress_outreach(row["id"], "germany_uwg_block")
                continue
            if row.get("do_not_contact"):
                db.suppress_outreach(row["id"], "contact_dnc")
                continue
            if row.get("verification") != "valid":
                db.suppress_outreach(row["id"], f"verification_{row.get('verification')}")
                continue
            domain = str(row.get("company_domain") or "").lower()
            if db.company_has_active_reply_or_interview(domain):
                db.suppress_outreach(row["id"], "company_reply_or_interview")
                continue
            if row["sequence_step"] == 0:
                active_cnt = db.count_active_company_contacts(domain)
                if active_cnt >= cfg.quotas.max_concurrent_contacts_per_co:
                    db.suppress_outreach(row["id"], "company_cooldown_cap")
                    continue

            jitter_min = _jitter()
            payload = {
                "id": row["id"],
                "contact_email": row["contact_email"],
                "subject": row["subject"],
                "body_plain": row["body_plain"],
                "in_reply_to": row.get("in_reply_to"),
                "references": row.get("references"),
                "jitter_minutes": jitter_min,
            }
            if dry_run or self._transport is None:
                sent_ids.append(row["id"])
                continue

            rfc_id = self._transport(payload)
            thread_id = row.get("gmail_thread_id") or rfc_id
            db.record_outreach_sent(row["id"], rfc_id, thread_id, now_utc.isoformat())
            sent_ids.append(row["id"])

        return sent_ids
