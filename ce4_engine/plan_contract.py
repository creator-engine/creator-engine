"""Immutable Plan Artifact contract & lane1_plan_approval policy (Pydantic v2).

Hardened:
- Uses dotfile-safe `normalize_repo_relpath` (never `lstrip("./")`).
- `requires_human_plan_approval` enforces BOTH `allowed_task_ids` AND `allowed_globs`
  on `MilestoneApproval` (using recursive `matches_glob`), preventing scope escape.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ce4_engine._paths import matches_glob, normalize_repo_relpath

Lane1ApprovalMode = Literal["per_task", "per_milestone"]


class PlanPreReviewError(ValueError):
    """Raised when a draft plan fails deterministic Agent Plan Pre-Review."""


class PlanArtifact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(min_length=1, max_length=128)
    goal: str = Field(min_length=8, max_length=1000)
    allowed_files: tuple[str, ...] = Field(min_length=1)
    acceptance_criteria: tuple[str, ...] = Field(min_length=1)
    test_commands: tuple[str, ...] = Field(min_length=1)
    blast_radius_summary: str = Field(min_length=10, max_length=500)
    recommended_pick: str = Field(min_length=4, max_length=300)
    risk_notes: tuple[str, ...] = ()
    milestone_id: str | None = None
    allow_existing_test_edits: tuple[str, ...] = ()

    @field_validator("allowed_files")
    @classmethod
    def _validate_allowed_files(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned: list[str] = []
        for path in value:
            norm = normalize_repo_relpath(path)
            if "*" in norm:
                raise ValueError(f"forbidden wildcard in allowed_files: {path!r}")
            cleaned.append(norm)
        return tuple(dict.fromkeys(cleaned))

    @field_validator("allow_existing_test_edits")
    @classmethod
    def _validate_existing_test_edits(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(dict.fromkeys(normalize_repo_relpath(p) for p in value if p.strip()))

    @field_validator("blast_radius_summary")
    @classmethod
    def _validate_two_sentence_summary(cls, value: str) -> str:
        sentences = [s.strip() for s in re.split(r"[.!?]+(?:\s+|$)", value.strip()) if s.strip()]
        if len(sentences) > 2:
            raise ValueError(f"blast_radius_summary must be at most 2 sentences, got {len(sentences)}")
        return value.strip()

    @property
    def plan_sha256(self) -> str:
        canonical = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class MilestoneApproval(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    milestone_id: str = Field(min_length=1)
    approved_by: str = Field(min_length=1)
    allowed_task_ids: tuple[str, ...] = Field(min_length=1)
    allowed_globs: tuple[str, ...] = Field(min_length=1)


def agent_plan_pre_review(plan: PlanArtifact) -> list[str]:
    """Deterministic Agent Plan Pre-Review run before surfacing to Needs you."""
    defects: list[str] = []
    if any(len(c.strip()) < 6 for c in plan.acceptance_criteria):
        defects.append("every acceptance criterion must be concrete (>= 6 chars)")
    if any(not cmd.strip() for cmd in plan.test_commands):
        defects.append("test_commands must not contain blank commands")
    return defects


def requires_human_plan_approval(
    *,
    lane: str,
    plan: PlanArtifact,
    lane1_plan_approval: Lane1ApprovalMode = "per_task",
    approved_milestone: MilestoneApproval | None = None,
) -> bool:
    """Decide whether a task must pause in `needs_you` for Plan Approval."""
    defects = agent_plan_pre_review(plan)
    if defects:
        raise PlanPreReviewError("; ".join(defects))
    if lane == "lane_0_fast_path":
        return False
    if lane == "lane_2_guarded":
        return True
    if lane1_plan_approval == "per_task":
        return True
    if (
        approved_milestone is not None
        and plan.milestone_id == approved_milestone.milestone_id
        and plan.task_id in approved_milestone.allowed_task_ids
        and all(
            any(matches_glob(f, g) for g in approved_milestone.allowed_globs)
            for f in plan.allowed_files
        )
    ):
        return False
    return True
