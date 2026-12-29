from __future__ import annotations

import hashlib
import os
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path

import typer

from fastapply.config import load_config, load_ledger, load_slugs
from fastapply.db import Database
from fastapply.discovery.ats_public import fetch_company_board
from fastapply.discovery.feeds import (
    fetch_himalayas,
    fetch_hn_who_is_hiring,
    fetch_remoteok,
    fetch_wwr_rss,
)
from fastapply.discovery.http_client import PoliteHttpClient, check_url_live
from fastapply.env_loader import load_dotenv_safe
from fastapply.models import RawOpportunity
from fastapply.notify.telegram import (
    TelegramClient,
    build_approval_keyboard,
    format_digest_message,
    format_ist_now,
)
from fastapply.pipeline.dedup import compute_canonical_key, deduplicate_batch
from fastapply.pipeline.scorer import score_opportunity
from fastapply.tailor.packet import build_packet

app = typer.Typer(
    name="fastapply",
    help="Local-first HITL job discovery, fact-linted packet export, and Telegram digest CLI.",
    no_args_is_help=True,
)


@app.callback()
def _load_env() -> None:
    load_dotenv_safe()


def _idempotency_key(canonical_key: str, candidate_email: str) -> str:
    return hashlib.sha256(f"{canonical_key}|{candidate_email.lower()}".encode("utf-8")).hexdigest()


