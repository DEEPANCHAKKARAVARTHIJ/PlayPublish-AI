import re
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator


class ApplicationCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    repository_url: str = Field(min_length=1, max_length=300)
    # A simulated application only ever holds deterministic fixture evidence.
    simulated: bool = False

    @field_validator("repository_url")
    @classmethod
    def validate_github_repository_url(cls, value: str) -> str:
        parsed = urlsplit(value.strip())
        raw_path = parsed.path
        path = raw_path[1:] if raw_path.startswith("/") else ""
        parts = path.split("/")
        if len(parts) == 3 and parts[-1] == "":
            parts = parts[:2]
        owner_pattern = r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$"
        repo_pattern = r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,98}[A-Za-z0-9])?$"
        repo_name = parts[1].removesuffix(".git") if len(parts) == 2 else ""
        if (
            parsed.scheme != "https"
            or parsed.hostname != "github.com"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port is not None
            or parsed.query
            or parsed.fragment
            or raw_path.startswith("//")
            or "%" in parsed.path
            or len(parts) != 2
            or not re.fullmatch(owner_pattern, parts[0])
            or not re.fullmatch(repo_pattern, repo_name)
            or ".." in repo_name
        ):
            raise ValueError("Use a GitHub repository URL like https://github.com/owner/repository")
        return f"https://github.com/{parts[0]}/{repo_name}"


class ApplicationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    repository_url: str
    package_name: str | None
    version_name: str | None
    version_code: int | None
    simulated: bool = False
    created_at: datetime


class WorkflowStart(BaseModel):
    idempotency_key: str = Field(min_length=8, max_length=160)
    mode: str = Field(
        default="semi_autonomous", pattern="^(manual|semi_autonomous|autonomous_preparation)$"
    )


class StepRead(BaseModel):
    name: str
    order_index: int
    status: str
    output: dict[str, Any] | None
    error: str | None


class ApprovalRead(BaseModel):
    id: str
    kind: str
    status: str
    summary: str


class WorkflowRead(BaseModel):
    id: str
    application_id: str
    kind: str
    mode: str
    status: str
    current_step: str | None
    attempt_count: int
    steps: list[StepRead]
    approvals: list[ApprovalRead]


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approved: bool


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=120)
    password: SecretStr = Field(min_length=1, max_length=1024)


class AnalysisStart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    branch: str | None = Field(default=None, min_length=1, max_length=255)
    commit_sha: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{40}$")
    force_reanalysis: bool = False


class BuildStart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    branch: str | None = Field(default=None, min_length=1, max_length=255)
    commit_sha: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{40}$")
    module_path: str = Field(default=":", pattern=r"^:(?:[A-Za-z0-9_-]+(?::[A-Za-z0-9_-]+)*)?$")
    variant: str = Field(default="debug", pattern=r"^[A-Za-z][A-Za-z0-9]*$")
    artifact_type: str = Field(default="apk", pattern=r"^(apk|aab)$")
    sign_release: bool = False
    signing_profile_id: str | None = Field(default=None, pattern=r"^[0-9a-fA-F-]{36}$")


class SigningProfileCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    key_alias: str = Field(min_length=1, max_length=255, pattern=r"^[A-Za-z0-9_.-]+$")
    # Opaque references in the administrator-controlled signing namespace only.
    store_password_env: str = Field(pattern=r"^PLAYPUBLISH_SIGNING_[A-Z0-9][A-Z0-9_]{0,99}$")
    key_password_env: str = Field(pattern=r"^PLAYPUBLISH_SIGNING_[A-Z0-9][A-Z0-9_]{0,99}$")
    test_only: bool = True
    expected_upload_certificate_sha256: str | None = Field(
        default=None, pattern=r"^(?:[0-9A-Fa-f]{2}:?){32}$"
    )


class SigningProfileApproval(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approved: bool


class ExpectedCertificate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    certificate_sha256: str = Field(pattern=r"^(?:[0-9A-Fa-f]{2}:?){32}$")


class ListingGenerate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    locale: str = Field(
        default="en-US", pattern=r"^(en-US|en-GB|hi-IN|ta-IN|es-ES|fr-FR)$", max_length=16
    )


class GameFact(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: str | None = Field(default=None, max_length=2000)
    status: str = Field(pattern=r"^(verified|user_confirmed|inferred|unknown)$")
    evidence: str | None = Field(default=None, max_length=1000)
    source: str | None = Field(default=None, max_length=500)


class GameProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    facts: dict[str, GameFact] = Field(max_length=80)


class ListingEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(max_length=200)
    short_description: str = Field(max_length=300)
    full_description: str = Field(max_length=6000)
    category: str = Field(max_length=300)
    keywords: list[str] = Field(max_length=30)
    tags: list[str] = Field(max_length=20)
    release_notes: str = Field(max_length=1000)
    feature_highlights: list[str] = Field(max_length=20)
    screenshot_captions: list[str] = Field(max_length=20)
    localization_draft: dict[str, dict[str, str]] = Field(default_factory=dict)


class ListingApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    acknowledge_warnings: bool = False
