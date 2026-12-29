from __future__ import annotations

import base64
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fastapply.db import Database
from fastapply.inbox.gmail_live import (
    GmailLiveFetcher,
    GmailLiveTransport,
    parse_gmail_api_message,
    renew_gmail_watch,
)
from fastapply.inbox.pubsub import GMAIL_PUSH_SENDER, handle_pubsub_push


def _b64u(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


class _FakeExec:
    def __init__(self, payload: Any = None, exc: Exception | None = None) -> None:
        self._payload = payload
        self._exc = exc

    def execute(self) -> Any:
        if self._exc is not None:
            raise self._exc
        return self._payload


class _FakeHttpError(Exception):
    def __init__(self, status: int, msg: str = "http error") -> None:
        super().__init__(msg)
        self.resp = type("Resp", (), {"status": status})()


class _FakeUsersResource:
    def __init__(
        self,
        *,
        history_pages: list[dict[str, Any]] | None = None,
        history_exc: Exception | None = None,
        messages_by_id: dict[str, dict[str, Any]] | None = None,
        list_ids: list[str] | None = None,
        profile_hid: str = "200",
        watch_resp: dict[str, Any] | None = None,
        send_resp: dict[str, Any] | None = None,
    ) -> None:
        self.history_pages = history_pages or []
        self.history_exc = history_exc
        self.messages_by_id = messages_by_id or {}
        self.list_ids = list_ids or []
        self.profile_hid = profile_hid
        self.watch_resp = watch_resp or {"historyId": "500", "expiration": "1798500000000"}
        self.send_resp = send_resp or {"id": "gm-1", "threadId": "th-99"}
        self.history_calls: list[dict[str, Any]] = []
        self.list_calls: list[dict[str, Any]] = []
        self.sent_bodies: list[dict[str, Any]] = []
        self.watch_bodies: list[dict[str, Any]] = []

    def getProfile(self, **kwargs: Any) -> _FakeExec:
        return _FakeExec({"historyId": self.profile_hid})

    def watch(self, **kwargs: Any) -> _FakeExec:
        self.watch_bodies.append(kwargs)
        return _FakeExec(self.watch_resp)

    def history(self) -> Any:
        parent = self

        class _H:
            def list(self, **kwargs: Any) -> _FakeExec:
                parent.history_calls.append(kwargs)
                if parent.history_exc is not None:
                    return _FakeExec(exc=parent.history_exc)
                idx = 0 if not kwargs.get("pageToken") else int(kwargs["pageToken"])
                return _FakeExec(parent.history_pages[idx])

        return _H()

    def messages(self) -> Any:
        parent = self

        class _M:
            def list(self, **kwargs: Any) -> _FakeExec:
                parent.list_calls.append(kwargs)
                return _FakeExec({"messages": [{"id": i} for i in parent.list_ids]})

            def get(self, **kwargs: Any) -> _FakeExec:
                return _FakeExec(parent.messages_by_id[kwargs["id"]])

            def send(self, **kwargs: Any) -> _FakeExec:
                parent.sent_bodies.append(kwargs["body"])
                return _FakeExec(parent.send_resp)

        return _M()


class _FakeService:
    def __init__(self, users_res: _FakeUsersResource) -> None:
        self._users = users_res

    def users(self) -> _FakeUsersResource:
        return self._users


def _sample_api_msg(msg_id: str = "m1", body: str = "Interview tomorrow!", with_ics: bool = False) -> dict[str, Any]:
    parts: list[dict[str, Any]] = [
        {"mimeType": "text/plain", "body": {"data": _b64u(body)}},
    ]
    if with_ics:
        parts.append(
            {
                "mimeType": "text/calendar",
                "filename": "invite.ics",
                "body": {"data": _b64u("BEGIN:VCALENDAR\nDTSTART:20261230T100000Z\nEND:VCALENDAR")},
            }
        )
    return {
        "id": msg_id,
        "threadId": f"th-{msg_id}",
        "internalDate": "1798520000000",
        "payload": {
            "mimeType": "multipart/mixed",
            "headers": [
                {"name": "From", "value": "Recruiter <recruiter@acme.io>"},
                {"name": "Subject", "value": "Interview invite"},
                {"name": "Date", "value": "Tue, 29 Dec 2026 06:00:00 +0000"},
                {"name": "Content-Type", "value": "multipart/mixed; boundary=x"},
            ],
            "parts": parts,
        },
    }


def test_parse_gmail_api_message_decodes_headers_body_and_ics():
    parsed = parse_gmail_api_message(_sample_api_msg("m42", "Let's chat", with_ics=True))
    assert parsed.gmail_message_id == "m42"
    assert parsed.thread_id == "th-m42"
    assert parsed.from_addr == "Recruiter <recruiter@acme.io>"
    assert parsed.body_text == "Let's chat"
    assert parsed.ics_text is not None and "DTSTART:20261230T100000Z" in parsed.ics_text
    assert parsed.date_utc.tzinfo is not None


def test_gmail_live_fetcher_paginates_history_and_surfaces_404_status():
    msg = _sample_api_msg("m1", "Quick question")
    users = _FakeUsersResource(
        history_pages=[
            {"historyId": "105", "nextPageToken": "1", "history": [{"messagesAdded": [{"message": {"id": "m1"}}]}]},
            {"historyId": "110", "history": [{"messagesAdded": [{"message": {"id": "m1"}}]}]},
        ],
        messages_by_id={"m1": msg},
    )
    fetcher = GmailLiveFetcher(_FakeService(users))
    msgs, hid = fetcher.fetch_since("100")
    assert len(msgs) == 1
    assert hid == "110"
    assert len(users.history_calls) == 2

    users_404 = _FakeUsersResource(history_exc=_FakeHttpError(404, "not found"))
    with pytest.raises(Exception) as exc_info:
        GmailLiveFetcher(_FakeService(users_404)).fetch_since("99")
    assert getattr(exc_info.value, "status_code", None) == 404

    users_init = _FakeUsersResource(list_ids=["m1"], messages_by_id={"m1": msg}, profile_hid="300")
    init_msgs, init_hid = GmailLiveFetcher(_FakeService(users_init)).fetch_since(None)
    assert len(init_msgs) == 1
    assert init_hid == "300"
    assert users_init.list_calls[0]["q"] == "newer_than:7d"


def test_gmail_live_transport_and_watch_renewal(tmp_path: Path):
    users = _FakeUsersResource(
        watch_resp={"historyId": "555", "expiration": "1799100000000"},
        send_resp={"id": "gm-9", "threadId": "th-77"},
    )
    svc = _FakeService(users)
    tx = GmailLiveTransport(svc, "me@custom.dev")
    rfc_id = tx(
        {
            "contact_email": "founder@nova.ai",
            "subject": "Quick note",
            "body_plain": "Hello there",
            "gmail_thread_id": "th-77",
        }
    )
    assert rfc_id.startswith("<") and rfc_id.endswith(">")
    assert tx.last_thread_id == "th-77"
    assert users.sent_bodies[0]["threadId"] == "th-77"
    raw_bytes = base64.urlsafe_b64decode(users.sent_bodies[0]["raw"] + "==")
    assert b"founder@nova.ai" in raw_bytes

    db = Database(tmp_path / "watch.db")
    db.migrate()
    expiry = renew_gmail_watch(svc, db, topic_name="projects/demo/topics/gmail-push")
    assert expiry.startswith("2027-") or expiry.startswith("2026-")
    assert db.get_bot_state("watch_expiry_utc") == expiry
    assert db.get_bot_state("gmail_history_id") == "555"
    db.close()


def test_pubsub_push_auth_check_and_history_dedupe(tmp_path: Path):
    db = Database(tmp_path / "ps.db")
    db.migrate()
    db.set_bot_state("gmail_history_id", "200")
    now = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)

    calls = 0

    class _SpyFetcher:
        def fetch_since(self, history_id: str | None):
            nonlocal calls
            calls += 1
            return ([parse_gmail_api_message(_sample_api_msg("m9", "We'd love to schedule an interview"))], "250")

    def _envelope(hid: int) -> dict[str, Any]:
        payload = json.dumps({"emailAddress": "me@custom.dev", "historyId": hid})
        return {"message": {"data": _b64u(payload)}}

    # Wrong sender must be rejected with 403 and never touch fetcher.
    rej = handle_pubsub_push(
        _envelope(250), db, _SpyFetcher(), now_utc=now, claimed_email="attacker@evil.io", verify_sender=True
    )
    assert rej["status"] == "rejected" and rej["http_status"] == 403
    assert calls == 0

    # Stale/duplicate historyId <= 200 must ACK 200 cleanly without calling Gmail API.
    dup = handle_pubsub_push(
        _envelope(195), db, _SpyFetcher(), now_utc=now, claimed_email=GMAIL_PUSH_SENDER, verify_sender=True
    )
    assert dup["status"] == "noop_duplicate" and dup["http_status"] == 200
    assert calls == 0

    # Malformed base64 JSON must reject cleanly with 400.
    bad = handle_pubsub_push(
        {"message": {"data": _b64u("not-json")}}, db, _SpyFetcher(), now_utc=now, claimed_email=GMAIL_PUSH_SENDER
    )
    assert bad["status"] == "rejected" and bad["http_status"] == 400

    # Fresh historyId > 200 triggers delta sync and advances cursor.
    ok = handle_pubsub_push(
        _envelope(250), db, _SpyFetcher(), now_utc=now, claimed_email=GMAIL_PUSH_SENDER, verify_sender=True
    )
    assert ok["status"] == "synced" and ok["http_status"] == 200 and ok["events_count"] == 1
    assert calls == 1
    assert db.get_bot_state("gmail_history_id") == "250"
    db.close()
