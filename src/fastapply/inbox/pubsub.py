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
    verified_claims: dict[str, Any] | None = None,
    verify_sender: bool = True,
    expected_mailbox: str | None = None,
    provider: TriageProvider | None = None,
    trusted_self_emails: set[str] | None = None,
) -> dict[str, Any]:
    """Process a Gmail Cloud Pub/Sub push notification.

    Security contract: any HTTP wrapper exposing this function MUST first verify
    the Google Pub/Sub OIDC Bearer JWT (signature, `aud`, `exp`, `email_verified`)
    before passing `claimed_email` or `verified_claims`.
    """
    if verify_sender:
        if verified_claims is not None:
            email_val = str(verified_claims.get("email") or "").strip().lower()
            if verified_claims.get("email_verified") is not True or email_val != GMAIL_PUSH_SENDER:
                return {
                    "status": "rejected",
                    "reason": "unauthorized_sender",
                    "http_status": 403,
                    "events_count": 0,
                }
        elif (claimed_email or "").strip().lower() != GMAIL_PUSH_SENDER:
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
        hid_str = str(payload.get("historyId") or "").strip()
        if not (hid_str.isascii() and hid_str.isdigit()):
            raise ValueError("Missing ASCII numeric historyId")
        incoming_hid = int(hid_str)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return {
            "status": "rejected",
            "reason": "malformed_push_payload",
            "http_status": 400,
            "events_count": 0,
        }

    if expected_mailbox:
        push_mb = str(payload.get("emailAddress") or "").strip().lower()
        if push_mb != expected_mailbox.strip().lower():
            return {
                "status": "rejected",
                "reason": "unexpected_mailbox",
                "http_status": 403,
                "events_count": 0,
            }

    stored_raw = (db.get_bot_state("gmail_history_id") or "").strip()
    if stored_raw and stored_raw.isascii() and stored_raw.isdigit() and incoming_hid <= int(stored_raw):
        return {
            "status": "noop_duplicate",
            "http_status": 200,
            "history_id": str(incoming_hid),
            "events_count": 0,
        }

    try:
        events = sync_inbox_delta(
            db,
            fetcher,
            now_utc=now_utc,
            provider=provider,
            trusted_self_emails=trusted_self_emails,
            raise_on_error=True,
        )
    except Exception as exc:
        status_code = getattr(exc, "status_code", None)
        http_status = 401 if status_code == 401 else 503
        return {
            "status": "error",
            "reason": "auth_error" if http_status == 401 else "sync_failed",
            "http_status": http_status,
            "events_count": 0,
        }

    return {
        "status": "synced",
        "http_status": 200,
        "history_id": db.get_bot_state("gmail_history_id") or str(incoming_hid),
        "events_count": len(events),
    }
