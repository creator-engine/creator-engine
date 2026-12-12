"""Phase 1 Live E2E & Invariant Tests for ce4_engine (NO mock-only gates)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys

import pytest

from ce4_core.launch_invariants import LaunchInvariantViolation
from ce4_engine.approval_ed25519 import (
    ApprovalVerificationError,
    generate_ed25519_keypair,
    make_statement,
    sign_approval_dsse,
    verify_approval_dsse,
)
from ce4_engine.ce4_cell import CE4Cell, main as ce4_cli_main
from ce4_engine.critic_gate import AxisResult, evaluate_disprove_done_gate
from ce4_engine.elephant_renewal import build_elephant_renewal
from ce4_engine.guarded_paths import classify_change_from_base_sha, validate_deploy_contracts
from ce4_engine.mutation_verifier import (
    MutationVerificationError,
    PlantedMutation,
    run_planted_bug_mutations,
)
from ce4_engine.plan_contract import (
    MilestoneApproval,
    PlanArtifact,
    requires_human_plan_approval,
)
from ce4_engine.profile_a_runner import (
    ApiTurnResponse,
    ProfileABudgetExceeded,
    ProfileASession,
    ProfileATransportError,
)
from ce4_engine.prover import is_test_only_commit, run_behavioral_prover
from ce4_engine.state_store import (
    BotHopBreakerTripped,
    FileOverlapError,
    StateStore,
    StateTransitionError,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_sample_product_repo(tmp_path: Path) -> tuple[Path, str]:
    """Create a real local Git repo with guarded-paths.yaml, app code, and tests."""
    repo = tmp_path / "product-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "CE4 Test")
    _git(repo, "config", "user.email", "ce4@example.invalid")

    (repo / "guarded-paths.yaml").write_text(
        """version: 1
lanes:
  lane_0_fast_path:
    max_changed_files: 3
    max_diff_lines: 40
    allowed_globs: ["README.md", "docs/**/*.md"]
  lane_1_unguarded:
    plan_approval_mode: per_task
  lane_2_guarded:
    require_owner_approval: true
    require_dual_review_globs: ["auth/**", "migrations/**"]
guarded_globs:
  - "auth/**"
  - "migrations/**"
  - "guarded-paths.yaml"
  - ".github/**"
unguarded_exceptions:
  - "ce4-models.yaml"
