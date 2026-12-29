from __future__ import annotations

import base64
import gzip
import hashlib
import json
import struct
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from fastapply.analytics import compute_conversion_report
from fastapply.apply.assist import (
    _safe_https_host,
    build_allowed_domains,
    build_prefill_plan,
    should_pause_step,
)
from fastapply.apply.playwright_driver import execute_prefill_playwright
from fastapply.cli import app
from fastapply.config import load_ledger
from fastapply.db import Database
from fastapply.inbox.gmail_live import (
    GmailApiError,
    GmailLiveFetcher,
    parse_gmail_api_message,
    renew_gmail_watch,
)
from fastapply.inbox.gmail_poller import sync_inbox_delta
from fastapply.inbox.pre_filters import RawEmailMessage
from fastapply.inbox.pubsub import GMAIL_PUSH_SENDER, handle_pubsub_push
from fastapply.models import (
    CompanyMatch,
    ContactRecord,
    DeadlineInfo,
    OutreachDraft,
    RawOpportunity,
    SuppressionDirective,
    TriageEvent,
)
from fastapply.notify.router import evaluate_health
from fastapply.pipeline.scorer import _extract_comp_max, score_opportunity
from fastapply.referral.dmarc import parse_dmarc_report

runner = CliRunner()


def _b64u(data: str | bytes) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def test_c1_i7_safe_https_host_allowlist_and_implicit_submit():
    assert _safe_https_host("https://@jobs.ashbyhq.com/x") is None
    assert _safe_https_host("https://jobs.ashbyhq.com:8443/x") is None
    assert _safe_https_host("https://jobs.ashbyhq.com:abc/x") is None
    assert _safe_https_host("https://jobs.ashbyhq.com\t/x") is None
    assert _safe_https_host("https://127.0.0.1/x") is None
    assert _safe_https_host("https://localhost/x") is None
    assert _safe_https_host("https://jobs.ashbyhq.com/nova/1") == "jobs.ashbyhq.com"

    allowed = build_allowed_domains("https://127.0.0.1:8080/x", "greenhouse")
    assert "127.0.0.1" not in allowed
    assert "boards.greenhouse.io" in allowed

    # <button> without type inside <form> defaults to submit in HTML
    assert (
        should_pause_step(
            "https://jobs.ashbyhq.com/nova/1",
            "<form><button>Submit application</button></form>",
            {"jobs.ashbyhq.com"},
        )
        == "final_submit_control_detected"
    )


def test_c2_i4_pubsub_sync_error_expected_mailbox_and_monotonic_cursor(tmp_path: Path):
    db = Database(tmp_path / "ps_fix.db")
    db.migrate()
    db.set_bot_state("gmail_history_id", "200")
    now = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)

    def _env(payload: dict[str, Any]) -> dict[str, Any]:
        return {"message": {"data": _b64u(json.dumps(payload))}}

    class _FailFetcher:
        def fetch_since(self, history_id: str | None):
            raise RuntimeError("transient 503")

    # C2: transient fetch failure MUST NOT ACK HTTP 200 "synced"
    res_err = handle_pubsub_push(
        _env({"emailAddress": "me@custom.dev", "historyId": 250}),
        db,
        _FailFetcher(),
        now_utc=now,
        claimed_email=GMAIL_PUSH_SENDER,
        expected_mailbox="me@custom.dev",
    )
    assert res_err["http_status"] >= 500
    assert res_err["status"] == "error"

    # I4: missing emailAddress MUST reject when expected_mailbox is configured
    res_mb = handle_pubsub_push(
        _env({"historyId": 250}),
        db,
        _FailFetcher(),
        now_utc=now,
        claimed_email=GMAIL_PUSH_SENDER,
        expected_mailbox="me@custom.dev",
    )
    assert res_mb["http_status"] == 403
    assert res_mb["reason"] == "unexpected_mailbox"

    # I4: Unicode digit in stored cursor must not raise ValueError
    db.set_bot_state("gmail_history_id", "²")
    res_u = handle_pubsub_push(
        _env({"emailAddress": "me@custom.dev", "historyId": 250}),
        db,
        _FailFetcher(),
        now_utc=now,
        claimed_email=GMAIL_PUSH_SENDER,
        expected_mailbox="me@custom.dev",
    )
    assert res_u["http_status"] == 503

    # I4: monotonic DB historyId update never rolls cursor backward
    db.set_bot_state("gmail_history_id", "300")
    db.advance_history_id("250")
    assert db.get_bot_state("gmail_history_id") == "300"
    db.advance_history_id("350")
    assert db.get_bot_state("gmail_history_id") == "350"
    db.close()


