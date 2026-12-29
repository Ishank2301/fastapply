from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from fastapply.analytics import compute_conversion_report, format_analytics_markdown
from fastapply.db import Database
from fastapply.models import (
    CompanyMatch,
    ContactRecord,
    DeadlineInfo,
    OutreachDraft,
    RawOpportunity,
    SuppressionDirective,
    TriageEvent,
)
from fastapply.notify.router import flush_deferred_notifications
from fastapply.notify.telegram import TelegramClient


def _event(eid: str, urgency: str = "P1") -> TriageEvent:
    return TriageEvent(
        event_id=eid,
        thread_id=f"th-{eid}",
        category="RECRUITER_SCREEN",
        urgency=urgency,
        company_match=CompanyMatch(canonical_name="Acme", method="sender_domain"),
        deadline=DeadlineInfo(),
        action_required="Reply with availability",
        suppression=SuppressionDirective(),
        confidence_score=0.95,
    )


def _seed_app(
    db: Database,
    *,
    key: str,
    domain: str,
    ats: str | None,
    tier: int,
    timing: str,
    state: str,
    submitted_at: str,
    with_referral: bool = False,
    with_interview_event: bool = False,
) -> str:
    opp = RawOpportunity(
        company_name=domain.split(".")[0].title(),
        company_domain=domain,
        title="Backend Engineer",
        ats_platform=ats,
        channel_tier=tier,
        apply_url=f"https://{domain}/jobs/{key}",
        source_url=f"https://{domain}/jobs/{key}",
        jd_text="Python Go Postgres.",
    )
    oid, _ = db.upsert_opportunity(opp, key, opp.apply_url)
    aid = db.stage_application(oid, f"idem-{key}", timing, None, initial_state=state)
    db.conn.execute("UPDATE applications SET submitted_at = ?, updated_at = ? WHERE id = ?", (submitted_at, submitted_at, aid))
    db.conn.commit()
    if with_referral:
        cid = db.upsert_contact(
            ContactRecord(
                company_domain=domain,
                full_name="Founder",
                role_persona="founder",
                email=f"founder@{domain}",
                verification="valid",
                source_type="hn",
            )
        )
        draft = OutreachDraft(
            application_id=aid,
            contact_email=f"founder@{domain}",
            sequence_step=0,
            subject="Hi",
            body_plain="Hello",
            scheduled_for_utc=submitted_at,
        )
        oe_id = db.queue_outreach(cid, draft, status="approved")
        db.record_outreach_sent(oe_id, f"<msg-{key}@{domain}>", f"th-{key}", submitted_at)
    if with_interview_event:
        ev = _event(f"ev-{key}").model_copy(update={"application_id": aid, "category": "INTERVIEW_INVITE", "urgency": "P0"})
        db.record_activity_event(ev)
    return aid


