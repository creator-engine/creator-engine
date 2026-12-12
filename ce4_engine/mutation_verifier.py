"""Planted-Bug Mutation Verifier (Captain PR #2530 mechanical proof engine).

Hardened against false-KILLED bypasses:
- Validates `head_sha` as strict 40-hex commit SHA.
- Rejects test files as mutation targets (mutating an assertion is NOT test quality proof).
- Runs a mandatory GREEN BASELINE with the EXACT `test_argv` before planting any mutant;
  if baseline exits != 0, fails closed as `ERROR`.
- Runs with scrubbed env (`FORBIDDEN_SEAT_ENV_KEYS` removed + `PYTHONDONTWRITEBYTECODE=1`).
- Accepts ONLY exit_code == 1 (test assertion failure) as `KILLED`; exit_code >= 2
  (syntax/collection/usage error) or timeout is `ERROR`.
- Resets with `git checkout --force` + `git clean -fdx` between every mutant and prunes worktree.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ce4_engine._paths import normalize_repo_relpath, require_hex40_sha, scrubbed_subprocess_env


MutationOutcome = Literal["KILLED", "SURVIVED", "ERROR"]


class PlantedMutation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    file_path: str = Field(min_length=1)
    line_number: int = Field(ge=1)
    original_snippet: str = Field(min_length=1)
    mutated_snippet: str = Field(min_length=1)
    rationale: str = Field(min_length=4, max_length=300)


@dataclass(frozen=True)
class MutationResult:
    mutation: PlantedMutation
    outcome: MutationOutcome
    exit_code: int
    duration_seconds: float
    output_excerpt: str


@dataclass(frozen=True)
class MutationReport:
    head_sha: str
    results: tuple[MutationResult, ...]
    baseline_passed: bool = True

    @property
    def overall_status(self) -> Literal["KILLED", "SURVIVED", "ERROR"]:
        if not self.baseline_passed or not self.results:
            return "ERROR"
        if any(r.outcome == "ERROR" for r in self.results):
            return "ERROR"
        if any(r.outcome == "SURVIVED" for r in self.results):
            return "SURVIVED"
        return "KILLED"

    def to_dict(self) -> dict:
        return {
            "head_sha": self.head_sha,
            "baseline_passed": self.baseline_passed,
            "overall_status": self.overall_status,
            "results": [
                {
                    "file_path": r.mutation.file_path,
                    "line_number": r.mutation.line_number,
                    "original_snippet": r.mutation.original_snippet,
                    "mutated_snippet": r.mutation.mutated_snippet,
                    "rationale": r.mutation.rationale,
                    "outcome": r.outcome,
                    "exit_code": r.exit_code,
                    "duration_seconds": round(r.duration_seconds, 3),
                    "output_excerpt": r.output_excerpt,
                }
                for r in self.results
            ],
        }


class MutationVerificationError(ValueError):
    """Raised on invalid mutation specification (count out of 1..3, test target, or out-of-diff)."""


def _is_test_target(norm_path: str) -> bool:
    name = Path(norm_path).name
    return (
        norm_path.startswith("tests/")
        or "/tests/" in norm_path
        or name == "conftest.py"
        or name.startswith("test_")
        or name.endswith(("_test.py", "_test.go", ".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx"))
    )


def _apply_mutation(worktree: Path, m: PlantedMutation) -> None:
    norm = normalize_repo_relpath(m.file_path)
    target = (worktree / norm).resolve()
    if not target.is_relative_to(worktree.resolve()) or not target.is_file():
        raise MutationVerificationError(f"mutation target missing or escapes worktree: {m.file_path!r}")
    lines = target.read_text(encoding="utf-8").splitlines(keepends=True)
    idx = m.line_number - 1
    if idx < 0 or idx >= len(lines):
        raise MutationVerificationError(f"line_number {m.line_number} out of range for {norm}")
    if m.original_snippet not in lines[idx]:
        raise MutationVerificationError(
            f"original_snippet {m.original_snippet!r} not found at {norm}:{m.line_number}"
        )
    lines[idx] = lines[idx].replace(m.original_snippet, m.mutated_snippet, 1)
    target.write_text("".join(lines), encoding="utf-8")


def run_planted_bug_mutations(
    *,
    repo_path: str | Path,
    head_sha: str,
    changed_files: list[str] | tuple[str, ...],
    mutations: list[PlantedMutation] | tuple[PlantedMutation, ...],
    test_argv: list[str] | tuple[str, ...],
    timeout_seconds: float = 15.0,
) -> MutationReport:
    """Plant 1..3 surgical bugs in a detached git worktree at 40-hex `head_sha` and run tests."""
    head = require_hex40_sha(head_sha, label="head_sha")
    if not (1 <= len(mutations) <= 3):
        raise MutationVerificationError(f"planted-bug requires 1..3 surgical mutations, got {len(mutations)}")
    if not test_argv:
        raise MutationVerificationError("test_argv must be non-empty")

    allowed_set = {normalize_repo_relpath(f) for f in changed_files if f.strip()}
    for m in mutations:
        norm = normalize_repo_relpath(m.file_path)
        if _is_test_target(norm):
            raise MutationVerificationError(f"refusing to mutate test file {norm!r}; mutate production code only")
        if norm not in allowed_set:
            raise MutationVerificationError(
                f"mutation target {norm!r} is outside changed_files={sorted(allowed_set)}"
            )
        if m.original_snippet == m.mutated_snippet:
            raise MutationVerificationError("mutated_snippet must differ from original_snippet")

    repo = Path(repo_path).resolve()
    wt_root = Path(tempfile.mkdtemp(prefix="ce4-mutant-wt-"))
    wt_dir = wt_root / "wt"
    child_env = scrubbed_subprocess_env()
    results: list[MutationResult] = []
    try:
        add_proc = subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "--detach", str(wt_dir), head],
            capture_output=True,
            text=True,
            check=False,
        )
        if add_proc.returncode != 0:
            raise MutationVerificationError(f"git worktree add failed: {add_proc.stderr.strip()}")

        # Mandatory GREEN baseline before planting any bug (kills sys.exit(1) PoC!)
        try:
            base_proc = subprocess.run(
                list(test_argv),
                cwd=str(wt_dir),
                env=child_env,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return MutationReport(
                head_sha=head,
                baseline_passed=False,
                results=(
                    MutationResult(
                        mutation=mutations[0],
                        outcome="ERROR",
                        exit_code=-1,
                        duration_seconds=0.0,
                        output_excerpt=f"baseline test execution failed: {exc}",
                    ),
                ),
            )
        if base_proc.returncode != 0:
            excerpt = ((base_proc.stdout or "") + "\n" + (base_proc.stderr or "")).strip()[-600:]
            return MutationReport(
                head_sha=head,
                baseline_passed=False,
                results=(
                    MutationResult(
                        mutation=mutations[0],
                        outcome="ERROR",
                        exit_code=base_proc.returncode,
                        duration_seconds=0.0,
                        output_excerpt=f"baseline failed with exit {base_proc.returncode}: {excerpt}",
                    ),
                ),
            )

        for m in mutations:
            subprocess.run(
                ["git", "-C", str(wt_dir), "checkout", "--force", head],
                capture_output=True,
                text=True,
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(wt_dir), "clean", "-fdx"],
                capture_output=True,
                text=True,
                check=True,
            )
            _apply_mutation(wt_dir, m)
            started = time.monotonic()
            try:
                proc = subprocess.run(
                    list(test_argv),
                    cwd=str(wt_dir),
                    env=child_env,
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds,
                    check=False,
                )
                elapsed = time.monotonic() - started
                excerpt = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-600:]
                # Strict exit code semantics: 0 = SURVIVED, 1 = KILLED (assertion failure), >=2 = ERROR (syntax/collection)
                if proc.returncode == 1:
                    outcome: MutationOutcome = "KILLED"
                elif proc.returncode == 0:
                    outcome = "SURVIVED"
                else:
                    outcome = "ERROR"
                results.append(
                    MutationResult(
                        mutation=m,
                        outcome=outcome,
                        exit_code=proc.returncode,
                        duration_seconds=elapsed,
                        output_excerpt=excerpt,
                    )
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                elapsed = time.monotonic() - started
                results.append(
                    MutationResult(
                        mutation=m,
                        outcome="ERROR",
                        exit_code=-1,
                        duration_seconds=elapsed,
                        output_excerpt=f"mutant execution error/timeout: {exc}",
                    )
                )
        return MutationReport(head_sha=head, results=tuple(results), baseline_passed=True)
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
