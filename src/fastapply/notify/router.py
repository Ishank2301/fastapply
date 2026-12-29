from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from fastapply.db import Database
from fastapply.models import HealthStatus, TriageEvent
from fastapply.notify.pushover import PushoverClient
from fastapply.notify.telegram import TelegramClient

_IST = ZoneInfo("Asia/Kolkata")


def _parse_hhmm(value: str) -> int:
    hh, mm = [int(p) for p in value.split(":", 1)]
    return hh * 60 + mm


def is_quiet_hours_ist(now_utc: datetime, quiet_range: list[str]) -> bool:
    if len(quiet_range) != 2:
        return False
    start = _parse_hhmm(quiet_range[0])
    end = _parse_hhmm(quiet_range[1])
    local = now_utc.astimezone(_IST)
    cur = local.hour * 60 + local.minute
    if start > end:
        return cur >= start or cur < end
    return start <= cur < end


def evaluate_health(
    db: Database,
    *,
    now_utc: datetime,
    oauth_ok: bool,
    watch_expiry_utc: datetime | None = None,
    bounce_threshold_pct: float = 3.0,
    dmarc_fail_rate_pct: float | None = None,
    dmarc_threshold_pct: float = 5.0,
) -> HealthStatus:
    alerts: list[str] = []
    if not oauth_ok:
        alerts.append("OAuth token invalid or expired (401/invalid_grant) — check outside Gmail immediately.")
    if watch_expiry_utc is not None:
        exp_dt = watch_expiry_utc.replace(tzinfo=timezone.utc) if watch_expiry_utc.tzinfo is None else watch_expiry_utc
        ttl_hours = (exp_dt - now_utc).total_seconds() / 3600.0
        if ttl_hours < 24.0:
            alerts.append(f"Gmail watch TTL below 24h ({ttl_hours:.1f}h remaining).")
    last_sync_raw = db.get_bot_state("last_inbox_sync_utc")
    if last_sync_raw:
        last_sync = datetime.fromisoformat(last_sync_raw)
        if last_sync.tzinfo is None:
            last_sync = last_sync.replace(tzinfo=timezone.utc)
        gap_hours = (now_utc - last_sync).total_seconds() / 3600.0
        if gap_hours > 6.0:
            alerts.append(f"Inbox silent gap >6h ({gap_hours:.1f}h since last sync).")
    else:
        alerts.append("Inbox never synced yet (last_inbox_sync_utc unset).")

    bounce_rate, sample = db.rolling_7d_bounce_rate(now_utc)
    paused = db.is_outbound_paused()
    if sample >= 15 and bounce_rate > bounce_threshold_pct:
        alerts.append(f"7-day hard bounce rate {bounce_rate:.1f}% > {bounce_threshold_pct:.1f}% (n={sample}).")
    elif paused:
        alerts.append(f"Outbound paused: {db.get_bot_state('outbound_paused_reason') or 'manual'}")

    if dmarc_fail_rate_pct is not None and dmarc_fail_rate_pct > dmarc_threshold_pct:
        alerts.append(f"DMARC alignment failure rate {dmarc_fail_rate_pct:.1f}% > {dmarc_threshold_pct:.1f}%.")

    healthy = not alerts
    return HealthStatus(
        healthy=healthy,
        alerts=alerts,
        urgency="P3" if healthy else "P0",
        bounce_rate_7d=bounce_rate,
        bounce_sample_7d=sample,
        outbound_paused=paused,
    )


def route_event(
    event: TriageEvent,
    db: Database,
    tg: TelegramClient,
    po: PushoverClient,
    *,
    now_utc: datetime,
    quiet_hours: list[str],
) -> str:
    label = f"[{event.urgency}] {event.category}"
    co = event.company_match.canonical_name or "Unknown"
    deadline_line = f"\nDeadline (IST): {event.deadline.iso_ist}" if event.deadline.iso_ist else ""
    link_line = f"\nLink: {event.referral_url or event.oa_url or event.meeting_url}" if (event.referral_url or event.oa_url or event.meeting_url) else ""
    text = f"{label} — {co}\nAction: {event.action_required}{deadline_line}{link_line}"

    if event.urgency == "P0":
        tg.send_message(text)
        po.send_alarm(f"FastApply {label}", text, priority=2)
        return "sent_p0"

    if event.urgency == "P1":
        urgent_deadline = event.deadline.hours_remaining is not None and event.deadline.hours_remaining < 24.0
        if is_quiet_hours_ist(now_utc, quiet_hours) and not urgent_deadline:
            db.defer_notification(event, text)
            return "deferred_quiet_hours"
        tg.send_message(text)
        return "sent_p1"

    if event.urgency == "P2":
        return "batched_p2"
    return "digest_p3"


def flush_deferred_notifications(
    db: Database,
    tg: TelegramClient,
    *,
    now_utc: datetime,
    quiet_hours: list[str],
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, object]:
    """Flush quiet-hours deferred notifications atomically without double-sending."""
    if not force and is_quiet_hours_ist(now_utc, quiet_hours):
        return {"status": "skipped_quiet_hours", "flushed": 0, "event_ids": []}

    pending = db.list_pending_notifications()
    if not pending:
        return {"status": "empty", "flushed": 0, "event_ids": []}

    if dry_run:
        return {
            "status": "dry_run",
            "flushed": 0,
            "would_flush": len(pending),
            "event_ids": [str(r["event_id"]) for r in pending],
        }

    flushed_ids: list[str] = []
    dry_ids: list[str] = []
    claim_ts = now_utc.isoformat()
    for row in pending:
        eid = str(row["event_id"])
        if not db.mark_notification_flushed(eid, claim_ts):
            continue
        try:
            res = tg.send_message(str(row["message_text"]))
        except Exception:
            db.release_notification_flush(eid, claim_ts)
            raise
        if isinstance(res, dict) and res.get("dry_run"):
            db.release_notification_flush(eid, claim_ts)
            dry_ids.append(eid)
            continue
        flushed_ids.append(eid)

    if dry_ids and not flushed_ids:
        return {
            "status": "dry_run",
            "flushed": 0,
            "would_flush": len(dry_ids),
            "event_ids": dry_ids,
        }
    return {"status": "flushed", "flushed": len(flushed_ids), "event_ids": flushed_ids}

