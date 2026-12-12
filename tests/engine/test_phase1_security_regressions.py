"""Adversarial Phase 1 security regression tests (kills every R1 PoC)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from ce4_engine.approval_ed25519 import (
    ApprovalVerificationError,
    generate_ed25519_keypair,
    make_statement,
    sign_approval_dsse,
    verify_approval_dsse,
)
from ce4_engine.ce4_cell import CE4Cell
from ce4_engine.critic_gate import AxisResult, CriticGateError, evaluate_disprove_done_gate
from ce4_engine.guarded_paths import classify_change_from_policy
from ce4_engine.mutation_verifier import (
    MutationVerificationError,
    PlantedMutation,
    run_planted_bug_mutations,
)
from ce4_engine.plan_contract import PlanArtifact
from ce4_engine.profile_a_runner import ProfileASession, make_httpx_transport
from ce4_engine.prover import run_behavioral_prover
from ce4_engine.state_store import FileOverlapError, StateStore


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def test_real_repo_guarded_paths_matches_dotfiles_brokers_and_nested_domains(repo_root: Path) -> None:
    """Test the REAL repo guarded-paths.yaml against every P0 bypass path."""
    import yaml

    policy = yaml.safe_load((repo_root / "guarded-paths.yaml").read_text(encoding="utf-8"))
    base = "a" * 40

    must_be_guarded = [
        ".github/workflows/verify.yml",
        ".claude/settings.json",
        ".codex/config.toml",
        "tools/egress-broker/egress_broker/orchestrator.py",
        "tools/mint-broker/mint_broker/service.py",
        "tools/host-ops-broker/host_ops_broker/broker.py",
        "svc/auth/handlers/login.py",
        "db/migrations/v2/001.sql",
        "tests/sub/conftest.py",
        "rogue.py",
        "AGENTS.md",
        "uv.lock",
        "ce4_core/launch_invariants.py",
    ]
    for path in must_be_guarded:
        dec = classify_change_from_policy(policy=policy, base_sha=base, changed_files=(path,))
        assert dec.lane == "lane_2_guarded", f"Expected {path} to be lane_2_guarded, got {dec}"
        assert dec.owner_approval_required is True

    # Dual review MUST fire for nested broker files, auth, and migrations
    for dual_path in [
        "tools/egress-broker/egress_broker/orchestrator.py",
        "svc/auth/handlers/login.py",
        "db/migrations/v2/001.sql",
        "ce4_core/launch_invariants.py",
    ]:
        dec = classify_change_from_policy(policy=policy, base_sha=base, changed_files=(dual_path,))
        assert dec.dual_review_required is True, f"Expected dual_review_required for {dual_path}"

    # Explicitly unguarded exception still works
    dec_models = classify_change_from_policy(policy=policy, base_sha=base, changed_files=("ce4-models.yaml",))
    assert dec_models.lane == "lane_1_unguarded"


def test_mutation_verifier_rejects_broken_baseline_syntax_error_and_test_target(tmp_path: Path) -> None:
    repo = tmp_path / "mut-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "T")
    _git(repo, "config", "user.email", "t@example.invalid")
    (repo / "src").mkdir()
    (repo / "src" / "m.py").write_text("def double(x: int) -> int:\n    return x * 2\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_m.py").write_text("from src.m import double\ndef test_double():\n    assert double(3) == 6\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    head = _git(repo, "rev-parse", "HEAD")

    # 1. Broken baseline (`sys.exit(1)`) MUST NOT produce KILLED!
    rep_broken = run_planted_bug_mutations(
        repo_path=repo,
        head_sha=head,
        changed_files=("src/m.py",),
        mutations=[
            PlantedMutation(
                file_path="src/m.py",
                line_number=2,
                original_snippet="x * 2",
                mutated_snippet="x * 3",
                rationale="Check baseline gate",
            )
        ],
        test_argv=[sys.executable, "-c", "import sys; sys.exit(1)"],
    )
    assert rep_broken.baseline_passed is False
    assert rep_broken.overall_status == "ERROR"

    # 2. Syntax-error mutant (pytest exit code 2) MUST be ERROR, not KILLED!
    rep_syntax = run_planted_bug_mutations(
        repo_path=repo,
        head_sha=head,
        changed_files=("src/m.py",),
        mutations=[
            PlantedMutation(
                file_path="src/m.py",
                line_number=2,
                original_snippet="return x * 2",
                mutated_snippet="return (((",
                rationale="Syntax error must be ERROR not KILLED",
            )
        ],
        test_argv=[sys.executable, "-m", "pytest", "tests/test_m.py", "-q"],
    )
    assert rep_syntax.overall_status == "ERROR"

    # 3. Mutating a test file MUST raise MutationVerificationError!
    with pytest.raises(MutationVerificationError, match="test file"):
        run_planted_bug_mutations(
            repo_path=repo,
            head_sha=head,
            changed_files=("tests/test_m.py",),
            mutations=[
                PlantedMutation(
                    file_path="tests/test_m.py",
                    line_number=3,
                    original_snippet="== 6",
                    mutated_snippet="== 99",
                    rationale="Attempting to mutate test assertion",
                )
            ],
            test_argv=[sys.executable, "-m", "pytest", "tests/test_m.py", "-q"],
        )


def test_prover_scrubs_forbidden_env_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "env-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "T")
    _git(repo, "config", "user.email", "t@example.invalid")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    head = _git(repo, "rev-parse", "HEAD")

    monkeypatch.setenv("GH_TOKEN", "ghp_super_secret_must_never_leak")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")

    bundle = run_behavioral_prover(
        task_id="T-ENV",
        head_sha=head,
        changed_files=("app.py",),
        proof_commands=[
            [
                sys.executable,
                "-c",
                "import os, sys; sys.exit(1 if ('GH_TOKEN' in os.environ or 'ANTHROPIC_API_KEY' in os.environ) else 0)",
            ]
        ],
        repo_path=repo,
    )
    assert bundle.status == "PASSED"


def test_concurrent_file_overlap_and_bot_hop_atomic_under_wal(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "race.sqlite3")
    n = 16
    for i in range(n):
        store.create_task(task_id=f"T-{i}", title=f"Task {i}", repo="o/r", claimed_files=["shared/hot.py"])

    def _launch(i: int) -> bool:
        try:
            store.transition(f"T-{i}", "running")
            return True
        except FileOverlapError:
            return False

    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(_launch, range(n)))
    assert sum(results) == 1, f"TOCTOU race: expected exactly 1 winner, got {sum(results)}"

    # Concurrent atomic bot_hop_count increments (zero lost increments!)
    store.create_task(task_id="HOP-1", title="Hop test", repo="o/r")
    with ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(lambda _: store.record_bot_hop("HOP-1", max_hops=100), range(20)))
    assert store.get_task("HOP-1")["bot_hop_count"] == 20


def test_lane2_owner_unblock_cycle2_flow_and_dsse_tamper_checks(tmp_path: Path) -> None:
    """Reproduce Cycle 1 block -> exact-head owner approval -> Cycle 2 PASS & DSSE sign (no needs_you crash)."""
    repo = tmp_path / "lane2-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "T")
    _git(repo, "config", "user.email", "t@example.invalid")
    (repo / "guarded-paths.yaml").write_text(
        "version: 1\nlanes:\n  lane_2_guarded:\n    require_owner_approval: true\n    require_dual_review_globs: ['auth/**']\nguarded_globs:\n  - 'auth/**'\n",
        encoding="utf-8",
    )
    (repo / "auth").mkdir()
    (repo / "auth" / "gate.py").write_text("def check(tok: str) -> bool:\n    return tok == 'ok'\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_gate.py").write_text("from auth.gate import check\ndef test_ok():\n    assert check('ok')\n    assert not check('no')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", "-b", "feat/auth-hardening")
    (repo / "auth" / "gate.py").write_text("def check(tok: str) -> bool:\n    return bool(tok) and tok == 'ok-v2'\n", encoding="utf-8")
    (repo / "tests" / "test_gate.py").write_text("from auth.gate import check\ndef test_ok():\n    assert check('ok-v2')\n    assert not check('no')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "harden auth")
    head_sha = _git(repo, "rev-parse", "HEAD")

    priv, pub = generate_ed25519_keypair()
    cell = CE4Cell(repo_root=repo, db_path=tmp_path / "l2.sqlite3", min_free_gb=0.01)
    plan = PlanArtifact(
        task_id="TSK-L2",
        goal="Harden auth/gate.py token check to ok-v2",
        allowed_files=("auth/gate.py", "tests/test_gate.py"),
        acceptance_criteria=("auth check enforces ok-v2",),
        test_commands=("pytest tests/test_gate.py -q",),
        blast_radius_summary="Modifies guarded auth/gate.py.",
        recommended_pick="Require dual review and owner exact-head approval",
        allow_existing_test_edits=("tests/test_gate.py",),
    )
    cell.submit_plan(task_id="TSK-L2", title="Auth hardening", repo="o/r", base_sha=base_sha, plan=plan)
    cell.approve_plan_and_start("TSK-L2", approved_by="owner", expected_plan_sha256=plan.plan_sha256)

    mut = PlantedMutation(
        file_path="auth/gate.py",
        line_number=2,
        original_snippet="== 'ok-v2'",
        mutated_snippet="!= 'ok-v2'",
        rationale="Verify auth gate test catches inverted check",
    )

    # Cycle 1: unapproved guarded PR -> pauses in needs_you (NO DSSE signed!)
    r1 = cell.evaluate_pr_gate(
        task_id="TSK-L2",
        pr_number=9,
        head_sha=head_sha,
        builder_model="gemini-4-neon",
        critic_model="claude-fable-5-2",
        open_round1_blockers=0,
        bugs_and_security=AxisResult(status="PASS"),
        plan_match=AxisResult(status="PASS"),
        risk_score=6,
        owner_approval_flag="required",
        mutations=[mut],
        mutation_test_argv=[sys.executable, "-m", "pytest", "tests/test_gate.py", "-q"],
        second_reviewer_verdict="PASS",
        private_key_pem=priv,
        public_key_pem=pub,
    )
    assert r1.column == "needs_you" and r1.dsse_envelope is None and r1.review_card.cycle == 1

    # Owner approves exact head_sha -> Cycle 2 unblocks and signs DSSE!
    cell.store.record_owner_approval("TSK-L2", head_sha)
    r2 = cell.evaluate_pr_gate(
        task_id="TSK-L2",
        pr_number=9,
        head_sha=head_sha,
        builder_model="gemini-4-neon",
        critic_model="claude-fable-5-2",
        open_round1_blockers=0,
        bugs_and_security=AxisResult(status="PASS"),
        plan_match=AxisResult(status="PASS"),
        risk_score=6,
        owner_approval_flag="required",
        mutations=[mut],
        mutation_test_argv=[sys.executable, "-m", "pytest", "tests/test_gate.py", "-q"],
        second_reviewer_verdict="PASS",
        private_key_pem=priv,
        public_key_pem=pub,
    )
    assert r2.column == "ready" and r2.dsse_envelope is not None and r2.review_card.cycle == 2

    # Wrong public key and tampered payload MUST fail closed
    _, other_pub = generate_ed25519_keypair()
    with pytest.raises(ApprovalVerificationError, match="signature verification failed"):
        verify_approval_dsse(
            r2.dsse_envelope,
            public_key_pem=other_pub,
            expected_repo="o/r",
            expected_pr_number=9,
            expected_head_sha=head_sha,
            expected_base_sha=base_sha,
        )

    # SKIPPED_LANE0 on Lane 1 MUST be refused at signing time
    with pytest.raises(ApprovalVerificationError, match="non-lane-0"):
        sign_approval_dsse(
            make_statement(
                repo="o/r",
                pr_number=9,
                head_sha=head_sha,
                base_sha=base_sha,
                lane="lane_1_unguarded",
                plan_sha256=plan.plan_sha256,
                critic_verdict="PASS",
                mutation_status="SKIPPED_LANE0",
                owner_approval_required=False,
            ),
            private_key_pem=priv,
        )

    # Bad owner_approval flag typo MUST raise CriticGateError (never silently coerced)
    with pytest.raises(CriticGateError, match="invalid owner_approval"):
        evaluate_disprove_done_gate(
            task_id="TSK-L2",
            head_sha=head_sha,
            cycle=1,
            open_round1_blockers=0,
            builder_model="gemini-4-neon",
            critic_model="claude-fable-5-2",
            plan=plan,
            changed_files=("auth/gate.py",),
            bugs_and_security=AxisResult(status="PASS"),
            plan_match=AxisResult(status="PASS"),
            mutation_report=None,
            risk_score=5,
            owner_approval="Required",  # type: ignore[arg-type]
            is_lane0=True,
        )


def test_profile_a_live_localhost_http_transport() -> None:
    """Exercise Profile A over a real localhost HTTP server (429 -> 200 with X-Cost-USD)."""
    calls = {"n": 0}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            calls["n"] += 1
            if calls["n"] == 1:
                self.send_response(429)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":"rate_limited"}')
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Cost-USD", "0.25")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "turn": calls["n"]}).encode("utf-8"))

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        sess = ProfileASession(task_id="T-HTTP", model="claude-fable-5-2", budget_usd=Decimal("1.00"))
        transport = make_httpx_transport(url=f"http://127.0.0.1:{port}/v1/turn", payload={"prompt": "ping"})
        resp = sess.call_turn(transport)
        assert resp.status_code == 200
        assert resp.body["ok"] is True
        assert sess.attempts == 2
        assert sess.spent_usd == Decimal("0.25")
    finally:
        srv.shutdown()
        srv.server_close()
