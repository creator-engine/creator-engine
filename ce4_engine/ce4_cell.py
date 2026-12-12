"""Unified CE4 Lean Cell Engine & CLI (`ce4 init|task|plan|run|review|renew|status`).

Hardened against caller-spoofed gate facts:
- `submit_plan` validates `plan.task_id == task_id` and pre-review BEFORE creating DB rows (no orphan tasks).
- `approve_plan_and_start` pins `expected_plan_sha256` so only the exact reviewed plan is approved.
- `evaluate_pr_gate` NEVER accepts caller-asserted `changed_files`, `diff_lines`,
  `edited_or_deleted_existing_tests`, or unpinned `base_sha`: it derives ALL diff facts directly
  from `git diff <stored_task_base_sha>..<head_sha>`!
- Executes `plan.test_commands` (plus optional proof commands) inside a detached `head_sha` worktree.
- Derives `cycle = task["review_cycle"] + 1` monotonically from SQLite WAL, checks `record_bot_hop`,
  handles Cycle 2 cleanly without crashing, persists DSSE attestation, and supports exact-head owner unblock.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import shlex
import sys
from typing import Any

from ce4_core import disk_headroom
from ce4_engine._paths import require_hex40_sha
from ce4_engine.approval_ed25519 import (
    ApprovalStatement,
    make_statement,
    sign_approval_dsse,
    verify_approval_dsse,
)
from ce4_engine.critic_gate import (
    AxisResult,
    CriticVerdict,
    OwnerApprovalFlag,
    ReviewCard,
    evaluate_disprove_done_gate,
)
from ce4_engine.elephant_renewal import build_elephant_renewal
from ce4_engine.guarded_paths import (
    GuardedPolicyError,
    LaneDecision,
    classify_change_from_base_sha,
    compute_git_diff_facts,
)
from ce4_engine.mutation_verifier import MutationReport, PlantedMutation, run_planted_bug_mutations
from ce4_engine.plan_contract import (
    Lane1ApprovalMode,
    MilestoneApproval,
    PlanArtifact,
    requires_human_plan_approval,
)
from ce4_engine.prover import ProofBundle, run_behavioral_prover
from ce4_engine.state_store import StateStore


@dataclass(frozen=True)
class GateEvaluationResult:
    task_id: str
    head_sha: str
    lane_decision: LaneDecision
    proof_bundle: ProofBundle
    review_card: ReviewCard
    dsse_envelope: dict[str, Any] | None
    pr_body: str
    column: str


def _parse_plan_test_commands(commands: tuple[str, ...]) -> list[list[str]]:
    parsed: list[list[str]] = []
    for cmd in commands:
        tokens = shlex.split(cmd)
        if not tokens:
            continue
        # Normalize python/pytest invocations to current interpreter when bare `python3` or `pytest` is used
        if tokens[0] in {"python", "python3"}:
            tokens[0] = sys.executable
        elif tokens[0] == "pytest":
            tokens = [sys.executable, "-m", "pytest", *tokens[1:]]
        parsed.append(tokens)
    return parsed


def render_pr_body(
    *,
    task_id: str,
    head_sha: str,
    plan: PlanArtifact,
    lane_decision: LaneDecision,
    proof_bundle: ProofBundle,
    review_card: ReviewCard,
) -> str:
    """Render an up-to-date PR body refreshed on every fix/review cycle (Blueprint §7.1)."""
    return "\n".join(
        [
            f"## CE4 Task `{task_id}` (head `{head_sha[:12]}` | cycle `{review_card.cycle}`)",
            "",
            f"- **Lane:** `{lane_decision.lane}` (host-evaluated from `base_sha={lane_decision.base_sha[:12]}`)",
            f"- **Plan SHA-256:** `{plan.plan_sha256}`",
            f"- **Blast Radius:** {plan.blast_radius_summary}",
            f"- **Prover:** `{proof_bundle.status}` ({proof_bundle.reason})",
            f"- **Disprove-Done Critic (`{review_card.critic_model}` vs `{review_card.builder_model}`):** "
            f"`{review_card.verdict}` | Risk `{review_card.risk_score}/10` | "
            f"Bugs/Sec `{review_card.bugs_and_security.status}` | "
            f"Plan `{review_card.plan_match.status}` | "
            f"Test/Planted-Bug `{review_card.test_quality.status}` (`{review_card.mutation_status}`)",
            f"- **Owner Approval Required:** `{lane_decision.owner_approval_required}`",
        ]
    )


class CE4Cell:
    """Host-owned deterministic blueprint cell orchestrator."""

    def __init__(self, *, repo_root: str | Path, db_path: str | Path | None = None, min_free_gb: float = 2.0) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.db_path = Path(db_path) if db_path is not None else (self.repo_root / ".ce4" / "state" / "ce4.sqlite3")
        self.min_free_gb = min_free_gb
        self.store = StateStore(self.db_path)

    def submit_plan(
        self,
        *,
        task_id: str,
        title: str,
        repo: str,
        base_sha: str,
        plan: PlanArtifact,
        lane1_plan_approval: Lane1ApprovalMode = "per_task",
        approved_milestone: MilestoneApproval | None = None,
    ) -> dict[str, Any]:
        """Validate plan & base_sha BEFORE creating task; route to `needs_you` or `running`."""
        if plan.task_id != task_id:
            raise ValueError(f"plan.task_id ({plan.task_id!r}) does not match task_id ({task_id!r})")
        pinned_base = require_hex40_sha(base_sha, label="base_sha")
        disk_headroom.check_headroom(self.repo_root, min_free_gb=self.min_free_gb)
        lane_dec = classify_change_from_base_sha(
            repo_path=self.repo_root,
            base_sha=pinned_base,
            changed_files=plan.allowed_files,
        )
        # Validate pre-review BEFORE mutating SQLite (prevents orphan tasks on PlanPreReviewError)
        needs_human = requires_human_plan_approval(
            lane=lane_dec.lane,
            plan=plan,
            lane1_plan_approval=lane1_plan_approval,
            approved_milestone=approved_milestone,
        )
        self.store.create_task(
            task_id=task_id,
            title=title,
            repo=repo,
            lane=lane_dec.lane,
            base_sha=pinned_base,
            claimed_files=plan.allowed_files,
        )
        self.store.save_plan(
            task_id=task_id,
            plan_sha256=plan.plan_sha256,
            payload=plan.model_dump(mode="json"),
            approved=not needs_human,
            approved_by=approved_milestone.approved_by
            if (not needs_human and approved_milestone)
            else ("lane0-auto" if not needs_human else None),
            milestone_id=plan.milestone_id,
        )
        if needs_human:
            return self.store.transition(
                task_id,
                "needs_you",
                needs_you_reason="plan_ready_for_review",
                needs_you_payload={
                    "plan_sha256": plan.plan_sha256,
                    "allowed_files": list(plan.allowed_files),
                    "blast_radius_summary": plan.blast_radius_summary,
                    "recommended_pick": plan.recommended_pick,
                    "lane": lane_dec.lane,
                },
            )
        return self.store.transition(task_id, "running", claimed_files=plan.allowed_files)

    def approve_plan_and_start(
        self,
        task_id: str,
        *,
        approved_by: str,
        expected_plan_sha256: str,
    ) -> dict[str, Any]:
        """Approve the EXACT plan SHA reviewed by the owner and transition task to running."""
        disk_headroom.check_headroom(self.repo_root, min_free_gb=self.min_free_gb)
        plan = self.store.get_latest_plan(task_id)
        if plan is None:
            raise KeyError(f"no plan registered for {task_id}")
        if plan["plan_sha256"] != expected_plan_sha256:
            raise ValueError(
                f"plan_sha256 mismatch: owner approved {expected_plan_sha256!r}, latest is {plan['plan_sha256']!r}"
            )
        self.store.approve_plan(expected_plan_sha256, approved_by=approved_by)
        return self.store.transition(task_id, "running", claimed_files=plan["payload"]["allowed_files"])

    def evaluate_pr_gate(
        self,
        *,
        task_id: str,
        pr_number: int,
        head_sha: str,
        builder_model: str,
        critic_model: str,
        open_round1_blockers: int,
        bugs_and_security: AxisResult,
        plan_match: AxisResult,
        risk_score: int,
        owner_approval_flag: OwnerApprovalFlag = "not_required",
        mutations: list[PlantedMutation] | tuple[PlantedMutation, ...] = (),
        mutation_test_argv: list[str] | tuple[str, ...] = (),
        extra_proof_commands: list[list[str]] | tuple[tuple[str, ...], ...] = (),
        rollback_safety_checked: bool = False,
        second_reviewer_verdict: CriticVerdict | None = None,
        private_key_pem: bytes,
        public_key_pem: bytes,
    ) -> GateEvaluationResult:
        """Host-derived PR Gate: derives ALL diff facts from git against stored task `base_sha`."""
        head = require_hex40_sha(head_sha, label="head_sha")
        task = self.store.get_task(task_id)
        if not task["base_sha"]:
            raise GuardedPolicyError(f"task {task_id} has no pinned base_sha")
        pinned_base = require_hex40_sha(str(task["base_sha"]), label="base_sha")

        plan_row = self.store.get_latest_plan(task_id)
        if plan_row is None or not plan_row["approved"]:
            raise ValueError(f"cannot evaluate PR gate without an approved plan for {task_id}")
        plan = PlanArtifact.model_validate(plan_row["payload"])

        # Enforce bot-to-bot hop breaker and derive monotonic cycle from SQLite SSOT
        self.store.record_bot_hop(task_id)
        task = self.store.record_head_push(task_id, head, pr_number=pr_number)
        next_cycle = int(task["review_cycle"]) + 1

        # 1. Host derives ALL diff facts directly from git (caller CANNOT spoof changed_files/diff_lines/tests!)
        diff_facts = compute_git_diff_facts(self.repo_root, base_sha=pinned_base, head_sha=head)

        # 2. Behavioral Prover executes plan.test_commands (+ extra proofs) inside detached head_sha worktree
        prover_cmds = _parse_plan_test_commands(plan.test_commands) + [list(c) for c in extra_proof_commands]
        proof_bundle = run_behavioral_prover(
            task_id=task_id,
            head_sha=head,
            changed_files=diff_facts.changed_files,
            proof_commands=prover_cmds,
            repo_path=self.repo_root,
        )
        self.store.save_proof_bundle(
            task_id=task_id,
            head_sha=head,
            status=proof_bundle.status,
            payload=proof_bundle.to_dict(),
        )

        # 3. Pre-classify from host-pinned base_sha guarded-paths.yaml
        pre_lane = classify_change_from_base_sha(
            repo_path=self.repo_root,
            base_sha=pinned_base,
            changed_files=diff_facts.changed_files,
            diff_lines=diff_facts.diff_lines,
            critic_owner_approval_required=(owner_approval_flag == "required"),
        )
        is_lane0 = pre_lane.lane == "lane_0_fast_path"

        # 4. Planted-Bug mechanical mutation proof (detached head_sha worktree, baseline-first!)
        mut_report: MutationReport | None = None
        if not is_lane0 and mutations and mutation_test_argv:
            mut_report = run_planted_bug_mutations(
                repo_path=self.repo_root,
                head_sha=head,
                changed_files=diff_facts.changed_files,
                mutations=mutations,
                test_argv=mutation_test_argv,
            )

        # 5. Disprove-Done Cross-Family Critic Gate (strict enum, monotonic cycle, git-derived edited tests)
        card = evaluate_disprove_done_gate(
            task_id=task_id,
            head_sha=head,
            cycle=next_cycle,
            open_round1_blockers=open_round1_blockers,
            builder_model=builder_model,
            critic_model=critic_model,
            plan=plan,
            changed_files=diff_facts.changed_files,
            edited_or_deleted_existing_tests=diff_facts.edited_or_deleted_existing_tests,
            bugs_and_security=bugs_and_security,
            plan_match=plan_match,
            mutation_report=mut_report,
            risk_score=risk_score,
            owner_approval=owner_approval_flag,
            owner_approved_head_sha=task["owner_approved_head_sha"],
            rollback_safety_checked=rollback_safety_checked,
            dual_review_required=pre_lane.dual_review_required,
            second_reviewer_verdict=second_reviewer_verdict,
            is_lane0=is_lane0,
        )
        self.store.save_review_card(
            task_id=task_id,
            head_sha=head,
            cycle=next_cycle,
            verdict=card.verdict,
            risk_score=card.risk_score,
            owner_approval=card.owner_approval,
            payload=card.model_dump(mode="json"),
        )

        # 6. Final Host base_sha Guarded Paths classification (with semantic critic escalation!)
        final_lane = classify_change_from_base_sha(
            repo_path=self.repo_root,
            base_sha=pinned_base,
            changed_files=diff_facts.changed_files,
            diff_lines=diff_facts.diff_lines,
            critic_owner_approval_required=(card.owner_approval == "required"),
        )

        pr_body = render_pr_body(
            task_id=task_id,
            head_sha=head,
            plan=plan,
            lane_decision=final_lane,
            proof_bundle=proof_bundle,
            review_card=card,
        )

        # 7. Sign & persist Ed25519/DSSE ONLY when Prover passed/skipped, Critic PASSED, and owner approved if guarded
        envelope: dict[str, Any] | None = None
        can_sign = (
            proof_bundle.status in {"PASSED", "SKIPPED_TEST_ONLY"}
            and card.verdict == "PASS"
            and (
                not final_lane.owner_approval_required
                or task["owner_approved_head_sha"] == head
            )
        )
        if can_sign:
            stmt: ApprovalStatement = make_statement(
                repo=task["repo"],
                pr_number=pr_number,
                head_sha=head,
                base_sha=pinned_base,
                lane=final_lane.lane,
                plan_sha256=plan.plan_sha256,
                critic_verdict=card.verdict,
                mutation_status=card.mutation_status,
                owner_approval_required=final_lane.owner_approval_required,
                owner_approved_head_sha=task["owner_approved_head_sha"],
                diff_sha256=diff_facts.diff_sha256,
                proof_sha256=proof_bundle.bundle_sha256,
            )
            envelope = sign_approval_dsse(stmt, private_key_pem=private_key_pem)
            verify_approval_dsse(
                envelope,
                public_key_pem=public_key_pem,
                expected_repo=task["repo"],
                expected_pr_number=pr_number,
                expected_head_sha=head,
                expected_base_sha=pinned_base,
                expected_lane=final_lane.lane,
                expected_diff_sha256=diff_facts.diff_sha256,
                mode="enforce",
            )
            self.store.save_dsse_attestation(task_id=task_id, head_sha=head, envelope=envelope)
            # Ensure task transitions cleanly from needs_you (if owner just unblocked) -> running -> ready
            cur_col = self.store.get_task(task_id)["column_name"]
            if cur_col == "needs_you":
                self.store.transition(task_id, "running")
            updated = self.store.transition(task_id, "ready")
        else:
            updated = self.store.transition(
                task_id,
                "needs_you",
                needs_you_reason="guarded_or_secret_or_decision",
                needs_you_payload={
                    "head_sha": head,
                    "cycle": next_cycle,
                    "lane": final_lane.lane,
                    "critic_verdict": card.verdict,
                    "risk_score": card.risk_score,
                    "reasons": list(final_lane.reasons),
                    "recommended_pick": (
                        "Approve guarded PR for exact head_sha"
                        if final_lane.owner_approval_required
                        else "Address critic findings and push fix commit"
                    ),
                },
            )

        return GateEvaluationResult(
            task_id=task_id,
            head_sha=head,
            lane_decision=final_lane,
            proof_bundle=proof_bundle,
            review_card=card,
            dsse_envelope=envelope,
            pr_body=pr_body,
            column=updated["column_name"],
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ce4", description="CE4 Lean Dark Factory CLI")
    parser.add_argument("--repo", default=".", help="Repository root path")
    parser.add_argument("--db", default=None, help="Path to SQLite WAL state DB")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="Initialize host SQLite WAL state store")
    sub.add_parser("status", help="Show 6-column board status as JSON")

    p_task = sub.add_parser("task", help="Create a new task in to_do")
    p_task.add_argument("task_id")
    p_task.add_argument("--title", required=True)
    p_task.add_argument("--repo-slug", default="artiumgoltsman/creator-engine")
    p_task.add_argument("--files", nargs="*", default=[])

    p_renew = sub.add_parser("renew", help="Generate host-verified Elephant PM renewal packet")
    p_renew.add_argument("--note", action="append", default=[])

    args = parser.parse_args(argv)
    cell = CE4Cell(repo_root=args.repo, db_path=args.db)

    if args.cmd == "init":
        print(json.dumps({"initialized": True, "db_path": str(cell.db_path)}))
        return 0
    if args.cmd == "status":
        tasks = cell.store.list_tasks()
        by_col: dict[str, list[dict[str, Any]]] = {
            c: [] for c in ("to_do", "needs_you", "running", "ready", "done", "canceled")
        }
        for t in tasks:
            by_col[t["column_name"]].append(t)
        print(json.dumps(by_col, indent=2))
        return 0
    if args.cmd == "task":
        created = cell.store.create_task(
            task_id=args.task_id,
            title=args.title,
            repo=args.repo_slug,
            claimed_files=args.files,
        )
        print(json.dumps(created, indent=2))
        return 0
    if args.cmd == "renew":
        pkt = build_elephant_renewal(repo_root=args.repo, pm_notes=args.note)
        print(json.dumps(pkt.to_dict(), indent=2))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
