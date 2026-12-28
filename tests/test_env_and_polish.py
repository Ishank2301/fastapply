from __future__ import annotations

import os
import stat
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from fastapply.cli import app
from fastapply.config import load_config
from fastapply.db import Database
from fastapply.env_loader import load_dotenv_safe
from fastapply.models import CompanySlug, RawOpportunity
from fastapply.pipeline.scorer import score_opportunity

runner = CliRunner()


def test_load_dotenv_safe_skips_existing_and_parses_quotes(tmp_path: Path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        '# comment\nFOO="bar"\nBAZ=\'qux\'\nexport KEEP=new\nEMPTY=\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("FOO", raising=False)
    monkeypatch.delenv("BAZ", raising=False)
    monkeypatch.setenv("KEEP", "orig")
    loaded = load_dotenv_safe(env_file)
    assert loaded == 3  # FOO, BAZ, EMPTY (KEEP preserved)
    assert os.environ["FOO"] == "bar"
    assert os.environ["BAZ"] == "qux"
    assert os.environ["KEEP"] == "orig"
    assert load_dotenv_safe(tmp_path / "missing.env") == 0


def test_init_sets_dotenv_permissions_0600(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env.example").write_text("TELEGRAM_BOT_TOKEN=\n", encoding="utf-8")
    res = runner.invoke(app, ["init", "--db", str(tmp_path / "fa.db")])
    assert res.exit_code == 0, res.output
    mode = stat.S_IMODE((tmp_path / ".env").stat().st_mode)
    assert mode == 0o600


def test_company_slug_rejects_unsafe_tokens():
    for bad in ("../evil", "a/b", "tok?x=1", "tok#frag", "tok space", "a@b"):
        with pytest.raises(ValidationError):
            CompanySlug(
                company_name="Acme",
                company_domain="acme.io",
                ats_platform="greenhouse",
                token=bad,
            )


def test_db_validates_initial_state_naive_utc_and_preserves_first_screenshot(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    db.migrate()
    opp = RawOpportunity(
        company_name="Acme",
        company_domain="acme.io",
        title="Backend Engineer",
        external_req_id="1",
        ats_platform="ashby",
        channel_tier=2,
        apply_url="https://jobs.ashbyhq.com/acme/1",
        source_url="https://jobs.ashbyhq.com/acme/1",
    )
    oid, _ = db.upsert_opportunity(opp, "k1", opp.source_url)
    with pytest.raises(ValueError, match="initial_state"):
        db.stage_application(oid, "i-bad", "apply_plus_note", None, initial_state="BOGUS")

    aid = db.stage_application(oid, "i-ok", "apply_plus_note", None, initial_state="AWAITING_APPROVAL")
    tok = db.create_callback_token(aid, "approve", ttl_hours=48)
    with pytest.raises(ValueError, match="timezone-aware"):
        db.consume_callback_token(tok, datetime.now())

    db.transition_application(aid, "AWAITING_HUMAN_SUBMIT")
    db.transition_application(aid, "APPLIED", proof_screenshot="/tmp/first.png")
    db.transition_application(aid, "IN_PROCESS", proof_screenshot="/tmp/second.png")
    assert db.get_application(aid)["proof_screenshot"] == "/tmp/first.png"
    assert db.conn.execute("PRAGMA busy_timeout").fetchone()[0] >= 5000
    db.close()


def test_mark_applied_rejects_directory(tmp_path: Path):
    res = runner.invoke(app, ["mark-applied", "some-id", "--screenshot", str(tmp_path), "--db", str(tmp_path / "x.db")])
    assert res.exit_code != 0


def test_scorer_negation_go_to_market_and_seniority_track():
    cfg = load_config(Path("config/fastapply_config.example.yaml"))
    now = datetime(2026, 12, 28, 6, 0, tzinfo=timezone.utc)

    paid_role = RawOpportunity(
        company_name="Acme",
        company_domain="acme.io",
        title="Backend Engineer",
        ats_platform="ashby",
        channel_tier=2,
        apply_url="https://jobs.ashbyhq.com/acme/1",
        source_url="https://jobs.ashbyhq.com/acme/1",
        location_raw="Remote - India",
        work_mode="remote_in",
        jd_text="This is a paid role (not unpaid). Help our go-to-market team with Python and Postgres.",
        posted_at=now.isoformat(),
    )
    score = score_opportunity(paid_role, cfg, now_utc=now)
    assert score.knockout_reason is None
    # Only Python + Postgres match (2/6 = 11.67), NOT Go from "go-to-market"
    assert score.breakdown["skills_fit"] == round(35.0 * (2 / 6), 2)

    intern_opp = paid_role.model_copy(update={"title": "Software Engineer - Intern"})
    mid_score = score_opportunity(intern_opp, cfg, now_utc=now)
    intern_cfg = cfg.model_copy(
        update={
            "candidate_profile": cfg.candidate_profile.model_copy(
                update={"seniority_track": "intern_new_grad"}
            )
        }
    )
    intern_score = score_opportunity(intern_opp, intern_cfg, now_utc=now)
    assert mid_score.breakdown["experience_alignment"] < intern_score.breakdown["experience_alignment"]
