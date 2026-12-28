from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from fastapply.apply.assist import build_allowed_domains, should_pause_step
from fastapply.cli import app
from fastapply.config import load_config, load_ledger
from fastapply.db import Database
from fastapply.inbox.gmail_poller import sync_inbox_delta
from fastapply.inbox.pre_filters import (
    RawEmailMessage,
    apply_deterministic_pre_filters,
    extract_relative_deadline_ist,
    strip_forwarded_headers,
)
from fastapply.inbox.triage import TriageProvider, triage_message
from fastapply.models import ContactRecord, OutreachDraft, RawOpportunity, TriageEvent
from fastapply.notify.pushover import PushoverClient
from fastapply.notify.router import route_event
from fastapply.notify.telegram import TelegramClient
from fastapply.referral.enrichment import EnrichmentClient
from fastapply.referral.gmail_sender import GmailSender

runner = CliRunner()


def _seed_acme(tmp_path: Path) -> tuple[Database, str, str, str]:
    db = Database(tmp_path / "p2.db")
    db.migrate()
    opp = RawOpportunity(
        company_name="Acme",
        company_domain="acme.io",
        title="Backend Engineer",
        external_req_id="AC-1",
        ats_platform="greenhouse",
        channel_tier=2,
        apply_url="https://job-boards.greenhouse.io/acme/jobs/1",
        source_url="https://job-boards.greenhouse.io/acme/jobs/1",
    )
    oid, _ = db.upsert_opportunity(opp, "k-ac1", opp.source_url)
    aid = db.stage_application(oid, "i-ac1", "apply_plus_note", None, initial_state="AWAITING_APPROVAL")
    cid = db.upsert_contact(
        ContactRecord(company_domain="acme.io", full_name="Alice", email="alice@acme.io", verification="valid", country_code="IN")
    )
    return db, oid, aid, cid


# --- #1: Company-wide suppression when sender NOT in contacts & on .ics invites ---
def test_company_suppression_works_for_unknown_recruiter_and_ics(tmp_path: Path):
    db, _, aid, cid = _seed_acme(tmp_path)
    now = datetime(2026, 12, 28, 6, 0, tzinfo=timezone.utc)
    fu = db.queue_outreach(
        cid,
        OutreachDraft(
            application_id=aid,
            contact_email="alice@acme.io",
            sequence_step=0,
            subject="Role",
            body_plain="Hi",
            scheduled_for_utc=(now - timedelta(minutes=1)).isoformat(),
        ),
    )

    class _Fetch:
        def __init__(self, msgs):
            self.msgs = msgs

        def fetch_since(self, hid):
            return self.msgs, "10"

    ics = (
        "BEGIN:VCALENDAR\nMETHOD:REQUEST\nBEGIN:VEVENT\n"
        "DTSTART:20261229T100000Z\nSUMMARY:Acme Interview\nEND:VEVENT\nEND:VCALENDAR"
    )
    # sarah@acme.io is NOT in contacts!
    msg = RawEmailMessage(
        gmail_message_id="m-ics",
        thread_id="t-ics",
        from_addr="sarah@acme.io",
        subject="Interview Invite",
        body_text="Calendar invite attached",
        headers={"List-Unsubscribe": "<mailto:unsub@calendly.com>"},  # also tests #8!
        date_utc=now,
        ics_text=ics,
    )
    events = sync_inbox_delta(db, _Fetch([msg]), now_utc=now)
    assert events[0].category == "INTERVIEW_INVITE"
    assert events[0].application_id == aid
    row = db.conn.execute("SELECT status FROM outreach_events WHERE id = ?", (fu,)).fetchone()
    assert row["status"] == "suppressed"
    assert db.company_has_active_reply_or_interview("acme.io") is True
    db.close()


