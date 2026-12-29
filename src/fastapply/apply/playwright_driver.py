from __future__ import annotations

import hashlib
import os
import stat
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


def _validate_resume_pdf(
    pdf_path_str: str,
    *,
    expected_sha256: str | None = None,
    allowed_root: Path | None = None,
) -> Path:
    path = Path(pdf_path_str)
    if path.suffix.lower() != ".pdf":
        raise ValueError(f"Refusing non-PDF resume upload: {path.name!r}")
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise ValueError(f"Resume PDF unreadable: {exc}") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError("Refusing symlink or non-regular file for resume PDF upload.")
    resolved = path.resolve()
    if allowed_root is not None and not resolved.is_relative_to(allowed_root.resolve()):
        raise ValueError("Resume PDF path is outside the allowed packets directory.")
    if expected_sha256:
        actual = hashlib.sha256(resolved.read_bytes()).hexdigest()
        if actual.lower() != expected_sha256.strip().lower():
            raise ValueError("Resume PDF SHA-256 mismatch — aborting upload.")
    return resolved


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
            try:
                context.close()
            except Exception:
                pass
            try:
                browser.close()
            except Exception:
                pass


def execute_prefill_playwright(
    plan: PrefillPlan,
    *,
    browser_launcher: Callable[[], Any] | None = None,
    screenshot_path: Path | None = None,
    expected_resume_sha256: str | None = None,
    allowed_resume_root: Path | None = None,
    wait_for_human: Callable[[], None] | None = None,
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

    validated_resume_paths: dict[str, str] = {}
    for field in plan.fields:
        if field.label == "resume_pdf":
            validated_resume_paths[field.label] = str(
                _validate_resume_pdf(
                    field.value,
                    expected_sha256=expected_resume_sha256,
                    allowed_root=allowed_resume_root,
                )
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

        ctx = getattr(page, "context", None)
        if ctx is not None and callable(getattr(ctx, "route", None)):
            ctx.route("**/*", _route_guard)
        else:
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

        mid_pause: str | None = None
        for field in plan.fields:
            if field.locked:
                skipped_locked += 1
                continue
            step_pause = should_pause_step(str(page.url), str(page.content()), allowed)
            if step_pause is not None and step_pause != "final_submit_control_detected":
                mid_pause = step_pause
                break
            loc = page.locator(field.selector).first
            if loc.count() <= 0:
                continue
            if field.label == "resume_pdf":
                loc.set_input_files(validated_resume_paths[field.label])
            else:
                loc.fill(field.value)
            filled_fields.append(field.label)

        if screenshot_path is not None and mid_pause is None:
            screenshot_path.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(screenshot_path), full_page=True)

        final_pause = (
            mid_pause
            or should_pause_step(str(page.url), str(page.content()), allowed)
            or "human_review_before_submit"
        )
        if wait_for_human is not None:
            wait_for_human()
        return {
            "status": "paused_for_human",
            "pause_reason": final_pause,
            "application_id": plan.application_id,
            "filled_fields": filled_fields,
            "skipped_locked_count": skipped_locked,
            "blocked_requests": blocked_requests,
            "submitted": False,
        }
