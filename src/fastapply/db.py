from __future__ import annotations

import json
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapply.models import ContactRecord, OutreachDraft, PacketArtifact, RawOpportunity, ScoreResult, TriageEvent

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "DISCOVERED": {"SKIPPED", "SCORED"},
    "SCORED": {"SKIPPED", "PACKET_READY"},
    "PACKET_READY": {"AWAITING_APPROVAL", "SKIPPED"},
    "AWAITING_APPROVAL": {"SKIPPED", "REFERRAL_PENDING", "AWAITING_HUMAN_SUBMIT"},
    "REFERRAL_PENDING": {"AWAITING_HUMAN_SUBMIT", "WITHDRAWN"},
    "AWAITING_HUMAN_SUBMIT": {"APPLIED", "SKIPPED", "WITHDRAWN"},
    "APPLIED": {"REFERRAL_SENT", "IN_PROCESS", "REJECTED", "GHOSTED", "WITHDRAWN"},
    "REFERRAL_SENT": {"IN_PROCESS", "REJECTED", "GHOSTED", "WITHDRAWN"},
    "IN_PROCESS": {"OA", "INTERVIEW", "REJECTED", "WITHDRAWN"},
    "OA": {"INTERVIEW", "REJECTED", "WITHDRAWN"},
    "INTERVIEW": {"OFFER", "REJECTED", "WITHDRAWN"},
    "OFFER": set(),
    "REJECTED": set(),
    "GHOSTED": set(),
    "WITHDRAWN": set(),
    "SKIPPED": set(),
}