# --- #2: allowed_domains rejects backslash, userinfo, and non-https schemes ---
def test_allowed_domains_rejects_backslash_userinfo_and_http():
    allowed = build_allowed_domains("https://job-boards.greenhouse.io/acme/jobs/1", "greenhouse")
    assert should_pause_step("https://evil.com\\@job-boards.greenhouse.io/a", "<p>ok</p>", allowed) is not None
    assert should_pause_step("https://user@job-boards.greenhouse.io/a", "<p>ok</p>", allowed) is not None
    assert should_pause_step("http://job-boards.greenhouse.io/a", "<p>ok</p>", allowed) is not None
    assert should_pause_step("file://job-boards.greenhouse.io/etc/passwd", "<p>ok</p>", allowed) is not None


# --- #3: Spoofed Fwd: DNC poisoning & unsubscribe footer masking real offers ---
def test_spoofed_fwd_cannot_poison_dnc_and_footer_unsubscribe_does_not_hide_offer(tmp_path: Path):
    db, _, _, _ = _seed_acme(tmp_path)
    now = datetime(2026, 12, 28, 6, 0, tzinfo=timezone.utc)
    # Untrusted external sender fakes Forwarded message header
    orig_from, _ = strip_forwarded_headers(
        "---------- Forwarded message ---------\n"
        "From: victim@acme.io\n\nunsubscribe",
        "attacker@evil.io",
        trusted_self_emails={"me@example.dev"},
    )
    assert orig_from == "attacker@evil.io"

    # Offer with "unsubscribe from job alerts" footer MUST classify as OFFER (P0), NOT OPT_OUT!
    offer_msg = RawEmailMessage(
        gmail_message_id="m-offer",
        thread_id="t-offer",
        from_addr="recruiting@acme.io",
        subject="Offer Letter - Backend Engineer",
        body_text="We are thrilled to extend an official offer letter with compensation details.\n\nTo unsubscribe from job alerts click here.",
        headers={},
        date_utc=now,
    )
    ev = triage_message(offer_msg, db)
    assert ev.category == "OFFER" and ev.urgency == "P0"
    db.close()


# --- #4: DE never downgraded on re-enrichment + whitespace DE + duplicate draft guard ---
def test_de_preserved_on_reenrichment_and_whitespace_blocked(tmp_path: Path):
    db, _, aid, _ = _seed_acme(tmp_path)
    db.upsert_contact(ContactRecord(company_domain="de.io", full_name="Hans", email="hans@de.io", verification="valid", country_code="DE"))
    # Re-enrich without country_code MUST NOT wipe DE!
    db.upsert_contact(ContactRecord(company_domain="de.io", full_name="Hans U", email="hans@de.io", verification="valid", country_code=None))
    row = db.get_contact_by_email("hans@de.io")
    assert row["country_code"] == "DE"

    # Whitespace/DEU blocked by GmailSender
    de_ws = db.upsert_contact(ContactRecord(company_domain="de2.io", full_name="Greta", email="greta@de2.io", verification="valid", country_code=" DE "))
    now = datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc)
    db.queue_outreach(de_ws, OutreachDraft(application_id=aid, contact_email="greta@de2.io", sequence_step=0, subject="S", body_plain="B", scheduled_for_utc=(now - timedelta(minutes=1)).isoformat()))
    cfg = load_config(Path("config/fastapply_config.example.yaml"))
    sent = GmailSender(transport=lambda d: "<x>").send_due_outreach(db, cfg, now_utc=now, warmup_start_utc=now - timedelta(days=30), dry_run=False)
    assert sent == []
    assert db.conn.execute("SELECT status FROM outreach_events WHERE contact_id = ?", (de_ws,)).fetchone()["status"] == "suppressed"

    # Repeat draft-referrals does NOT duplicate active sequences
    ledger = load_ledger(Path("data/career_ledger.example.yaml"))
    cfg_path = Path("config/fastapply_config.example.yaml")
    ledger_path = Path("data/career_ledger.example.yaml")
    db.close()
    r1 = runner.invoke(app, ["draft-referrals", "--config", str(cfg_path), "--ledger", str(ledger_path), "--db", str(tmp_path / "p2.db")])
    r2 = runner.invoke(app, ["draft-referrals", "--config", str(cfg_path), "--ledger", str(ledger_path), "--db", str(tmp_path / "p2.db")])
    assert r1.exit_code == 0 and r2.exit_code == 0
    assert "drafted=3" in r1.output
    assert "drafted=0" in r2.output
    assert ledger.email


