from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import respx
from typer.testing import CliRunner

from fastapply.cli import app
from fastapply.db import Database
from fastapply.inbox.gmail_poller import sync_inbox_delta
from fastapply.inbox.pre_filters import RawEmailMessage
from fastapply.models import ContactRecord, OutreachDraft, RawOpportunity

runner = CliRunner()


@respx.mock
def test_v1_end_to_end_cli_flow(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "v1.db"
    cfg_path = Path("config/fastapply_config.example.yaml")
    ledger_path = Path("data/career_ledger.example.yaml")
    now = datetime.now(timezone.utc)

    db = Database(db_path)
    db.migrate()
    opp = RawOpportunity(
        company_name="Nova",
        company_domain="nova.ai",
        title="Backend Engineer",
        external_req_id="NV-7",
        ats_platform="ashby",
        channel_tier=2,
        apply_url="https://jobs.ashbyhq.com/nova/nv7",
        source_url="https://jobs.ashbyhq.com/nova/nv7",
        jd_text="Python Go Postgres",
    )
    oid, _ = db.upsert_opportunity(opp, "k-nv7", opp.source_url)
    aid = db.stage_application(oid, "i-nv7", "apply_plus_note", None, initial_state="AWAITING_APPROVAL")
    # Seed a DE contact to confirm draft-referrals skips DE safely.
    db.upsert_contact(ContactRecord(company_domain="de.io", full_name="Hans", email="hans@de.io", verification="valid", country_code="DE"))
    db.close()

    # Mock Apollo + Hunter verify for `fastapply enrich`
    monkeypatch.setenv("APOLLO_API_KEY", "test-ap")
    monkeypatch.setenv("HUNTER_API_KEY", "test-hu")
    respx.post("https://api.apollo.io/api/v1/mixed_people/search").mock(
        return_value=httpx.Response(
            200,
            json={"people": [{"name": "Priya Founder", "title": "Co-founder & CTO", "email": "priya@nova.ai"}]},
        )
    )
    respx.get("https://api.hunter.io/v2/email-verifier").mock(
        return_value=httpx.Response(200, json={"data": {"result": "deliverable"}})
    )

    r_enr = runner.invoke(app, ["enrich", "--domain", "nova.ai", "--country", "IN", "--db", str(db_path)])
    assert r_enr.exit_code == 0, r_enr.output
    assert "priya@nova.ai" in r_enr.output

    r_draft = runner.invoke(
        app,
        ["draft-referrals", "--config", str(cfg_path), "--ledger", str(ledger_path), "--db", str(db_path)],
    )
    assert r_draft.exit_code == 0, r_draft.output
    assert "hans@de.io" not in r_draft.output
    assert "drafted=3" in r_draft.output

    r_send = runner.invoke(
        app,
        [
            "send-queue",
            "--config", str(cfg_path),
            "--db", str(db_path),
            "--warmup-start", (now - timedelta(days=30)).isoformat(),
            "--dry-run",
        ],
    )
    assert r_send.exit_code == 0, r_send.output

    # Simulate referral reply via sync_inbox_delta -> suppresses pending follow-ups
    db = Database(db_path)
    class FakeFetcher:
        def fetch_since(self, history_id):
            return [
                RawEmailMessage(
                    gmail_message_id="m1",
                    thread_id="t1",
                    from_addr="priya@nova.ai",
                    subject="Referral link",
                    body_text="Here is your referral link: https://jobs.ashbyhq.com/nova/nv7?referral=123",
                    date_utc=now,
                )
            ], "500"

    events = sync_inbox_delta(db, FakeFetcher(), now_utc=now)
    assert events[0].category == "REFERRAL_GRANTED"
    sup_cnt = db.conn.execute("SELECT COUNT(*) FROM outreach_events WHERE status = 'suppressed'").fetchone()[0]
    assert sup_cnt == 3

    # Seed 4/20 bounces -> health reports unhealthy P0 -> resume-outbound clears breaker
    for i in range(20):
        cid = db.upsert_contact(ContactRecord(company_domain=f"b{i}.io", full_name=f"B{i}", email=f"b{i}@b{i}.io", verification="valid", country_code="IN"))
        oid_e = db.queue_outreach(cid, OutreachDraft(contact_email=f"b{i}@b{i}.io", sequence_step=0, subject="S", body_plain="B", scheduled_for_utc=now.isoformat()))
        db.record_outreach_sent(oid_e, f"<m{i}>", f"t{i}", now.isoformat())
        if i < 4:
            db.mark_outreach_bounced_for_email(f"b{i}@b{i}.io")
    db.set_outbound_paused(True, "bounce_circuit_breaker")
    db.close()

    r_sync_dry = runner.invoke(app, ["sync-inbox", "--db", str(db_path), "--dry-run"])
    assert r_sync_dry.exit_code == 0, r_sync_dry.output

    r_health = runner.invoke(app, ["health", "--db", str(db_path)])
    assert r_health.exit_code == 0, r_health.output
    assert "healthy: false" in r_health.output.lower()

    r_res = runner.invoke(app, ["resume-outbound", "--db", str(db_path)])
    assert r_res.exit_code == 0, r_res.output
    db = Database(db_path)
    assert db.is_outbound_paused() is False
    db.close()

    r_pre = runner.invoke(
        app,
        ["prefill", aid, "--ledger", str(ledger_path), "--db", str(db_path), "--dry-run"],
    )
    assert r_pre.exit_code == 0, r_pre.output
    assert "stops_before_submit" in r_pre.output
