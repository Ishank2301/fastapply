from __future__ import annotations

from typing import Any

import httpx


class PushoverClient:
    """Pushover P0 emergency alarm client (repeats until acknowledged on Priority 2)."""

    def __init__(
        self,
        app_token: str | None,
        user_key: str | None,
        client: httpx.Client | None = None,
    ) -> None:
        self.app_token = app_token or None
        self.user_key = user_key or None
        self._client = client

    def send_alarm(
        self,
        title: str,
        message: str,
        *,
        priority: int = 2,
        retry_s: int = 300,
        expire_s: int = 3600,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "title": title[:250],
            "message": message[:1024],
            "priority": priority,
        }
        if priority == 2:
            retry = min(10800, max(30, retry_s))
            payload["retry"] = retry
            payload["expire"] = max(retry, min(10800, expire_s))
        if not self.app_token or not self.user_key:
            return {"dry_run": True, "payload": payload}

        form = {"token": self.app_token, "user": self.user_key, **payload}
        own = self._client is None
        http = self._client or httpx.Client(timeout=15.0)
        try:
            resp = http.post("https://api.pushover.net/1/messages.json", data=form)
            if resp.status_code >= 400:
                raise RuntimeError(f"Pushover API failed (status={resp.status_code})")
            return resp.json()
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Pushover API network error ({type(exc).__name__})") from None
        finally:
            if own:
                http.close()
