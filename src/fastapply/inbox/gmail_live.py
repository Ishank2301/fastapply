from __future__ import annotations

import base64
from datetime import datetime, timezone
from email.utils import make_msgid, parsedate_to_datetime
from typing import Any

from bs4 import BeautifulSoup

from fastapply.db import Database
from fastapply.inbox.pre_filters import RawEmailMessage
from fastapply.referral.gmail_sender import build_rfc5322_plain_message


class GmailApiError(RuntimeError):
    """Normalized Gmail API error exposing HTTP status_code for sync_inbox_delta."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _extract_status_code(exc: Exception) -> int | None:
    direct = getattr(exc, "status_code", None)
    if isinstance(direct, int):
        return direct
    resp = getattr(exc, "resp", None)
    status = getattr(resp, "status", None) if resp is not None else None
    return int(status) if isinstance(status, (int, str)) and str(status).isdigit() else None


def _decode_b64url(data: str) -> str:
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")


def _parse_headers(payload: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for item in payload.get("headers") or []:
        name = str(item.get("name") or "").strip()
        if name:
            headers[name] = str(item.get("value") or "")
    return headers


def _header_get(headers: dict[str, str], key: str) -> str:
    kl = key.lower()
    for k, v in headers.items():
        if k.lower() == kl:
            return v
    return ""


def _walk_parts(
    part: dict[str, Any],
    plain_chunks: list[str],
    html_chunks: list[str],
    ics_chunks: list[str],
) -> None:
    mime = str(part.get("mimeType") or "").lower()
    filename = str(part.get("filename") or "").lower()
    body = part.get("body") or {}
    data = body.get("data")
    if isinstance(data, str) and data:
        decoded = _decode_b64url(data)
        if mime == "text/calendar" or filename.endswith(".ics"):
            ics_chunks.append(decoded)
        elif mime == "text/plain":
            plain_chunks.append(decoded)
        elif mime == "text/html":
            html_chunks.append(decoded)
    for child in part.get("parts") or []:
        if isinstance(child, dict):
            _walk_parts(child, plain_chunks, html_chunks, ics_chunks)


def _parse_date_utc(date_hdr: str, internal_date_ms: Any) -> datetime:
    if date_hdr:
        try:
            dt = parsedate_to_datetime(date_hdr)
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        except (TypeError, ValueError, IndexError):
            pass
    if internal_date_ms is not None and str(internal_date_ms).isdigit():
        return datetime.fromtimestamp(int(internal_date_ms) / 1000.0, tz=timezone.utc)
    return datetime.now(timezone.utc)


def parse_gmail_api_message(payload: dict[str, Any]) -> RawEmailMessage:
    """Convert a Gmail API users.messages.get(format='full') dict into RawEmailMessage."""
    root = payload.get("payload") or {}
    headers = _parse_headers(root)
    plain_chunks: list[str] = []
    html_chunks: list[str] = []
    ics_chunks: list[str] = []
    _walk_parts(root, plain_chunks, html_chunks, ics_chunks)

    if plain_chunks:
        body_text = "\n".join(plain_chunks).strip()
    elif html_chunks:
        body_text = BeautifulSoup("\n".join(html_chunks), "html.parser").get_text(" ", strip=True)
    else:
        body_text = ""

    return RawEmailMessage(
        gmail_message_id=str(payload.get("id") or ""),
        thread_id=str(payload.get("threadId") or payload.get("id") or ""),
        from_addr=_header_get(headers, "From"),
        subject=_header_get(headers, "Subject"),
        body_text=body_text,
        headers=headers,
        date_utc=_parse_date_utc(_header_get(headers, "Date"), payload.get("internalDate")),
        ics_text="\n".join(ics_chunks).strip() or None,
        content_type=_header_get(headers, "Content-Type") or str(root.get("mimeType") or "text/plain"),
    )


class GmailLiveFetcher:
    """GmailDeltaFetcher backed by google-api-python-client users.history / messages APIs."""

    def __init__(
        self,
        service: Any,
        user_id: str = "me",
        *,
        max_fallback_results: int = 50,
    ) -> None:
        self.service = service
        self.user_id = user_id
        self.max_fallback_results = max_fallback_results

    def fetch_since(self, history_id: str | None) -> tuple[list[RawEmailMessage], str]:
        users = self.service.users()
        msg_ids: list[str] = []
        seen_ids: set[str] = set()
        latest_hid = str(history_id or "0")

        try:
            if history_id is not None:
                page_token: str | None = None
                while True:
                    kwargs: dict[str, Any] = {
                        "userId": self.user_id,
                        "startHistoryId": str(history_id),
                        "historyTypes": ["messageAdded"],
                    }
                    if page_token:
                        kwargs["pageToken"] = page_token
                    resp = users.history().list(**kwargs).execute()
                    if resp.get("historyId"):
                        latest_hid = str(resp["historyId"])
                    for item in resp.get("history") or []:
                        for added in item.get("messagesAdded") or []:
                            mid = str((added.get("message") or {}).get("id") or "")
                            if mid and mid not in seen_ids:
                                seen_ids.add(mid)
                                msg_ids.append(mid)
                    page_token = resp.get("nextPageToken")
                    if not page_token:
                        break
            else:
                profile = users.getProfile(userId=self.user_id).execute()
                latest_hid = str(profile.get("historyId") or "0")
                resp = users.messages().list(
                    userId=self.user_id,
                    q="newer_than:7d",
                    maxResults=self.max_fallback_results,
                ).execute()
                for entry in resp.get("messages") or []:
                    mid = str(entry.get("id") or "")
                    if mid and mid not in seen_ids:
                        seen_ids.add(mid)
                        msg_ids.append(mid)

            messages: list[RawEmailMessage] = []
            for mid in msg_ids:
                raw_msg = users.messages().get(userId=self.user_id, id=mid, format="full").execute()
                messages.append(parse_gmail_api_message(raw_msg))
            return messages, latest_hid
        except GmailApiError:
            raise
        except Exception as exc:
            status = _extract_status_code(exc)
            raise GmailApiError(
                f"Gmail API fetch failed (status={status}, error={type(exc).__name__})",
                status_code=status,
            ) from None


class GmailLiveTransport:
    """EmailTransport callable that sends plain-text RFC 5322 mail via Gmail API."""

    def __init__(self, service: Any, sender_email: str, user_id: str = "me") -> None:
        self.service = service
        self.sender_email = sender_email
        self.user_id = user_id
        self.last_thread_id: str | None = None

    def __call__(self, draft: dict[str, Any]) -> str:
        msg = build_rfc5322_plain_message(self.sender_email, draft)
        domain = self.sender_email.split("@", 1)[1] if "@" in self.sender_email else "localhost"
        if not msg.get("Message-ID"):
            msg["Message-ID"] = make_msgid(domain=domain)
        rfc_id = str(msg["Message-ID"])
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
        body: dict[str, Any] = {"raw": raw}
        if draft.get("gmail_thread_id"):
            body["threadId"] = str(draft["gmail_thread_id"])
        try:
            resp = self.service.users().messages().send(userId=self.user_id, body=body).execute()
        except Exception as exc:
            status = _extract_status_code(exc)
            raise GmailApiError(
                f"Gmail API send failed (status={status}, error={type(exc).__name__})",
                status_code=status,
            ) from None
        self.last_thread_id = str(resp["threadId"]) if resp.get("threadId") else None
        return rfc_id


def build_gmail_service(credentials_path: str, token_path: str) -> Any:
    """Lazily construct an authenticated Gmail v1 service (requires optional 'gmail' extra)."""
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ImportError as exc:
        raise RuntimeError(
            "Live Gmail integration requires optional extra: pip install '.[gmail]'."
        ) from exc

    scopes = [
        "https://www.googleapis.com/auth/gmail.send",
        "https://www.googleapis.com/auth/gmail.readonly",
    ]
    import os
    from pathlib import Path

    tok_file = Path(token_path)
    creds = Credentials.from_authorized_user_file(str(tok_file), scopes) if tok_file.exists() else None
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(credentials_path, scopes)
            creds = flow.run_local_server(port=0)
        tok_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(tok_file), os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(creds.to_json())
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def renew_gmail_watch(
    service: Any,
    db: Database,
    *,
    topic_name: str,
    user_id: str = "me",
    label_ids: list[str] | None = None,
) -> str:
    """Call users.watch and persist expiry timestamp (and seed historyId if unset)."""
    resp = service.users().watch(
        userId=user_id,
        body={"topicName": topic_name, "labelIds": label_ids or ["INBOX"]},
    ).execute()
    exp_raw = resp.get("expiration")
    if exp_raw is None or not str(exp_raw).isdigit():
        raise RuntimeError("Gmail watch response missing numeric expiration epoch ms.")
    expiry_utc = datetime.fromtimestamp(int(exp_raw) / 1000.0, tz=timezone.utc).isoformat()
    db.set_bot_state("watch_expiry_utc", expiry_utc)
    if resp.get("historyId") and not db.get_bot_state("gmail_history_id"):
        db.set_bot_state("gmail_history_id", str(resp["historyId"]))
    return expiry_utc