def test_flush_deferred_notifications_quiet_hours_dry_run_and_no_double_send(tmp_path: Path):
    db = Database(tmp_path / "flush.db")
    db.migrate()
    db.defer_notification(_event("n1"), "[P1] RECRUITER_SCREEN — Acme")
    db.defer_notification(_event("n2"), "[P1] OA_ASSESSMENT — Beta")

    sent: list[str] = []

    class _SpyTg:
        def send_message(self, text: str, reply_markup=None):
            sent.append(text)
            return {"ok": True}

    # 20:00 UTC == 01:30 IST (inside quiet hours 23:00-07:30)
    quiet_now = datetime(2026, 12, 29, 20, 0, tzinfo=timezone.utc)
    res_q = flush_deferred_notifications(db, _SpyTg(), now_utc=quiet_now, quiet_hours=["23:00", "07:30"])
    assert res_q["status"] == "skipped_quiet_hours"
    assert res_q["flushed"] == 0
    assert len(db.list_pending_notifications()) == 2

    # Morning IST (03:00 UTC == 08:30 IST) with unconfigured dry-run Telegram must NOT mark flushed.
    morning_now = datetime(2026, 12, 29, 3, 0, tzinfo=timezone.utc)
    dry_tg = TelegramClient(bot_token=None, chat_id=None)
    res_dry = flush_deferred_notifications(db, dry_tg, now_utc=morning_now, quiet_hours=["23:00", "07:30"])
    assert res_dry["status"] == "dry_run"
    assert res_dry["flushed"] == 0
    assert len(db.list_pending_notifications()) == 2

    # Live send flushes once and re-run never double-sends.
    res_ok = flush_deferred_notifications(db, _SpyTg(), now_utc=morning_now, quiet_hours=["23:00", "07:30"])
    assert res_ok["status"] == "flushed"
    assert res_ok["flushed"] == 2
    assert len(sent) == 2
    assert db.list_pending_notifications() == []

    res_again = flush_deferred_notifications(db, _SpyTg(), now_utc=morning_now, quiet_hours=["23:00", "07:30"])
    assert res_again["flushed"] == 0
    assert len(sent) == 2

    # force=True works even during quiet hours.
    db.defer_notification(_event("n3"), "[P1] Force test")
    res_force = flush_deferred_notifications(db, _SpyTg(), now_utc=quiet_now, quiet_hours=["23:00", "07:30"], force=True)
    assert res_force["flushed"] == 1
    db.close()


def test_analytics_handles_empty_db_without_zero_division(tmp_path: Path):
    db = Database(tmp_path / "empty.db")
    db.migrate()
    report = compute_conversion_report(db, now_utc=datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc), window_days=15)
    assert report["overall"]["applied"] == 0
    assert report["overall"]["reply_rate_pct"] == 0.0
    assert report["overall"]["interview_rate_pct"] == 0.0
    md = format_analytics_markdown(report)
    assert "0.0%" in md
    db.close()


def test_analytics_computes_breakdowns_and_recommendations(tmp_path: Path):
    db = Database(tmp_path / "ana.db")
    db.migrate()
    now = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)
    recent = "2026-12-20T06:00:00+00:00"
    old = "2026-11-01T06:00:00+00:00"

    # 3 referral-first Ashby apps -> 2 interviews (high ROI)
    for i in range(3):
        _seed_app(
            db,
            key=f"ash-{i}",
            domain=f"ash{i}.io",
            ats="ashby",
            tier=2,
            timing="referral_first",
            state="INTERVIEW" if i < 2 else "APPLIED",
            submitted_at=recent,
            with_referral=True,
            with_interview_event=(i < 2),
        )
    # 5 cold Tier 3 aggregator apps -> 0 interviews (low ROI warning)
    for i in range(5):
        _seed_app(
            db,
            key=f"agg-{i}",
            domain=f"agg{i}.io",
            ats="aggregator",
            tier=3,
            timing="apply_plus_note",
            state="APPLIED",
            submitted_at=recent,
            with_referral=False,
        )
    # Out-of-window record ignored in 15-day report
    _seed_app(
        db,
        key="old-1",
        domain="old.io",
        ats="greenhouse",
        tier=2,
        timing="apply_plus_note",
        state="OFFER",
        submitted_at=old,
    )

    report = compute_conversion_report(db, now_utc=now, window_days=15)
    assert report["overall"]["applied"] == 8
    assert report["overall"]["interviews"] == 2
    assert report["overall"]["interview_rate_pct"] == 25.0
    assert report["by_outreach_mode"]["referral"]["interview_rate_pct"] == 66.7
    assert report["by_outreach_mode"]["cold"]["interview_rate_pct"] == 0.0
    assert report["by_ats"]["ashby"]["interviews"] == 2
    assert report["by_tier"]["tier_3"]["applied"] == 5
    recs = " ".join(report["recommendations"]).lower()
    assert "referral" in recs
    assert "tier 3" in recs or "tier_3" in recs
    md = format_analytics_markdown(report)
    assert "ashby" in md and "Recommendations" in md
    db.close()
