from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from fastapply.apply.assist import (
    _safe_https_host,
    is_local_residential_runtime,
    should_pause_step,
)
from fastapply.models import PrefillPlan


@contextmanager
def _default_playwright_page() -> Iterator[Any]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Live local Playwright pre-fill requires optional extra: pip install '.[assist]'."
        ) from exc

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()
        try:
            yield page
        finally:
            context.close()
            browser.close()


def execute_prefill_playwright(
    plan: PrefillPlan,
    *,
    browser_launcher: Callable[[], Any] | None = None,
    screenshot_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run strictly local, HTTPS-allowlisted assisted pre-fill; never clicks Submit."""
    if not is_local_residential_runtime(env):
        raise RuntimeError(
            "Refusing live Playwright pre-fill inside cloud/CI/datacenter runtime."
        )

    allowed = {d.strip().lower() for d in plan.allowed_domains if d.strip()}
    start_host = _safe_https_host(plan.apply_url)
    if not start_host or start_host not in allowed:
        raise ValueError(
            f"Refusing navigation to unsafe or off-allowlist apply_url: {plan.apply_url!r}"
        )

    blocked_requests: list[str] = []
    filled_fields: list[str] = []
    skipped_locked = 0
    launcher = browser_launcher or _default_playwright_page

    with launcher() as page:
        def _route_guard(route: Any) -> None:
            req_url = str(route.request.url)
            host = _safe_https_host(req_url)
            if not host or host not in allowed:
                blocked_requests.append(req_url)
                route.abort()
                return
            route.continue_()

        page.route("**/*", _route_guard)
        page.goto(plan.apply_url, wait_until="domcontentloaded")

        initial_pause = should_pause_step(str(page.url), str(page.content()), allowed)
        if initial_pause is not None and initial_pause != "final_submit_control_detected":
            return {
                "status": "paused_for_human",
                "pause_reason": initial_pause,
                "application_id": plan.application_id,
                "filled_fields": filled_fields,
                "skipped_locked_count": skipped_locked,
                "blocked_requests": blocked_requests,
                "submitted": False,
            }

        for field in plan.fields:
            if field.locked:
                skipped_locked += 1
                continue
            loc = page.locator(field.selector).first
            if loc.count() <= 0:
                continue
            if field.label == "resume_pdf":
                loc.set_input_files(field.value)
            else:
                loc.fill(field.value)
            filled_fields.append(field.label)

        if screenshot_path is not None:
            screenshot_path.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(screenshot_path), full_page=True)

        final_pause = should_pause_step(str(page.url), str(page.content()), allowed) or "human_review_before_submit"
        return {
            "status": "paused_for_human",
            "pause_reason": final_pause,
            "application_id": plan.application_id,
            "filled_fields": filled_fields,
            "skipped_locked_count": skipped_locked,
            "blocked_requests": blocked_requests,
            "submitted": False,
        }
