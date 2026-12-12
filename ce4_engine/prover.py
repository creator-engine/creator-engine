"""Behavioral Prover (the second half of Captain).

Runs live behavioral verification commands (E2E / DB / API / UI checks) inside
the worktree or sandbox and emits an atomic ProofBundle. Automatically skips
test-only commits (`SKIPPED_TEST_ONLY`) to avoid wasted cycles.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import subprocess
import time
from typing import Literal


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
    """Return True iff non-empty changed_files touches ONLY test files."""
    norm = [f.strip().lstrip("./").replace("\\", "/") for f in changed_files if f.strip()]
    if not norm:
        return False
    for path in norm:
        name = Path(path).name
        is_test = (
            path.startswith("tests/")
            or "/tests/" in path
            or name.startswith("test_")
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
    cwd: str | Path,
    timeout_seconds: float = 60.0,
    artifacts: tuple[str, ...] = (),
) -> ProofBundle:
    """Execute live behavioral proof commands; skip automatically for test-only commits."""
    if is_test_only_commit(changed_files):
        return ProofBundle(
            task_id=task_id,
            head_sha=head_sha,
            status="SKIPPED_TEST_ONLY",
            commands=(),
            artifacts=(),
            reason="commit modifies test files only; behavioral prover skipped",
        )
    if not proof_commands:
        return ProofBundle(
            task_id=task_id,
            head_sha=head_sha,
            status="FAILED",
            commands=(),
            reason="no behavioral proof commands supplied for non-test commit",
        )

    executed: list[CommandProof] = []
    all_ok = True
    for argv in proof_commands:
        started = time.monotonic()
        try:
            proc = subprocess.run(
                list(argv),
                cwd=str(cwd),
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
        except subprocess.TimeoutExpired as exc:
            elapsed = time.monotonic() - started
            msg = f"timeout after {timeout_seconds}s: {exc}"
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

    return ProofBundle(
        task_id=task_id,
        head_sha=head_sha,
        status="PASSED" if all_ok else "FAILED",
        commands=tuple(executed),
        artifacts=artifacts,
        reason="all behavioral proofs passed" if all_ok else "behavioral proof command failed",
    )
