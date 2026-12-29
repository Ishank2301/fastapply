from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapply.models import AppConfig, CareerLedger, PacketArtifact, RawOpportunity, ScoreResult
from fastapply.tailor.ats_tuner import inspect_pdf_ats_readiness, tune_resume_for_jd
from fastapply.tailor.fact_linter import lint_generated_text
from fastapply.tailor.renderer import build_rendercv_yaml, compile_resume_pdf
from fastapply.tailor.sanitizer import sanitize_jd_html, wrap_untrusted_jd

_REFERRAL_FIRST_DOMAINS = {
    "google.com",
    "amazon.com",
    "meta.com",
    "microsoft.com",
    "apple.com",
    "stripe.com",
}


def _safe_slug(text: str, max_len: int = 32) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_")
    return (cleaned or "item")[:max_len]


def _clean_header_field(text: str, max_len: int = 120) -> str:
    no_ctrl = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", sanitize_jd_html(text))
    return re.sub(r"\s+", " ", no_ctrl).strip()[:max_len]


def _keyword_present(text: str, kw: str) -> bool:
    escaped = re.escape(kw.strip())
    flags = 0 if kw in {"Go", "REST", "Node"} else re.IGNORECASE
    return bool(re.search(rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])", text, flags=flags))


def choose_timing_strategy(
    opp: RawOpportunity,
) -> Literal["referral_first", "apply_plus_note", "direct_only"]:
    domain = opp.company_domain.lower().strip()
    if domain in _REFERRAL_FIRST_DOMAINS or opp.ats_platform in ("workday", "icims", "taleo"):
        return "referral_first"
    return "apply_plus_note"


def _select_experiences(ledger: CareerLedger, clean_jd: str) -> list[str]:
    ranked: list[tuple[int, str]] = []
    for exp in ledger.experiences:
        blob = " ".join([exp.title, *exp.highlights])
        hits = sum(1 for skill in ledger.verified_skills if _keyword_present(clean_jd, skill) and _keyword_present(blob, skill))
        ranked.append((hits, exp.id))
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    return [eid for _, eid in ranked]


def _pick_best_highlight(ledger: CareerLedger, clean_jd: str) -> str:
    best_line = ledger.experiences[0].highlights[0] if ledger.experiences and ledger.experiences[0].highlights else ledger.summary
    best_score = -1
    for exp in ledger.experiences:
        for line in exp.highlights:
            score = sum(1 for s in ledger.verified_skills if _keyword_present(clean_jd, s) and _keyword_present(line, s))
            if score > best_score:
                best_score = score
                best_line = line
    return best_line


def _draft_cover_note(
    ledger: CareerLedger,
    company_clean: str,
    title_clean: str,
    req_clean: str,
    highlight: str,
    matched_skills: list[str],
    resume_url: str,
) -> str:
    skills_phrase = ", ".join(matched_skills[:4]) if matched_skills else "your core stack"
    req_ref = f" (Req #{req_clean})" if req_clean else ""
    return (
        f"Subject: Application for {title_clean}{req_ref}\n\n"
        f"Hi {company_clean} team,\n\n"
        f"I applied for the {title_clean} role{req_ref} and wanted to share one relevant proof point: {highlight}\n\n"
        f"Stack overlap: {skills_phrase}. "
        f"I'm based in {ledger.location}.\n\n"
        f"Resume: {resume_url}\n"
        f"Best,\n{ledger.full_name}\n"
    )


def _draft_referral_note(
    ledger: CareerLedger,
    company_clean: str,
    title_clean: str,
    req_clean: str,
    highlight: str,
    timing: str,
    resume_url: str,
) -> str:
    req_ref = f" (Req #{req_clean})" if req_clean else ""
    if timing == "referral_first":
        ask = (
            "I haven't submitted on the portal yet so I don't lock out a referral. "
            "If my background looks solid, would you feel comfortable referring me?"
        )
    else:
        ask = "Would you be open to a quick 10-minute chat this week?"
    return (
        f"Subject: Quick question on {title_clean}{req_ref}\n\n"
        f"Hi [First Name],\n\n"
        f"I noticed {company_clean} is hiring for {title_clean}{req_ref}. "
        f"Most relevant highlight: {highlight}\n\n"
        f"{ask}\n\n"
        f"Resume: {resume_url}\n"
        f"Thanks,\n{ledger.full_name}\n"
    )