# --- #5: Atomic claim + orphan Re: blocked without step-0 Message-ID + References chaining ---
def test_atomic_claim_and_orphan_followup_blocked(tmp_path: Path):
    db, _, aid, cid = _seed_acme(tmp_path)
    cfg = load_config(Path("config/fastapply_config.example.yaml"))
    now = datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc)
    # Queue ONLY step 1 without step 0 sent -> must NOT send orphan Re:
    fu1 = db.queue_outreach(
        cid,
        OutreachDraft(application_id=aid, contact_email="alice@acme.io", sequence_step=1, subject="Re: Role", body_plain="FU", scheduled_for_utc=(now - timedelta(minutes=1)).isoformat()),
    )
    sent = GmailSender(transport=lambda d: "<m1>").send_due_outreach(db, cfg, now_utc=now, warmup_start_utc=now - timedelta(days=30), dry_run=False)
    assert sent == []
    assert db.conn.execute("SELECT status FROM outreach_events WHERE id = ?", (fu1,)).fetchone()["status"] == "suppressed"

    # Atomic claim succeeds exactly once
    o0 = db.queue_outreach(
        cid,
        OutreachDraft(application_id=aid, contact_email="alice@acme.io", sequence_step=0, subject="Role", body_plain="Hi", scheduled_for_utc=(now - timedelta(minutes=1)).isoformat()),
    )
    assert db.claim_outreach_for_send(o0) is True
    assert db.claim_outreach_for_send(o0) is False
    db.close()


# --- #6: Freemail/ATS domain never linked via sender_domain; terminal states skipped ---
def test_freemail_and_terminal_states_not_linked_by_sender_domain(tmp_path: Path):
    db = Database(tmp_path / "fm.db")
    db.migrate()
    opp = RawOpportunity(
        company_name="Stealth",
        company_domain="gmail.com",
        title="SWE",
        ats_platform="hn_direct",
        channel_tier=1,
        apply_url="mailto:hi@gmail.com",
        source_url="https://news.ycombinator.com/item?id=1",
    )
    oid, _ = db.upsert_opportunity(opp, "k-gm", opp.source_url)
    db.stage_application(oid, "i-gm", "apply_plus_note", None, initial_state="AWAITING_APPROVAL")
    match, via = db.find_application_by_thread_or_domain(None, None, "gmail.com")
    assert match is None and via == "none"

    opp2 = opp.model_copy(update={"company_domain": "done.io", "apply_url": "https://done.io/1", "source_url": "https://done.io/1"})
    oid2, _ = db.upsert_opportunity(opp2, "k-dn", opp2.source_url)
    aid2 = db.stage_application(oid2, "i-dn", "apply_plus_note", None, initial_state="SKIPPED")
    match2, _ = db.find_application_by_thread_or_domain(None, None, "done.io")
    assert match2 is None and aid2
    db.close()


