"""Behavioral Prover (the second half of Captain).

Hardened:
- Always executes inside an isolated detached git worktree checked out at 40-hex `head_sha`
  (NEVER in the host checkout!).
- Scrubs `FORBIDDEN_SEAT_ENV_KEYS` from the subprocess environment.
- Auto-skips ONLY true test-case commits (never skips `conftest.py` or `tests/fixtures/**`).
- Converts missing-binary `OSError` / timeouts into `FAILED` cleanly.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Literal

from ce4_engine._paths import normalize_repo_relpath, require_hex40_sha, scrubbed_subprocess_env


ProofStatus = Literal["PASSED", "FAILED", "SKIPPED_TEST_ONLY"]


@dataclass(frozen=True)
class CommandProof:
    argv: tuple[str, ...]
    exit_code: int
    duration_seconds: float
    stdout_sha256: str
    output_excerpt: str


@dataclass(frozen=True)
class ProofBundle:
    task_id: str
    head_sha: str
    status: ProofStatus
    commands: tuple[CommandProof, ...]
    artifacts: tuple[str, ...] = ()
    reason: str = ""

    @property
    def bundle_sha256(self) -> str:
        import json

        canonical = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "head_sha": self.head_sha,
            "status": self.status,
            "reason": self.reason,
            "artifacts": list(self.artifacts),
            "commands": [
                {
                    "argv": list(c.argv),
                    "exit_code": c.exit_code,
                    "duration_seconds": round(c.duration_seconds, 3),
                    "stdout_sha256": c.stdout_sha256,
                    "output_excerpt": c.output_excerpt,
                }
                for c in self.commands
            ],
        }


def is_test_only_commit(changed_files: list[str] | tuple[str, ...]) -> bool:
    """Return True iff non-empty changed_files touches ONLY test files (excluding conftest/fixtures)."""
    norm = [normalize_repo_relpath(f) for f in changed_files if f.strip()]
    if not norm:
        return False
    for path in norm:
        name = Path(path).name
        if name == "conftest.py" or "/fixtures/" in path or path.startswith("tests/fixtures/"):
            return False
        is_test = (
            (name.startswith("test_") and name.endswith(".py"))
            or name.endswith(("_test.py", "_test.go", ".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx"))
        )
        if not is_test:
            return False
    return True


def run_behavioral_prover(
    *,
    task_id: str,
    head_sha: str,
    changed_files: list[str] | tuple[str, ...],
    proof_commands: list[list[str]] | tuple[tuple[str, ...], ...],
    repo_path: str | Path,
    timeout_seconds: float = 60.0,
    artifacts: tuple[str, ...] = (),
) -> ProofBundle:
    """Execute live behavioral proof commands in a detached worktree at `head_sha`."""
    head = require_hex40_sha(head_sha, label="head_sha")
    if is_test_only_commit(changed_files):
        return ProofBundle(
            task_id=task_id,
            head_sha=head,
            status="SKIPPED_TEST_ONLY",
            commands=(),
            artifacts=(),
            reason="commit modifies test files only; behavioral prover skipped",
        )
    if not proof_commands:
        return ProofBundle(
            task_id=task_id,
            head_sha=head,
            status="FAILED",
            commands=(),
            reason="no behavioral proof commands supplied for non-test commit",
        )

    repo = Path(repo_path).resolve()
    wt_root = Path(tempfile.mkdtemp(prefix="ce4-prover-wt-"))
    wt_dir = wt_root / "wt"
    child_env = scrubbed_subprocess_env()
    executed: list[CommandProof] = []
    all_ok = True
    try:
        add_proc = subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "--detach", str(wt_dir), head],
            capture_output=True,
            text=True,
            check=False,
        )
        if add_proc.returncode != 0:
            return ProofBundle(
                task_id=task_id,
                head_sha=head,
                status="FAILED",
                commands=(),
                reason=f"failed to checkout detached worktree at {head}: {add_proc.stderr.strip()}",
            )

        for argv in proof_commands:
            started = time.monotonic()
            try:
                proc = subprocess.run(
                    list(argv),
                    cwd=str(wt_dir),
                    env=child_env,
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds,
                    check=False,
                )
                elapsed = time.monotonic() - started
                combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
                digest = hashlib.sha256(combined.encode("utf-8")).hexdigest()
                executed.append(
                    CommandProof(
                        argv=tuple(argv),
                        exit_code=proc.returncode,
                        duration_seconds=elapsed,
                        stdout_sha256=digest,
                        output_excerpt=combined[-600:],
                    )
                )
                if proc.returncode != 0:
                    all_ok = False
                    break
            except (OSError, subprocess.TimeoutExpired) as exc:
                elapsed = time.monotonic() - started
                msg = f"proof command execution error: {exc}"
                executed.append(
                    CommandProof(
                        argv=tuple(argv),
                        exit_code=-1,
                        duration_seconds=elapsed,
                        stdout_sha256=hashlib.sha256(msg.encode("utf-8")).hexdigest(),
                        output_excerpt=msg,
                    )
                )
                all_ok = False
                break
    finally:
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "remove", "--force", str(wt_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "prune"],
            capture_output=True,
            text=True,
            check=False,
        )
        shutil.rmtree(wt_root, ignore_errors=True)

    return ProofBundle(
        task_id=task_id,
        head_sha=head,
        status="PASSED" if all_ok else "FAILED",
        commands=tuple(executed),
        artifacts=artifacts,
        reason="all behavioral proofs passed in detached head_sha worktree" if all_ok else "behavioral proof failed",
    )
