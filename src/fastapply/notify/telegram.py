from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from fastapply.db import Database

_IST = ZoneInfo("Asia/Kolkata")
_TELEGRAM_MAX_LEN = 4096


def format_ist_now(now_utc: datetime | None = None) -> str:
    dt = (now_utc or datetime.now(timezone.utc)).astimezone(_IST)
    return dt.strftime("%d %b %Y %H:%M IST")


def format_digest_message(
    items: list[tuple[dict[str, Any], dict[str, Any]]],
    *,
    ist_date_label: str,
) -> str:
    header = f"FastApply Morning Digest — {ist_date_label}\nStaged opportunities: {len(items)}\n"
    if not items:
        return f"{header}\nNo new high-fit matches today."
    lines = [header]
    shown = 0
    for idx, (opp, app) in enumerate(items, start=1):
        bd = opp.get("score_breakdown_dict") or {}
        band = bd.get("band", "?")
        score = opp.get("fit_score") or 0.0
        entry = (
            f"\n{idx}. [{band} {score:.1f}] {opp['company_name'][:40]} — {opp['title'][:50]}\n"
            f"   Tier {opp['channel_tier']} | {opp['ats_platform']} | {app['timing_strategy']}\n"
            f"   {opp['apply_url']}\n"
        )
        candidate = "".join(lines) + entry
        if len(candidate) > _TELEGRAM_MAX_LEN - 64:
            remaining = len(items) - shown
            lines.append(f"\n...and {remaining} more (truncated to fit Telegram 4096-char limit).")
            break
        lines.append(entry)
        shown += 1
    return "".join(lines)[:_TELEGRAM_MAX_LEN]


def build_approval_keyboard(
    db: Database, application_id: str, apply_url: str
) -> dict[str, Any]:
    approve_tok = db.create_callback_token(application_id, "approve", ttl_hours=48)
    skip_tok = db.create_callback_token(application_id, "skip", ttl_hours=48)
    row: list[dict[str, str]] = [
        {"text": "Approve", "callback_data": approve_tok},
        {"text": "Skip", "callback_data": skip_tok},
    ]
    if apply_url.startswith(("http://", "https://")):
        row.append({"text": "Open Link", "url": apply_url})
    return {"inline_keyboard": [row]}


class TelegramClient:
    def __init__(
        self,
        bot_token: str | None,
        chat_id: str | None,
        client: httpx.Client | None = None,
    ) -> None:
        self.bot_token = bot_token or None
        self.chat_id = str(chat_id) if chat_id is not None and str(chat_id).strip() else None
        self._client = client

    def _post(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.bot_token:
            return {"dry_run": True, "method": method, "payload": payload}
        url = f"https://api.telegram.org/bot{self.bot_token}/{method}"
        own_client = self._client is None
        http = self._client or httpx.Client(timeout=15.0)
        try:
            resp = http.post(url, json=payload)
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPStatusError as exc:
            # Never propagate raw httpx exception containing bot token in URL.
            raise RuntimeError(f"Telegram API {method} failed (status={exc.response.status_code})") from None
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Telegram API {method} network error ({type(exc).__name__})") from None
        finally:
            if own_client:
                http.close()

    def send_message(
        self, text: str, reply_markup: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": self.chat_id or "DRY_RUN",
            "text": text[:_TELEGRAM_MAX_LEN],
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self._post("sendMessage", payload)

    def answer_callback_query(self, callback_query_id: str, text: str) -> dict[str, Any]:
        return self._post(
            "answerCallbackQuery",
            {"callback_query_id": callback_query_id, "text": text[:200]},
        )

    def get_updates(self, offset: int | None = None, timeout_s: int = 20) -> list[dict[str, Any]]:
        if not self.bot_token:
            return []
        payload: dict[str, Any] = {"timeout": timeout_s}
        if offset is not None:
            payload["offset"] = offset
        data = self._post("getUpdates", payload)
        return list(data.get("result") or [])

    def handle_callback_update(
        self, update: dict[str, Any], db: Database, *, now_utc: datetime | None = None
    ) -> str:
        cq = update.get("callback_query") or {}
        cb_id = str(cq.get("id") or "")
        data = str(cq.get("data") or "")
        chat_id = str(((cq.get("message") or {}).get("chat") or {}).get("id") or "")
        # Fail closed if owner chat_id is unconfigured or mismatched.
        if not self.chat_id or chat_id != self.chat_id:
            msg = "Unauthorized chat."
            if cb_id and self.bot_token:
                self.answer_callback_query(cb_id, msg)
            return msg

        now = now_utc or datetime.now(timezone.utc)
        try:
            app_id, action, already_used = db.consume_callback_token(data, now)
        except KeyError:
            msg = "Unknown action token."
            if cb_id and self.bot_token:
                self.answer_callback_query(cb_id, msg)
            return msg
        except ValueError:
            msg = "Action token expired."
            if cb_id and self.bot_token:
                self.answer_callback_query(cb_id, msg)
            return msg

        if already_used:
            msg = "Already processed."
            if cb_id and self.bot_token:
                self.answer_callback_query(cb_id, msg)
            return msg

        app_row = db.get_application(app_id)
        if app_row["state"] != "AWAITING_APPROVAL":
            msg = f"No longer awaiting approval (state={app_row['state']})."
            if cb_id and self.bot_token:
                self.answer_callback_query(cb_id, msg)
            return msg

        if action == "approve":
            db.transition_application(app_id, "AWAITING_HUMAN_SUBMIT")
            msg = "Approved for local submit."
        elif action == "skip":
            db.transition_application(app_id, "SKIPPED")
            msg = "Skipped."
        else:
            msg = f"Unsupported action: {action}"

        if cb_id and self.bot_token:
            self.answer_callback_query(cb_id, msg)
        return msg
