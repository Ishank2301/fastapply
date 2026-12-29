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
    if type(exc).__name__ == "RefreshError" or "invalid_grant" in str(exc).lower():
        return 401
    resp = getattr(exc, "resp", None)
    status = getattr(resp, "status", None) if resp is not None else None
    return int(status) if isinstance(status, (int, str)) and str(status).isascii() and str(status).isdigit() else None


def _decode_b64url(data: str, *, charset: str = "utf-8") -> str:
    padded = data + "=" * (-len(data) % 4)
    raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    try:
        return raw.decode(charset, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _extract_charset(content_type: str) -> str:
    import re

    m = re.search(r"charset\s*=\s*\"?([A-Za-z0-9._-]+)\"?", content_type, flags=re.IGNORECASE)
    return m.group(1) if m else "utf-8"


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
    *,
    message_id: str = "",
    service: Any = None,
    user_id: str = "me",
) -> None:
    part_headers = _parse_headers(part)
    mime = str(part.get("mimeType") or "").lower()
    filename = str(part.get("filename") or "").lower()
    charset = _extract_charset(_header_get(part_headers, "Content-Type"))
    body = part.get("body") or {}
    data = body.get("data")
    att_id = body.get("attachmentId")
    if isinstance(data, str) and data:
        try:
            decoded = _decode_b64url(data, charset=charset)
        except Exception:
            decoded = ""
        if decoded:
            if mime == "text/calendar" or filename.endswith(".ics"):
                ics_chunks.append(decoded)
            elif mime == "text/plain":
                plain_chunks.append(decoded)
            elif mime == "text/html":
                html_chunks.append(decoded)
    elif (
        service is not None
        and message_id
        and isinstance(att_id, str)
        and (mime == "text/calendar" or filename.endswith(".ics"))
        and len(ics_chunks) == 0
    ):
        try:
            att = service.users().messages().attachments().get(
                userId=user_id, messageId=message_id, id=att_id
            ).execute()
            adata = att.get("data") if isinstance(att, dict) else None
            if isinstance(adata, str) and len(adata) <= 350_000:
                ics_chunks.append(_decode_b64url(adata, charset=charset))
        except Exception:
            pass
    for child in part.get("parts") or []:
        if isinstance(child, dict):
            _walk_parts(
                child,
                plain_chunks,
                html_chunks,
                ics_chunks,
                message_id=message_id,
                service=service,
                user_id=user_id,
            )