@app.command()
def init(
    db: Path = typer.Option(Path("data/fastapply.db"), "--db", help="SQLite database path."),
) -> None:
    """Copy example config templates (if missing) and initialize the SQLite CRM."""
    pairs = [
        (Path("config/fastapply_config.example.yaml"), Path("config/fastapply_config.yaml")),
        (Path("config/company_slugs.example.yaml"), Path("config/company_slugs.yaml")),
        (Path("data/career_ledger.example.yaml"), Path("data/career_ledger.yaml")),
        (Path(".env.example"), Path(".env")),
    ]
    for src, dst in pairs:
        if src.exists() and not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.name == ".env":
                try:
                    fd = os.open(str(dst), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                except FileExistsError:
                    continue
                with os.fdopen(fd, "wb") as handle:
                    handle.write(src.read_bytes())
            else:
                shutil.copy2(src, dst)
            typer.echo(f"Created {dst} from {src}")
    database = Database(db)
    database.migrate()
    database.close()
    typer.echo(f"Initialized database at {db}")


@app.command("run-daily")
def run_daily(
    config: Path = typer.Option(Path("config/fastapply_config.yaml"), "--config"),
    ledger: Path = typer.Option(Path("data/career_ledger.yaml"), "--ledger"),
    slugs: Path = typer.Option(Path("config/company_slugs.yaml"), "--slugs"),
    db: Path = typer.Option(Path("data/fastapply.db"), "--db"),
    out_dir: Path = typer.Option(Path("packets"), "--out-dir"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Skip live Telegram HTTP calls."),
    no_pdf: bool = typer.Option(False, "--no-pdf", help="Skip RenderCV PDF rendering."),
    hn_thread_id: str | None = typer.Option(None, "--hn-thread-id", help="Optional HN thread ID override."),
) -> None:
    """Run discovery -> dedup -> score -> liveness -> tailor/lint -> packet -> digest."""
    cfg = load_config(config)
    truth_ledger = load_ledger(ledger)
    slug_list = [s for s in load_slugs(slugs) if s.enabled]
    database = Database(db)
    database.migrate()

    user_agent = f"FastApplyPersonal/0.1 (+mailto:{cfg.identity.portal_email})"
    client = PoliteHttpClient(user_agent=user_agent)
    now_utc = datetime.now(timezone.utc)
    collected: list[RawOpportunity] = []

    try:
        grouped_ok: dict[tuple[str, str], bool] = {}
        grouped_seen: dict[tuple[str, str], set[str]] = {}
        for slug in slug_list:
            res = fetch_company_board(slug, client)
            database.record_fetch_run(
                res.source_label,
                ok=res.ok,
                found_count=len(res.opportunities),
                error_text=res.error,
            )
            if not res.ok:
                typer.echo(f"[warn] {res.source_label}: {res.error}")
            key = (slug.company_domain, slug.ats_platform)
            grouped_ok[key] = grouped_ok.get(key, True) and res.ok
            grouped_seen.setdefault(key, set()).update(o.apply_url for o in res.opportunities)
            collected.extend(res.opportunities)

        for (domain, platform), all_ok in grouped_ok.items():
            database.mark_missing_closed_for_source(
                domain, platform, grouped_seen[(domain, platform)], fetch_ok=all_ok
            )

        feed_results = [
            fetch_hn_who_is_hiring(client, thread_id=hn_thread_id),
            fetch_himalayas(
                client,
                country="IN",
                hide_ai_training=not cfg.candidate_profile.ai_eval_contracts_ok,
            ),
            fetch_wwr_rss(client),
            fetch_remoteok(client),
        ]
        for res in feed_results:
            database.record_fetch_run(
                res.source_label,
                ok=res.ok,
                found_count=len(res.opportunities),
                error_text=res.error,
            )
            if not res.ok:
                typer.echo(f"[warn] {res.source_label}: {res.error}")
            collected.extend(res.opportunities)

        deduped = deduplicate_batch(collected)
        scored_candidates: list[tuple[str, RawOpportunity, float, object]] = []

        for opp in deduped:
            canon = database.find_existing_fuzzy_canonical_key(opp) or compute_canonical_key(opp)
            oid, _ = database.upsert_opportunity(opp, canon, opp.source_url)
            score = score_opportunity(opp, cfg, now_utc=now_utc)
            database.record_score(oid, score)
            if score.band in ("A", "B"):
                scored_candidates.append((oid, opp, score.total, score))

        scored_candidates.sort(key=lambda t: t[2], reverse=True)
        remaining_quota = max(
            0, cfg.quotas.max_applications_per_day - database.count_staged_today_utc(now_utc)
        )
        staged_count = 0
        for oid, opp, _, score in scored_candidates:
            if staged_count >= remaining_quota:
                break
            if database.get_application_by_opportunity(oid) is not None:
                continue
            if opp.apply_url.startswith(("http://", "https://")) and not check_url_live(
                opp.apply_url, client
            ):
                continue
            try:
                packet = build_packet(
                    opp,
                    score,  # type: ignore[arg-type]
                    truth_ledger,
                    cfg,
                    out_dir,
                    render_pdf=not no_pdf,
                )
            except ValueError as exc:
                typer.echo(f"[lint-block] {opp.company_name} / {opp.title}: {exc}")
                continue
            idem = _idempotency_key(compute_canonical_key(opp), truth_ledger.email)
            aid = database.stage_application(
                oid,
                idem,
                packet.timing_strategy,
                packet,
                initial_state="PACKET_READY",
            )
            database.transition_application(aid, "AWAITING_APPROVAL")
            staged_count += 1

        awaiting = database.list_awaiting_approval()
        digest = format_digest_message(awaiting, ist_date_label=format_ist_now(now_utc))
        env_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        env_chat = os.environ.get("TELEGRAM_CHAT_ID")
        live_tg = (not dry_run) and bool(env_token and env_chat)
        if not dry_run and bool(env_token) != bool(env_chat):
            typer.echo("[warn] Both TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required; falling back to dry-run.")
        tg = TelegramClient(
            bot_token=env_token if live_tg else None,
            chat_id=env_chat if live_tg else None,
        )
        tg.send_message(digest)
        if live_tg:
            unsent = database.list_awaiting_approval(unsent_only=True)
            sent_ids: list[str] = []
            for opp_row, app_row in unsent[: cfg.quotas.max_applications_per_day]:
                kb = build_approval_keyboard(database, app_row["id"], opp_row["apply_url"])
                card = (
                    f"{opp_row['company_name']} — {opp_row['title']}\n"
                    f"Score: {opp_row['fit_score']:.1f} | Tier {opp_row['channel_tier']} | {app_row['timing_strategy']}"
                )
                tg.send_message(card, reply_markup=kb)
                sent_ids.append(app_row["id"])
            if sent_ids:
                database.mark_digest_sent(sent_ids)

        typer.echo(
            f"Run complete: collected={len(collected)} deduped={len(deduped)} "
            f"new_staged={staged_count} awaiting_approval={len(awaiting)}"
        )
    finally:
        client.close()
        database.close()


@app.command("poll-bot")
def poll_bot(
    db: Path = typer.Option(Path("data/fastapply.db"), "--db"),
    poll_interval_s: float = typer.Option(2.0, "--interval"),
) -> None:
    """Long-poll Telegram for 1-tap Approve/Skip callbacks (zero public HTTPS endpoint needed)."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise typer.BadParameter("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in environment.")
    database = Database(db)
    database.migrate()
    tg = TelegramClient(bot_token=token, chat_id=chat_id)
    saved = database.get_bot_state("telegram_offset")
    offset: int | None = int(saved) if saved and saved.isdigit() else None
    typer.echo("Polling Telegram callbacks (Ctrl+C to stop)...")
    try:
        while True:
            try:
                for upd in tg.get_updates(offset=offset):
                    offset = int(upd["update_id"]) + 1
                    database.set_bot_state("telegram_offset", str(offset))
                    if "callback_query" in upd:
                        result = tg.handle_callback_update(upd, database)
                        typer.echo(f"Callback -> {result}")
            except Exception as exc:
                typer.echo(f"[warn] poll-bot transient error: {exc}")
                time.sleep(min(30.0, poll_interval_s * 2))
                continue
            time.sleep(poll_interval_s)
    except KeyboardInterrupt:
        typer.echo("Stopped polling.")
    finally:
        database.close()


@app.command("mark-applied")
def mark_applied(
    application_id: str = typer.Argument(..., help="Application UUID from CRM."),
    screenshot: Path = typer.Option(..., "--screenshot", help="Path to confirmation PNG screenshot."),
    db: Path = typer.Option(Path("data/fastapply.db"), "--db"),
) -> None:
    """Mark an approved application APPLIED and attach immutable confirmation screenshot proof."""
    if not screenshot.is_file():
        raise typer.BadParameter(f"Screenshot path must be an existing file: {screenshot}")
    database = Database(db)
    database.migrate()
    try:
        database.transition_application(
            application_id,
            "APPLIED",
            proof_screenshot=str(screenshot.resolve()),
            submitted_at=datetime.now(timezone.utc).isoformat(),
        )
    finally:
        database.close()
    typer.echo(f"Marked {application_id} as APPLIED with screenshot proof.")


@app.command()
def stats(
    db: Path = typer.Option(Path("data/fastapply.db"), "--db"),
) -> None:
    """Print CRM funnel counts by state and channel tier."""
    database = Database(db)
    database.migrate()
    try:
        data = database.pipeline_stats()
    finally:
        database.close()
    for key in sorted(data):
        typer.echo(f"{key}: {data[key]}")


@app.command()
def enrich(
    domain: str = typer.Option(..., "--domain", help="Company domain (e.g., nova.ai)."),
    country: str | None = typer.Option(None, "--country", help="ISO country code (e.g., IN, US, DE)."),
    role: list[str] = typer.Option(["founder", "engineering manager", "recruiter"], "--role"),
    db: Path = typer.Option(Path("data/fastapply.db"), "--db"),
) -> None:
    """Discover and verify referral contacts via Apollo -> Hunter -> MillionVerifier waterfall."""
    from fastapply.referral.enrichment import EnrichmentClient

    client = EnrichmentClient(
        apollo_api_key=os.environ.get("APOLLO_API_KEY"),
        hunter_api_key=os.environ.get("HUNTER_API_KEY"),
        millionverifier_api_key=os.environ.get("MILLIONVERIFIER_API_KEY"),
    )
    contacts = client.enrich_company_contacts(domain, role, country_code=country)
    database = Database(db)
    database.migrate()
    try:
        for c in contacts:
            database.upsert_contact(c)
            typer.echo(f"Saved {c.email} [{c.role_persona} | {c.verification} | {c.source_type}]")
        typer.echo(f"Total saved: {len(contacts)}")
    finally:
        database.close()


@app.command("draft-referrals")
def draft_referrals(
    config: Path = typer.Option(Path("config/fastapply_config.yaml"), "--config"),
    ledger: Path = typer.Option(Path("data/career_ledger.yaml"), "--ledger"),
    db: Path = typer.Option(Path("data/fastapply.db"), "--db"),
) -> None:
    """Draft 3-step plain-text referral sequences for verified contacts on awaiting applications."""
    from fastapply.models import ContactRecord
    from fastapply.referral.outreach import _is_germany, draft_referral_sequence

    cfg = load_config(config)
    truth_ledger = load_ledger(ledger)
    now_utc = datetime.now(timezone.utc)
    database = Database(db)
    database.migrate()
    drafted = 0
    try:
        for opp_row, app_row in database.list_awaiting_approval():
            domain = opp_row["company_domain"]
            if database.company_has_active_reply_or_interview(domain):
                continue
            contacts = database.list_contacts_for_company(domain)
            queued_for_co = database.count_active_company_contacts(domain)
            for crow in contacts:
                if queued_for_co >= cfg.quotas.max_concurrent_contacts_per_co:
                    break
                if crow["do_not_contact"] or crow["verification"] != "valid":
                    continue
                if _is_germany(crow.get("country_code"), crow["email"]):
                    continue
                if database.has_active_outreach_step(app_row["id"], crow["id"], 0):
                    continue
                contact = ContactRecord(
                    company_domain=crow["company_domain"],
                    full_name=crow["full_name"],
                    role_persona=crow["role_persona"],
                    email=crow["email"],
                    verification=crow["verification"],
                    source_type=crow["source_type"],
                    source_url=crow.get("source_url"),
                    country_code=crow.get("country_code"),
                    do_not_contact=bool(crow["do_not_contact"]),
                    dnc_reason=crow.get("dnc_reason"),
                )
                opp_ctx = {
                    "id": app_row["id"],
                    "company_name": opp_row["company_name"],
                    "title": opp_row["title"],
                    "external_req_id": opp_row.get("external_req_id"),
                    "timing_strategy": app_row["timing_strategy"],
                }
                seq = draft_referral_sequence(
                    contact,
                    truth_ledger,
                    opp_ctx,
                    resume_public_url=cfg.identity.resume_public_url,
                    now_utc=now_utc,
                )
                for draft in seq:
                    if draft.sequence_step == 0:
                        st = "draft" if cfg.autonomy.require_hitl_first_touch_email else "approved"
                    else:
                        st = "approved" if cfg.autonomy.auto_send_verified_followups else "draft"
                    database.queue_outreach(crow["id"], draft, status=st)
                    drafted += 1
                queued_for_co += 1
                typer.echo(f"Queued sequence for {contact.email} ({opp_row['company_name']})")
        typer.echo(f"drafted={drafted}")
    finally:
        database.close()


@app.command("send-queue")
def send_queue(
    config: Path = typer.Option(Path("config/fastapply_config.yaml"), "--config"),
    db: Path = typer.Option(Path("data/fastapply.db"), "--db"),
    warmup_start: str = typer.Option(..., "--warmup-start", help="ISO UTC date organic ramp began."),
    dry_run: bool = typer.Option(True, "--dry-run/--live"),
) -> None:
    """Process due approved referral emails enforcing organic ramp, cooldowns, and bounce breaker."""
    from fastapply.referral.gmail_sender import GmailSender, check_oauth_mode_warning

    cfg = load_config(config)
    warn = check_oauth_mode_warning(cfg.identity.oauth_mode)
    if warn:
        typer.echo(f"[warn] {warn}")
    w_dt = datetime.fromisoformat(warmup_start.replace("Z", "+00:00"))
    if w_dt.tzinfo is None:
        w_dt = w_dt.replace(tzinfo=timezone.utc)

    transport = None
    if not dry_run:
        from fastapply.inbox.gmail_live import GmailApiError, GmailLiveTransport, build_gmail_service

        creds_path = os.environ.get("GOOGLE_CLIENT_SECRETS", "credentials.json")
        token_path = os.environ.get("GOOGLE_TOKEN_PATH", "token.json")
        try:
            service = build_gmail_service(creds_path, token_path)
        except (GmailApiError, RuntimeError, FileNotFoundError, ValueError, OSError) as exc:
            typer.echo(f"Live send unavailable: {exc}")
            raise typer.Exit(code=1)
        transport = GmailLiveTransport(service, cfg.identity.sending_email)

    database = Database(db)
    database.migrate()
    try:
        sender = GmailSender(transport=transport)
        try:
            sent = sender.send_due_outreach(
                database,
                cfg,
                now_utc=datetime.now(timezone.utc),
                warmup_start_utc=w_dt,
                dry_run=dry_run,
            )
        except Exception as exc:
            if getattr(exc, "status_code", None) == 401:
                database.set_bot_state("oauth_ok", "0")
            typer.echo(f"send_queue failed: {exc}")
            raise typer.Exit(code=1)
        typer.echo(f"send_queue complete: processed={len(sent)} dry_run={dry_run}")
    finally:
        database.close()


@app.command("sync-inbox")
def sync_inbox(
    config: Path = typer.Option(Path("config/fastapply_config.yaml"), "--config"),
    db: Path = typer.Option(Path("data/fastapply.db"), "--db"),
    dry_run: bool = typer.Option(True, "--dry-run/--live"),
) -> None:
    """Run Gmail delta sync -> deterministic filters -> triage -> suppression sync."""
    database = Database(db)
    database.migrate()
    try:
        if dry_run:
            hid = database.get_bot_state("gmail_history_id") or "unset"
            last_sync = database.get_bot_state("last_inbox_sync_utc") or "never"
            oauth_ok = database.get_bot_state("oauth_ok") or "unknown"
            typer.echo(f"sync-inbox dry-run (read-only): history_id={hid} last_sync={last_sync} oauth_ok={oauth_ok}")
            return

        from fastapply.inbox.gmail_live import GmailApiError, GmailLiveFetcher, build_gmail_service
        from fastapply.inbox.gmail_poller import sync_inbox_delta

        cfg = load_config(config) if config.exists() else None
        creds_path = os.environ.get("GOOGLE_CLIENT_SECRETS", "credentials.json")
        token_path = os.environ.get("GOOGLE_TOKEN_PATH", "token.json")
        try:
            service = build_gmail_service(creds_path, token_path)
            trusted = {cfg.identity.sending_email, cfg.identity.portal_email} if cfg else None
            events = sync_inbox_delta(
                database,
                GmailLiveFetcher(service),
                now_utc=datetime.now(timezone.utc),
                trusted_self_emails=trusted,
                raise_on_error=True,
            )
        except (GmailApiError, RuntimeError, FileNotFoundError, ValueError, OSError) as exc:
            if getattr(exc, "status_code", None) == 401:
                database.set_bot_state("oauth_ok", "0")
            typer.echo(f"Live inbox sync failed: {exc}")
            raise typer.Exit(code=1)
        typer.echo(f"sync-inbox complete: events={len(events)}")
    finally:
        database.close()


@app.command()
def prefill(
    application_id: str = typer.Argument(..., help="Application UUID from CRM."),
    ledger: Path = typer.Option(Path("data/career_ledger.yaml"), "--ledger"),
    db: Path = typer.Option(Path("data/fastapply.db"), "--db"),
    screenshot: Path | None = typer.Option(None, "--screenshot", help="Optional pre-submit screenshot path."),
    dry_run: bool = typer.Option(True, "--dry-run/--live"),
) -> None:
    """Build or run a strictly local, CAPTCHA-pausing assisted-apply pre-fill plan."""
    import json
    from fastapply.apply.assist import build_prefill_plan, execute_prefill_dry_run, is_local_residential_runtime

    if not dry_run and not is_local_residential_runtime():
        raise typer.BadParameter("Refusing live browser pre-fill inside cloud/CI/datacenter runtime.")
    truth_ledger = load_ledger(ledger)
    database = Database(db)
    database.migrate()
    try:
        app_row = database.get_application(application_id)
        opp_row = database.get_opportunity(app_row["opportunity_id"])
        plan = build_prefill_plan(opp_row, app_row, truth_ledger)
        if dry_run:
            typer.echo(json.dumps(execute_prefill_dry_run(plan), indent=2))
            return
        from fastapply.apply.playwright_driver import execute_prefill_playwright

        try:
            res = execute_prefill_playwright(
                plan,
                screenshot_path=screenshot,
                expected_resume_sha256=app_row.get("resume_pdf_sha256"),
            )
        except (RuntimeError, ValueError) as exc:
            typer.echo(f"Live pre-fill stopped: {exc}")
            raise typer.Exit(code=1)
        typer.echo(json.dumps(res, indent=2))
    finally:
        database.close()


@app.command("resume-outbound")
def resume_outbound(
    db: Path = typer.Option(Path("data/fastapply.db"), "--db"),
) -> None:
    """Manually clear outbound pause / bounce circuit breaker after investigation."""
    database = Database(db)
    database.migrate()
    try:
        database.set_outbound_paused(False, "")
        typer.echo("Outbound queue resumed.")
    finally:
        database.close()


@app.command()
def health(
    db: Path = typer.Option(Path("data/fastapply.db"), "--db"),
    dmarc_report: Path | None = typer.Option(None, "--dmarc-report", help="Optional DMARC rua XML/gz report to include."),
) -> None:
    """Evaluate OAuth canary, Gmail watch TTL, inbox silent gap, bounce breaker, and optional DMARC health."""
    from fastapply.notify.router import evaluate_health

    database = Database(db)
    database.migrate()
    try:
        oauth_ok = (database.get_bot_state("oauth_ok") or "1") == "1"
        watch_raw = database.get_bot_state("watch_expiry_utc")
        extra_alerts: list[str] = []
        watch_dt = None
        if watch_raw:
            try:
                watch_dt = datetime.fromisoformat(watch_raw.replace("Z", "+00:00"))
            except ValueError:
                extra_alerts.append(f"Malformed watch_expiry_utc stored in bot_state: {watch_raw!r}")

        dmarc_fail_rate: float | None = None
        if dmarc_report is not None:
            from fastapply.referral.dmarc import parse_dmarc_report

            try:
                dmarc_fail_rate = float(parse_dmarc_report(dmarc_report)["fail_rate_pct"])
            except (ValueError, OSError) as exc:
                extra_alerts.append(f"DMARC report check failed: {exc}")

        status = evaluate_health(
            database,
            now_utc=datetime.now(timezone.utc),
            oauth_ok=oauth_ok,
            watch_expiry_utc=watch_dt,
            dmarc_fail_rate_pct=dmarc_fail_rate,
        )
        all_alerts = [*extra_alerts, *status.alerts]
        healthy = status.healthy and not extra_alerts
        urgency = "P3" if healthy else "P0"
        typer.echo(f"healthy: {str(healthy).lower()}")
        typer.echo(f"urgency: {urgency}")
        typer.echo(f"bounce_rate_7d: {status.bounce_rate_7d}% (n={status.bounce_sample_7d})")
        typer.echo(f"outbound_paused: {status.outbound_paused}")
        for alert in all_alerts:
            typer.echo(f"alert: {alert}")
    finally:
        database.close()


@app.command("flush-notifications")
def flush_notifications(
    config: Path = typer.Option(Path("config/fastapply_config.yaml"), "--config"),
    db: Path = typer.Option(Path("data/fastapply.db"), "--db"),
    force: bool = typer.Option(False, "--force", help="Flush even during quiet hours IST."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview queued notifications without sending."),
) -> None:
    """Flush quiet-hours deferred Telegram notifications atomically."""
    from fastapply.notify.router import flush_deferred_notifications

    cfg = load_config(config)
    env_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    env_chat = os.environ.get("TELEGRAM_CHAT_ID")
    live = (not dry_run) and bool(env_token and env_chat)
    tg = TelegramClient(
        bot_token=env_token if live else None,
        chat_id=env_chat if live else None,
    )
    database = Database(db)
    database.migrate()
    try:
        res = flush_deferred_notifications(
            database,
            tg,
            now_utc=datetime.now(timezone.utc),
            quiet_hours=cfg.notifications.quiet_hours_ist,
            force=force,
            dry_run=dry_run,
        )
        extra = f" would_flush={res['would_flush']}" if "would_flush" in res else ""
        typer.echo(f"flush-notifications: status={res['status']} flushed={res['flushed']}{extra}")
    finally:
        database.close()


@app.command()
def analytics(
    days: int = typer.Option(15, "--days", min=1, max=365, help="Lookback window in days."),
    db: Path = typer.Option(Path("data/fastapply.db"), "--db"),
    out: Path | None = typer.Option(None, "--out", help="Optional Markdown report output path."),
) -> None:
    """Compute windowed conversion analytics and re-targeting recommendations."""
    from fastapply.analytics import compute_conversion_report, format_analytics_markdown

    database = Database(db)
    database.migrate()
    try:
        report = compute_conversion_report(database, now_utc=datetime.now(timezone.utc), window_days=days)
        md = format_analytics_markdown(report)
        if out is not None:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(md, encoding="utf-8")
            typer.echo(f"Wrote analytics report to {out}")
        else:
            typer.echo(md)
    finally:
        database.close()


@app.command("dmarc-check")
def dmarc_check(
    report_path: Path = typer.Argument(..., help="Path to DMARC rua .xml or .xml.gz report."),
) -> None:
    """Safely parse a DMARC rua aggregate XML/gzip report (2 MB cap, XXE blocked)."""
    import json
    from fastapply.referral.dmarc import parse_dmarc_report

    try:
        summary = parse_dmarc_report(report_path)
    except (ValueError, OSError) as exc:
        typer.echo(f"DMARC report rejected: {exc}")
        raise typer.Exit(code=1)
    typer.echo(json.dumps(summary, indent=2))


@app.command("export-reactive")
def export_reactive(
    ledger: Path = typer.Option(Path("data/career_ledger.yaml"), "--ledger"),
    out: Path | None = typer.Option(None, "--out", help="Optional output JSON path."),
) -> None:
    """Export CareerLedger to Reactive Resume v6 JSON (omits locked_answers and prohibited_claims)."""
    import json
    from fastapply.tailor.reactive_export import export_reactive_resume_json

    truth_ledger = load_ledger(ledger)
    payload = json.dumps(export_reactive_resume_json(truth_ledger), indent=2)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(payload, encoding="utf-8")
        typer.echo(f"Exported Reactive Resume v6 JSON to {out}")
    else:
        typer.echo(payload)


@app.command("renew-watch")
def renew_watch(
    topic: str | None = typer.Option(None, "--topic", help="GCP Pub/Sub topic (or set GMAIL_PUBSUB_TOPIC)."),
    db: Path = typer.Option(Path("data/fastapply.db"), "--db"),
) -> None:
    """Renew Gmail users.watch Pub/Sub subscription and persist watch_expiry_utc."""
    resolved_topic = (topic or os.environ.get("GMAIL_PUBSUB_TOPIC") or "").strip()
    if not resolved_topic:
        typer.echo("Missing Pub/Sub topic: pass --topic or set GMAIL_PUBSUB_TOPIC.")
        raise typer.Exit(code=1)

    from fastapply.inbox.gmail_live import GmailApiError, build_gmail_service, renew_gmail_watch

    creds_path = os.environ.get("GOOGLE_CLIENT_SECRETS", "credentials.json")
    token_path = os.environ.get("GOOGLE_TOKEN_PATH", "token.json")
    database = Database(db)
    database.migrate()
    try:
        try:
            service = build_gmail_service(creds_path, token_path)
            expiry = renew_gmail_watch(service, database, topic_name=resolved_topic)
        except (GmailApiError, RuntimeError, FileNotFoundError, ValueError, OSError) as exc:
            if getattr(exc, "status_code", None) == 401:
                database.set_bot_state("oauth_ok", "0")
            typer.echo(f"renew-watch unavailable: {exc}")
            raise typer.Exit(code=1)
        typer.echo(f"Gmail watch renewed until {expiry}")
    finally:
        database.close()


@app.command()
def tune(
    company: str = typer.Option(..., "--company", help="Target company name."),
    title: str = typer.Option(..., "--title", help="Target role title."),
    jd_file: Path | None = typer.Option(None, "--jd-file", help="Path to plain-text or HTML JD file."),
    jd_text: str | None = typer.Option(None, "--jd-text", help="Inline job description text."),
    apply_url: str = typer.Option("https://example.com/job", "--apply-url", help="Optional job URL."),
    ledger: Path = typer.Option(Path("data/career_ledger.yaml"), "--ledger"),
    config: Path = typer.Option(Path("config/fastapply_config.yaml"), "--config"),
    out_dir: Path = typer.Option(Path("packets"), "--out-dir"),
    max_projects: int = typer.Option(3, "--max-projects", min=1, max=6),
    no_pdf: bool = typer.Option(False, "--no-pdf", help="Skip RenderCV PDF rendering."),
) -> None:
    """Tune your verified career ledger to a single JD and export an ATS-friendly 1-page packet + gap report."""
    import json

    if jd_file is not None:
        raw_jd = jd_file.read_text(encoding="utf-8")
    elif jd_text is not None:
        raw_jd = jd_text
    else:
        raise typer.BadParameter("Provide either --jd-file or --jd-text.")

    cfg = load_config(config)
    truth_ledger = load_ledger(ledger)
    from urllib.parse import urlsplit

    dom = (urlsplit(apply_url).hostname or "company.example").lower()
    opp = RawOpportunity(
        company_name=company,
        company_domain=dom,
        title=title,
        ats_platform="manual",
        channel_tier=2,
        apply_url=apply_url,
        source_url=apply_url,
        jd_text=raw_jd,
        posted_at=datetime.now(timezone.utc).isoformat(),
    )
    score = score_opportunity(opp, cfg, now_utc=datetime.now(timezone.utc))
    packet = build_packet(
        opp,
        score,
        truth_ledger,
        cfg,
        out_dir,
        render_pdf=not no_pdf,
        max_projects=max_projects,
    )
    report = json.loads(Path(packet.ats_report_path).read_text(encoding="utf-8")) if packet.ats_report_path else {}
    typer.echo(f"Packet: {packet.packet_dir}")
    if packet.resume_pdf_path:
        typer.echo(f"PDF: {packet.resume_pdf_path} (pages={report.get('ats_checks', {}).get('pdf_page_count')})")
    elif packet.render_warning:
        typer.echo(f"[warn] {packet.render_warning}")
    typer.echo(f"ATS Keyword Coverage: {packet.ats_keyword_coverage_pct}%")
    typer.echo(f"Matched Verified Skills: {', '.join(report.get('matched_verified_skills', [])) or '(none)'}")
    typer.echo(f"Honest Skill Gaps (NOT added): {', '.join(report.get('missing_jd_keywords', [])) or '(none)'}")
    typer.echo(f"ATS Report: {packet.ats_report_path}")



