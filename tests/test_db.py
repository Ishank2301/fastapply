from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fastapply.db import ALLOWED_TRANSITIONS, Database
from fastapply.models import RawOpportunity, ScoreResult


def _sample_opp(url: str = "https://jobs.ashbyhq.com/acme/1") -> RawOpportunity:
    return RawOpportunity(
        company_name="Acme",
        company_domain="acme.com",
        title="Backend Engineer",
        external_req_id="1",
        ats_platform="ashby",
        channel_tier=2,
        apply_url=url,
        source_url=url,
        location_raw="Bengaluru / Remote",
        work_mode="remote_in",
        jd_text="Python Postgres",
        posted_at="2026-12-27T00:00:00Z",
    )


def test_upsert_merges_cross_posted_source_urls(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    db.migrate()
    id1, new1 = db.upsert_opportunity(
        _sample_opp("https://a.example/1"), "k1", "https://a.example/1"
    )
    id2, new2 = db.upsert_opportunity(
        _sample_opp("https://b.example/1"), "k1", "https://b.example/1"
    )
    assert (id1, new1, new2) == (id2, True, False)
    row = db.get_opportunity(id1)
    assert set(row["source_urls"]) == {"https://a.example/1", "https://b.example/1"}


def test_failed_fetch_never_closes_existing_opportunities(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    db.migrate()
    oid, _ = db.upsert_opportunity(_sample_opp(), "k1", "https://jobs.ashbyhq.com/acme/1")
    assert db.mark_missing_closed_for_source("acme.com", "ashby", set(), fetch_ok=False) == 0
    assert db.get_opportunity(oid)["is_closed"] == 0


def test_successful_fetch_closes_missing_opportunities_only(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    db.migrate()
    oid1, _ = db.upsert_opportunity(_sample_opp("https://jobs.ashbyhq.com/acme/1"), "k1", "https://jobs.ashbyhq.com/acme/1")
    oid2, _ = db.upsert_opportunity(_sample_opp("https://jobs.ashbyhq.com/acme/2"), "k2", "https://jobs.ashbyhq.com/acme/2")
    closed = db.mark_missing_closed_for_source(
        "acme.com", "ashby", {"https://jobs.ashbyhq.com/acme/2"}, fetch_ok=True
    )
    assert closed == 1
    assert db.get_opportunity(oid1)["is_closed"] == 1
    assert db.get_opportunity(oid2)["is_closed"] == 0


def test_state_machine_enforces_valid_transitions_and_callback_nonce(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    db.migrate()
    oid, _ = db.upsert_opportunity(_sample_opp(), "k1", "https://jobs.ashbyhq.com/acme/1")
    db.record_score(
        oid,
        ScoreResult(total=85.0, band="A", breakdown={"skills_fit": 35.0}),
    )
    aid = db.stage_application(
        oid, "idem1", "apply_plus_note", packet=None, initial_state="AWAITING_APPROVAL"
    )
    assert "OFFER" not in ALLOWED_TRANSITIONS["AWAITING_APPROVAL"]
    with pytest.raises(ValueError):
        db.transition_application(aid, "OFFER")
    db.transition_application(aid, "AWAITING_HUMAN_SUBMIT")
    tok = db.create_callback_token(aid, "approve", ttl_hours=48)
    assert len(tok.encode("utf-8")) <= 64
    now = datetime.now(timezone.utc)
    assert db.consume_callback_token(tok, now) == (aid, "approve", False)
    assert db.consume_callback_token(tok, now) == (aid, "approve", True)
    with pytest.raises(ValueError):
        tok2 = db.create_callback_token(aid, "skip", ttl_hours=48)
        db.consume_callback_token(tok2, now + timedelta(hours=49))
    stats = db.pipeline_stats()
    assert stats["state_AWAITING_HUMAN_SUBMIT"] == 1
    assert stats["tier_2"] == 1