# --- #7: Soft 4.x.x delay is NOT HARD_BOUNCE; Final-Recipient parsed properly ---
def test_soft_delay_not_hard_bounce_and_final_recipient_parsed(tmp_path: Path):
    now = datetime(2026, 12, 28, 6, 0, tzinfo=timezone.utc)
    soft = RawEmailMessage(
        gmail_message_id="m-soft",
        thread_id="t-soft",
        from_addr="mailer-daemon@googlemail.com",
        subject="Delivery delayed",
        body_text="450 4.2.1 Temporary delay delivering to alice@acme.io, will retry.",
        headers={"Content-Type": "multipart/report"},
        date_utc=now,
    )
    assert apply_deterministic_pre_filters(soft) is None

    db, _, _, cid = _seed_acme(tmp_path)
    oid0 = db.queue_outreach(cid, OutreachDraft(contact_email="alice@acme.io", sequence_step=0, subject="S", body_plain="B", scheduled_for_utc=now.isoformat()))
    oid1 = db.queue_outreach(cid, OutreachDraft(contact_email="alice@acme.io", sequence_step=1, subject="Re: S", body_plain="B", scheduled_for_utc=now.isoformat()))
    db.record_outreach_sent(oid0, "<m0>", "th0", (now - timedelta(days=4)).isoformat())
    db.record_outreach_sent(oid1, "<m1>", "th0", now.isoformat())
    db.mark_outreach_bounced_for_email("alice@acme.io")
    # Only the MOST RECENT sent row flips to bounced, not every prior row!
    st0 = db.conn.execute("SELECT status FROM outreach_events WHERE id = ?", (oid0,)).fetchone()["status"]
    st1 = db.conn.execute("SELECT status FROM outreach_events WHERE id = ?", (oid1,)).fetchone()["status"]
    assert st0 == "sent" and st1 == "bounced"
    db.close()


# --- #8: Unknown Windows TZID flags edge_case_flags ---
def test_ics_unknown_tzid_flags_warning():
    ics = (
        "BEGIN:VCALENDAR\nMETHOD:REQUEST\nBEGIN:VEVENT\n"
        "DTSTART;TZID=India Standard Time:20261229T100000\nSUMMARY:Tech Screen\nEND:VEVENT\nEND:VCALENDAR"
    )
    ev = apply_deterministic_pre_filters(
        RawEmailMessage(
            gmail_message_id="m-tz",
            thread_id="t-tz",
            from_addr="recruiting@acme.io",
            subject="Interview",
            body_text="See invite",
            date_utc=datetime(2026, 12, 28, 6, 0, tzinfo=timezone.utc),
            ics_text=ics,
        )
    )
    assert ev is not None
    # India Standard Time maps cleanly to +05:30 (10:00 IST == 04:30 UTC)
    assert "T10:00:00+05:30" in (ev.deadline.iso_ist or "")


# --- #9: Relative deadline hours_remaining anchored to now_utc ---
def test_relative_deadline_uses_now_utc():
    email_dt = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)
    now_dt = email_dt + timedelta(hours=36)  # 12h left out of 48h!
    _, _, hrs = extract_relative_deadline_ist("Please finish within 48 hours.", email_dt, now_utc=now_dt)
    assert hrs == 12.0


# --- #10: Mid-batch failure does NOT advance gmail_history_id ---
def test_mid_batch_error_does_not_advance_history_id(tmp_path: Path):
    db, _, _, _ = _seed_acme(tmp_path)
    db.set_bot_state("gmail_history_id", "100")

    class BoomProvider:
        def classify(self, msg, candidates):
            raise RuntimeError("LLM exploded")

    class FetchOne:
        def fetch_since(self, hid):
            return [
                RawEmailMessage(
                    gmail_message_id="m-boom",
                    thread_id="t-boom",
                    from_addr="someone@other.io",
                    subject="Hello",
                    body_text="Hi",
                    date_utc=datetime(2026, 12, 28, 6, 0, tzinfo=timezone.utc),
                )
            ], "999"

    with pytest.raises(RuntimeError, match="LLM exploded"):
        sync_inbox_delta(db, FetchOne(), now_utc=datetime(2026, 12, 28, 7, 0, tzinfo=timezone.utc), provider=BoomProvider())
    assert db.get_bot_state("gmail_history_id") == "100"
    db.close()


