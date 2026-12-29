from __future__ import annotations

import base64
import json
from datetime import datetime
from typing import Any

from fastapply.db import Database
from fastapply.inbox.gmail_poller import GmailDeltaFetcher, sync_inbox_delta
from fastapply.inbox.triage import TriageProvider

GMAIL_PUSH_SENDER = "gmail-api-push@system.gserviceaccount.com"


def _decode_push_data(data_b64: str) -> dict[str, Any]:
    padded = data_b64 + "=" * (-len(data_b64) % 4)
    raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("Pub/Sub data payload must decode to a JSON object.")
    return parsed


def handle_pubsub_push(
    body: dict[str, Any],
    db: Database,
    fetcher: GmailDeltaFetcher,
    *,
    now_utc: datetime,
    claimed_email: str | None = None,
    verify_sender: bool = True,
    expected_mailbox: str | None = None,
    provider: TriageProvider | None = None,
    trusted_self_emails: set[str] | None = None,
) -> dict[str, Any]:
    """Process a Gmail Cloud Pub/Sub push notification with sender check and monotonic historyId dedupe."""
    if verify_sender:
        if (claimed_email or "").strip().lower() != GMAIL_PUSH_SENDER:
            return {
                "status": "rejected",
                "reason": "unauthorized_sender",
                "http_status": 403,
                "events_count": 0,
            }

    msg_obj = body.get("message") if isinstance(body, dict) else None
    data_b64 = msg_obj.get("data") if isinstance(msg_obj, dict) else None
    if not isinstance(data_b64, str) or not data_b64.strip():
        return {
            "status": "rejected",
            "reason": "missing_message_data",
            "http_status": 400,
            "events_count": 0,
        }

    try:
        payload = _decode_push_data(data_b64.strip())
        hid_raw = payload.get("historyId")
        if hid_raw is None or not str(hid_raw).isdigit():
            raise ValueError("Missing numeric historyId")
        incoming_hid = int(str(hid_raw))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return {
            "status": "rejected",
            "reason": "malformed_push_payload",
            "http_status": 400,
            "events_count": 0,
        }

    if expected_mailbox:
        push_mb = str(payload.get("emailAddress") or "").strip().lower()
        if push_mb and push_mb != expected_mailbox.strip().lower():
            return {
                "status": "rejected",
                "reason": "unexpected_mailbox",
                "http_status": 403,
                "events_count": 0,
            }

    stored_raw = db.get_bot_state("gmail_history_id")
    if stored_raw and stored_raw.isdigit() and incoming_hid <= int(stored_raw):
        return {
            "status": "noop_duplicate",
            "http_status": 200,
            "history_id": str(incoming_hid),
            "events_count": 0,
        }

    events = sync_inbox_delta(
        db,
        fetcher,
        now_utc=now_utc,
        provider=provider,
        trusted_self_emails=trusted_self_emails,
    )
    return {
        "status": "synced",
        "http_status": 200,
        "history_id": db.get_bot_state("gmail_history_id") or str(incoming_hid),
        "events_count": len(events),
    }
