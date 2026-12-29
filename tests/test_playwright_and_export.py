from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from fastapply.apply.assist import build_prefill_plan
from fastapply.apply.playwright_driver import execute_prefill_playwright
from fastapply.config import load_ledger
from fastapply.tailor.reactive_export import export_reactive_resume_json


class _FakeRoute:
    def __init__(self, url: str) -> None:
        self.request = type("Req", (), {"url": url})()
        self.aborted = False
        self.continued = False

    def abort(self) -> None:
        self.aborted = True

    def continue_(self) -> None:
        self.continued = True


class _FakeLocator:
    def __init__(self, page: _FakePage, selector: str) -> None:
        self._page = page
        self._selector = selector

    @property
    def first(self) -> _FakeLocator:
        return self

    def count(self) -> int:
        return 1

    def fill(self, value: str) -> None:
        self._page.filled.append((self._selector, value))

    def set_input_files(self, path: str) -> None:
        self._page.uploaded.append((self._selector, path))


class _FakePage:
    def __init__(self, *, url: str, html: str, probe_routes: list[str] | None = None) -> None:
        self.url = url
        self._html = html
        self._probe_routes = probe_routes or []
        self._route_handler: Any = None
        self.routes: list[_FakeRoute] = []
        self.filled: list[tuple[str, str]] = []
        self.uploaded: list[tuple[str, str]] = []
        self.clicked: list[str] = []
        self.screenshots: list[str] = []

    def route(self, pattern: str, handler: Any) -> None:
        self._route_handler = handler

    def goto(self, url: str, **kwargs: Any) -> None:
        self.url = url
        if self._route_handler:
            for rurl in self._probe_routes:
                r = _FakeRoute(rurl)
                self._route_handler(r)
                self.routes.append(r)

    def content(self) -> str:
        return self._html

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self, selector)

    def screenshot(self, *, path: str, full_page: bool = False) -> None:
        self.screenshots.append(path)


def _sample_plan(apply_url: str = "https://jobs.ashbyhq.com/nova/123", pdf_path: str = "/tmp/resume.pdf"):
    ledger = load_ledger(Path("data/career_ledger.example.yaml"))
    opp = {"ats_platform": "ashby", "apply_url": apply_url}
    app = {"id": "app-1", "resume_pdf_path": pdf_path}
    return build_prefill_plan(opp, app, ledger)


def test_playwright_refuses_cloud_runtime_and_unsafe_urls():
    plan = _sample_plan()
    with pytest.raises(RuntimeError, match="cloud|CI|datacenter"):
        execute_prefill_playwright(plan, env={"GITHUB_ACTIONS": "true"})

    bad_plan = _sample_plan("http://jobs.ashbyhq.com/nova/123")
    with pytest.raises(ValueError, match="unsafe|allowlist|HTTPS"):
        execute_prefill_playwright(bad_plan, env={})


def test_playwright_blocks_off_allowlist_routes_and_halts_on_captcha(tmp_path: Path):
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    page = _FakePage(
        url="https://jobs.ashbyhq.com/nova/123",
        html='<div class="g-recaptcha" data-sitekey="abc"></div><input type="text">',
        probe_routes=[
            "https://jobs.ashbyhq.com/nova/123",
            "https://evil-tracker.example/beacon",
            "http://jobs.ashbyhq.com/downgrade",
            "https://user:pass@jobs.ashbyhq.com/weird",
        ],
    )

    @contextmanager
    def _launch():
        yield page

    res = execute_prefill_playwright(_sample_plan(pdf_path=str(pdf)), browser_launcher=_launch, env={})
    assert res["status"] == "paused_for_human"
    assert res["pause_reason"] == "captcha_detected"
    assert res["submitted"] is False
    assert page.filled == []
    assert page.routes[0].continued is True
    assert all(r.aborted for r in page.routes[1:])
    assert len(res["blocked_requests"]) == 3


def test_playwright_fills_unlocked_fields_and_never_clicks_submit(tmp_path: Path):
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    page = _FakePage(
        url="https://jobs.ashbyhq.com/nova/123",
        html='<form><input name="_systemfield_name"><button type="submit">Submit application</button></form>',
    )

    @contextmanager
    def _launch():
        yield page

    shot = tmp_path / "proof.png"
    res = execute_prefill_playwright(_sample_plan(pdf_path=str(pdf)), browser_launcher=_launch, screenshot_path=shot, env={})
    assert res["status"] == "paused_for_human"
    assert res["pause_reason"] == "final_submit_control_detected"
    assert res["submitted"] is False
    assert len(page.filled) >= 2
    assert len(page.uploaded) == 1
    assert page.clicked == []
    assert res["skipped_locked_count"] > 0
    assert page.screenshots == [str(shot)]


def test_reactive_resume_export_omits_locked_answers_and_prohibited_claims():
    ledger = load_ledger(Path("data/career_ledger.example.yaml"))
    exported = export_reactive_resume_json(ledger)
    assert exported["schema"] == "reactive-resume-v6"
    assert exported["basics"]["name"] == ledger.full_name
    assert len(exported["sections"]["experience"]) == len(ledger.experiences)
    assert len(exported["sections"]["skills"]) == len(ledger.verified_skills)

    serialized = json.dumps(exported).lower()
    for forbidden_key in (
        "locked_answers",
        "prohibited_claims",
        "current_ctc",
        "expected_ctc",
        "notice_period",
        "requires_us_sponsorship",
        "work_auth_india",
    ):
        assert forbidden_key not in serialized
    for claim in ledger.prohibited_claims:
        assert claim.lower() not in serialized
