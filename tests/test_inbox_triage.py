from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapply.db import Database
from fastapply.inbox.gmail_poller import sync_inbox_delta
from fastapply.inbox.pre_filters import (
    RawEmailMessage,
    apply_deterministic_pre_filters,
    extract_relative_deadline_ist,
    strip_forwarded_headers,
)
from fastapply.inbox.triage import triage_message
from fastapply.models import ContactRecord, OutreachDraft, RawOpportunity, TriageEvent


def _seed_app(tmp_path: Path) -> tuple[Database, str, str, str]:
    db = Database(tmp_path / "in.db")
    db.migrate()
    opp = RawOpportunity(
        company_name="Acme",
        company_domain="acme.io",
        title="Backend Engineer",
        external_req_id="4042",
        ats_platform="greenhouse",
        channel_tier=2,
        apply_url="https://job-boards.greenhouse.io/acme/jobs/4042",
        source_url="https://job-boards.greenhouse.io/acme/jobs/4042",
    )
    oid, _ = db.upsert_opportunity(opp, "k-acme-4042", opp.source_url)
    aid = db.stage_application(oid, "i-acme", "apply_plus_note", None, initial_state="AWAITING_APPROVAL")
    db.transition_application(aid, "AWAITING_HUMAN_SUBMIT")
    db.transition_application(aid, "APPLIED", submitted_at="2026-12-27T05:00:00+00:00")
    cid = db.upsert_contact(
        ContactRecord(company_domain="acme.io", full_name="Alice", email="alice@acme.io", verification="valid", country_code="IN")
    )
    return db, oid, aid, cid


def test_deterministic_ooo_bounce_noise_and_ics():
    base_dt = datetime(2026, 12, 28, 6, 0, tzinfo=timezone.utc)

    ooo = RawEmailMessage(
        gmail_message_id="m1",
        thread_id="t1",
        from_addr="alice@acme.io",
        subject="Out of Office",
        body_text="I am out of office and will return on 2027-01-05.",
        headers={"Auto-Submitted": "auto-replied"},
        date_utc=base_dt,
    )
    ev_ooo = apply_deterministic_pre_filters(ooo)
    assert ev_ooo is not None and ev_ooo.category == "OOO"
    assert ev_ooo.suppression.ooo_return_date_utc is not None

    bounce = RawEmailMessage(
        gmail_message_id="m2",
        thread_id="t2",
        from_addr="mailer-daemon@googlemail.com",
        subject="Delivery Status Notification (Failure)",
        body_text="550 5.1.1 The email account alice@acme.io does not exist.",
        headers={"Content-Type": "multipart/report"},
        date_utc=base_dt,
    )
    ev_b = apply_deterministic_pre_filters(bounce)
    assert ev_b is not None and ev_b.category == "HARD_BOUNCE"
    assert ev_b.suppression.permanent_dnc is True

    news = RawEmailMessage(
        gmail_message_id="m3",
        thread_id="t3",
        from_addr="digest@newsletter.example",
        subject="Weekly Tech",
        body_text="Top links this week",
        headers={"List-Unsubscribe": "<mailto:unsub@newsletter.example>"},
        date_utc=base_dt,
    )
    ev_n = apply_deterministic_pre_filters(news)
    assert ev_n is not None and ev_n.category == "NOISE" and ev_n.urgency == "P3"

    ics = (
        "BEGIN:VCALENDAR\nMETHOD:CANCEL\nBEGIN:VEVENT\n"
        "DTSTART:20261229T100000Z\nSUMMARY:Acme Technical Interview\n"
        "END:VEVENT\nEND:VCALENDAR"
    )
    cal = RawEmailMessage(
        gmail_message_id="m4",
        thread_id="t4",
        from_addr="recruiting@acme.io",
        subject="Canceled: Acme Interview",
        body_text="Meeting canceled",
        headers={},
        date_utc=base_dt,
        ics_text=ics,
    )
    ev_cal = apply_deterministic_pre_filters(cal)
    assert ev_cal is not None and ev_cal.urgency == "P0" and ev_cal.category == "INTERVIEW_INVITE"
    assert "+05:30" in (ev_cal.deadline.iso_ist or "")


