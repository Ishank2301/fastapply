from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SupportedAtsPlatform = Literal[
    "greenhouse",
    "ashby",
    "lever",
    "rippling",
    "workable",
    "keka",
]


class CompFloorConfig(BaseModel):
    india_lpa_min: float | None = None
    global_usd_min: float | None = None


class CandidateProfileConfig(BaseModel):
    seniority_track: Literal["intern_new_grad", "mid_senior", "staff_pm"] = "mid_senior"
    target_roles: list[str]
    include_keywords: list[str]
    exclude_keywords: list[str] = Field(default_factory=list)
    min_match_score: float = Field(default=72.0, ge=0.0, le=100.0)
    ai_eval_contracts_ok: bool = False


class TargetingConfig(BaseModel):
    geography_allowed: list[str]
    require_eor_or_contractor_ok: bool = True
    skip_germany_cold_email: bool = True
    comp_currency_floor: CompFloorConfig = Field(default_factory=CompFloorConfig)


class QuotasConfig(BaseModel):
    max_applications_per_day: int = Field(default=15, ge=1, le=50)
    max_new_referral_emails_per_day: int = Field(default=12, ge=0, le=30)
    max_followups_per_thread: int = Field(default=2, ge=0, le=2)
    max_concurrent_contacts_per_co: int = Field(default=2, ge=1, le=3)
    bounce_circuit_breaker_pct: float = Field(default=3.0, gt=0.0, le=10.0)


class AutonomyConfig(BaseModel):
    auto_discover_and_tailor: bool = True
    require_hitl_submit: bool = True
    require_hitl_first_touch_email: bool = True
    auto_send_verified_followups: bool = False
    jobspy_fallback_enabled: bool = False


class LockedAnswers(BaseModel):
    model_config = ConfigDict(frozen=True)

    work_auth_india: bool
    requires_us_sponsorship: bool
    notice_period_days: int | str
    current_ctc_lpa: float | str
    expected_ctc_lpa: float | str
    willing_to_relocate_india: bool


class ResumeConfig(BaseModel):
    ledger_path: str = "./data/career_ledger.yaml"
    writing_samples_dir: str = "./data/writing-samples/"
    compiler: Literal["rendercv_typst", "reactive_resume_v6"] = "rendercv_typst"
    locked_answers: LockedAnswers


class IdentityConfig(BaseModel):
    budget_tier: Literal["lean_free", "pro_individual", "power_sprint"] = "pro_individual"
    sending_email: str
    portal_email: str
    resume_public_url: str
    oauth_mode: Literal["workspace_internal", "personal_published_unverified"] = "workspace_internal"
    never_store_linkedin_creds: Literal[True] = True


class NotificationsConfig(BaseModel):
    primary_channel: Literal["telegram", "discord", "slack", "ntfy"] = "telegram"
    p0_alarm_backup: Literal["pushover", "ntfy", "none"] = "pushover"
    whatsapp_enabled: bool = False
    timezone: str = "Asia/Kolkata"
    morning_digest_ist: str = "08:30"
    evening_digest_ist: str = "20:30"
    quiet_hours_ist: list[str] = Field(default_factory=lambda: ["23:00", "07:30"])
    inbox_ingestion: Literal["gmail_poll_10m", "gmail_pubsub_watch"] = "gmail_poll_10m"


class AppConfig(BaseModel):
    candidate_profile: CandidateProfileConfig
    targeting: TargetingConfig
    quotas: QuotasConfig
    autonomy: AutonomyConfig
    resume: ResumeConfig
    identity: IdentityConfig
    notifications: NotificationsConfig


class ExperienceEntry(BaseModel):
    id: str
    company: str
    title: str
    location: str
    start_date: str
    end_date: str
    highlights: list[str]


class ProjectEntry(BaseModel):
    id: str
    name: str
    url: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    highlights: list[str]


class EducationEntry(BaseModel):
    id: str
    institution: str
    degree: str
    field: str
    start_date: str
    end_date: str
    gpa: str | None = None


class CareerLedger(BaseModel):
    full_name: str
    email: str
    phone: str | None = None
    github_url: str | None = None
    linkedin_url: str | None = None
    website_url: str | None = None
    location: str
    summary: str
    experiences: list[ExperienceEntry]
    projects: list[ProjectEntry] = Field(default_factory=list)
    education: list[EducationEntry] = Field(default_factory=list)
    verified_skills: set[str]
    locked_answers: LockedAnswers
    prohibited_claims: list[str] = Field(default_factory=list)


class CompanySlug(BaseModel):
    company_name: str
    company_domain: str
    ats_platform: SupportedAtsPlatform
    token: str
    portal_id: str | None = None
    enabled: bool = True


class RawOpportunity(BaseModel):
    company_name: str
    company_domain: str
    title: str
    external_req_id: str | None = None
    ats_platform: str
    channel_tier: int = Field(ge=1, le=4)
    apply_url: str
    source_url: str
    extra_source_urls: list[str] = Field(default_factory=list)
    location_raw: str | None = None
    work_mode: str | None = None
    comp_summary: str | None = None
    comp_currency: str | None = None
    jd_text: str = ""
    posted_at: str | None = None
    contact_email: str | None = None


class FetchResult(BaseModel):
    opportunities: list[RawOpportunity] = Field(default_factory=list)
    ok: bool = True
    error: str | None = None
    source_label: str = ""


class ScoreResult(BaseModel):
    total: float
    band: Literal["A", "B", "C", "SKIP"]
    knockout_reason: str | None = None
    breakdown: dict[str, float] = Field(default_factory=dict)
    flags: list[str] = Field(default_factory=list)


class FactLintResult(BaseModel):
    passed: bool
    violations: list[str] = Field(default_factory=list)
    checked_tokens: int = 0


class PacketArtifact(BaseModel):
    packet_dir: str
    resume_yaml_path: str
    resume_pdf_path: str | None = None
    resume_pdf_sha256: str | None = None
    cover_note_path: str
    referral_draft_path: str
    qa_answers_path: str
    jd_snapshot_path: str
    timing_strategy: Literal["referral_first", "apply_plus_note", "direct_only"]
    fact_lint_passed: bool
    render_warning: str | None = None


class TelegramCallbackRecord(BaseModel):
    token: str
    application_id: str
    action: str
    expires_at_utc: datetime
    consumed_at_utc: datetime | None = None