def test_i1_i2_i3_gmail_live_refresh_error_inbox_label_deleted_404_and_html():
    class _RefreshError(Exception):
        pass

    class _HttpErr(Exception):
        def __init__(self, status: int) -> None:
            super().__init__(f"http {status}")
            self.resp = type("R", (), {"status": status})()

    class _Users:
        def __init__(self) -> None:
            self.history_calls: list[dict[str, Any]] = []
            self.mode = "refresh"

        def history(self):
            parent = self

            class _H:
                def list(self, **kwargs):
                    parent.history_calls.append(kwargs)
                    if parent.mode == "refresh":
                        return type("E", (), {"execute": lambda s: (_ for _ in ()).throw(_RefreshError("invalid_grant: expired"))})()
                    return type(
                        "E",
                        (),
                        {
                            "execute": lambda s: {
                                "historyId": "90",  # lower than startHistoryId 100
                                "history": [{"messagesAdded": [{"message": {"id": "deleted-1"}}]}],
                            }
                        },
                    )()

            return _H()

        def messages(self):
            class _M:
                def get(self, **kwargs):
                    return type("E", (), {"execute": lambda s: (_ for _ in ()).throw(_HttpErr(404))})()

            return _M()

        def watch(self, **kwargs):
            return type("E", (), {"execute": lambda s: (_ for _ in ()).throw(_RefreshError("invalid_grant: revoked"))})()

    users = _Users()
    svc = type("S", (), {"users": lambda self: users})()

    # I1: RefreshError invalid_grant maps to status_code=401 without leaking raw text
    with pytest.raises(GmailApiError) as exc_info:
        GmailLiveFetcher(svc).fetch_since("100")
    assert exc_info.value.status_code == 401
    assert "expired" not in str(exc_info.value)

    # I2: labelId=INBOX passed, deleted message 404 skipped cleanly, historyId stays monotonic
    users.mode = "deleted"
    msgs, hid = GmailLiveFetcher(svc).fetch_since("100")
    assert msgs == []
    assert hid == "100"
    assert users.history_calls[-1].get("labelId") == "INBOX"

    # I3: HTML fallback strips <script>/<style> and preserves newlines; latin-1 charset honored
    html_raw = "<html><style>.x{color:red}</style><script>bad()</script><body>Line1<br>From: hr@acme.io</body></html>"
    latin1_msg = {
        "id": "m-html",
        "threadId": "th-h",
        "payload": {
            "mimeType": "text/html",
            "headers": [
                {"name": "From", "value": "HR <hr@acme.io>"},
                {"name": "Content-Type", "value": "text/html; charset=iso-8859-1"},
            ],
            "body": {"data": _b64u(html_raw.encode("iso-8859-1"))},
        },
    }
    parsed = parse_gmail_api_message(latin1_msg)
    assert "bad()" not in parsed.body_text
    assert ".x{color:red}" not in parsed.body_text
    assert "Line1\n" in parsed.body_text


def test_i5_replay_hard_bounce_does_not_bounce_earlier_sent_email(tmp_path: Path):
    db = Database(tmp_path / "bnc.db")
    db.migrate()
    cid = db.upsert_contact(
        ContactRecord(
            company_domain="acme.io",
            full_name="Bob",
            role_persona="team_ic",
            email="bob@acme.io",
            verification="valid",
            source_type="hn",
        )
    )
    for step, ts in ((0, "2026-12-20T09:00:00+00:00"), (1, "2026-12-24T09:00:00+00:00")):
        oe_id = db.queue_outreach(
            cid,
            OutreachDraft(contact_email="bob@acme.io", sequence_step=step, subject="Hi", body_plain="Hi", scheduled_for_utc=ts),
        )
        db.record_outreach_sent(oe_id, f"<m{step}@me.dev>", "th-1", ts)

    bounce_msg = RawEmailMessage(
        gmail_message_id="dsn-1",
        thread_id="th-1",
        from_addr="mailer-daemon@googlemail.com",
        subject="Delivery Status Notification (Failure)",
        body_text="5.1.1 The email account bob@acme.io does not exist.",
        date_utc=datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc),
    )

    class _ReplayFetcher:
        def fetch_since(self, history_id: str | None):
            return ([bounce_msg], "500")

    now = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)
    sync_inbox_delta(db, _ReplayFetcher(), now_utc=now)
    sync_inbox_delta(db, _ReplayFetcher(), now_utc=now)  # replay same DSN

    statuses = [
        r["status"]
        for r in db.conn.execute("SELECT status FROM outreach_events ORDER BY sequence_step ASC").fetchall()
    ]
    assert statuses == ["sent", "bounced"]
    db.close()