def test_fwd_strip_relative_deadline_and_new_thread_matching(tmp_path: Path):
    db, _, aid, cid = _seed_app(tmp_path)
    sent_dt = datetime(2026, 12, 28, 6, 0, tzinfo=timezone.utc)  # 11:30 IST

    orig_from, orig_body = strip_forwarded_headers(
        "---------- Forwarded message ---------\n"
        "From: Sarah Recruiter <sarah@acme.io>\n"
        "Subject: Online Assessment\n\n"
        "Please complete within 48 hours on CodeSignal.",
        "me@gmail.com",
        trusted_self_emails={"me@gmail.com"},
    )
    assert orig_from == "sarah@acme.io"
    assert "48 hours" in orig_body

    iso_utc, iso_ist, hrs = extract_relative_deadline_ist(orig_body, sent_dt)
    assert iso_utc == "2026-12-30T06:00:00+00:00"
    assert iso_ist == "2026-12-30T11:30:00+05:30"
    assert hrs == 48.0

    # New thread (no In-Reply-To) matches active 90d application via corporate domain @acme.io
    reply = RawEmailMessage(
        gmail_message_id="m5",
        thread_id="brand-new-thread",
        from_addr="sarah@acme.io",
        subject="Assessment Link for Backend Engineer",
        body_text="Please complete within 48 hours: https://codesignal.com/oa/123",
        headers={},
        date_utc=sent_dt,
    )
    ev = triage_message(reply, db)
    assert ev.application_id == aid
    assert ev.company_match.matched_via == "sender_domain"
    assert ev.category == "OA_ASSESSMENT"
    assert ev.deadline.iso_ist == "2026-12-30T11:30:00+05:30"

    # Low-confidence agency reply routes to P2 manual review
    class AgencyProvider:
        def classify(self, msg: RawEmailMessage, candidates: list[dict]) -> TriageEvent:
            return TriageEvent(
                event_id=msg.gmail_message_id,
                thread_id=msg.thread_id,
                category="RECRUITER_SCREEN",
                urgency="P1",
                confidence_score=0.55,
            )

    agency = RawEmailMessage(
        gmail_message_id="m6",
        thread_id="ag-t",
        from_addr="jobs@mystery-staffing.io",
        subject="Series B fintech opportunity",
        body_text="Interested in chatting?",
        headers={},
        date_utc=sent_dt,
    )
    ev_ag = triage_message(agency, db, provider=AgencyProvider())
    assert ev_ag.urgency == "P2"
    assert "manual_review" in ev_ag.edge_case_flags
    assert cid
    db.close()


def test_sync_inbox_delta_suppresses_referral_handles_404_and_401(tmp_path: Path):
    db, _, aid, cid = _seed_app(tmp_path)
    now = datetime(2026, 12, 28, 8, 0, tzinfo=timezone.utc)
    # Queue pending follow-up at acme.io
    fu_id = db.queue_outreach(
        cid,
        OutreachDraft(
            application_id=aid,
            contact_email="alice@acme.io",
            sequence_step=1,
            subject="Re: Role",
            body_plain="Following up",
            scheduled_for_utc=(now + timedelta(days=3)).isoformat(),
        ),
    )

    class FakeFetcher:
        def __init__(self, messages, new_hid="200", err=None):
            self.messages = messages
            self.new_hid = new_hid
            self.err = err

        def fetch_since(self, history_id: str | None) -> tuple[list[RawEmailMessage], str]:
            if self.err:
                raise self.err
            return self.messages, self.new_hid

    ref_msg = RawEmailMessage(
        gmail_message_id="m-ref",
        thread_id="t-ref",
        from_addr="alice@acme.io",
        subject="Referral link for you",
        body_text="Here is your referral link: https://boards.greenhouse.io/acme/jobs/4042?gh_src=xyz123",
        headers={},
        date_utc=now,
    )
    events = sync_inbox_delta(db, FakeFetcher([ref_msg], "205"), now_utc=now)
    assert len(events) == 1 and events[0].category == "REFERRAL_GRANTED"
    assert db.get_bot_state("gmail_history_id") == "205"
    assert db.get_bot_state("oauth_ok") == "1"
    # Pending follow-up auto-suppressed on referral grant!
    row = db.conn.execute("SELECT status FROM outreach_events WHERE id = ?", (fu_id,)).fetchone()
    assert row["status"] == "suppressed"

    # HTTP 404 stale historyId triggers bounded resync fallback without crash
    class StaleHistoryError(RuntimeError):
        status_code = 404

    class ResyncFetcher:
        def __init__(self):
            self.calls = 0

        def fetch_since(self, history_id: str | None):
            self.calls += 1
            if self.calls == 1 and history_id is not None:
                raise StaleHistoryError("historyId too old")
            return [], "300"

    rf = ResyncFetcher()
    sync_inbox_delta(db, rf, now_utc=now)
    assert rf.calls == 2 and db.get_bot_state("gmail_history_id") == "300"

    # HTTP 401 marks OAuth canary failed
    class AuthErr(RuntimeError):
        status_code = 401

    sync_inbox_delta(db, FakeFetcher([], err=AuthErr("invalid_grant")), now_utc=now)
    assert db.get_bot_state("oauth_ok") == "0"
    db.close()
