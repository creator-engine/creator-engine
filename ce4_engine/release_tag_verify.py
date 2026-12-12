"""Lane 3 Release Gate: OpenSSH `sshsig` Annotated Tag Verifier.

Hardened against R1 P0-1, P1-1, P1-2:
- Requires `protected_ref` strictly under `refs/remotes/` (prevents local tag/branch shadow refs!),
  resolves it ONCE to a 40-hex commit SHA, and reads `<sha>:.github/release-allowed-signers`.
- Enforces `fullmatch` semver tag validation, annotated tag object, exact internal `tag <name>`
  header equality (prevents tag replay across tag names!), and verifies by exact tag object SHA.
- Pins `-c gpg.format=ssh -c gpg.ssh.program=ssh-keygen` so repo-local git config cannot hijack verification.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Final

from ce4_engine._paths import require_hex40_sha

SEMVER_TAG_RE: Final[re.Pattern[str]] = re.compile(
    r"^v(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:-(?:rc|alpha|beta)\.[1-9]\d*)?$"
)
SAFE_REMOTE_REF_RE: Final[re.Pattern[str]] = re.compile(r"^refs/remotes/[A-Za-z0-9._-]+/[A-Za-z0-9._/-]{1,96}$")


class ReleaseTagVerificationError(ValueError):
    """Raised when a release tag fails semver, annotated-object, allowed-signers, or sshsig verification."""


@dataclass(frozen=True)
class VerifiedReleaseTag:
    tag_name: str
    tag_object_sha: str
    target_commit_sha: str
    protected_signers_ref: str
    protected_signers_commit_sha: str
    signer_principal: str
    verification_detail: str
    pipeline_stages: tuple[str, ...] = (
        "verified_sshsig_tag",
        "off_host_oci_build",
        "isolated_rehearsal",
        "rollback_test",
        "owner_cutover",
    )


def _normalize_protected_remote_ref(protected_ref: str) -> str:
    if "\n" in protected_ref or "\r" in protected_ref:
        raise ReleaseTagVerificationError(f"invalid protected_ref={protected_ref!r}")
    ref = protected_ref.strip()
    if ref == "origin/main":
        ref = "refs/remotes/origin/main"
    if not SAFE_REMOTE_REF_RE.fullmatch(ref) or ".." in ref:
        raise ReleaseTagVerificationError(
            f"protected_ref must be a fully-qualified refs/remotes/<remote>/<branch>, got {protected_ref!r}"
        )
    return ref


def load_allowed_signers_from_protected_ref(
    repo_path: str | Path,
    *,
    protected_ref: str = "refs/remotes/origin/main",
    signers_relpath: str = ".github/release-allowed-signers",
) -> tuple[str, str]:
    """Resolve fully-qualified `refs/remotes/...` to a 40-hex SHA and read allowed signers from it."""
    full_ref = _normalize_protected_remote_ref(protected_ref)
    repo = str(repo_path)
    rev = subprocess.run(
        ["git", "-C", repo, "rev-parse", "--verify", f"{full_ref}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if rev.returncode != 0:
        raise ReleaseTagVerificationError(
            f"failed to resolve protected remote ref {full_ref!r}: {rev.stderr.strip()}"
        )
    pinned_sha = require_hex40_sha(rev.stdout.strip(), label="protected_signers_commit_sha")

    proc = subprocess.run(
        ["git", "-C", repo, "show", f"{pinned_sha}:{signers_relpath}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise ReleaseTagVerificationError(
            f"failed to read {signers_relpath} from {full_ref} ({pinned_sha}): {proc.stderr.strip()}"
        )
    active_lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if not active_lines:
        raise ReleaseTagVerificationError(
            f"{signers_relpath} on {full_ref} ({pinned_sha}) contains no active sshsig signer keys"
        )
    return pinned_sha, "\n".join(active_lines) + "\n"


def verify_signed_release_tag(
    repo_path: str | Path,
    *,
    tag_name: str,
    protected_ref: str = "refs/remotes/origin/main",
    signers_relpath: str = ".github/release-allowed-signers",
) -> VerifiedReleaseTag:
    """Verify an annotated semver release tag signed with OpenSSH sshsig against protected remote signers."""
    if "\n" in tag_name or "\r" in tag_name or not SEMVER_TAG_RE.fullmatch(tag_name):
        raise ReleaseTagVerificationError(f"release tag {tag_name!r} does not match semver vX.Y.Z[-rc.N]")
    ssh_keygen_bin = shutil.which("ssh-keygen")
    if ssh_keygen_bin is None:
        raise ReleaseTagVerificationError("ssh-keygen binary is required for OpenSSH sshsig verification")

    repo = str(Path(repo_path).resolve())
    full_tag_ref = f"refs/tags/{tag_name}"

    # 1. Confirm ref is an annotated tag object (reject lightweight tags!)
    obj_type = subprocess.run(
        ["git", "-C", repo, "cat-file", "-t", full_tag_ref],
        capture_output=True,
        text=True,
        check=False,
    )
    if obj_type.returncode != 0 or obj_type.stdout.strip() != "tag":
        raise ReleaseTagVerificationError(
            f"{full_tag_ref} must be an annotated tag object, got {obj_type.stdout.strip()!r}"
        )

    tag_sha = require_hex40_sha(
        subprocess.run(
            ["git", "-C", repo, "rev-parse", "--verify", full_tag_ref],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip(),
        label="tag_object_sha",
    )
    commit_sha = require_hex40_sha(
        subprocess.run(
            ["git", "-C", repo, "rev-parse", "--verify", f"{tag_sha}^{{commit}}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip(),
        label="target_commit_sha",
    )

    # 2. Prevent tag replay (P1-1): verify internal tag header `tag <name>` equals `tag_name`!
    raw_tag = subprocess.run(
        ["git", "-C", repo, "cat-file", "tag", tag_sha],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    header_block = raw_tag.split("\n\n", 1)[0]
    header_tag_names = [ln[4:].strip() for ln in header_block.splitlines() if ln.startswith("tag ")]
    if header_tag_names != [tag_name]:
        raise ReleaseTagVerificationError(
            f"tag replay detected: ref {full_tag_ref} points to tag object declaring {header_tag_names!r}"
        )

    # 3. Load allowed signers STRICTLY from resolved refs/remotes/... commit SHA
    full_protected_ref = _normalize_protected_remote_ref(protected_ref)
    signers_commit_sha, signers_text = load_allowed_signers_from_protected_ref(
        repo,
        protected_ref=full_protected_ref,
        signers_relpath=signers_relpath,
    )

    tmp_dir = Path(tempfile.mkdtemp(prefix="ce4-sshsig-"))
    try:
        signers_file = tmp_dir / "allowed_signers"
        signers_file.write_text(signers_text, encoding="utf-8")

        # 4. Pin gpg.format=ssh AND gpg.ssh.program=<absolute ssh-keygen> (prevents P1-2 config hijack!)
        verify_proc = subprocess.run(
            [
                "git",
                "-C",
                repo,
                "-c",
                "gpg.format=ssh",
                "-c",
                f"gpg.ssh.program={ssh_keygen_bin}",
                "-c",
                f"gpg.ssh.allowedSignersFile={signers_file}",
                "verify-tag",
                tag_sha,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        combined = ((verify_proc.stdout or "") + "\n" + (verify_proc.stderr or "")).strip()
        if verify_proc.returncode != 0 or 'Good "git" signature' not in combined:
            raise ReleaseTagVerificationError(
                f"sshsig verification failed for tag {tag_name!r} against {full_protected_ref!r}: {combined}"
            )

        m = re.search(r'Good "git" signature for ([^\s]+) with ', combined)
        principal = m.group(1) if m else "unknown"

        return VerifiedReleaseTag(
            tag_name=tag_name,
            tag_object_sha=tag_sha,
            target_commit_sha=commit_sha,
            protected_signers_ref=full_protected_ref,
            protected_signers_commit_sha=signers_commit_sha,
            signer_principal=principal,
            verification_detail=combined,
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