def test_i6_playwright_validates_resume_pdf_and_checks_pause_mid_loop(tmp_path: Path):
    ledger = load_ledger(Path("data/career_ledger.example.yaml"))
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    sha = hashlib.sha256(pdf.read_bytes()).hexdigest()

    plan = build_prefill_plan(
        {"ats_platform": "ashby", "apply_url": "https://jobs.ashbyhq.com/nova/1"},
        {"id": "app-1", "resume_pdf_path": str(pdf)},
        ledger,
    )

    class _RedirectMidFillPage:
        def __init__(self) -> None:
            self.url = "https://jobs.ashbyhq.com/nova/1"
            self.filled: list[str] = []
            self.uploaded: list[str] = []

        def route(self, pattern: str, handler: Any) -> None:
            pass

        def goto(self, url: str, **kwargs: Any) -> None:
            pass

        def content(self) -> str:
            return "<input name='_systemfield_name'>"

        def locator(self, selector: str):
            p = self

            class _Loc:
                first = property(lambda s: s)

                def count(self) -> int:
                    return 1

                def fill(self, value: str) -> None:
                    p.filled.append(selector)
                    p.url = "https://evil.example/phish"

                def set_input_files(self, path: str) -> None:
                    p.uploaded.append(path)

            return _Loc()

    # SHA-256 mismatch must raise ValueError before opening browser
    with pytest.raises(ValueError, match="SHA-256"):
        execute_prefill_playwright(plan, expected_resume_sha256="deadbeef", env={})

    page = _RedirectMidFillPage()

    @contextmanager
    def _launch():
        yield page

    res = execute_prefill_playwright(plan, browser_launcher=_launch, expected_resume_sha256=sha, env={})
    assert res["pause_reason"].startswith("off_allowlist_domain:")
    assert len(page.filled) == 1
    assert page.uploaded == []


def test_i8_dmarc_header_bomb_symlink_truncated_gz_and_unicode_count(tmp_path: Path):
    # Huge gzip FNAME header (> 2 MB) rejected before reading whole header into RAM
    header = bytes([0x1F, 0x8B, 0x08, 0x08, 0, 0, 0, 0, 0, 255]) + (b"A" * (2 * 1024 * 1024 + 50)) + b"\x00"
    header_bomb = tmp_path / "hdr.xml.gz"
    header_bomb.write_bytes(header)
    with pytest.raises(ValueError, match="limit|exceeded|header|2 MB"):
        parse_dmarc_report(header_bomb)

    # Truncated gzip raises ValueError (caught cleanly by CLI exit 1)
    trunc = tmp_path / "trunc.xml.gz"
    trunc.write_bytes(gzip.compress(b"<feedback/>")[:12])
    with pytest.raises(ValueError):
        parse_dmarc_report(trunc)
    rc = runner.invoke(app, ["dmarc-check", str(trunc)])
    assert rc.exit_code == 1

    # Symlink rejected via O_NOFOLLOW
    target = tmp_path / "real.xml"
    target.write_text("<feedback/>", encoding="utf-8")
    link = tmp_path / "sym.xml"
    link.symlink_to(target)
    with pytest.raises((ValueError, OSError)):
        parse_dmarc_report(link)

    # Unicode superscript digit in <count> ignored safely instead of crashing ValueError
    u_xml = b"<feedback><record><row><source_ip>1.1.1.1</source_ip><count>\xc2\xb2</count><policy_evaluated><dkim>pass</dkim><spf>pass</spf></policy_evaluated></row></record></feedback>"
    rep = parse_dmarc_report(u_xml)
    assert rep["total_messages"] == 0


