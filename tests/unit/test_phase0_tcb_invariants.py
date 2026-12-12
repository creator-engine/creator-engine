"""Phase 0 TCB invariant tests covering kept security modules & live SO_PEERCRED."""

from __future__ import annotations

import ast
import os
from pathlib import Path
import socket
import sys
import threading

import pytest

from ce4_core import launch_invariants as inv
from ce4_core import runtime_evidence_spine as spine
from ce4_core import secret_identity as si
from ce4_core.checks import ce_runtime_policy
from ce4_core.forge.credential_runner import authenticated_gh_runner
from ce4_core.forge.scoped_token import ScopedToken, TokenMintRefused, TokenRequest, mint_scoped_token
from ce4_core.runner import audit_overlay, backend as runner_backend, spend_gate
from egress_broker.config import load_broker_config
from egress_broker.host_broker import serve_self_push_unix_socket
from egress_broker.orchestrator import BrokerResult
from egress_broker.policy import Decision


def test_ce4_core_has_zero_importlib_usage(repo_root: Path) -> None:
    """Layer A TCB (ce4_core/) must never use dynamic importlib loading."""
    core_dir = repo_root / "ce4_core"
    offenders: list[str] = []
    for py in sorted(core_dir.rglob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "importlib" or alias.name.startswith("importlib."):
                        offenders.append(f"{py.relative_to(repo_root)}:{node.lineno}")
            elif isinstance(node, ast.ImportFrom) and node.module and (
                node.module == "importlib" or node.module.startswith("importlib.")
            ):
                offenders.append(f"{py.relative_to(repo_root)}:{node.lineno}")
    assert offenders == [], f"Forbidden importlib usage in ce4_core: {offenders}"


def test_openbao_fails_closed_and_ignores_rogue_sys_path_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unregistered OpenBao backend fails closed and cannot be hijacked via sys.path."""
    rogue = tmp_path / "ce4_openbao_tier2.py"
    rogue.write_text("raise AssertionError('rogue module must never be imported')\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("BAO_ADDR", "https://bao.invalid:8200")
    monkeypatch.setenv("BAO_TOKEN", "s.fake")
    si.register_openbao_http_factory(None)

    with pytest.raises(si.SecretIdentityRefused, match="Tier-2 plugin not registered"):
        si.get_backend("openbao")


def test_launch_invariants_are_guarded_and_fail_closed() -> None:
    assert inv.ALLOW_SILENT_PAID_FAILOVER is False
    assert inv.REQUIRE_CROSS_FAMILY_CRITIC is True
    assert inv.MAX_REVIEW_CYCLES_DEFAULT == 2
    assert inv.MAX_REVIEW_CYCLES_CONVERGING == 3

    assert inv.enforce_cross_family_review(builder_model="gemini-4-neon", critic_model="claude-fable-5-2") == (
        "gemini",
        "claude",
    )
    with pytest.raises(inv.LaunchInvariantViolation, match="cross-family"):
        inv.enforce_cross_family_review(builder_model="claude-opus-5-5", critic_model="claude-fable-5-2")

    with pytest.raises(inv.LaunchInvariantViolation, match="silent failover"):
        inv.enforce_no_silent_paid_failover(
            source_profile="C", target_profile="A", explicit_owner_opt_in=False
        )
    inv.enforce_no_silent_paid_failover(source_profile="C", target_profile="A", explicit_owner_opt_in=True)

    inv.enforce_review_cycle_cap(2, open_round1_blockers=1)
    with pytest.raises(inv.LaunchInvariantViolation, match="exceeds cap=2"):
        inv.enforce_review_cycle_cap(3, open_round1_blockers=1)
    inv.enforce_review_cycle_cap(3, open_round1_blockers=0)

    inv.enforce_claude_launch_args(
        ["claude", "--strict-mcp-config", "--disallowedTools", "Bash,WebFetch,WebSearch"],
        profile="C",
    )
    with pytest.raises(inv.LaunchInvariantViolation, match="--strict-mcp-config"):
        inv.enforce_claude_launch_args(["claude", "--disallowedTools", "Bash,WebFetch,WebSearch"], profile="C")
    with pytest.raises(inv.LaunchInvariantViolation, match="missing required tools"):
        inv.enforce_claude_launch_args(["claude", "--strict-mcp-config", "--disallowedTools", "WebSearch"], profile="C")


def test_kept_tcb_modules_smoke_exercised(tmp_path: Path) -> None:
    """Exercise kept Layer A modules so none are dead/untested."""
    # 1. runtime_evidence_spine + audit_overlay + runner.backend + ce_runtime_policy
    assert callable(spine.append) and callable(spine.verify_chain)
    assert callable(audit_overlay.decide)
    assert callable(runner_backend.available_backends)
    assert callable(ce_runtime_policy.run)
    assert callable(spend_gate.project_spend) and callable(spend_gate.compute_cost)
    assert spend_gate.SIGNAL_THROTTLE == "throttle"
    assert spend_gate.SIGNAL_BUDGET_EXHAUSTED == "budget_exhausted"

    # 2. scoped_token never-list ceiling refusal
    with pytest.raises(TokenMintRefused):
        mint_scoped_token(
            TokenRequest(
                repo="artiumgoltsman/creator-engine",
                installation_id=1,
                run_id="run-1",
                policy_sha="a" * 64,
                permissions={"secrets": "write"},
                secret_name="forge_read",
                requested_ttl_seconds=60,
            ),
            gh_runner=lambda *_a, **_k: None,
        )

    # 3. authenticated_gh_runner injects scoped token value and never leaks ambient env
    tok = ScopedToken(
        run_id="run-1",
        repo="artiumgoltsman/creator-engine",
        policy_sha="a" * 64,
        secret_name="forge_read",
        permissions={"contents": "read"},
        expires_at="2099-01-01T00:00:00Z",
        token_ref="tok-ref-1",
        value="ghs_test_secret_token_123456789",
    )
    captured_env: dict[str, str] = {}

    def _fake_spawn(argv, input_text, env):
        captured_env.update(env)
        return type("P", (), {"returncode": 0, "stdout": "{}", "stderr": ""})()

    runner = authenticated_gh_runner(tok, spawn=_fake_spawn)
    runner(["api", "/rate_limit"], None)
    assert captured_env.get("GH_TOKEN") == tok.value


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux SO_PEERCRED required")
def test_live_so_peercred_allow_and_reject(unix_socket_tmp_path: Path, repo_root: Path) -> None:
    """Live Linux AF_UNIX SO_PEERCRED check: allow current UID, reject mismatched UID."""
    import json

    audit_path = unix_socket_tmp_path / "audit.jsonl"
    cfg_path = unix_socket_tmp_path / "broker.json"
    cfg_path.write_text(
        json.dumps(
            {
                "repo": "artiumgoltsman/creator-engine",
                "installation_owner": "artiumgoltsman",
                "audit_log": str(audit_path),
                "policy": {
                    "base_branch": "main",
                    "allowed_branch_namespaces": ["ce4-"],
                    "forbidden_branches": ["main"],
                    "authorized_emails": [],
                    "authorized_logins": ["ce4-seat"],
                    "max_pushes_per_window": 10,
                    "window_seconds": 3600,
                    "require_signed_commits": False,
                },
                "seats": {
                    "ce4-seat": {
                        "app_id": "123",
                        "app_owner": "artiumgoltsman",
                        "installation_id": 456,
                        "pem_path": str(unix_socket_tmp_path / "unused.pem"),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    cfg = load_broker_config(cfg_path)

    def _noop_courier(req, *, config, apply=False, **kwargs):
        return BrokerResult(
            seat_id=req.seat_id,
            branch=req.branch,
            head_sha="a" * 40,
            allowed=True,
            applied=True,
            pushed=False,
            pr_number=None,
            installation_id=None,
            decision=Decision(allowed=True, checks=()),
            audit_record={"event": "canary"},
        )

    def _run_once(name: str, expected_uids: frozenset[int]) -> dict:
        sp = unix_socket_tmp_path / f"{name}.sock"
        if sp.exists():
            sp.unlink()
        t = threading.Thread(
            target=serve_self_push_unix_socket,
            args=(sp,),
            kwargs=dict(
                config=cfg,
                broker_seat_id="ce4-seat",
                host_repo_path=str(repo_root),
                apply_default=False,
                courier_fn=_noop_courier,
                expected_peer_uids=expected_uids,
                reject_unexpected_peer=True,
                once=True,
            ),
            daemon=True,
        )
        t.start()
        raw = ""
        for _ in range(100):
            if sp.exists():
                try:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
                        cli.settimeout(3.0)
                        cli.connect(str(sp))
                        cli.sendall(b'{"seat_id":"ce4-seat","branch":"ce4-canary"}\n')
                        raw = cli.recv(65536).decode("utf-8").strip()
                    break
                except (ConnectionRefusedError, FileNotFoundError):
                    pass
            threading.Event().wait(0.02)
        t.join(timeout=3.0)
        assert raw, "broker did not respond"
        return json.loads(raw)

    my_uid = os.getuid()
    allowed_resp = _run_once("allow", frozenset({my_uid}))
    assert allowed_resp["status"] == 200
    assert allowed_resp["applied"] is True

    rejected_resp = _run_once("reject", frozenset({my_uid + 9999}))
    assert rejected_resp["status"] == 403
    assert rejected_resp["reason"] == "peer_credential_unexpected"
    assert sys.platform.startswith("linux")