_NON_CORPORATE_DOMAINS: frozenset[str] = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "yahoo.com",
        "outlook.com",
        "hotmail.com",
        "icloud.com",
        "proton.me",
        "protonmail.com",
        "greenhouse.io",
        "ashbyhq.com",
        "lever.co",
        "workable.com",
        "keka.com",
        "rippling.com",
        "calendly.com",
    }
)
_TERMINAL_STATES: tuple[str, ...] = ("SKIPPED", "REJECTED", "WITHDRAWN", "GHOSTED")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self.conn.execute("PRAGMA journal_mode = WAL;")
        self.conn.execute("PRAGMA busy_timeout = 5000;")

    def close(self) -> None:
        self.conn.close()

    def migrate(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS opportunities (
              id                TEXT PRIMARY KEY,
              canonical_key     TEXT NOT NULL UNIQUE,
              company_domain    TEXT NOT NULL,
              company_name      TEXT NOT NULL,
              title             TEXT NOT NULL,
              external_req_id   TEXT,
              ats_platform      TEXT,
              channel_tier      INTEGER NOT NULL CHECK (channel_tier BETWEEN 1 AND 4),
              apply_url         TEXT NOT NULL,
              source_urls_json  TEXT NOT NULL DEFAULT '[]',
              location_raw      TEXT,
              work_mode         TEXT,
              comp_summary      TEXT,
              comp_currency     TEXT,
              fit_score         REAL,
              score_breakdown   TEXT,
              jd_snapshot_text  TEXT,
              first_seen_at     TEXT NOT NULL,
              posted_at         TEXT,
              liveness_checked  TEXT,
              is_closed         INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS applications (
              id                  TEXT PRIMARY KEY,
              opportunity_id      TEXT NOT NULL UNIQUE REFERENCES opportunities(id),
              idempotency_key     TEXT NOT NULL UNIQUE,
              state               TEXT NOT NULL,
              timing_strategy     TEXT NOT NULL,
              resume_pdf_path     TEXT,
              resume_pdf_sha256   TEXT,
              cover_note_text     TEXT,
              qa_answers_json     TEXT,
              proof_screenshot    TEXT,
              referral_url_used   TEXT,
              fact_lint_passed    INTEGER NOT NULL DEFAULT 0,
              digest_sent_at      TEXT,
              submitted_at        TEXT,
              last_activity_at    TEXT,
              updated_at          TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS bot_state (
              key                 TEXT PRIMARY KEY,
              value               TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS suppressed_emails (
              email               TEXT PRIMARY KEY,
              reason              TEXT NOT NULL,
              created_at          TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS pending_notifications (
              event_id            TEXT PRIMARY KEY,
              urgency             TEXT NOT NULL,
              message_text        TEXT NOT NULL,
              created_at          TEXT NOT NULL,
              flushed_at          TEXT
            );

            CREATE TABLE IF NOT EXISTS contacts (
              id                TEXT PRIMARY KEY,
              company_domain    TEXT NOT NULL,
              full_name         TEXT NOT NULL,
              role_persona      TEXT NOT NULL,
              email             TEXT UNIQUE,
              verification      TEXT NOT NULL,
              source_type       TEXT NOT NULL,
              source_url        TEXT,
              country_code      TEXT,
              do_not_contact    INTEGER NOT NULL DEFAULT 0,
              dnc_reason        TEXT,
              created_at        TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS outreach_events (
              id                TEXT PRIMARY KEY,
              application_id    TEXT REFERENCES applications(id),
              contact_id        TEXT NOT NULL REFERENCES contacts(id),
              sequence_step     INTEGER NOT NULL,
              status            TEXT NOT NULL,
              gmail_thread_id   TEXT,
              rfc_message_id    TEXT,
              subject           TEXT NOT NULL,
              body_plain        TEXT NOT NULL,
              scheduled_for_utc TEXT,
              sent_at_utc       TEXT,
              suppressed_reason TEXT
            );

            CREATE TABLE IF NOT EXISTS activity_events (
              id                TEXT PRIMARY KEY,
              application_id    TEXT REFERENCES applications(id),
              contact_id        TEXT REFERENCES contacts(id),
              gmail_message_id  TEXT UNIQUE,
              category          TEXT NOT NULL,
              urgency           TEXT NOT NULL,
              deadline_ist      TEXT,
              raw_metadata_json TEXT,
              confidence        REAL,
              user_acked_at     TEXT,
              created_at        TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS telegram_callbacks (
              token             TEXT PRIMARY KEY,
              application_id    TEXT NOT NULL REFERENCES applications(id),
              action            TEXT NOT NULL,
              expires_at_utc    TEXT NOT NULL,
              consumed_at_utc   TEXT
            );

            CREATE TABLE IF NOT EXISTS fetch_runs (
              id                TEXT PRIMARY KEY,
              source_label      TEXT NOT NULL,
              ok                INTEGER NOT NULL,
              found_count       INTEGER NOT NULL,
              error_text        TEXT,
              ran_at_utc        TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_opp_domain_closed ON opportunities(company_domain, is_closed);
            CREATE INDEX IF NOT EXISTS idx_app_state_updated ON applications(state, updated_at);
            CREATE INDEX IF NOT EXISTS idx_outreach_status_sched ON outreach_events(status, scheduled_for_utc);
            CREATE INDEX IF NOT EXISTS idx_contacts_domain_dnc ON contacts(company_domain, do_not_contact);
            """
        )
        # Lightweight forward migration for pre-existing MVP DBs without digest_sent_at.
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(applications)").fetchall()}
        if "digest_sent_at" not in cols:
            self.conn.execute("ALTER TABLE applications ADD COLUMN digest_sent_at TEXT")
        self.conn.commit()

    def record_fetch_run(
        self, source_label: str, *, ok: bool, found_count: int, error_text: str | None = None
    ) -> None:
        self.conn.execute(
            "INSERT INTO fetch_runs(id, source_label, ok, found_count, error_text, ran_at_utc) VALUES (?, ?, ?, ?, ?, ?)",
            (str(uuid.uuid4()), source_label, int(ok), found_count, error_text, _utc_now_iso()),
        )
        self.conn.commit()

    def upsert_opportunity(
        self, opp: RawOpportunity, canonical_key: str, source_url: str
    ) -> tuple[str, bool]:
        all_incoming = [source_url, opp.apply_url, *opp.extra_source_urls]
        existing = self.conn.execute(
            "SELECT id, source_urls_json, channel_tier, apply_url FROM opportunities WHERE canonical_key = ?",
            (canonical_key,),
        ).fetchone()
        if existing:
            urls: list[str] = json.loads(existing["source_urls_json"])
            for url in [existing["apply_url"], *all_incoming]:
                if url and url not in urls:
                    urls.append(url)
            new_tier = min(existing["channel_tier"], opp.channel_tier)
            new_apply = opp.apply_url if opp.channel_tier < existing["channel_tier"] else existing["apply_url"]
            self.conn.execute(
                "UPDATE opportunities SET source_urls_json = ?, channel_tier = ?, apply_url = ?, is_closed = 0, liveness_checked = ? WHERE id = ?",
                (json.dumps(urls), new_tier, new_apply, _utc_now_iso(), existing["id"]),
            )
            self.conn.commit()
            return str(existing["id"]), False

        opp_id = str(uuid.uuid4())
        unique_urls: list[str] = []
        for url in all_incoming:
            if url and url not in unique_urls:
                unique_urls.append(url)
        self.conn.execute(
            """
            INSERT INTO opportunities(
              id, canonical_key, company_domain, company_name, title,
              external_req_id, ats_platform, channel_tier, apply_url, source_urls_json,
              location_raw, work_mode, comp_summary, comp_currency, jd_snapshot_text,
              first_seen_at, posted_at, liveness_checked, is_closed
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                opp_id,
                canonical_key,
                opp.company_domain,
                opp.company_name,
                opp.title,
                opp.external_req_id,
                opp.ats_platform,
                opp.channel_tier,
                opp.apply_url,
                json.dumps(unique_urls),
                opp.location_raw,
                opp.work_mode,
                opp.comp_summary,
                opp.comp_currency,
                opp.jd_text,
                _utc_now_iso(),
                opp.posted_at,
                _utc_now_iso(),
            ),
        )
        self.conn.commit()
        return opp_id, True

    def get_opportunity(self, opportunity_id: str) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM opportunities WHERE id = ?", (opportunity_id,)
        ).fetchone()
        if not row:
            raise KeyError(f"Unknown opportunity_id: {opportunity_id}")
        data = dict(row)
        data["source_urls"] = json.loads(data["source_urls_json"])
        data["score_breakdown_dict"] = (
            json.loads(data["score_breakdown"]) if data.get("score_breakdown") else {}
        )
        return data

    def get_application(self, application_id: str) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM applications WHERE id = ?", (application_id,)
        ).fetchone()
        if not row:
            raise KeyError(f"Unknown application_id: {application_id}")
        return dict(row)

    def get_application_by_opportunity(self, opportunity_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM applications WHERE opportunity_id = ?", (opportunity_id,)
        ).fetchone()
        return dict(row) if row else None

    def find_existing_fuzzy_canonical_key(self, opp: RawOpportunity) -> str | None:
        from difflib import SequenceMatcher
        from fastapply.pipeline.dedup import normalize_title
        from fastapply.tailor.sanitizer import sanitize_jd_html

        if not opp.jd_text:
            return None
        target_title = normalize_title(opp.title)
        rows = self.conn.execute(
            "SELECT id, canonical_key, title FROM opportunities WHERE lower(company_domain) = ? AND is_closed = 0",
            (opp.company_domain.lower(),),
        ).fetchall()
        title_matches = [r for r in rows if normalize_title(r["title"]) == target_title]
        if not title_matches:
            return None
        target_jd = sanitize_jd_html(opp.jd_text).lower()
        if not target_jd:
            return None
        for row in title_matches:
            jd_row = self.conn.execute(
                "SELECT jd_snapshot_text FROM opportunities WHERE id = ?", (row["id"],)
            ).fetchone()
            cand_jd = sanitize_jd_html((jd_row["jd_snapshot_text"] if jd_row else "") or "").lower()
            if not cand_jd:
                continue
            max_len = max(len(cand_jd), len(target_jd))
            if abs(len(cand_jd) - len(target_jd)) / max_len > 0.15:
                continue
            if SequenceMatcher(None, cand_jd, target_jd).ratio() >= 0.88:
                return str(row["canonical_key"])
        return None

    def mark_missing_closed_for_source(
        self,
        company_domain: str,
        ats_platform: str,
        seen_urls: set[str],
        fetch_ok: bool,
    ) -> int:
        if not fetch_ok:
            return 0
        rows = self.conn.execute(
            "SELECT id, apply_url, source_urls_json, channel_tier FROM opportunities WHERE company_domain = ? AND ats_platform = ? AND is_closed = 0",
            (company_domain, ats_platform),
        ).fetchall()
        closed = 0
        for row in rows:
            if row["channel_tier"] == 1:
                continue
            known_urls = set(json.loads(row["source_urls_json"]))
            known_urls.add(row["apply_url"])
            if not (known_urls & seen_urls):
                self.conn.execute(
                    "UPDATE opportunities SET is_closed = 1, liveness_checked = ? WHERE id = ?",
                    (_utc_now_iso(), row["id"]),
                )
                closed += 1
        self.conn.commit()
        return closed

    def record_score(self, opportunity_id: str, score: ScoreResult) -> None:
        payload = {
            "breakdown": score.breakdown,
            "flags": score.flags,
            "band": score.band,
            "knockout_reason": score.knockout_reason,
        }
        self.conn.execute(
            "UPDATE opportunities SET fit_score = ?, score_breakdown = ? WHERE id = ?",
            (score.total, json.dumps(payload), opportunity_id),
        )
        self.conn.commit()

    def stage_application(
        self,
        opportunity_id: str,
        idempotency_key: str,
        timing_strategy: str,
        packet: PacketArtifact | None,
        initial_state: str = "PACKET_READY",
    ) -> str:
        if initial_state not in ALLOWED_TRANSITIONS:
            raise ValueError(f"Unknown initial_state: {initial_state}")
        existing = self.conn.execute(
            "SELECT id FROM applications WHERE opportunity_id = ? OR idempotency_key = ?",
            (opportunity_id, idempotency_key),
        ).fetchone()
        if existing:
            return str(existing["id"])

        app_id = str(uuid.uuid4())
        now = _utc_now_iso()
        cover_note = None
        qa_json = None
        pdf_path = None
        pdf_sha = None
        lint_ok = 0
        if packet is not None:
            pdf_path = packet.resume_pdf_path
            pdf_sha = packet.resume_pdf_sha256
            cover_note = Path(packet.cover_note_path).read_text(encoding="utf-8")
            qa_json = Path(packet.qa_answers_path).read_text(encoding="utf-8")
            lint_ok = int(packet.fact_lint_passed)

        self.conn.execute(
            """
            INSERT INTO applications(
              id, opportunity_id, idempotency_key, state, timing_strategy,
              resume_pdf_path, resume_pdf_sha256, cover_note_text, qa_answers_json,
              fact_lint_passed, last_activity_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                app_id,
                opportunity_id,
                idempotency_key,
                initial_state,
                timing_strategy,
                pdf_path,
                pdf_sha,
                cover_note,
                qa_json,
                lint_ok,
                now,
                now,
            ),
        )
        self.conn.commit()
        return app_id

    def transition_application(
        self,
        application_id: str,
        to_state: str,
        *,
        proof_screenshot: str | None = None,
        submitted_at: str | None = None,
    ) -> None:
        row = self.conn.execute(
            "SELECT state FROM applications WHERE id = ?", (application_id,)
        ).fetchone()
        if not row:
            raise KeyError(f"Unknown application_id: {application_id}")
        current = str(row["state"])
        if to_state not in ALLOWED_TRANSITIONS.get(current, set()):
            raise ValueError(f"Illegal state transition: {current} -> {to_state}")
        now = _utc_now_iso()
        self.conn.execute(
            """
            UPDATE applications
               SET state = ?,
                   proof_screenshot = COALESCE(proof_screenshot, ?),
                   submitted_at = COALESCE(submitted_at, ?),
                   last_activity_at = ?,
                   updated_at = ?
             WHERE id = ?
            """,
            (to_state, proof_screenshot, submitted_at, now, now, application_id),
        )
        self.conn.commit()

    def create_callback_token(
        self, application_id: str, action: str, ttl_hours: int = 48
    ) -> str:
        prefix = action.strip().lower()[:3] or "act"
        token = f"{prefix}:{secrets.token_urlsafe(12)}"
        if len(token.encode("utf-8")) > 64:
            raise RuntimeError("Callback token exceeded Telegram 64-byte cap.")
        expires = (datetime.now(timezone.utc) + timedelta(hours=ttl_hours)).isoformat()
        self.conn.execute(
            "INSERT INTO telegram_callbacks(token, application_id, action, expires_at_utc) VALUES (?, ?, ?, ?)",
            (token, application_id, action, expires),
        )
        self.conn.commit()
        return token

    def consume_callback_token(
        self, token: str, now_utc: datetime
    ) -> tuple[str, str, bool]:
        if now_utc.tzinfo is None or now_utc.utcoffset() is None:
            raise ValueError("now_utc must be timezone-aware UTC datetime.")
        row = self.conn.execute(
            "SELECT application_id, action, expires_at_utc, consumed_at_utc FROM telegram_callbacks WHERE token = ?",
            (token,),
        ).fetchone()
        if not row:
            raise KeyError(f"Unknown callback token: {token}")
        expires = datetime.fromisoformat(row["expires_at_utc"])
        if now_utc > expires:
            raise ValueError("Callback token expired")
        if row["consumed_at_utc"] is not None:
            return str(row["application_id"]), str(row["action"]), True
        # Atomic single-use claim + revoke sibling tokens for the same application.
        cur = self.conn.execute(
            "UPDATE telegram_callbacks SET consumed_at_utc = ? WHERE token = ? AND consumed_at_utc IS NULL",
            (now_utc.isoformat(), token),
        )
        if cur.rowcount == 0:
            return str(row["application_id"]), str(row["action"]), True
        self.conn.execute(
            "UPDATE telegram_callbacks SET consumed_at_utc = ? WHERE application_id = ? AND consumed_at_utc IS NULL",
            (now_utc.isoformat(), row["application_id"]),
        )
        self.conn.commit()
        return str(row["application_id"]), str(row["action"]), False

    def count_staged_today_utc(self, now_utc: datetime) -> int:
        prefix = now_utc.strftime("%Y-%m-%d")
        return int(
            self.conn.execute(
                "SELECT COUNT(*) FROM applications WHERE updated_at LIKE ? AND state IN ('PACKET_READY', 'AWAITING_APPROVAL', 'AWAITING_HUMAN_SUBMIT', 'APPLIED')",
                (f"{prefix}%",),
            ).fetchone()[0]
        )

    def mark_digest_sent(self, application_ids: list[str]) -> None:
        now = _utc_now_iso()
        for aid in application_ids:
            self.conn.execute(
                "UPDATE applications SET digest_sent_at = ? WHERE id = ?", (now, aid)
            )
        self.conn.commit()

    def get_bot_state(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM bot_state WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else None

    def set_bot_state(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO bot_state(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.conn.commit()

    def list_awaiting_approval(
        self, *, unsent_only: bool = False
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        where = "a.state = 'AWAITING_APPROVAL'"
        if unsent_only:
            where += " AND a.digest_sent_at IS NULL"
        rows = self.conn.execute(
            f"""
            SELECT a.id AS app_id, o.id AS opp_id
              FROM applications a
              JOIN opportunities o ON o.id = a.opportunity_id
             WHERE {where}
             ORDER BY o.fit_score DESC
            """
        ).fetchall()
        return [(self.get_opportunity(r["opp_id"]), self.get_application(r["app_id"])) for r in rows]

    # --- Phase 2 Contact & Provenance Helpers ---
    def upsert_contact(self, contact: ContactRecord) -> str:
        email = contact.email.strip().lower()
        tomb = self.conn.execute(
            "SELECT reason FROM suppressed_emails WHERE email = ?", (email,)
        ).fetchone()
        existing = self.conn.execute(
            "SELECT id, do_not_contact, dnc_reason, country_code FROM contacts WHERE email = ?", (email,)
        ).fetchone()
        incoming_cc = contact.country_code.strip().upper() if contact.country_code else None
        if existing:
            dnc = 1 if (existing["do_not_contact"] or contact.do_not_contact or tomb) else 0
            reason = existing["dnc_reason"] or (tomb["reason"] if tomb else None) or contact.dnc_reason
            prev_cc = existing["country_code"]
            # Never clear or downgrade DE/DEU UWG protection on re-enrichment.
            if prev_cc and prev_cc.strip().upper() in ("DE", "DEU"):
                country_code = prev_cc.strip().upper()
            else:
                country_code = incoming_cc or prev_cc
            self.conn.execute(
                """
                UPDATE contacts
                   SET full_name = ?, role_persona = ?, verification = ?,
                       source_type = ?, source_url = ?, country_code = ?,
                       do_not_contact = ?, dnc_reason = ?
                 WHERE id = ?
                """,
                (
                    contact.full_name,
                    contact.role_persona,
                    contact.verification,
                    contact.source_type,
                    contact.source_url,
                    country_code,
                    dnc,
                    reason,
                    existing["id"],
                ),
            )
            self.conn.commit()
            return str(existing["id"])
        cid = str(uuid.uuid4())
        dnc_init = int(bool(contact.do_not_contact or tomb))
        reason_init = (tomb["reason"] if tomb else None) or contact.dnc_reason
        self.conn.execute(
            """
            INSERT INTO contacts(
              id, company_domain, full_name, role_persona, email,
              verification, source_type, source_url, country_code,
              do_not_contact, dnc_reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cid,
                contact.company_domain.lower(),
                contact.full_name,
                contact.role_persona,
                email,
                contact.verification,
                contact.source_type,
                contact.source_url,
                incoming_cc,
                dnc_init,
                reason_init,
                _utc_now_iso(),
            ),
        )
        self.conn.commit()
        return cid

    def get_contact_by_email(self, email: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM contacts WHERE email = ?", (email.strip().lower(),)
        ).fetchone()
        return dict(row) if row else None

    def list_contacts_for_company(self, company_domain: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM contacts WHERE lower(company_domain) = ? ORDER BY created_at ASC",
            (company_domain.lower(),),
        ).fetchall()
        return [dict(r) for r in rows]

    def set_contact_dnc(self, email: str, reason: str) -> None:
        em = email.strip().lower()
        self.conn.execute(
            "INSERT INTO suppressed_emails(email, reason, created_at) VALUES (?, ?, ?) "
            "ON CONFLICT(email) DO UPDATE SET reason = excluded.reason",
            (em, reason, _utc_now_iso()),
        )
        self.conn.execute(
            "UPDATE contacts SET do_not_contact = 1, dnc_reason = ? WHERE email = ?",
            (reason, em),
        )
        self.conn.commit()

    # --- Phase 2 Outreach, Cooldown & Bounce-Breaker Helpers ---
    def queue_outreach(
        self, contact_id: str, draft: OutreachDraft, *, status: str = "approved"
    ) -> str:
        oid = str(uuid.uuid4())
        self.conn.execute(
            """
            INSERT INTO outreach_events(
              id, application_id, contact_id, sequence_step, status,
              subject, body_plain, scheduled_for_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                oid,
                draft.application_id,
                contact_id,
                draft.sequence_step,
                status,
                draft.subject,
                draft.body_plain,
                draft.scheduled_for_utc,
            ),
        )
        self.conn.commit()
        return oid

    def has_active_outreach_step(
        self, application_id: str | None, contact_id: str, sequence_step: int
    ) -> bool:
        if application_id:
            row = self.conn.execute(
                "SELECT 1 FROM outreach_events WHERE application_id = ? AND contact_id = ? AND sequence_step = ? AND status != 'suppressed' LIMIT 1",
                (application_id, contact_id, sequence_step),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT 1 FROM outreach_events WHERE application_id IS NULL AND contact_id = ? AND sequence_step = ? AND status != 'suppressed' LIMIT 1",
                (contact_id, sequence_step),
            ).fetchone()
        return row is not None

    def claim_outreach_for_send(self, outreach_id: str) -> bool:
        cur = self.conn.execute(
            "UPDATE outreach_events SET status = 'sending' WHERE id = ? AND status IN ('approved', 'scheduled')",
            (outreach_id,),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def release_outreach_claim(self, outreach_id: str) -> None:
        self.conn.execute(
            "UPDATE outreach_events SET status = 'approved' WHERE id = ? AND status = 'sending'",
            (outreach_id,),
        )
        self.conn.commit()

    def list_due_outreach(self, now_utc: datetime) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT oe.*, c.email AS contact_email, c.company_domain, c.country_code,
                   c.do_not_contact, c.verification
              FROM outreach_events oe
              JOIN contacts c ON c.id = oe.contact_id
             WHERE oe.status IN ('approved', 'scheduled')
               AND oe.scheduled_for_utc <= ?
             ORDER BY oe.scheduled_for_utc ASC
            """,
            (now_utc.isoformat(),),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            prior = self.conn.execute(
                """
                SELECT rfc_message_id FROM outreach_events
                 WHERE contact_id = ? AND sequence_step < ? AND rfc_message_id IS NOT NULL
                   AND status IN ('sent', 'bounced')
                 ORDER BY sequence_step ASC, sent_at_utc ASC
                """,
                (d["contact_id"], d["sequence_step"]),
            ).fetchall()
            ids = [str(p["rfc_message_id"]) for p in prior]
            d["in_reply_to"] = ids[-1] if ids else None
            d["references"] = " ".join(ids) if ids else None
            out.append(d)
        return out

    def record_outreach_sent(
        self, outreach_id: str, rfc_message_id: str, gmail_thread_id: str, sent_at_utc: str
    ) -> None:
        self.conn.execute(
            "UPDATE outreach_events SET status = 'sent', rfc_message_id = ?, gmail_thread_id = ?, sent_at_utc = ? WHERE id = ?",
            (rfc_message_id, gmail_thread_id, sent_at_utc, outreach_id),
        )
        self.conn.commit()

    def suppress_outreach(self, outreach_id: str, reason: str) -> None:
        self.conn.execute(
            "UPDATE outreach_events SET status = 'suppressed', suppressed_reason = ? WHERE id = ? AND status IN ('draft', 'approved', 'scheduled')",
            (reason, outreach_id),
        )
        self.conn.commit()

    def suppress_pending_for_contact(self, email: str, reason: str) -> int:
        cur = self.conn.execute(
            """
            UPDATE outreach_events
               SET status = 'suppressed', suppressed_reason = ?
             WHERE status IN ('draft', 'approved', 'scheduled')
               AND contact_id IN (SELECT id FROM contacts WHERE email = ?)
            """,
            (reason, email.strip().lower()),
        )
        self.conn.commit()
        return cur.rowcount

    def suppress_pending_for_company(self, company_domain: str, reason: str) -> int:
        cur = self.conn.execute(
            """
            UPDATE outreach_events
               SET status = 'suppressed', suppressed_reason = ?
             WHERE status IN ('draft', 'approved', 'scheduled')
               AND contact_id IN (SELECT id FROM contacts WHERE lower(company_domain) = ?)
            """,
            (reason, company_domain.lower()),
        )
        self.conn.commit()
        return cur.rowcount

    def count_outreach_sent_today(self, now_utc: datetime) -> int:
        prefix = now_utc.strftime("%Y-%m-%d")
        return int(
            self.conn.execute(
                "SELECT COUNT(*) FROM outreach_events WHERE status IN ('sent', 'bounced') AND sent_at_utc LIKE ?",
                (f"{prefix}%",),
            ).fetchone()[0]
        )

    def rolling_7d_bounce_rate(self, now_utc: datetime) -> tuple[float, int]:
        cutoff = (now_utc - timedelta(days=7)).isoformat()
        row = self.conn.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN status = 'bounced' THEN 1 ELSE 0 END) AS bounces
              FROM outreach_events
             WHERE status IN ('sent', 'bounced') AND sent_at_utc >= ?
            """,
            (cutoff,),
        ).fetchone()
        total = int(row["total"] or 0)
        bounces = int(row["bounces"] or 0)
        if total == 0:
            return 0.0, 0
        return round((bounces / total) * 100.0, 2), total

    def is_outbound_paused(self) -> bool:
        return self.get_bot_state("outbound_paused") == "1"

    def set_outbound_paused(self, paused: bool, reason: str = "") -> None:
        self.set_bot_state("outbound_paused", "1" if paused else "0")
        self.set_bot_state("outbound_paused_reason", reason if paused else "")

    def count_active_company_contacts(self, company_domain: str) -> int:
        return int(
            self.conn.execute(
                """
                SELECT COUNT(DISTINCT oe.contact_id)
                  FROM outreach_events oe
                  JOIN contacts c ON c.id = oe.contact_id
                 WHERE lower(c.company_domain) = ?
                   AND oe.status = 'sent'
                """,
                (company_domain.lower(),),
            ).fetchone()[0]
        )

    def company_has_active_reply_or_interview(self, company_domain: str) -> bool:
        dom = company_domain.lower()
        row = self.conn.execute(
            """
            SELECT 1 FROM activity_events ae
              LEFT JOIN applications a ON a.id = ae.application_id
              LEFT JOIN opportunities o ON o.id = a.opportunity_id
              LEFT JOIN contacts c ON c.id = ae.contact_id
             WHERE ae.category IN ('REFERRAL_GRANTED', 'INTERVIEW_INVITE', 'OA_ASSESSMENT', 'RECRUITER_SCREEN', 'OFFER', 'REJECTION')
               AND (lower(o.company_domain) = ? OR lower(c.company_domain) = ?)
             LIMIT 1
            """,
            (dom, dom),
        ).fetchone()
        return row is not None

    def advance_history_id(self, new_hid: str) -> None:
        raw = str(new_hid).strip()
        if not (raw.isascii() and raw.isdigit()):
            return
        self.conn.execute(
            """
            INSERT INTO bot_state(key, value) VALUES ('gmail_history_id', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            WHERE bot_state.value GLOB '*[^0-9]*'
               OR CAST(bot_state.value AS INTEGER) < CAST(excluded.value AS INTEGER)
            """,
            (raw,),
        )
        self.conn.commit()

    # --- Phase 2 Inbox Activity & Thread-Link Helpers ---
    def record_activity_event_with_status(
        self, event: TriageEvent, *, contact_id: str | None = None
    ) -> tuple[str, bool]:
        existing = self.conn.execute(
            "SELECT id FROM activity_events WHERE gmail_message_id = ?", (event.event_id,)
        ).fetchone()
        if existing:
            return str(existing["id"]), False
        aid = str(uuid.uuid4())
        self.conn.execute(
            """
            INSERT INTO activity_events(
              id, application_id, contact_id, gmail_message_id, category,
              urgency, deadline_ist, raw_metadata_json, confidence, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                aid,
                event.application_id,
                contact_id,
                event.event_id,
                event.category,
                event.urgency,
                event.deadline.iso_ist,
                event.model_dump_json(),
                event.confidence_score,
                _utc_now_iso(),
            ),
        )
        self.conn.commit()
        return aid, True

    def record_activity_event(
        self, event: TriageEvent, *, contact_id: str | None = None
    ) -> str:
        aid, _ = self.record_activity_event_with_status(event, contact_id=contact_id)
        return aid

    def find_application_by_thread_or_domain(
        self,
        thread_id: str | None,
        in_reply_to: str | None,
        sender_domain: str,
    ) -> tuple[dict[str, Any] | None, str]:
        if thread_id:
            row = self.conn.execute(
                """
                SELECT a.id AS application_id, o.company_name, o.company_domain, o.external_req_id
                  FROM outreach_events oe
                  JOIN applications a ON a.id = oe.application_id
                  JOIN opportunities o ON o.id = a.opportunity_id
                 WHERE oe.gmail_thread_id = ?
                 LIMIT 1
                """,
                (thread_id,),
            ).fetchone()
            if row:
                return dict(row), "thread_id"
        if in_reply_to:
            row = self.conn.execute(
                """
                SELECT a.id AS application_id, o.company_name, o.company_domain, o.external_req_id
                  FROM outreach_events oe
                  JOIN applications a ON a.id = oe.application_id
                  JOIN opportunities o ON o.id = a.opportunity_id
                 WHERE oe.rfc_message_id = ?
                 LIMIT 1
                """,
                (in_reply_to.strip(),),
            ).fetchone()
            if row:
                return dict(row), "in_reply_to"
        dom = sender_domain.lower().strip()
        if dom and dom not in _NON_CORPORATE_DOMAINS:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
            placeholders = ",".join("?" for _ in _TERMINAL_STATES)
            rows = self.conn.execute(
                f"""
                SELECT a.id AS application_id, o.company_name, o.company_domain, o.external_req_id
                  FROM applications a
                  JOIN opportunities o ON o.id = a.opportunity_id
                 WHERE a.updated_at >= ?
                   AND a.state NOT IN ({placeholders})
                 ORDER BY a.updated_at DESC
                """,
                (cutoff, *_TERMINAL_STATES),
            ).fetchall()
            for r in rows:
                od = str(r["company_domain"]).lower().strip()
                if od in _NON_CORPORATE_DOMAINS:
                    continue
                if dom == od or dom.endswith(f".{od}"):
                    return dict(r), "sender_domain"
        return None, "none"

    def reschedule_ooo_followups(self, email: str, new_scheduled_utc: str) -> int:
        cur = self.conn.execute(
            """
            UPDATE outreach_events
               SET scheduled_for_utc = ?
             WHERE status IN ('approved', 'scheduled')
               AND contact_id IN (SELECT id FROM contacts WHERE email = ?)
            """,
            (new_scheduled_utc, email.strip().lower()),
        )
        self.conn.commit()
        return cur.rowcount

    def mark_outreach_bounced_for_email(self, email: str) -> int:
        # Mark only the most recent sent message as bounced (not earlier delivered steps).
        row = self.conn.execute(
            """
            SELECT id FROM outreach_events
             WHERE status = 'sent'
               AND contact_id IN (SELECT id FROM contacts WHERE email = ?)
             ORDER BY sent_at_utc DESC, sequence_step DESC
             LIMIT 1
            """,
            (email.strip().lower(),),
        ).fetchone()
        if not row:
            return 0
        self.conn.execute("UPDATE outreach_events SET status = 'bounced' WHERE id = ?", (row["id"],))
        self.conn.commit()
        return 1

    def defer_notification(self, event: TriageEvent, message_text: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO pending_notifications(event_id, urgency, message_text, created_at) VALUES (?, ?, ?, ?)",
            (event.event_id, event.urgency, message_text, _utc_now_iso()),
        )
        self.conn.commit()

    def list_pending_notifications(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM pending_notifications WHERE flushed_at IS NULL ORDER BY created_at ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    def mark_notification_flushed(self, event_id: str, flushed_at_utc: str) -> bool:
        cur = self.conn.execute(
            "UPDATE pending_notifications SET flushed_at = ? WHERE event_id = ? AND flushed_at IS NULL",
            (flushed_at_utc, event_id),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def release_notification_flush(self, event_id: str, expected_flushed_at: str) -> None:
        self.conn.execute(
            "UPDATE pending_notifications SET flushed_at = NULL WHERE event_id = ? AND flushed_at = ?",
            (event_id, expected_flushed_at),
        )
        self.conn.commit()

    def analytics_rows(self, since_utc: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT a.id AS application_id,
                   a.state,
                   a.timing_strategy,
                   a.submitted_at,
                   a.updated_at,
                   o.ats_platform,
                   o.channel_tier,
                   o.company_domain,
                   o.fit_score,
                   EXISTS(
                     SELECT 1 FROM outreach_events oe
                      WHERE oe.application_id = a.id
                        AND oe.status = 'sent'
                   ) AS has_referral_outreach,
                   EXISTS(
                     SELECT 1 FROM activity_events ae
                      WHERE ae.application_id = a.id
                        AND ae.category IN (
                          'REFERRAL_GRANTED', 'RECRUITER_SCREEN', 'OA_ASSESSMENT',
                          'INTERVIEW_INVITE', 'OFFER'
                        )
                   ) AS has_reply,
                   EXISTS(
                     SELECT 1 FROM activity_events ae
                      WHERE ae.application_id = a.id
                        AND ae.category = 'REJECTION'
                   ) AS has_rejection,
                   EXISTS(
                     SELECT 1 FROM activity_events ae
                      WHERE ae.application_id = a.id
                        AND ae.category = 'INTERVIEW_INVITE'
                   ) AS has_interview_event,
                   EXISTS(
                     SELECT 1 FROM activity_events ae
                      WHERE ae.application_id = a.id
                        AND ae.category = 'OFFER'
                   ) AS has_offer_event
              FROM applications a
              JOIN opportunities o ON o.id = a.opportunity_id
             WHERE COALESCE(a.submitted_at, a.updated_at) >= ?
             ORDER BY COALESCE(a.submitted_at, a.updated_at) DESC
            """,
            (since_utc,),
        ).fetchall()
        return [dict(r) for r in rows]

    def pipeline_stats(self) -> dict[str, int]:
        stats: dict[str, int] = {
            "opportunities_total": int(
                self.conn.execute("SELECT COUNT(*) FROM opportunities").fetchone()[0]
            ),
            "opportunities_open": int(
                self.conn.execute("SELECT COUNT(*) FROM opportunities WHERE is_closed = 0").fetchone()[0]
            ),
        }
        for row in self.conn.execute(
            "SELECT state, COUNT(*) AS c FROM applications GROUP BY state"
        ).fetchall():
            stats[f"state_{row['state']}"] = int(row["c"])
        for row in self.conn.execute(
            "SELECT channel_tier, COUNT(*) AS c FROM opportunities GROUP BY channel_tier"
        ).fetchall():
            stats[f"tier_{row['channel_tier']}"] = int(row["c"])
        return stats
