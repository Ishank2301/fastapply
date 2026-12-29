from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from typer.testing import CliRunner

from fastapply.cli import app
from fastapply.db import Database
from fastapply.models import (
    CompanyMatch,
    DeadlineInfo,
    RawOpportunity,
    SuppressionDirective,
    TriageEvent,
)

runner = CliRunner()


def test_v2_cli_help_lists_phase3_commands():
    res = runner.invoke(app, ["--help"])
    assert res.exit_code == 0
    for cmd in ("flush-notifications", "analytics", "dmarc-check", "export-reactive", "renew-watch"):
        assert cmd in res.output


def test_v2_e2e_cli_commands_offline(tmp_path: Path):
    db_path = tmp_path / "v2.db"
    cfg_path = Path("config/fastapply_config.example.yaml")
    ledger_path = Path("data/career_ledger.example.yaml")

    db = Database(db_path)
    db.migrate()
    now_iso = datetime.now(timezone.utc).isoformat()
    ev = TriageEvent(
        event_id="v2-ev-1",
        thread_id="th-v2",
        category="RECRUITER_SCREEN",
        urgency="P1",
        company_match=CompanyMatch(canonical_name="Acme", method="sender_domain"),
        deadline=DeadlineInfo(),
        action_required="Schedule screen",
        suppression=SuppressionDirective(),
        confidence_score=0.9,
    )
    db.defer_notification(ev, "[P1] RECRUITER_SCREEN — Acme")
    opp = RawOpportunity(
        company_name="Acme",
        company_domain="acme.io",
        title="Backend Engineer",
        ats_platform="greenhouse",
        channel_tier=2,
        apply_url="https://boards.greenhouse.io/acme/jobs/1",
        source_url="https://boards.greenhouse.io/acme/jobs/1",
        jd_text="Python Go Postgres.",
    )
    oid, _ = db.upsert_opportunity(opp, "k1", opp.apply_url)
    aid = db.stage_application(oid, "idem-v2", "referral_first", None, initial_state="APPLIED")
    db.conn.execute("UPDATE applications SET submitted_at = ? WHERE id = ?", (now_iso, aid))
    db.conn.commit()
    db.set_bot_state("last_inbox_sync_utc", now_iso)
    db.set_bot_state("watch_expiry_utc", "2027-01-10T00:00:00+00:00")
    db.close()

    # 1. flush-notifications dry-run leaves queued item untouched
    rf = runner.invoke(app, ["flush-notifications", "--db", str(db_path), "--config", str(cfg_path), "--force", "--dry-run"])
    assert rf.exit_code == 0, rf.output
    assert "would_flush=1" in rf.output or "dry_run" in rf.output

    # 2. analytics writes 15-day Markdown report
    report_out = tmp_path / "analytics.md"
    ra = runner.invoke(app, ["analytics", "--db", str(db_path), "--days", "15", "--out", str(report_out)])
    assert ra.exit_code == 0, ra.output
    assert report_out.exists()
    assert "greenhouse" in report_out.read_text(encoding="utf-8")

    # 3. dmarc-check parses valid XML and rejects XXE with exit code 1
    good_xml = tmp_path / "dmarc.xml"
    good_xml.write_text(
        "<feedback><report_metadata><org_name>google.com</org_name></report_metadata>"
        "<policy_published><domain>me.dev</domain><p>none</p></policy_published>"
        "<record><row><source_ip>1.2.3.4</source_ip><count>12</count>"
        "<policy_evaluated><dkim>pass</dkim><spf>pass</spf></policy_evaluated></row></record></feedback>",
        encoding="utf-8",
    )
    rd = runner.invoke(app, ["dmarc-check", str(good_xml)])
    assert rd.exit_code == 0, rd.output
    parsed = json.loads(rd.output)
    assert parsed["total_messages"] == 12
    assert parsed["recommended_policy"] == "quarantine"

    bad_xml = tmp_path / "xxe.xml"
    bad_xml.write_text('<!DOCTYPE x [<!ENTITY e "1">]><feedback/>', encoding="utf-8")
    rb = runner.invoke(app, ["dmarc-check", str(bad_xml)])
    assert rb.exit_code == 1

    # 4. export-reactive emits clean JSON without locked_answers/prohibited_claims
    rx_out = tmp_path / "reactive.json"
    rx = runner.invoke(app, ["export-reactive", "--ledger", str(ledger_path), "--out", str(rx_out)])
    assert rx.exit_code == 0, rx.output
    raw_json = rx_out.read_text(encoding="utf-8")
    assert '"schema": "reactive-resume-v6"' in raw_json
    assert "locked_answers" not in raw_json
    assert "prohibited_claims" not in raw_json

    # 5. renew-watch without topic exits cleanly with code 1
    rw = runner.invoke(app, ["renew-watch", "--db", str(db_path)], env={"GMAIL_PUBSUB_TOPIC": ""})
    assert rw.exit_code == 1

    # 6. health reads persisted watch_expiry_utc
    rh = runner.invoke(app, ["health", "--db", str(db_path)])
    assert rh.exit_code == 0, rh.output
    assert "healthy:" in rh.output