def build_packet(
    opp: RawOpportunity,
    score: ScoreResult,
    ledger: CareerLedger,
    cfg: AppConfig,
    out_dir: Path,
    *,
    render_pdf: bool = True,
    summary_override: str | None = None,
    max_projects: int = 3,
) -> PacketArtifact:
    clean_jd = sanitize_jd_html(opp.jd_text)
    wrapped_jd = wrap_untrusted_jd(clean_jd)
    company_clean = _clean_header_field(opp.company_name, 80)
    title_clean = _clean_header_field(opp.title, 100)
    req_clean = _clean_header_field(opp.external_req_id or "", 40)

    tuned = tune_resume_for_jd(ledger, clean_jd, role_title=title_clean, max_projects=max_projects)
    summary = summary_override if summary_override is not None else tuned.tailored_summary
    selected_ids = tuned.selected_experience_ids or _select_experiences(ledger, clean_jd)
    top_exp_id = selected_ids[0] if selected_ids else None
    highlight = (
        tuned.ordered_experience_highlights[top_exp_id][0]
        if top_exp_id and tuned.ordered_experience_highlights.get(top_exp_id)
        else _pick_best_highlight(ledger, clean_jd)
    )
    matched_skills = tuned.matched_verified_skills
    timing = choose_timing_strategy(opp)
    cover_note = _draft_cover_note(ledger, company_clean, title_clean, req_clean, highlight, matched_skills, cfg.identity.resume_public_url)
    referral_note = _draft_referral_note(ledger, company_clean, title_clean, req_clean, highlight, timing, cfg.identity.resume_public_url)

    # Lint candidate-authored claims + static template text (excluding sanitized employer metadata).
    scrubbed_notes = cover_note + "\n" + referral_note
    for meta in (company_clean, title_clean, req_clean):
        if meta:
            scrubbed_notes = scrubbed_notes.replace(meta, "")
    lint = lint_generated_text("\n".join([summary, highlight, ", ".join(matched_skills), scrubbed_notes]), ledger)
    if not lint.passed:
        raise ValueError(f"Fact lint failed: {', '.join(lint.violations)}")

    year = datetime.now(timezone.utc).year
    name_slug = _safe_slug(ledger.full_name, 24)
    co_slug = _safe_slug(company_clean, 24)
    role_slug = _safe_slug(title_clean, 24)
    req_slug = (
        _safe_slug(req_clean, 12)
        if req_clean
        else hashlib.sha256(opp.apply_url.encode("utf-8")).hexdigest()[:8]
    )
    out_resolved = out_dir.resolve()
    pkt_dir = (out_resolved / f"{co_slug}_{role_slug}_{req_slug}").resolve()
    if not pkt_dir.is_relative_to(out_resolved):
        raise ValueError("Packet path escapes output directory.")
    pkt_dir.mkdir(parents=True, exist_ok=True)

    yaml_content = build_rendercv_yaml(ledger, opp, summary, selected_ids, tuned_plan=tuned)
    yaml_path = pkt_dir / "resume.yaml"
    yaml_path.write_text(yaml_content, encoding="utf-8")

    pdf_path: Path | None = None
    pdf_sha: str | None = None
    render_warning: str | None = None
    if render_pdf:
        target_pdf = pkt_dir / f"{name_slug}_{co_slug}_{role_slug}_{year}.pdf"
        pdf_path, render_warning = compile_resume_pdf(yaml_content, target_pdf)
        if pdf_path and pdf_path.exists():
            pdf_sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()

    pdf_checks = inspect_pdf_ats_readiness(pdf_path)
    tuned.ats_checks.update(pdf_checks)
    if pdf_checks.get("pdf_page_count") and pdf_checks["pdf_page_count"] > 1:
        tuned.recommendations.append(
            f"Compiled PDF is {pdf_checks['pdf_page_count']} pages — try --max-projects 2 to fit strictly on 1 page."
        )

    cover_path = pkt_dir / "cover_note.txt"
    referral_path = pkt_dir / "referral_draft.txt"
    qa_path = pkt_dir / "qa_answers.json"
    jd_path = pkt_dir / "jd_snapshot.txt"
    ats_path = pkt_dir / "ats_report.json"

    cover_path.write_text(cover_note, encoding="utf-8")
    referral_path.write_text(referral_note, encoding="utf-8")
    qa_payload = ledger.locked_answers.model_dump()
    qa_payload["apply_url"] = opp.apply_url
    qa_payload["score_total"] = score.total
    qa_payload["score_band"] = score.band
    qa_path.write_text(json.dumps(qa_payload, indent=2), encoding="utf-8")
    jd_path.write_text(wrapped_jd, encoding="utf-8")
    ats_path.write_text(json.dumps(tuned.to_report_dict(), indent=2), encoding="utf-8")

    return PacketArtifact(
        packet_dir=str(pkt_dir),
        resume_yaml_path=str(yaml_path),
        resume_pdf_path=str(pdf_path) if pdf_path else None,
        resume_pdf_sha256=pdf_sha,
        cover_note_path=str(cover_path),
        referral_draft_path=str(referral_path),
        qa_answers_path=str(qa_path),
        jd_snapshot_path=str(jd_path),
        ats_report_path=str(ats_path),
        ats_keyword_coverage_pct=tuned.keyword_coverage_pct,
        timing_strategy=timing,
        fact_lint_passed=True,
        render_warning=render_warning,
    )
