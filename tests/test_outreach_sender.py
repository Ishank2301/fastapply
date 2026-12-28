from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from fastapply.config import load_config, load_ledger
from fastapply.db import Database
from fastapply.models import ContactRecord, OutreachDraft, RawOpportunity
from fastapply.referral.gmail_sender import GmailSender, check_oauth_mode_warning
from fastapply.referral.outreach import (
    compute_send_window_utc,
    draft_referral_sequence,
    organic_ramp_cap,
)


def _setup(tmp_path: Path) -> tuple[Database, str, str]:
    db = Database(tmp_path / "out.db")
    db.migrate()
    opp = RawOpportunity(
        company_name="Nova",
        company_domain="nova.ai",
        title="Backend Engineer",
        external_req_id="NV-1",
        ats_platform="ashby",
        channel_tier=2,
        apply_url="https://jobs.ashbyhq.com/nova/nv1",
        source_url="https://jobs.ashbyhq.com/nova/nv1",
        jd_text="Python Go Postgres Distributed Systems",
    )
    oid, _ = db.upsert_opportunity(opp, "k-nv1", opp.source_url)
    aid = db.stage_application(oid, "i-nv1", "apply_plus_note", None, initial_state="AWAITING_APPROVAL")
    return db, oid, aid


def test_organic_ramp_caps_and_oauth_warning():
    start = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    assert organic_ramp_cap(start, start + timedelta(days=2), 25) == 5
    assert organic_ramp_cap(start, start + timedelta(days=10), 25) == 10
    assert organic_ramp_cap(start, start + timedelta(days=17), 25) == 20
    assert organic_ramp_cap(start, start + timedelta(days=30), 25) == 25
    assert organic_ramp_cap(start, start + timedelta(days=30), 40) == 30
    assert check_oauth_mode_warning("workspace_internal") is None
    assert "7-day" in (check_oauth_mode_warning("personal_published_unverified") or "").lower() or "unverified" in (
        check_oauth_mode_warning("personal_published_unverified") or ""
    ).lower()


def test_draft_blocks_germany_and_non_valid_emails():
    ledger = load_ledger(Path("data/career_ledger.example.yaml"))
    now = datetime(2026, 12, 29, 4, 0, tzinfo=timezone.utc)  # Tue
    opp = {"company_name": "Nova", "title": "Backend Engineer", "external_req_id": "NV-1", "timing_strategy": "apply_plus_note"}

    for bad_c in (
        ContactRecord(company_domain="de.io", full_name="Hans", email="hans@de.io", verification="valid", country_code="DE"),
        ContactRecord(company_domain="x.io", full_name="A", email="a@x.io", verification="catch_all", country_code="US"),
        ContactRecord(company_domain="x.io", full_name="B", email="b@x.io", verification="invalid", country_code="IN"),
        ContactRecord(company_domain="x.io", full_name="C", email="c@x.io", verification="unverified", country_code="IN"),
        ContactRecord(company_domain="x.io", full_name="D", email="d@x.io", verification="valid", country_code="IN", do_not_contact=True),
    ):
        with pytest.raises(ValueError):
            draft_referral_sequence(bad_c, ledger, opp, resume_public_url="https://example.dev/r.pdf", now_utc=now)


def test_draft_sequence_plain_text_zero_pixel_and_followups():
    ledger = load_ledger(Path("data/career_ledger.example.yaml"))
    now = datetime(2026, 12, 29, 4, 0, tzinfo=timezone.utc)
    c = ContactRecord(company_domain="nova.ai", full_name="Priya CTO", role_persona="founder", email="priya@nova.ai", verification="valid", country_code="IN")
    opp = {"id": "app1", "company_name": "Nova", "title": "Backend Engineer", "external_req_id": "NV-1", "timing_strategy": "apply_plus_note"}
    seq = draft_referral_sequence(c, ledger, opp, resume_public_url="https://example.dev/r.pdf", now_utc=now)
    assert len(seq) == 3  # step 0 + FU1 (+4 bd) + FU2 (+10 bd)
    assert not seq[0].subject.lower().startswith("re:")
    assert seq[1].subject.startswith("Re: ")
    assert seq[2].subject.startswith("Re: ")
    for d in seq:
        assert "<img" not in d.body_plain.lower()
        assert "bit.ly" not in d.body_plain.lower()
        assert d.body_plain.count("https://") <= 2
    assert len(seq[0].body_plain.split()) <= 115
    assert len(seq[1].body_plain.split()) <= 60
    assert len(seq[2].body_plain.split()) <= 50


