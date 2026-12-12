"""Cold Cross-Family Disprove-Done Critic Gate (Layer B).

Hardened:
- Strict `owner_approval` enum validation (rejects typos like `"Required"` instead of coercing!).
- Clean exact-head owner unblock flow: when `owner_approval=="required"` AND `owner_approved_head_sha==head_sha`,
  emits `verdict="PASS"` (with `owner_approval="required"` preserved) so exact-head owner approval unblocks Lane 2;
  otherwise emits `verdict="BLOCKED"`.
- Broadened migration/DDL detection (`migrations/`, `alembic/`, `prisma/migrations/`, `.sql`).
- Uses dotfile-safe `normalize_repo_relpath`.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ce4_core.launch_invariants import (
    enforce_cross_family_review,
    enforce_review_cycle_cap,
)
from ce4_engine._paths import normalize_repo_relpath
from ce4_engine.mutation_verifier import MutationReport
from ce4_engine.plan_contract import PlanArtifact


AxisStatus = Literal["PASS", "FAIL"]
CriticVerdict = Literal["PASS", "CHANGES_REQUESTED", "BLOCKED"]
OwnerApprovalFlag = Literal["not_required", "required"]
_VALID_OWNER_FLAGS = frozenset({"not_required", "required"})


class CriticGateError(ValueError):
    """Raised when a critic invocation or review card violates a hard invariant."""


class AxisResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: AxisStatus
    findings: tuple[str, ...] = ()


class ReviewCard(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str
    head_sha: str
    cycle: int = Field(ge=1)
    builder_model: str
    builder_family: str
    critic_model: str
    critic_family: str
    reviewer_identity: str = "reviewer-app[bot]"
    bugs_and_security: AxisResult
    plan_match: AxisResult
    test_quality: AxisResult
    risk_score: int = Field(ge=1, le=10)
    owner_approval: OwnerApprovalFlag
    verdict: CriticVerdict
    mutation_status: Literal["KILLED", "SURVIVED", "ERROR", "SKIPPED_LANE0"]
    rollback_safety_checked: bool = False
    edited_existing_tests_audited: tuple[str, ...] = ()
    dual_review_required: bool = False
    second_reviewer_verdict: CriticVerdict | None = None


def _is_migration_path(norm_path: str) -> bool:
    low = norm_path.lower()
    return (
        low.startswith(("migrations/", "alembic/", "prisma/migrations/"))
        or "/migrations/" in low
        or "/alembic/" in low
        or low.endswith(".sql")
    )


def evaluate_disprove_done_gate(
    *,
    task_id: str,
    head_sha: str,
    cycle: int,
    open_round1_blockers: int,
    builder_model: str,
    critic_model: str,
    plan: PlanArtifact,
    changed_files: list[str] | tuple[str, ...],
    edited_or_deleted_existing_tests: list[str] | tuple[str, ...] = (),
    bugs_and_security: AxisResult,
    plan_match: AxisResult,
    mutation_report: MutationReport | None,
    risk_score: int,
    owner_approval: OwnerApprovalFlag = "not_required",
    owner_approved_head_sha: str | None = None,
    rollback_safety_checked: bool = False,
    dual_review_required: bool = False,
    second_reviewer_verdict: CriticVerdict | None = None,
    is_lane0: bool = False,
) -> ReviewCard:
    """Enforce all Disprove-Done critic invariants and emit a validated ReviewCard."""
    if owner_approval not in _VALID_OWNER_FLAGS:
        raise CriticGateError(f"invalid owner_approval flag {owner_approval!r}; must be 'not_required' or 'required'")

    builder_family, critic_family = enforce_cross_family_review(
        builder_model=builder_model,
        critic_model=critic_model,
    )
    enforce_review_cycle_cap(cycle, open_round1_blockers=open_round1_blockers)

    extra_bug_findings = list(bugs_and_security.findings)
    extra_plan_findings = list(plan_match.findings)
    test_findings: list[str] = []

    norm_changed = [normalize_repo_relpath(f) for f in changed_files if f.strip()]
    touched_migrations = [f for f in norm_changed if _is_migration_path(f)]
    if touched_migrations and not rollback_safety_checked:
        extra_bug_findings.append(
            f"rollback/downgrade check required for migrations {touched_migrations}: verify old_binary(new_db) & idempotent job replay"
        )

    audited_tests = tuple(sorted({normalize_repo_relpath(t) for t in edited_or_deleted_existing_tests if t.strip()}))
    allowed_test_edits = set(plan.allow_existing_test_edits)
    unauthorized_test_edits = [t for t in audited_tests if t not in allowed_test_edits]
    if unauthorized_test_edits:
        test_findings.append(f"existing tests edited/deleted without Plan approval: {unauthorized_test_edits}")

    if is_lane0:
        mut_status: Literal["KILLED", "SURVIVED", "ERROR", "SKIPPED_LANE0"] = "SKIPPED_LANE0"
    elif mutation_report is None:
        mut_status = "ERROR"
        test_findings.append("missing Planted-Bug mutation report for non-Lane-0 change")
    else:
        mut_status = mutation_report.overall_status
        if mut_status != "KILLED":
            survived = [
                f"{r.mutation.file_path}:{r.mutation.line_number}"
                for r in mutation_report.results
                if r.outcome != "KILLED"
            ]
            test_findings.append(f"planted-bug mutation {mut_status} at {survived}")

    plan_allowed = set(plan.allowed_files)
    out_of_scope = [f for f in norm_changed if f not in plan_allowed]
    if out_of_scope:
        extra_plan_findings.append(f"diff touched files outside approved Plan: {out_of_scope}")

    final_bugs = AxisResult(
        status="FAIL"
        if (bugs_and_security.status == "FAIL" or len(extra_bug_findings) > len(bugs_and_security.findings))
        else "PASS",
        findings=tuple(extra_bug_findings),
    )
    final_plan = AxisResult(
        status="FAIL"
        if (plan_match.status == "FAIL" or len(extra_plan_findings) > len(plan_match.findings))
        else "PASS",
        findings=tuple(extra_plan_findings),
    )
    final_tests = AxisResult(
        status="FAIL" if test_findings else "PASS",
        findings=tuple(test_findings),
    )

    effective_owner_approval: OwnerApprovalFlag = owner_approval
    if risk_score >= 8:
        effective_owner_approval = "required"

    owner_approved_exact_head = owner_approved_head_sha is not None and owner_approved_head_sha == head_sha

    if final_bugs.status == "FAIL" or final_plan.status == "FAIL" or final_tests.status == "FAIL":
        verdict: CriticVerdict = "CHANGES_REQUESTED"
    elif dual_review_required and second_reviewer_verdict != "PASS":
        verdict = "BLOCKED"
    elif effective_owner_approval == "required" and not owner_approved_exact_head:
        verdict = "BLOCKED"
    else:
        verdict = "PASS"

    return ReviewCard(
        task_id=task_id,
        head_sha=head_sha,
        cycle=cycle,
        builder_model=builder_model,
        builder_family=builder_family,
        critic_model=critic_model,
        critic_family=critic_family,
        bugs_and_security=final_bugs,
        plan_match=final_plan,
        test_quality=final_tests,
        risk_score=risk_score,
        owner_approval=effective_owner_approval,
        verdict=verdict,
        mutation_status=mut_status,
        rollback_safety_checked=rollback_safety_checked,
        edited_existing_tests_audited=audited_tests,
        dual_review_required=dual_review_required,
        second_reviewer_verdict=second_reviewer_verdict,
    )
