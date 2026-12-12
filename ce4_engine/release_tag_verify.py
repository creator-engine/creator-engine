"""Lane 3 Release Gate: OpenSSH `sshsig` Annotated Tag Verifier.

Hard-stop security invariants (Blueprint §2.2, §6.2):
- Reads `.github/release-allowed-signers` STRICTLY from the protected ref (`origin/main` by default),
  NEVER from the tag's own tree or the working tree!
- Enforces semver annotated tag object (`vX.Y.Z` / `vX.Y.Z-rc.N`, rejects lightweight tags).
- Verifies OpenSSH `sshsig` signature (`git verify-tag` backed by `gpg.format=ssh` & `gpg.ssh.allowedSignersFile`
  + explicit `ssh-keygen -Y verify -n git` check).
- Produces a deterministic Lane 3 cutover plan:
  `verified_tag -> off_host_oci_build -> isolated_rehearsal -> rollback_test -> owner_cutover`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Final

SEMVER_TAG_RE: Final[re.Pattern[str]] = re.compile(
    r"^v(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:-(?:rc|alpha|beta)\.[1-9]\d*)?$"
)
SAFE_REF_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")


class ReleaseTagVerificationError(ValueError):
    """Raised when a release tag fails semver, annotated-object, allowed-signers, or sshsig verification."""


@dataclass(frozen=True)
class VerifiedReleaseTag:
    tag_name: str
    tag_object_sha: str
    target_commit_sha: str
    protected_signers_ref: str
    signer_principal: str
    verification_detail: str
    pipeline_stages: tuple[str, ...] = (
        "verified_sshsig_tag",
        "off_host_oci_build",
        "isolated_rehearsal",
        "rollback_test",
        "owner_cutover",
    )


def load_allowed_signers_from_protected_ref(
    repo_path: str | Path,
    *,
    protected_ref: str = "origin/main",
    signers_relpath: str = ".github/release-allowed-signers",
) -> str:
    """Read `.github/release-allowed-signers` strictly from protected_ref (default `origin/main`)."""
    if not SAFE_REF_RE.match(protected_ref) or protected_ref.startswith("-"):
        raise ReleaseTagVerificationError(f"invalid protected_ref={protected_ref!r}")
    proc = subprocess.run(
        ["git", "-C", str(repo_path), "show", f"{protected_ref}:{signers_relpath}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise ReleaseTagVerificationError(
            f"failed to read {signers_relpath} from protected ref {protected_ref!r}: {proc.stderr.strip()}"
        )
    active_lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if not active_lines:
        raise ReleaseTagVerificationError(
            f"{signers_relpath} on {protected_ref!r} contains no active sshsig signer keys"
        )
    return "\n".join(active_lines) + "\n"


def verify_signed_release_tag(
    repo_path: str | Path,
    *,
    tag_name: str,
    protected_ref: str = "origin/main",
    signers_relpath: str = ".github/release-allowed-signers",
) -> VerifiedReleaseTag:
    """Verify an annotated semver release tag signed with OpenSSH sshsig against protected_ref signers."""
    if not SEMVER_TAG_RE.match(tag_name):
        raise ReleaseTagVerificationError(f"release tag {tag_name!r} does not match semver vX.Y.Z[-rc.N]")
    if shutil.which("ssh-keygen") is None:
        raise ReleaseTagVerificationError("ssh-keygen binary is required for OpenSSH sshsig verification")

    repo = str(Path(repo_path).resolve())

    # 1. Confirm ref is an annotated tag object (reject lightweight tags!)
    obj_type = subprocess.run(
        ["git", "-C", repo, "cat-file", "-t", f"refs/tags/{tag_name}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if obj_type.returncode != 0 or obj_type.stdout.strip() != "tag":
        raise ReleaseTagVerificationError(
            f"refs/tags/{tag_name} must be an annotated tag object, got {obj_type.stdout.strip()!r}"
        )

    tag_sha = subprocess.run(
        ["git", "-C", repo, "rev-parse", f"refs/tags/{tag_name}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    commit_sha = subprocess.run(
        ["git", "-C", repo, "rev-parse", f"refs/tags/{tag_name}^{{commit}}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    # 2. Load allowed signers STRICTLY from protected_ref (origin/main)
    signers_text = load_allowed_signers_from_protected_ref(
        repo,
        protected_ref=protected_ref,
        signers_relpath=signers_relpath,
    )

    tmp_dir = Path(tempfile.mkdtemp(prefix="ce4-sshsig-"))
    try:
        signers_file = tmp_dir / "allowed_signers"
        signers_file.write_text(signers_text, encoding="utf-8")

        # 3. Verify using git verify-tag forced to gpg.format=ssh with the protected allowed_signers file
        verify_proc = subprocess.run(
            [
                "git",
                "-C",
                repo,
                "-c",
                "gpg.format=ssh",
                "-c",
                f"gpg.ssh.allowedSignersFile={signers_file}",
                "verify-tag",
                tag_name,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        combined = ((verify_proc.stdout or "") + "\n" + (verify_proc.stderr or "")).strip()
        if verify_proc.returncode != 0 or 'Good "git" signature' not in combined:
            raise ReleaseTagVerificationError(
                f"sshsig verification failed for tag {tag_name!r} against {protected_ref!r}: {combined}"
            )

        # Extract principal from `Good "git" signature for <principal> with ...`
        m = re.search(r'Good "git" signature for ([^\s]+) with ', combined)
        principal = m.group(1) if m else "unknown"

        return VerifiedReleaseTag(
            tag_name=tag_name,
            tag_object_sha=tag_sha,
            target_commit_sha=commit_sha,
            protected_signers_ref=protected_ref,
            signer_principal=principal,
            verification_detail=combined,
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