""",
        encoding="utf-8",
    )
    (repo / "src").mkdir()
    (repo / "src" / "calc.py").write_text(
        "def add_positive(a: int, b: int) -> int:\n    if a < 0 or b < 0:\n        raise ValueError('negative')\n    return a + b\n",
        encoding="utf-8",
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(
        "import pytest\nfrom src.calc import add_positive\n\n"
        "def test_add_positive():\n    assert add_positive(2, 3) == 5\n\n"
        "def test_rejects_negative():\n    with pytest.raises(ValueError):\n        add_positive(-1, 2)\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial commit")
    base_sha = _git(repo, "rev-parse", "HEAD")
    return repo, base_sha


def test_live_e2e_plan_approve_run_planted_bug_critic_ed25519_ready(tmp_path: Path) -> None:
    """Full Phase 1 Live E2E: Plan -> Approve -> Run -> Real Worktree Prover & Mutation -> Critic -> Ed25519 -> Ready."""
    repo, base_sha = _init_sample_product_repo(tmp_path)
    _git(repo, "checkout", "-b", "feat/add-clamp")
    (repo / "src" / "calc.py").write_text(
        "def add_positive(a: int, b: int) -> int:\n"
        "    if a < 0 or b < 0:\n"
        "        raise ValueError('negative')\n"
        "    return a + b\n\n"
        "def clamp(val: int, lo: int, hi: int) -> int:\n"
        "    if val < lo:\n"
        "        return lo\n"
        "    if val > hi:\n"
        "        return hi\n"
        "    return val\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_calc.py").write_text(
        "import pytest\nfrom src.calc import add_positive, clamp\n\n"
        "def test_add_positive():\n    assert add_positive(2, 3) == 5\n\n"
        "def test_rejects_negative():\n    with pytest.raises(ValueError):\n        add_positive(-1, 2)\n\n"
        "def test_clamp_bounds():\n    assert clamp(-5, 0, 10) == 0\n    assert clamp(15, 0, 10) == 10\n    assert clamp(5, 0, 10) == 5\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "feat: add clamp helper")
    head_sha = _git(repo, "rev-parse", "HEAD")
    # Switch host checkout back to main so we prove Prover & Mutation run in detached head_sha worktree!
    _git(repo, "checkout", "main")

    priv_pem, pub_pem = generate_ed25519_keypair()
    cell = CE4Cell(repo_root=repo, db_path=tmp_path / "state.sqlite3", min_free_gb=0.01)

    plan = PlanArtifact(
        task_id="TSK-101",
        goal="Add clamp(val, lo, hi) helper and boundary tests in src/calc.py",
        allowed_files=("src/calc.py", "tests/test_calc.py"),
        acceptance_criteria=("clamp enforces lower and upper bounds", "pytest passes with planted-bug kill"),
        test_commands=("pytest tests/test_calc.py -q",),
        blast_radius_summary="Adds a pure helper function in src/calc.py. Zero changes to auth or guarded paths.",
        recommended_pick="Approve plan and run Lane 1 autonomous cycle",
        allow_existing_test_edits=("tests/test_calc.py",),
    )

    t_ny = cell.submit_plan(
        task_id="TSK-101",
        title="Add clamp helper",
        repo="artiumgoltsman/product-repo",
        base_sha=base_sha,
        plan=plan,
        lane1_plan_approval="per_task",
    )
    assert t_ny["column_name"] == "needs_you"
    assert t_ny["needs_you_reason"] == "plan_ready_for_review"

    t_run = cell.approve_plan_and_start(
        "TSK-101",
        approved_by="artiumgoltsman",
        expected_plan_sha256=plan.plan_sha256,
    )
    assert t_run["column_name"] == "running"

    res = cell.evaluate_pr_gate(
        task_id="TSK-101",
        pr_number=42,
        head_sha=head_sha,
        builder_model="gemini-4-neon",
        critic_model="claude-fable-5-2",
        open_round1_blockers=0,
        bugs_and_security=AxisResult(status="PASS"),
        plan_match=AxisResult(status="PASS"),
        risk_score=2,
        mutations=[
            PlantedMutation(
                file_path="src/calc.py",
                line_number=8,
                original_snippet="return lo",
                mutated_snippet="return hi",
                rationale="Verify lower-bound clamp test catches inverted boundary return",
            )
        ],
        mutation_test_argv=[sys.executable, "-m", "pytest", "tests/test_calc.py", "-q"],
        private_key_pem=priv_pem,
        public_key_pem=pub_pem,
    )

    assert res.column == "ready"
    assert res.lane_decision.lane == "lane_1_unguarded"
    assert res.proof_bundle.status == "PASSED"
    assert res.review_card.verdict == "PASS"
    assert res.review_card.mutation_status == "KILLED"
    assert res.review_card.builder_family == "gemini"
    assert res.review_card.critic_family == "claude"
    assert res.dsse_envelope is not None
    assert cell.store.get_latest_dsse_attestation("TSK-101") is not None
    assert "TSK-101" in res.pr_body and head_sha[:12] in res.pr_body

    with pytest.raises(ApprovalVerificationError, match="exact-head invalidation"):
        verify_approval_dsse(
            res.dsse_envelope,
            public_key_pem=pub_pem,
            expected_repo="artiumgoltsman/product-repo",
            expected_pr_number=42,
            expected_head_sha="b" * 40,
            expected_base_sha=base_sha,
            mode="enforce",
        )


def test_guarded_paths_reads_only_base_sha_and_blocks_head_tampering(tmp_path: Path) -> None:
    repo, base_sha = _init_sample_product_repo(tmp_path)
    _git(repo, "checkout", "-b", "feat/sneaky-auth")
    (repo / "guarded-paths.yaml").write_text("version: 1\nguarded_globs: []\n", encoding="utf-8")
    (repo / "auth").mkdir()
    (repo / "auth" / "login.py").write_text("def allow_all(): return True\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "sneaky attempt")

    dec = classify_change_from_base_sha(
        repo_path=repo,
        base_sha=base_sha,
        changed_files=("guarded-paths.yaml", "auth/login.py"),
    )
    assert dec.lane == "lane_2_guarded"
    assert dec.owner_approval_required is True
    assert dec.dual_review_required is True
    assert "auth/login.py" in dec.guarded_hits
    assert "guarded-paths.yaml" in dec.guarded_hits


def test_planted_bug_catches_weak_test_as_survived(tmp_path: Path) -> None:
    repo, _base = _init_sample_product_repo(tmp_path)
    (repo / "src" / "weak.py").write_text("def f(x: int) -> int:\n    if x > 10:\n        return 99\n    return x\n", encoding="utf-8")
    (repo / "tests" / "test_weak.py").write_text("from src.weak import f\ndef test_only_small():\n    assert f(2) == 2\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "weak test")
    head = _git(repo, "rev-parse", "HEAD")

    report = run_planted_bug_mutations(
        repo_path=repo,
        head_sha=head,
        changed_files=("src/weak.py", "tests/test_weak.py"),
        mutations=[
            PlantedMutation(
                file_path="src/weak.py",
                line_number=3,
                original_snippet="return 99",
                mutated_snippet="return -999",
                rationale="Check if x > 10 branch is actually tested",
            )
        ],
        test_argv=[sys.executable, "-m", "pytest", "tests/test_weak.py", "-q"],
    )
    assert report.overall_status == "SURVIVED"

    with pytest.raises(MutationVerificationError, match="1..3"):
        run_planted_bug_mutations(
            repo_path=repo, head_sha=head, changed_files=("src/weak.py",), mutations=[], test_argv=["true"]
        )


def test_state_store_overlap_bot_hop_alerts_and_owner_invalidation(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "ce4.sqlite3")
    store.create_task(task_id="T1", title="Task 1", repo="o/r", claimed_files=["src/a.py", "src/b.py"])
    store.create_task(task_id="T2", title="Task 2", repo="o/r", claimed_files=["src/b.py", "src/c.py"])

    store.transition("T1", "running")
    with pytest.raises(FileOverlapError, match="src/b.py"):
        store.transition("T2", "running")

    with pytest.raises(StateTransitionError):
        store.transition("T1", "needs_you", needs_you_reason="random_reason")

    # Cannot approve unpushed future SHA
    with pytest.raises(StateTransitionError, match="cannot approve"):
        store.record_owner_approval("T1", "a" * 40)

    store.record_head_push("T1", "a" * 40, pr_number=10)
    store.record_owner_approval("T1", "a" * 40)
    assert store.get_task("T1")["owner_approved_head_sha"] == "a" * 40
    store.transition("T1", "ready")
    # New push invalidates owner approval AND demotes ready -> running!
    updated = store.record_head_push("T1", "b" * 40)
    assert updated["owner_approved_head_sha"] is None
    assert updated["column_name"] == "running"

    for _ in range(2):
        store.record_bot_hop("T1", max_hops=2)
    with pytest.raises(BotHopBreakerTripped):
        store.record_bot_hop("T1", max_hops=2)

    store2 = StateStore(tmp_path / "ce4.sqlite3")
    pending = store2.pending_alerts()
    assert len(pending) == 1 and pending[0]["level"] == "critical"
    store2.mark_alert_delivered(pending[0]["id"])
    assert store2.pending_alerts() == []


def test_lane1_plan_approval_per_task_vs_per_milestone() -> None:
    plan = PlanArtifact(
        task_id="T-M1",
        goal="Implement feature under approved milestone",
        allowed_files=("src/mod.py",),
        acceptance_criteria=("unit tests pass cleanly",),
        test_commands=("pytest tests/test_mod.py",),
        blast_radius_summary="Scoped to src/mod.py only.",
        recommended_pick="Auto-run under milestone approval",
        milestone_id="M-2026-12",
    )
    milestone = MilestoneApproval(
        milestone_id="M-2026-12",
        approved_by="artiumgoltsman",
        allowed_task_ids=("T-M1", "T-M2"),
        allowed_globs=("src/**",),
    )
    assert requires_human_plan_approval(lane="lane_1_unguarded", plan=plan, lane1_plan_approval="per_task") is True
    assert (
        requires_human_plan_approval(
            lane="lane_1_unguarded",
            plan=plan,
            lane1_plan_approval="per_milestone",
            approved_milestone=milestone,
        )
        is False
    )
    # Scope escape outside milestone.allowed_globs STILL requires human approval!
    docs_milestone = MilestoneApproval(
        milestone_id="M-2026-12",
        approved_by="artiumgoltsman",
        allowed_task_ids=("T-M1",),
        allowed_globs=("docs/**",),
    )
    assert (
        requires_human_plan_approval(
            lane="lane_1_unguarded",
            plan=plan,
            lane1_plan_approval="per_milestone",
            approved_milestone=docs_milestone,
        )
        is True
    )
    assert (
        requires_human_plan_approval(
            lane="lane_2_guarded",
            plan=plan,
            lane1_plan_approval="per_milestone",
            approved_milestone=milestone,
        )
        is True
    )


def test_critic_rules_migrations_edited_tests_cross_family_and_contradiction_lock() -> None:
    plan = PlanArtifact(
        task_id="T-CRIT",
        goal="Run schema migration safely",
        allowed_files=("migrations/001.sql", "tests/test_auth.py"),
        acceptance_criteria=("migration is backward compatible",),
        test_commands=("pytest",),
        blast_radius_summary="Touches DB migration 001.sql.",
        recommended_pick="Review migration rollback safety",
    )

    with pytest.raises(LaunchInvariantViolation, match="cross-family"):
        evaluate_disprove_done_gate(
            task_id="T-CRIT",
            head_sha="a" * 40,
            cycle=1,
            open_round1_blockers=0,
            builder_model="gemini-4-neon",
            critic_model="gemini-4-carbon",
            plan=plan,
            changed_files=("migrations/001.sql",),
            bugs_and_security=AxisResult(status="PASS"),
            plan_match=AxisResult(status="PASS"),
            mutation_report=None,
            risk_score=3,
            is_lane0=True,
        )

    card = evaluate_disprove_done_gate(
        task_id="T-CRIT",
        head_sha="a" * 40,
        cycle=1,
        open_round1_blockers=0,
        builder_model="gemini-4-neon",
        critic_model="claude-fable-5-2",
        plan=plan,
        changed_files=("migrations/001.sql", "tests/test_auth.py"),
        edited_or_deleted_existing_tests=("tests/test_auth.py",),
        bugs_and_security=AxisResult(status="PASS"),
        plan_match=AxisResult(status="PASS"),
        mutation_report=None,
        risk_score=4,
        rollback_safety_checked=False,
        is_lane0=True,
    )
    assert card.verdict == "CHANGES_REQUESTED"
    assert card.bugs_and_security.status == "FAIL"
    assert card.test_quality.status == "FAIL"

    blocked = evaluate_disprove_done_gate(
        task_id="T-CRIT",
        head_sha="a" * 40,
        cycle=1,
        open_round1_blockers=0,
        builder_model="gemini-4-neon",
        critic_model="claude-fable-5-2",
        plan=plan,
        changed_files=("migrations/001.sql",),
        bugs_and_security=AxisResult(status="PASS"),
        plan_match=AxisResult(status="PASS"),
        mutation_report=None,
        risk_score=5,
        owner_approval="required",
        rollback_safety_checked=True,
        is_lane0=True,
    )
    assert blocked.verdict == "BLOCKED"


def test_prover_skips_test_only_commits_and_never_skips_conftest(tmp_path: Path) -> None:
    assert is_test_only_commit(["tests/unit/test_a.py", "src/foo.test.ts"]) is True
    assert is_test_only_commit(["tests/conftest.py"]) is False
    assert is_test_only_commit(["tests/fixtures/sample.txt"]) is False
    assert is_test_only_commit(["tests/unit/test_a.py", "src/foo.py"]) is False
    bundle = run_behavioral_prover(
        task_id="T-SKIP",
        head_sha="c" * 40,
        changed_files=("tests/unit/test_a.py",),
        proof_commands=[],
        repo_path=tmp_path,
    )
    assert bundle.status == "SKIPPED_TEST_ONLY"


def test_profile_a_first_class_budget_retry_and_no_silent_failover() -> None:
    # Default explicit_owner_opt_in is False -> fails closed on C -> A!
    with pytest.raises(LaunchInvariantViolation, match="silent failover"):
        ProfileASession(
            task_id="T-PA0",
            model="claude-fable-5-2",
            budget_usd=Decimal("1.00"),
            source_profile="C",
        )

    sess = ProfileASession(task_id="T-PA1", model="claude-fable-5-2", budget_usd=Decimal("1.00"))
    responses = iter(
        [
            ApiTurnResponse(status_code=429, body={"err": "rate"}, cost_usd=Decimal("0.00")),
            ApiTurnResponse(status_code=503, body={"err": "down"}, cost_usd=Decimal("0.00")),
            ApiTurnResponse(status_code=200, body={"ok": True}, cost_usd=Decimal("0.40")),
        ]
    )
    out = sess.call_turn(lambda _attempt: next(responses))
    assert out.status_code == 200 and sess.attempts == 3 and sess.spent_usd == Decimal("0.40")

    sess_401 = ProfileASession(task_id="T-PA2", model="claude-fable-5-2", budget_usd=Decimal("1.00"))
    with pytest.raises(ProfileATransportError) as exc:
        sess_401.call_turn(lambda _a: ApiTurnResponse(status_code=401, body={}, cost_usd=Decimal("0")))
    assert exc.value.status_code == 401 and sess_401.attempts == 1

    with pytest.raises(ProfileABudgetExceeded):
        sess.call_turn(lambda _a: ApiTurnResponse(status_code=200, body={}, cost_usd=Decimal("0.70")))


def test_ed25519_wall_modes_and_expiry() -> None:
    priv, pub = generate_ed25519_keypair()
    now = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
    stmt = make_statement(
        repo="o/r",
        pr_number=1,
        head_sha="a" * 40,
        base_sha="b" * 40,
        lane="lane_1_unguarded",
        plan_sha256="c" * 64,
        critic_verdict="PASS",
        mutation_status="KILLED",
        owner_approval_required=False,
        ttl_seconds=60,
        now=now,
    )
    env = sign_approval_dsse(stmt, private_key_pem=priv)
    ok, reason, _ = verify_approval_dsse(
        env,
        public_key_pem=pub,
        expected_repo="o/r",
        expected_pr_number=1,
        expected_head_sha="a" * 40,
        expected_base_sha="b" * 40,
        expected_lane="lane_1_unguarded",
        mode="enforce",
        now=now + timedelta(seconds=30),
    )
    assert ok and reason == "verified"

    with pytest.raises(ApprovalVerificationError, match="expired"):
        verify_approval_dsse(
            env,
            public_key_pem=pub,
            expected_repo="o/r",
            expected_pr_number=1,
            expected_head_sha="a" * 40,
            expected_base_sha="b" * 40,
            mode="enforce",
            now=now + timedelta(seconds=120),
        )
    ok_warn, reason_warn, _ = verify_approval_dsse(
        env,
        public_key_pem=pub,
        expected_repo="o/r",
        expected_pr_number=1,
        expected_head_sha="a" * 40,
        expected_base_sha="b" * 40,
        mode="warn",
        now=now + timedelta(seconds=120),
    )
    assert ok_warn is False and reason_warn.startswith("warn:")


def test_elephant_renewal_deploy_contracts_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, _ = _init_sample_product_repo(tmp_path)
    host_state = tmp_path / "host-broker-state"
    host_state.mkdir()
    (host_state / "ports.json").write_text(json.dumps({"ui": 8410}), encoding="utf-8")

    pkt = build_elephant_renewal(
        repo_root=repo,
        host_state_dir=host_state,
        pm_notes=["Remember to check PR #7"],
        forge_read_prs=lambda: [{"number": 7, "state": "open"}],
        cold_transcript_text="# Old PM session\nDone.",
    )
    d = pkt.to_dict()
    assert d["VERIFIED_HOST_FACTS"]["ports_status"] == "VERIFIED"
    assert d["VERIFIED_HOST_FACTS"]["ports"] == {"ui": 8410}
    assert d["VERIFIED_HOST_FACTS"]["prs_status"] == "VERIFIED"
    assert d["VERIFIED_HOST_FACTS"]["open_prs"] == [{"number": 7, "state": "open"}]
    assert d["UNVERIFIED_PM_NOTE"] == ["Remember to check PR #7"]
    assert pkt.archived_transcript_path and Path(pkt.archived_transcript_path).is_file()

    # Missing forge_read_prs is explicitly reported as UNAVAILABLE (never faked as verified empty!)
    pkt_no_forge = build_elephant_renewal(repo_root=repo, host_state_dir=host_state)
    assert pkt_no_forge.prs_status == "UNAVAILABLE"

    dc = repo / "deploy-contracts.yaml"
    dc.write_text(
        "contracts:\n  - service: api\n    app_repo: o/app\n    ops_repo: o/ops\n    healthcheck_path: /healthz\n    rollback_compatible: true\n",
        encoding="utf-8",
    )
    assert validate_deploy_contracts(dc)["contracts"][0]["service"] == "api"

    db = tmp_path / "cli.sqlite3"
    assert ce4_cli_main(["--repo", str(repo), "--db", str(db), "init"]) == 0
    assert ce4_cli_main(["--repo", str(repo), "--db", str(db), "task", "T-CLI", "--title", "CLI Smoke"]) == 0
    assert ce4_cli_main(["--repo", str(repo), "--db", str(db), "status"]) == 0
    captured = capsys.readouterr().out
    assert "T-CLI" in captured