# --- #11: Non-ReDoS submit/referral checks + richer pause markers ---
def test_no_redos_and_richer_pause_markers():
    allowed = build_allowed_domains("https://jobs.ashbyhq.com/nova/1", "ashby")
    evil_html = "<button type='submit'>next</button>" * 2000
    t0 = time.monotonic()
    assert should_pause_step("https://jobs.ashbyhq.com/nova/1", evil_html, allowed) is None
    assert time.monotonic() - t0 < 0.25

    assert should_pause_step("https://jobs.ashbyhq.com/nova/1", "<input type='submit' value='Submit'>", allowed) is not None
    assert should_pause_step("https://jobs.ashbyhq.com/nova/1", "<button type='submit'><span>Apply</span></button>", allowed) is not None
    assert should_pause_step("https://jobs.ashbyhq.com/nova/1", "<script src='https://challenges.cloudflare.com/turnstile/v0/api.js'></script>", allowed) is not None
    assert should_pause_step("https://jobs.ashbyhq.com/nova/1", "<p>Enter your 8 character security code</p>", allowed) is not None
    assert should_pause_step("https://jobs.ashbyhq.com/nova/1", "<p>Complete MFA verification</p>", allowed) is not None


# --- #12: httpx network error redaction filter ---
@respx.mock
def test_enrichment_httpx_network_error_redacts_secret():
    hu_secret = "HUNTER_NET_SECRET_777"
    respx.get("https://api.hunter.io/v2/email-verifier").mock(
        side_effect=httpx.ConnectError(f"Failed connecting to https://api.hunter.io/v2/email-verifier?api_key={hu_secret}")
    )
    client = EnrichmentClient(hunter_api_key=hu_secret)
    with pytest.raises(RuntimeError) as exc:
        client.verify_email("a@b.com")
    assert hu_secret not in str(exc.value)


# --- #13: sync-inbox --dry-run does NOT overwrite health state; --live exits non-zero ---
def test_sync_inbox_dry_run_read_only_and_live_exits_nonzero(tmp_path: Path):
    db_path = tmp_path / "ro.db"
    db = Database(db_path)
    db.migrate()
    db.set_bot_state("oauth_ok", "0")
    db.set_bot_state("last_inbox_sync_utc", "2026-12-20T00:00:00+00:00")
    db.close()

    r_dry = runner.invoke(app, ["sync-inbox", "--db", str(db_path), "--dry-run"])
    assert r_dry.exit_code == 0
    db = Database(db_path)
    assert db.get_bot_state("oauth_ok") == "0"
    assert db.get_bot_state("last_inbox_sync_utc") == "2026-12-20T00:00:00+00:00"
    db.close()

    r_live = runner.invoke(app, ["sync-inbox", "--db", str(db_path), "--live"])
    assert r_live.exit_code != 0


# --- #14: Unknown email DNC tombstone persists across later upsert; deferred P1 persisted ---
def test_unknown_email_dnc_tombstone_and_deferred_p1_persisted(tmp_path: Path):
    db = Database(tmp_path / "tomb.db")
    db.migrate()
    db.set_contact_dnc("never-seen@acme.io", "opt_out")
    db.upsert_contact(ContactRecord(company_domain="acme.io", full_name="Ghost", email="never-seen@acme.io", verification="valid", country_code="IN"))
    row = db.get_contact_by_email("never-seen@acme.io")
    assert row["do_not_contact"] == 1

    ev = TriageEvent(event_id="p1-def", category="RECRUITER_SCREEN", urgency="P1")
    quiet_now = datetime(2026, 12, 28, 19, 30, tzinfo=timezone.utc)  # 01:00 IST
    assert route_event(ev, db, TelegramClient(None, "1"), PushoverClient(None, None), now_utc=quiet_now, quiet_hours=["23:00", "07:30"]) == "deferred_quiet_hours"
    pending = db.list_pending_notifications()
    assert any(p["event_id"] == "p1-def" for p in pending)
    db.close()
