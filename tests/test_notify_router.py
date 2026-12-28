from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import respx

from fastapply.db import Database
from fastapply.models import ContactRecord, DeadlineInfo, OutreachDraft, TriageEvent
from fastapply.notify.pushover import PushoverClient
from fastapply.notify.router import evaluate_health, is_quiet_hours_ist, route_event
from fastapply.notify.telegram import TelegramClient


@respx.mock
def test_pushover_redacts_tokens_on_http_error():
    app_tok = "PO_APP_SECRET_111"
    user_key = "PO_USER_SECRET_222"
    respx.post("https://api.pushover.net/1/messages.json").mock(
        return_value=httpx.Response(400, json={"errors": ["invalid"]})
    )
    po = PushoverClient(app_token=app_tok, user_key=user_key)
    with pytest.raises(RuntimeError) as exc_info:
        po.send_alarm("Offer Alert", "Check inbox")
    assert app_tok not in str(exc_info.value)
    assert user_key not in str(exc_info.value)
    assert "400" in str(exc_info.value)


def test_quiet_hours_ist_wraps_midnight():
    # 01:00 IST == 19:30 UTC previous day
    quiet_dt = datetime(2026, 12, 28, 19, 30, tzinfo=timezone.utc)
    # 08:00 IST == 02:30 UTC same day
    active_dt = datetime(2026, 12, 29, 2, 30, tzinfo=timezone.utc)
    assert is_quiet_hours_ist(quiet_dt, ["23:00", "07:30"]) is True
    assert is_quiet_hours_ist(active_dt, ["23:00", "07:30"]) is False


def test_route_event_p0_bypasses_quiet_hours_and_p1_defers(tmp_path: Path):
    db = Database(tmp_path / "r.db")
    db.migrate()
    tg_calls: list[str] = []
    po_calls: list[dict] = []

    class FakeTG(TelegramClient):
        def __init__(self):
            super().__init__(bot_token=None, chat_id="1")

        def send_message(self, text: str, reply_markup=None):
            tg_calls.append(text)
            return {"ok": True}

    class FakePO(PushoverClient):
        def __init__(self):
            super().__init__(app_token=None, user_key=None)

        def send_alarm(self, title: str, message: str, *, priority: int = 2, retry_s: int = 300, expire_s: int = 3600):
            po_calls.append({"title": title, "priority": priority})
            return {"ok": True}

    quiet_now = datetime(2026, 12, 28, 19, 30, tzinfo=timezone.utc)  # 01:00 IST
    tg, po = FakeTG(), FakePO()

    p0 = TriageEvent(event_id="e0", category="OFFER", urgency="P0", action_required="REVIEW_OFFER")
    assert route_event(p0, db, tg, po, now_utc=quiet_now, quiet_hours=["23:00", "07:30"]) == "sent_p0"
    assert len(tg_calls) == 1 and len(po_calls) == 1 and po_calls[0]["priority"] == 2

    p1_normal = TriageEvent(event_id="e1", category="RECRUITER_SCREEN", urgency="P1")
    assert route_event(p1_normal, db, tg, po, now_utc=quiet_now, quiet_hours=["23:00", "07:30"]) == "deferred_quiet_hours"
    assert len(tg_calls) == 1

    p1_urgent_oa = TriageEvent(
        event_id="e2",
        category="OA_ASSESSMENT",
        urgency="P1",
        deadline=DeadlineInfo(hours_remaining=18.0, iso_ist="2026-12-29T19:00:00+05:30"),
    )
    assert route_event(p1_urgent_oa, db, tg, po, now_utc=quiet_now, quiet_hours=["23:00", "07:30"]) == "sent_p1"
    assert len(tg_calls) == 2

    p2 = TriageEvent(event_id="e3", category="ATS_CONFIRMATION", urgency="P2")
    assert route_event(p2, db, tg, po, now_utc=quiet_now, quiet_hours=["23:00", "07:30"]) == "batched_p2"
    db.close()


def test_evaluate_health_flags_oauth_watch_silent_gap_and_bounce_breaker(tmp_path: Path):
    db = Database(tmp_path / "h.db")
    db.migrate()
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    db.set_bot_state("last_inbox_sync_utc", (now - timedelta(hours=8)).isoformat())

    for i in range(15):
        cid = db.upsert_contact(ContactRecord(company_domain=f"c{i}.io", full_name=f"P{i}", email=f"p{i}@c{i}.io", verification="valid", country_code="IN"))
        oid = db.queue_outreach(cid, OutreachDraft(contact_email=f"p{i}@c{i}.io", sequence_step=0, subject="S", body_plain="B", scheduled_for_utc=now.isoformat()))
        db.record_outreach_sent(oid, f"<m{i}>", f"t{i}", now.isoformat())
        if i < 2:
            db.mark_outreach_bounced_for_email(f"p{i}@c{i}.io")

    status = evaluate_health(
        db,
        now_utc=now,
        oauth_ok=False,
        watch_expiry_utc=now + timedelta(hours=10),
    )
    assert status.healthy is False
    assert status.urgency == "P0"
    joined = " ".join(status.alerts).lower()
    assert "oauth" in joined
    assert "watch" in joined
    assert "silent" in joined
    assert "bounce" in joined
    db.close()