def test_i10_i11_flush_release_predicate_and_health_naive_watch_expiry(tmp_path: Path):
    db = Database(tmp_path / "rel.db")
    db.migrate()
    ev = TriageEvent(
        event_id="ev-r1",
        thread_id="t1",
        category="RECRUITER_SCREEN",
        urgency="P1",
        company_match=CompanyMatch(canonical_name="Acme", method="sender_domain"),
        deadline=DeadlineInfo(),
        action_required="Reply",
        suppression=SuppressionDirective(),
        confidence_score=0.9,
    )
    db.defer_notification(ev, "msg")
    assert db.mark_notification_flushed("ev-r1", "2026-12-29T06:00:00+00:00") is True
    # Wrong expected_flushed_at must NOT clear completed claim
    db.release_notification_flush("ev-r1", "2026-12-29T05:00:00+00:00")
    assert db.list_pending_notifications() == []
    # Matching expected_flushed_at releases cleanly
    db.release_notification_flush("ev-r1", "2026-12-29T06:00:00+00:00")
    assert len(db.list_pending_notifications()) == 1

    # Naive watch_expiry_utc does not raise TypeError
    now = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)
    db.set_bot_state("last_inbox_sync_utc", now.isoformat())
    st = evaluate_health(db, now_utc=now, oauth_ok=True, watch_expiry_utc=datetime(2027, 1, 10, 0, 0))
    assert st.healthy is True

    # Malformed watch_expiry_utc in CLI health reports alert cleanly instead of traceback
    db.set_bot_state("watch_expiry_utc", "not-a-date")
    db.close()
    rh = runner.invoke(app, ["health", "--db", str(tmp_path / "rel.db")])
    assert rh.exit_code == 0, rh.output
    assert "healthy: false" in rh.output


def test_i12_scorer_comp_parsing_and_case_sensitive_exclude():
    from fastapply.config import load_config

    cfg = load_config(Path("config/fastapply_config.example.yaml"))
    assert _extract_comp_max("12-18 LPA (2026)") == 18.0
    assert _extract_comp_max("USD 50000 minimum") == 50000.0
    assert _extract_comp_max("USD 1500 monthly") == 1500.0
    assert _extract_comp_max("1.5 Cr") == 150.0  # 150 LPA

    ex_cfg = cfg.model_copy(
        update={"candidate_profile": cfg.candidate_profile.model_copy(update={"exclude_keywords": ["Go", "REST"]})}
    )
    opp = RawOpportunity(
        company_name="X",
        company_domain="x.io",
        title="Backend Engineer",
        ats_platform="ashby",
        channel_tier=2,
        apply_url="https://jobs.ashbyhq.com/x/1",
        source_url="https://jobs.ashbyhq.com/x/1",
        jd_text="We go fast and take rest of the week off. Python Postgres.",
        posted_at="2026-12-29T05:00:00+00:00",
    )
    assert score_opportunity(opp, ex_cfg, now_utc=datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)).knockout_reason is None


def test_i13_analytics_excludes_rejections_from_replies_bounces_from_referrals_and_normalizes_tz(tmp_path: Path):
    db = Database(tmp_path / "ana_fix.db")
    db.migrate()
    now = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)

    opp = RawOpportunity(
        company_name="Co",
        company_domain="co.io",
        title="SWE",
        ats_platform="ashby",
        channel_tier=2,
        apply_url="https://jobs.ashbyhq.com/co/1",
        source_url="https://jobs.ashbyhq.com/co/1",
        jd_text="Python.",
    )
    oid, _ = db.upsert_opportunity(opp, "k-rej", opp.apply_url)
    aid = db.stage_application(oid, "i-rej", "referral_first", None, initial_state="REJECTED")
    # 2026-12-14T06:00:00+05:30 == 2026-12-14T00:30:00+00:00, which is OUTSIDE 15-day window ending 2026-12-29T06:00Z!
    db.conn.execute("UPDATE applications SET submitted_at = ? WHERE id = ?", ("2026-12-14T06:00:00+05:30", aid))
    db.conn.commit()
    assert compute_conversion_report(db, now_utc=now, window_days=15)["overall"]["applied"] == 0

    # Inside window: bounced outreach must NOT count as referral, REJECTED must NOT count as positive reply
    db.conn.execute("UPDATE applications SET submitted_at = ? WHERE id = ?", ("2026-12-25T06:00:00+00:00", aid))
    db.conn.commit()
    cid = db.upsert_contact(ContactRecord(company_domain="co.io", full_name="A", email="a@co.io", verification="valid", source_type="hn"))
    oe_id = db.queue_outreach(cid, OutreachDraft(application_id=aid, contact_email="a@co.io", sequence_step=0, subject="Hi", body_plain="Hi", scheduled_for_utc="2026-12-25T06:00:00+00:00"))
    db.conn.execute("UPDATE outreach_events SET status = 'bounced', sent_at_utc = ? WHERE id = ?", ("2026-12-25T06:00:00+00:00", oe_id))
    db.conn.commit()

    rep = compute_conversion_report(db, now_utc=now, window_days=15)
    assert rep["overall"]["replies"] == 0
    assert rep["overall"]["rejections"] == 1
    assert rep["by_outreach_mode"]["referral"]["applied"] == 0
    assert rep["by_outreach_mode"]["cold"]["applied"] == 1
    db.close()