def _parse_date_utc(date_hdr: str, internal_date_ms: Any) -> datetime:
    if date_hdr:
        try:
            dt = parsedate_to_datetime(date_hdr)
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        except (TypeError, ValueError, IndexError):
            pass
    raw_ms = str(internal_date_ms or "").strip()
    if raw_ms.isascii() and raw_ms.isdigit():
        try:
            return datetime.fromtimestamp(int(raw_ms) / 1000.0, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            pass
    return datetime.now(timezone.utc)


def _html_to_lines(html_text: str) -> str:
    soup = BeautifulSoup(html_text, "html.parser")
    for tag in soup.find_all(["script", "style", "noscript"]):
        tag.decompose()
    return soup.get_text("\n", strip=True)


def parse_gmail_api_message(
    payload: dict[str, Any],
    *,
    service: Any = None,
    user_id: str = "me",
) -> RawEmailMessage:
    """Convert a Gmail API users.messages.get(format='full') dict into RawEmailMessage."""
    root = payload.get("payload") or {}
    headers = _parse_headers(root)
    msg_id = str(payload.get("id") or "")
    plain_chunks: list[str] = []
    html_chunks: list[str] = []
    ics_chunks: list[str] = []
    _walk_parts(
        root,
        plain_chunks,
        html_chunks,
        ics_chunks,
        message_id=msg_id,
        service=service,
        user_id=user_id,
    )

    if plain_chunks:
        body_text = "\n".join(plain_chunks).strip()
    elif html_chunks:
        body_text = _html_to_lines("\n".join(html_chunks))
    else:
        body_text = ""

    # Use first VCALENDAR attachment only so distinct invites never mix fields.
    ics_text = ics_chunks[0].strip() if ics_chunks else None
    return RawEmailMessage(
        gmail_message_id=msg_id,
        thread_id=str(payload.get("threadId") or msg_id),
        from_addr=_header_get(headers, "From"),
        subject=_header_get(headers, "Subject"),
        body_text=body_text,
        headers=headers,
        date_utc=_parse_date_utc(_header_get(headers, "Date"), payload.get("internalDate")),
        ics_text=ics_text,
        content_type=_header_get(headers, "Content-Type") or str(root.get("mimeType") or "text/plain"),
    )


def _advance_local_hid(current: str, candidate: Any) -> str:
    cand = str(candidate or "").strip()
    if not (cand.isascii() and cand.isdigit()):
        return current
    if current.isascii() and current.isdigit():
        return cand if int(cand) > int(current) else current
    return cand


class GmailLiveFetcher:
    """GmailDeltaFetcher backed by google-api-python-client users.history / messages APIs."""

    def __init__(
        self,
        service: Any,
        user_id: str = "me",
        *,
        max_fallback_results: int = 50,
        max_pages: int = 50,
    ) -> None:
        self.service = service
        self.user_id = user_id
        self.max_fallback_results = max_fallback_results
        self.max_pages = max_pages

    def fetch_since(self, history_id: str | None) -> tuple[list[RawEmailMessage], str]:
        users = self.service.users()
        msg_ids: list[str] = []
        seen_ids: set[str] = set()
        latest_hid = str(history_id or "0")

        try:
            if history_id is not None:
                page_token: str | None = None
                seen_tokens: set[str] = set()
                for _ in range(self.max_pages):
                    kwargs: dict[str, Any] = {
                        "userId": self.user_id,
                        "startHistoryId": str(history_id),
                        "historyTypes": ["messageAdded"],
                        "labelId": "INBOX",
                    }
                    if page_token:
                        kwargs["pageToken"] = page_token
                    resp = users.history().list(**kwargs).execute()
                    if resp.get("historyId"):
                        latest_hid = _advance_local_hid(latest_hid, resp["historyId"])
                    for item in resp.get("history") or []:
                        for added in item.get("messagesAdded") or []:
                            mid = str((added.get("message") or {}).get("id") or "")
                            if mid and mid not in seen_ids:
                                seen_ids.add(mid)
                                msg_ids.append(mid)
                    next_token = resp.get("nextPageToken")
                    if not next_token or next_token in seen_tokens:
                        break
                    seen_tokens.add(next_token)
                    page_token = next_token
            else:
                profile = users.getProfile(userId=self.user_id).execute()
                latest_hid = _advance_local_hid("0", profile.get("historyId"))
                resp = users.messages().list(
                    userId=self.user_id,
                    q="newer_than:7d",
                    labelIds=["INBOX"],
                    maxResults=self.max_fallback_results,
                ).execute()
                for entry in resp.get("messages") or []:
                    mid = str(entry.get("id") or "")
                    if mid and mid not in seen_ids:
                        seen_ids.add(mid)
                        msg_ids.append(mid)

            messages: list[RawEmailMessage] = []
            for mid in msg_ids:
                try:
                    raw_msg = users.messages().get(userId=self.user_id, id=mid, format="full").execute()
                    messages.append(parse_gmail_api_message(raw_msg, service=self.service, user_id=self.user_id))
                except Exception as msg_exc:
                    if _extract_status_code(msg_exc) == 404:
                        # Skip messages deleted/trashed between history.list and messages.get.
                        continue
                    raise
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
        self.last_thread_id = None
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


def _write_token_atomic_0600(tok_file: Any, content: str) -> None:
    import os
    import secrets
    import stat

    tok_file.parent.mkdir(parents=True, exist_ok=True)
    if tok_file.exists():
        st = os.lstat(tok_file)
        if stat.S_ISLNK(st.st_mode):
            raise RuntimeError("Refusing to overwrite symlinked OAuth token file.")
    tmp_path = tok_file.parent / f".{tok_file.name}.{secrets.token_hex(6)}.tmp"
    fd = os.open(
        str(tmp_path),
        os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp_path), str(tok_file))
    except Exception:
        if fd >= 0:
            os.close(fd)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def build_gmail_service(
    credentials_path: str,
    token_path: str,
    *,
    interactive: bool | None = None,
) -> Any:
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

    import os
    import stat
    import sys
    from pathlib import Path

    scopes = [
        "https://www.googleapis.com/auth/gmail.send",
        "https://www.googleapis.com/auth/gmail.readonly",
    ]
    tok_file = Path(token_path)
    if tok_file.exists():
        st = os.lstat(tok_file)
        if not stat.S_ISLNK(st.st_mode) and (st.st_mode & 0o077):
            os.chmod(tok_file, 0o600)
    creds = Credentials.from_authorized_user_file(str(tok_file), scopes) if tok_file.exists() else None
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception as exc:
                raise GmailApiError(
                    f"Gmail OAuth token refresh failed (error={type(exc).__name__})",
                    status_code=_extract_status_code(exc) or 401,
                ) from None
        else:
            allow_interactive = sys.stdin.isatty() if interactive is None else interactive
            if not allow_interactive:
                raise RuntimeError("Gmail OAuth token missing/invalid in non-interactive mode.")
            flow = InstalledAppFlow.from_client_secrets_file(credentials_path, scopes)
            creds = flow.run_local_server(port=0)
        _write_token_atomic_0600(tok_file, creds.to_json())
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
    try:
        resp = service.users().watch(
            userId=user_id,
            body={"topicName": topic_name, "labelIds": label_ids or ["INBOX"]},
        ).execute()
    except GmailApiError:
        raise
    except Exception as exc:
        status = _extract_status_code(exc)
        raise GmailApiError(
            f"Gmail watch renewal failed (status={status}, error={type(exc).__name__})",
            status_code=status,
        ) from None
    exp_raw = str(resp.get("expiration") or "").strip()
    if not (exp_raw.isascii() and exp_raw.isdigit()):
        raise RuntimeError("Gmail watch response missing numeric expiration epoch ms.")
    expiry_utc = datetime.fromtimestamp(int(exp_raw) / 1000.0, tz=timezone.utc).isoformat()
    db.set_bot_state("watch_expiry_utc", expiry_utc)
    if resp.get("historyId") and not db.get_bot_state("gmail_history_id"):
        db.advance_history_id(str(resp["historyId"]))
    return expiry_utc
