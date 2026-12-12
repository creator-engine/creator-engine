"""Phase 3 Live Tests: OpenSSH sshsig Release Tag Gate + Localhost-Only FastAPI SSE Cockpit."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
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
from ce4_engine.state_store import StateStore


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="OpenSSH ssh-keygen required")
def test_live_sshsig_release_tag_verify_from_protected_origin_main_only(tmp_path: Path) -> None:
    """Live OpenSSH sshsig proof: real Ed25519 SSH key signs annotated tag; verifies strictly from origin/main."""
    # 1. Generate two real Ed25519 SSH keypairs (owner vs attacker)
    owner_key = tmp_path / "owner_ed25519"
    attacker_key = tmp_path / "attacker_ed25519"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(owner_key)], check=True)
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(attacker_key)], check=True)
    owner_pub = (tmp_path / "owner_ed25519.pub").read_text(encoding="utf-8").strip()
    attacker_pub = (tmp_path / "attacker_ed25519.pub").read_text(encoding="utf-8").strip()

    # 2. Create bare origin + clone with `.github/release-allowed-signers` on `origin/main`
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

    # 3. Create REAL sshsig-signed annotated release tag `v4.0.0` with owner's Ed25519 key
    subprocess.run(
        [
            "git", "-C", str(repo),
            "-c", "gpg.format=ssh",
            "-c", f"user.signingkey={owner_key}",
            "tag", "-s", "v4.0.0", "-m", "Release v4.0.0",
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    verified = verify_signed_release_tag(repo, tag_name="v4.0.0", protected_ref="origin/main")
    assert verified.tag_name == "v4.0.0"
    assert verified.signer_principal == "owner@creator-engine.invalid"
    assert verified.pipeline_stages == (
        "verified_sshsig_tag",
        "off_host_oci_build",
        "isolated_rehearsal",
        "rollback_test",
        "owner_cutover",
    )

    # 4. Attacker adds own key to working tree AND signs tag `v4.0.1` -> MUST FAIL because verifier reads origin/main ONLY!
    (repo / ".github" / "release-allowed-signers").write_text(
        f'attacker@evil.invalid namespaces="git" {attacker_pub}\n',
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "attacker tries to add key on feature commit")
    subprocess.run(
        [
            "git", "-C", str(repo),
            "-c", "gpg.format=ssh",
            "-c", f"user.signingkey={attacker_key}",
            "tag", "-s", "v4.0.1", "-m", "Forged release",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    with pytest.raises(ReleaseTagVerificationError, match="sshsig verification failed"):
        verify_signed_release_tag(repo, tag_name="v4.0.1", protected_ref="origin/main")

    # 5. Unsigned / lightweight / bad-semver tags MUST fail closed!
    _git(repo, "tag", "v4.0.2")
    with pytest.raises(ReleaseTagVerificationError, match="annotated tag"):
        verify_signed_release_tag(repo, tag_name="v4.0.2", protected_ref="origin/main")
    with pytest.raises(ReleaseTagVerificationError, match="semver"):
        verify_signed_release_tag(repo, tag_name="legacy/v0.3.6", protected_ref="origin/main")


def test_cockpit_api_localhost_guard_rest_and_sse_over_sqlite_wal(tmp_path: Path, repo_root: Path) -> None:
    # Localhost-only binding guard
    assert enforce_localhost_bind("127.0.0.1") == "127.0.0.1"
    with pytest.raises(LoopbackOnlyError):
        enforce_localhost_bind("0.0.0.0")
    with pytest.raises(LoopbackOnlyError):
        enforce_localhost_bind("192.168.1.10")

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

    app = create_cockpit_app(
        state_db_path=state_db,
        brain_db_path=brain_db,
        repo_name="artiumgoltsman/creator-engine",
        repo_root=repo_root,
    )
    client = TestClient(app)

    # 1. Health & 5 brokers
    h = client.get("/api/health")
    assert h.status_code == 200 and h.json()["bind_policy"] == "localhost_only" and len(h.json()["brokers"]) == 5

    # 2. 6-column board
    b = client.get("/api/board")
    assert b.status_code == 200
    assert b.json()["counts"]["needs_you"] == 1
    assert b.json()["pending_secrets"] == 1

    # 3. 1-click Approve Plan pinned to exact plan_sha256
    bad_ap = client.post("/api/tasks/TSK-301/approve-plan", json={"plan_sha256": "wrong"})
    assert bad_ap.status_code == 409
    ok_ap = client.post("/api/tasks/TSK-301/approve-plan", json={"plan_sha256": plan.plan_sha256, "approved_by": "artium"})
    assert ok_ap.status_code == 200 and ok_ap.json()["task"]["column_name"] == "running"

    # 4. Brain FTS5 search returns real ADR-0001 with BREADCRUMB_NOTICE
    br = client.get("/api/brain/search", params={"q": "ADR-0001"})
    assert br.status_code == 200
    assert len(br.json()["results"]) >= 1
    assert "BREADCRUMB ONLY" in br.json()["results"][0]["notice"]

    # 5. Admin overview + Keep-or-Delete (canceling auto-withdraws sec-301!)
    adm = client.get("/api/admin/overview")
    assert adm.status_code == 200 and len(adm.json()["secret_requests"]) == 1
    dec = client.post("/api/tasks/TSK-301/decision", json={"decision": "canceled"})
    assert dec.status_code == 200 and dec.json()["task"]["column_name"] == "canceled"
    assert store.get_secret_request("sec-301")["status"] == "withdrawn"

    # 6. SSE stream emits SQLite WAL events cleanly
    sse = client.get("/api/events/stream", params={"after_id": 0, "max_events": 5})
    assert sse.status_code == 200 and "text/event-stream" in sse.headers["content-type"]
    assert "event: task_created" in sse.text and json.dumps("TSK-301") in sse.text
