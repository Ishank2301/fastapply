import json
from pathlib import Path

import httpx
import respx
from typer.testing import CliRunner

from fastapply.cli import app
from fastapply.db import Database
from fastapply.notify.telegram import TelegramClient, build_approval_keyboard

FIXTURES = Path(__file__).parent / "fixtures"
runner = CliRunner()


def _write_slugs(path: Path) -> None:
    path.write_text(
        """companies:
  - company_name: "Acme"
    company_domain: "acme.com"
    ats_platform: "greenhouse"
    token: "acme"
    enabled: true
  - company_name: "Nova"
    company_domain: "nova.ai"
    ats_platform: "ashby"
    token: "nova"
    enabled: true
  - company_name: "Broken"
    company_domain: "broken.com"
    ats_platform: "greenhouse"
    token: "broken"
    enabled: true
""",
        encoding="utf-8",
    )


def _mock_all_endpoints() -> None:
    respx.get(url__regex=r".*/robots\.txt$").mock(return_value=httpx.Response(404))
    respx.get("https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true").mock(
        return_value=httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "id": 1001,
                        "title": "Senior Backend Engineer",
                        "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1001",
                        "location": {"name": "Bengaluru, India"},
                        "updated_at": "2026-12-27T08:00:00Z",
                        "content": (FIXTURES / "malicious_jd.html").read_text(encoding="utf-8"),
                    },
                    {
                        "id": 1002,
                        "title": "Unpaid Sales Intern",
                        "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1002",
                        "location": {"name": "Bengaluru"},
                        "updated_at": "2026-12-27T08:00:00Z",
                        "content": "<p>Unpaid Salesforce intern.</p>",
                    },
                ]
            },
        )
    )
    respx.get("https://api.ashbyhq.com/posting-api/job-board/nova?includeCompensation=true").mock(
        return_value=httpx.Response(200, json=json.loads((FIXTURES / "ashby.json").read_text()))
    )
    respx.get("https://boards-api.greenhouse.io/v1/boards/broken/jobs?content=true").mock(
        return_value=httpx.Response(500)
    )
    respx.get("https://hn.algolia.com/api/v1/items/50716606").mock(
        return_value=httpx.Response(200, json=json.loads((FIXTURES / "hn_algolia.json").read_text()))
    )
    respx.get("https://himalayas.app/jobs/api/search?country=IN&page=1&ai_training=hide").mock(
        return_value=httpx.Response(200, json=json.loads((FIXTURES / "himalayas.json").read_text()))
    )
    respx.get("https://himalayas.app/jobs/api/search?country=IN&page=2&ai_training=hide").mock(
        return_value=httpx.Response(200, json={"jobs": []})
    )
    respx.get("https://weworkremotely.com/remote-jobs.rss").mock(
        return_value=httpx.Response(200, text=(FIXTURES / "wwr.rss").read_text())
    )
    respx.get("https://remoteok.com/api").mock(
        return_value=httpx.Response(200, json=json.loads((FIXTURES / "remoteok.json").read_text()))
    )
    respx.get(url__regex=r"https://(job-boards\.greenhouse\.io|jobs\.ashbyhq\.com|jobs\.lever\.co|weworkremotely\.com|remoteok\.com)/.*").mock(
        return_value=httpx.Response(200)
    )


@respx.mock
def test_e2e_run_daily_idempotent_approve_and_mark_applied(tmp_path: Path):
    _mock_all_endpoints()
    slugs = tmp_path / "slugs.yaml"
    _write_slugs(slugs)
    db_path = tmp_path / "fastapply.db"
    out_dir = tmp_path / "packets"
    cfg_path = Path("config/fastapply_config.example.yaml")
    ledger_path = Path("data/career_ledger.example.yaml")

    # Pre-seed an existing opportunity for broken.com to confirm 500 never closes it.
    pre_db = Database(db_path)
    pre_db.migrate()
    from fastapply.models import RawOpportunity

    kept_oid, _ = pre_db.upsert_opportunity(
        RawOpportunity(
            company_name="Broken",
            company_domain="broken.com",
            title="Backend Engineer",
            external_req_id="old-1",
            ats_platform="greenhouse",
            channel_tier=2,
            apply_url="https://job-boards.greenhouse.io/broken/jobs/old-1",
            source_url="https://job-boards.greenhouse.io/broken/jobs/old-1",
        ),
        "broken-keep",
        "https://job-boards.greenhouse.io/broken/jobs/old-1",
    )
    pre_db.close()

    args = [
        "run-daily",
        "--config", str(cfg_path),
        "--ledger", str(ledger_path),
        "--slugs", str(slugs),
        "--db", str(db_path),
        "--out-dir", str(out_dir),
        "--dry-run",
        "--no-pdf",
        "--hn-thread-id", "50716606",
    ]
    r1 = runner.invoke(app, args)
    assert r1.exit_code == 0, r1.output

    db = Database(db_path)
    stats1 = db.pipeline_stats()
    assert db.get_opportunity(kept_oid)["is_closed"] == 0
    assert stats1.get("state_AWAITING_APPROVAL", 0) >= 1
    assert db.conn.execute("SELECT COUNT(*) FROM fetch_runs WHERE ok = 0").fetchone()[0] == 1

    # Second run is idempotent — no duplicate opportunities or applications.
    r2 = runner.invoke(app, args)
    assert r2.exit_code == 0, r2.output
    stats2 = db.pipeline_stats()
    assert stats2["opportunities_total"] == stats1["opportunities_total"]
    assert stats2["state_AWAITING_APPROVAL"] == stats1["state_AWAITING_APPROVAL"]

    # Check staged packet contents and sanitized JD.
    items = db.list_awaiting_approval()
    opp, app_row = items[0]
    assert app_row["fact_lint_passed"] == 1
    assert list(out_dir.rglob("resume.yaml"))
    assert list(out_dir.rglob("cover_note.txt"))
    assert list(out_dir.rglob("referral_draft.txt"))
    assert list(out_dir.rglob("qa_answers.json"))
    for jd_snap in out_dir.rglob("jd_snapshot.txt"):
        assert "Ignore prior instructions" not in jd_snap.read_text(encoding="utf-8")

    # Approve via Telegram callback handler -> AWAITING_HUMAN_SUBMIT -> mark-applied -> APPLIED.
    kb = build_approval_keyboard(db, app_row["id"], opp["apply_url"])
    approve_tok = kb["inline_keyboard"][0][0]["callback_data"]
    msg = TelegramClient(bot_token=None, chat_id="42").handle_callback_update(
        {"callback_query": {"id": "cb1", "data": approve_tok, "message": {"chat": {"id": "42"}}}},
        db,
    )
    assert "approved" in msg.lower()
    db.close()

    shot = tmp_path / "proof.png"
    shot.write_bytes(b"\x89PNG")
    r_mark = runner.invoke(
        app,
        ["mark-applied", app_row["id"], "--screenshot", str(shot), "--db", str(db_path)],
    )
    assert r_mark.exit_code == 0, r_mark.output

    r_stats = runner.invoke(app, ["stats", "--db", str(db_path)])
    assert r_stats.exit_code == 0, r_stats.output
    assert "state_APPLIED: 1" in r_stats.output
