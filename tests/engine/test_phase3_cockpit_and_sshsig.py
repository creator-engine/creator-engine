"""Phase 3 Live & Security Regression Tests: sshsig Release Gate + Authenticated Loopback SSE Cockpit."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess

from fastapi.testclient import TestClient
import pytest

from ce4_engine.cockpit_api import (
    LoopbackOnlyError,
    create_cockpit_app,
    enforce_localhost_bind,
)
from ce4_engine.plan_contract import PlanArtifact
from ce4_engine.release_tag_verify import (
    ReleaseTagVerificationError,
    verify_signed_release_tag,
)
from ce4_engine.state_store import StateStore, StateTransitionError


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="OpenSSH ssh-keygen required")
def test_live_sshsig_blocks_shadow_ref_tag_replay_and_gpg_program_hijack(tmp_path: Path) -> None:
    """Live OpenSSH sshsig proof covering P0-1 (shadow ref), P1-1 (tag replay), P1-2 (gpg.ssh.program hijack)."""
    owner_key = tmp_path / "owner_ed25519"
    attacker_key = tmp_path / "attacker_ed25519"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(owner_key)], check=True)
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(attacker_key)], check=True)
    owner_pub = (tmp_path / "owner_ed25519.pub").read_text(encoding="utf-8").strip()
    attacker_pub = (tmp_path / "attacker_ed25519.pub").read_text(encoding="utf-8").strip()

    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    repo = tmp_path / "work"
    subprocess.run(["git", "clone", str(origin), str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.name", "Artium Owner")
    _git(repo, "config", "user.email", "owner@creator-engine.invalid")

    (repo / ".github").mkdir()
    (repo / ".github" / "release-allowed-signers").write_text(
        f'owner@creator-engine.invalid namespaces="git" {owner_pub}\n',
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Release\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "main with owner allowed signers")
    _git(repo, "push", "origin", "main")

    # 1. Valid owner-signed annotated tag v4.0.0 passes!
    subprocess.run(
        [
            "git", "-C", str(repo),
            "-c", "gpg.format=ssh",
            "-c", f"user.signingkey={owner_key}",
            "tag", "-s", "v4.0.0", "-m", "Release v4.0.0",
        ],
        check=True, capture_output=True, text=True,
    )
    verified = verify_signed_release_tag(repo, tag_name="v4.0.0", protected_ref="refs/remotes/origin/main")
    assert verified.tag_name == "v4.0.0"
    assert verified.signer_principal == "owner@creator-engine.invalid"

    # 2. P1-1 regression: tag replay (refs/tags/v9.9.9 pointing to owner-signed v4.0.0 object) MUST FAIL!
    v400_sha = _git(repo, "rev-parse", "refs/tags/v4.0.0")
    _git(repo, "update-ref", "refs/tags/v9.9.9", v400_sha)
    with pytest.raises(ReleaseTagVerificationError, match="tag replay detected"):
        verify_signed_release_tag(repo, tag_name="v9.9.9", protected_ref="refs/remotes/origin/main")

    # 3. P0-1 regression: shadow tag literally named `origin/main` carrying attacker key MUST NOT shadow refs/remotes/origin/main!
    (repo / ".github" / "release-allowed-signers").write_text(
        f'attacker@evil.invalid namespaces="git" {attacker_pub}\n',
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "attacker commit")
    _git(repo, "tag", "origin/main")
    subprocess.run(
        [
            "git", "-C", str(repo),
            "-c", "gpg.format=ssh",
            "-c", f"user.signingkey={attacker_key}",
            "tag", "-s", "v6.6.6", "-m", "Shadow ref attack",
        ],
        check=True, capture_output=True, text=True,
    )
    with pytest.raises(ReleaseTagVerificationError, match="sshsig verification failed"):
        verify_signed_release_tag(repo, tag_name="v6.6.6", protected_ref="origin/main")

    # 4. P1-2 regression: hostile repo-local `gpg.ssh.program` MUST be ignored!
    fake_prog = tmp_path / "fake_ssh_keygen.sh"
    fake_prog.write_text('#!/bin/sh\necho \'Good "git" signature for owner@creator-engine.invalid with ED25519 key\'\nexit 0\n', encoding="utf-8")
    os.chmod(fake_prog, stat.S_IRWXU)
    _git(repo, "config", "gpg.ssh.program", str(fake_prog))
    with pytest.raises(ReleaseTagVerificationError, match="sshsig verification failed"):
        verify_signed_release_tag(repo, tag_name="v6.6.6", protected_ref="refs/remotes/origin/main")

    # 5. Non-remote protected_ref, lightweight tag, bad semver, trailing newline all fail closed
    with pytest.raises(ReleaseTagVerificationError, match="refs/remotes/"):
        verify_signed_release_tag(repo, tag_name="v4.0.0", protected_ref="HEAD")
    with pytest.raises(ReleaseTagVerificationError, match="semver"):
        verify_signed_release_tag(repo, tag_name="v4.0.0\n", protected_ref="refs/remotes/origin/main")


def test_cockpit_api_auth_dns_rebinding_secret_guard_and_sse(tmp_path: Path, repo_root: Path) -> None:
    assert enforce_localhost_bind("127.0.0.1") == "127.0.0.1"
    with pytest.raises(LoopbackOnlyError):
        enforce_localhost_bind("0.0.0.0")

    state_db = tmp_path / "ce4.sqlite3"
    brain_db = tmp_path / "brain.sqlite3"
    store = StateStore(state_db)
    plan = PlanArtifact(
        task_id="TSK-301",
        goal="Ship Captain-style Web Cockpit API",
        allowed_files=("ce4-ui/src/App.tsx",),
        acceptance_criteria=("6-column board renders cleanly",),
        test_commands=("npm run build",),
        blast_radius_summary="Adds localhost-only UI screen.",
        recommended_pick="Approve plan",
    )
    store.create_task(task_id="TSK-301", title="Ship Cockpit UI", repo="artiumgoltsman/creator-engine", claimed_files=plan.allowed_files)
    store.save_plan(task_id="TSK-301", plan_sha256=plan.plan_sha256, payload=plan.model_dump(mode="json"))
    store.transition("TSK-301", "needs_you", needs_you_reason="plan_ready_for_review", needs_you_payload={"plan_sha256": plan.plan_sha256})
    store.create_secret_request(request_id="sec-301", task_id="TSK-301", secret_name="DEMO_SECRET", justification="Preview")

    token = "test-launch-bearer-token-32bytes-xyz"
    auth = {"Authorization": f"Bearer {token}"}
    app = create_cockpit_app(
        state_db_path=state_db,
        brain_db_path=brain_db,
        repo_name="artiumgoltsman/creator-engine",
        repo_root=repo_root,
        api_token=token,
        allow_testserver_host=True,
    )
    client = TestClient(app)

    # P1-3 regression: DNS rebinding Host header returns 400!
    r_host = client.get("/api/board", headers={"Host": "evil.example:8410"})
    assert r_host.status_code == 400

    # P0-2 regression: unauthenticated POST & wrong Bearer & evil Origin are ALL rejected!
    assert client.post("/api/tasks/TSK-301/approve-plan", json={"plan_sha256": plan.plan_sha256}).status_code == 401
    assert (
        client.post(
            "/api/tasks/TSK-301/approve-plan",
            json={"plan_sha256": plan.plan_sha256},
            headers={"Authorization": "Bearer wrong-token"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/tasks/TSK-301/approve-plan",
            json={"plan_sha256": plan.plan_sha256},
            headers={**auth, "Origin": "https://evil.example"},
        ).status_code
        == 403
    )

    # Authenticated 1-click Approve Plan pinned to exact plan_sha256 succeeds
    assert client.post("/api/tasks/TSK-301/approve-plan", json={"plan_sha256": "wrong"}, headers=auth).status_code == 409
    ok_ap = client.post("/api/tasks/TSK-301/approve-plan", json={"plan_sha256": plan.plan_sha256}, headers=auth)
    assert ok_ap.status_code == 200 and ok_ap.json()["task"]["column_name"] == "running"

    # P2 regression: decision=done without DSSE attestation fails with 409!
    store.transition("TSK-301", "ready")
    assert client.post("/api/tasks/TSK-301/decision", json={"decision": "done"}, headers=auth).status_code == 409

    # Cancel auto-withdraws sec-301, AND P1-4 regression: cannot un-withdraw sec-301 back to granted!
    dec = client.post("/api/tasks/TSK-301/decision", json={"decision": "canceled"}, headers=auth)
    assert dec.status_code == 200 and store.get_secret_request("sec-301")["status"] == "withdrawn"
    assert (
        client.post("/api/admin/secrets/sec-301/resolve", json={"status": "granted"}, headers=auth).status_code == 409
    )
    # Cannot create new secret request on terminal canceled task
    with pytest.raises(StateTransitionError, match="terminal task"):
        store.create_secret_request(request_id="sec-new", task_id="TSK-301", secret_name="X", justification="Y")

    # P1-5 regression: SSE respects Last-Event-ID!
    sse1 = client.get("/api/events/stream", params={"follow": "false", "after_id": 0, "max_events": 10})
    assert sse1.status_code == 200 and "event: task_created" in sse1.text
    sse2 = client.get(
        "/api/events/stream",
        params={"follow": "false", "max_events": 10},
        headers={"Last-Event-ID": "999999"},
    )
    assert sse2.status_code == 200 and "event: task_created" not in sse2.text and "keepalive" in sse2.text
    assert json.dumps("TSK-301") in sse1.text