def test_compute_send_window_utc_dst_and_business_day():
    # Saturday Dec 26 2026 -> advances to Tue Dec 29 (skips weekend + Mon early triage)
    sat = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
    win_us = compute_send_window_utc("US", sat)
    ny = win_us.astimezone(ZoneInfo("America/New_York"))
    assert ny.weekday() in (1, 2, 3)  # Tue-Thu
    assert 9 <= ny.hour <= 12


def test_sender_enforces_direct_block_company_cooldown_and_bounce_breaker(tmp_path: Path):
    cfg = load_config(Path("config/fastapply_config.example.yaml"))
    db, _, aid = _setup(tmp_path)
    now = datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc)
    warmup = now - timedelta(days=30)

    # DE contact force-inserted directly into DB MUST still be blocked by GmailSender
    de_cid = db.upsert_contact(ContactRecord(company_domain="de.io", full_name="Hans", email="hans@de.io", verification="valid", country_code="DE"))
    db.queue_outreach(de_cid, OutreachDraft(application_id=aid, contact_email="hans@de.io", sequence_step=0, subject="Hi", body_plain="Hello", scheduled_for_utc=(now - timedelta(minutes=1)).isoformat()))

    # 2 valid contacts + 1 extra (max_concurrent_contacts_per_co = 2)
    c1 = db.upsert_contact(ContactRecord(company_domain="nova.ai", full_name="A", email="a@nova.ai", verification="valid", country_code="IN"))
    c2 = db.upsert_contact(ContactRecord(company_domain="nova.ai", full_name="B", email="b@nova.ai", verification="valid", country_code="IN"))
    c3 = db.upsert_contact(ContactRecord(company_domain="nova.ai", full_name="C", email="c@nova.ai", verification="valid", country_code="IN"))
    for cid, em in ((c1, "a@nova.ai"), (c2, "b@nova.ai"), (c3, "c@nova.ai")):
        db.queue_outreach(cid, OutreachDraft(application_id=aid, contact_email=em, sequence_step=0, subject="Role", body_plain="Hi", scheduled_for_utc=(now - timedelta(minutes=5)).isoformat()))

    sent_payloads: list[dict] = []

    def fake_transport(draft: dict) -> str:
        sent_payloads.append(draft)
        return f"<msg-{len(sent_payloads)}@example.dev>"

    sender = GmailSender(transport=fake_transport)
    sent_ids = sender.send_due_outreach(db, cfg, now_utc=now, warmup_start_utc=warmup, dry_run=False)
    assert len(sent_ids) == 2  # DE blocked + 3rd company contact blocked by cooldown!
    assert {p["contact_email"] for p in sent_payloads} == {"a@nova.ai", "b@nova.ai"}

    # Small sample bounce (1/5) does NOT trip breaker
    assert db.rolling_7d_bounce_rate(now) == (0.0, 2)

    # Seed 16 sent + 4 bounced (20% > 3%, n=20 >= 15) -> trips breaker and freezes outbound
    for i in range(16):
        cx = db.upsert_contact(ContactRecord(company_domain=f"co{i}.io", full_name=f"P{i}", email=f"p{i}@co{i}.io", verification="valid", country_code="IN"))
        oid_msg = db.queue_outreach(cx, OutreachDraft(application_id=None, contact_email=f"p{i}@co{i}.io", sequence_step=0, subject="Hi", body_plain="Hi", scheduled_for_utc=now.isoformat()))
        db.record_outreach_sent(oid_msg, f"<b{i}@example.dev>", f"th{i}", now.isoformat())
        if i < 4:
            db.conn.execute("UPDATE outreach_events SET status = 'bounced' WHERE id = ?", (oid_msg,))
    db.conn.commit()
    rate, sample = db.rolling_7d_bounce_rate(now)
    assert sample >= 15 and rate > 3.0

    c_new = db.upsert_contact(ContactRecord(company_domain="fresh.io", full_name="Z", email="z@fresh.io", verification="valid", country_code="IN"))
    db.queue_outreach(c_new, OutreachDraft(application_id=None, contact_email="z@fresh.io", sequence_step=0, subject="Hi", body_plain="Hi", scheduled_for_utc=(now - timedelta(minutes=1)).isoformat()))
    assert sender.send_due_outreach(db, cfg, now_utc=now, warmup_start_utc=warmup, dry_run=False) == []
    assert db.is_outbound_paused() is True
    db.close()
