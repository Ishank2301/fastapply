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
            shutil.copy2(src, dst)
            if dst.name == ".env":
                os.chmod(dst, 0o600)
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
