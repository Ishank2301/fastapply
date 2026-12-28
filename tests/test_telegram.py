from datetime import datetime, timezone
from pathlib import Path

from fastapply.db import Database
from fastapply.models import RawOpportunity, ScoreResult
from fastapply.notify.telegram import (
    TelegramClient,
    build_approval_keyboard,
    format_digest_message,
)


def _setup_db(tmp_path: Path, *, company: str = "Nova", title: str = "Backend Engineer") -> tuple[Database, str, str]:
    db = Database(tmp_path / "t.db")
    db.migrate()
    opp = RawOpportunity(
        company_name=company,
        company_domain="nova.ai",
        title=title,
        external_req_id="1",
        ats_platform="ashby",
        channel_tier=2,
        apply_url="https://jobs.ashbyhq.com/nova/1",
        source_url="https://jobs.ashbyhq.com/nova/1",
        location_raw="Remote - India",
        jd_text="Python Go Postgres",
    )
    oid, _ = db.upsert_opportunity(opp, "k1", opp.source_url)
    db.record_score(oid, ScoreResult(total=86.5, band="A", breakdown={"skills_fit": 35.0}))
    aid = db.stage_application(oid, "idem-1", "apply_plus_note", packet=None, initial_state="AWAITING_APPROVAL")
    return db, oid, aid


def test_keyboard_callback_data_never_exceeds_64_bytes(tmp_path: Path):
    db, _, aid = _setup_db(tmp_path, company="A" * 120, title="B" * 120)
    kb = build_approval_keyboard(db, aid, "https://jobs.ashbyhq.com/nova/1")
    buttons = [btn for row in kb["inline_keyboard"] for btn in row]
    callback_btns = [b for b in buttons if "callback_data" in b]
    assert len(callback_btns) == 2
    for btn in callback_btns:
        assert len(btn["callback_data"].encode("utf-8")) <= 64


def test_digest_truncates_safely_within_4096_chars(tmp_path: Path):
    db = Database(tmp_path / "d.db")
    db.migrate()
    items = []
    for i in range(60):
        opp = RawOpportunity(
            company_name=f"Company-{i}-" + ("X" * 50),
            company_domain=f"co{i}.example",
            title="Senior Distributed Systems Backend Engineer " + ("Y" * 40),
            external_req_id=str(i),
            ats_platform="greenhouse",
            channel_tier=2,
            apply_url=f"https://job-boards.greenhouse.io/co{i}/jobs/{i}",
            source_url=f"https://job-boards.greenhouse.io/co{i}/jobs/{i}",
            jd_text="Python",
        )
        oid, _ = db.upsert_opportunity(opp, f"k{i}", opp.source_url)
        db.record_score(oid, ScoreResult(total=85.0, band="A", breakdown={}))
        aid = db.stage_application(oid, f"i{i}", "apply_plus_note", None, initial_state="AWAITING_APPROVAL")
        items.append((db.get_opportunity(oid), db.get_application(aid)))
    msg = format_digest_message(items, ist_date_label="28 Dec 2026 08:30 IST")
    assert len(msg) <= 4096
    assert "28 Dec 2026 08:30 IST" in msg


def test_callback_double_tap_is_idempotent_and_rejects_unauthorized_chat(tmp_path: Path):
    db, _, aid = _setup_db(tmp_path)
    kb = build_approval_keyboard(db, aid, "https://jobs.ashbyhq.com/nova/1")
    approve_tok = kb["inline_keyboard"][0][0]["callback_data"]
    client = TelegramClient(bot_token=None, chat_id="12345")
    now = datetime.now(timezone.utc)

    # Unauthorized chat rejected without mutating DB
    unauth = client.handle_callback_update(
        {"callback_query": {"id": "cb0", "data": approve_tok, "message": {"chat": {"id": "99999"}}}},
        db,
        now_utc=now,
    )
    assert "unauthorized" in unauth.lower()
    assert db.get_application(aid)["state"] == "AWAITING_APPROVAL"

    # First tap transitions once
    first = client.handle_callback_update(
        {"callback_query": {"id": "cb1", "data": approve_tok, "message": {"chat": {"id": "12345"}}}},
        db,
        now_utc=now,
    )
    assert "approved" in first.lower()
    assert db.get_application(aid)["state"] == "AWAITING_HUMAN_SUBMIT"

    # Second tap is idempotent
    second = client.handle_callback_update(
        {"callback_query": {"id": "cb2", "data": approve_tok, "message": {"chat": {"id": "12345"}}}},
        db,
        now_utc=now,
    )
    assert "already processed" in second.lower()
    assert db.get_application(aid)["state"] == "AWAITING_HUMAN_SUBMIT"

    # Dry-run send performs no network call
    res = client.send_message("hello dry run")
    assert res["dry_run"] is True
