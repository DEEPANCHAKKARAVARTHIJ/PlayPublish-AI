from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, HttpUrl


class ApplicationCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    repository_url: HttpUrl


class ApplicationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    repository_url: str
    package_name: str | None
    version_name: str | None
    version_code: int | None
    created_at: datetime


class WorkflowStart(BaseModel):
    idempotency_key: str = Field(min_length=8, max_length=160)
    mode: str = Field(
        default="semi_autonomous", pattern="^(manual|semi_autonomous|autonomous_preparation)$"
    )


class StepRead(BaseModel):
    name: str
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
    approved: bool
    decided_by: str = Field(min_length=1, max_length=120)
