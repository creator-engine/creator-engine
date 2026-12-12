"""Planted-Bug Mutation Verifier (Captain PR #2530 mechanical proof engine).

Opens an isolated detached git worktree at `HEAD`, plants 1..3 surgical semantic
mutations targeting only the PR's changed files, executes ONLY the relevant test
command with bounded timeout, records mechanical `KILLED | SURVIVED` evidence,
and always tears down the detached worktree.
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

    @property
    def overall_status(self) -> Literal["KILLED", "SURVIVED", "ERROR"]:
        if not self.results:
            return "ERROR"
        if any(r.outcome == "ERROR" for r in self.results):
            return "ERROR"
        if any(r.outcome == "SURVIVED" for r in self.results):
            return "SURVIVED"
        return "KILLED"

    def to_dict(self) -> dict:
        return {
            "head_sha": self.head_sha,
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
    """Raised on invalid mutation specification (count out of 1..3 or out-of-diff target)."""


def _apply_mutation(worktree: Path, m: PlantedMutation) -> None:
    target = (worktree / m.file_path).resolve()
    if not target.is_relative_to(worktree.resolve()) or not target.is_file():
        raise MutationVerificationError(f"mutation target missing or escapes worktree: {m.file_path!r}")
    lines = target.read_text(encoding="utf-8").splitlines(keepends=True)
    idx = m.line_number - 1
    if idx < 0 or idx >= len(lines):
        raise MutationVerificationError(f"line_number {m.line_number} out of range for {m.file_path}")
    if m.original_snippet not in lines[idx]:
        raise MutationVerificationError(
            f"original_snippet {m.original_snippet!r} not found at {m.file_path}:{m.line_number}"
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
    """Plant 1..3 surgical bugs in a detached git worktree at `head_sha` and run tests."""
    if not (1 <= len(mutations) <= 3):
        raise MutationVerificationError(f"planted-bug requires 1..3 surgical mutations, got {len(mutations)}")
    allowed_set = {f.strip().lstrip("./").replace("\\", "/") for f in changed_files}
    for m in mutations:
        norm = m.file_path.strip().lstrip("./").replace("\\", "/")
        if norm not in allowed_set:
            raise MutationVerificationError(
                f"mutation target {m.file_path!r} is outside changed_files={sorted(allowed_set)}"
            )
        if m.original_snippet == m.mutated_snippet:
            raise MutationVerificationError("mutated_snippet must differ from original_snippet")

    repo = Path(repo_path).resolve()
    wt_root = Path(tempfile.mkdtemp(prefix="ce4-mutant-wt-"))
    wt_dir = wt_root / "wt"
    results: list[MutationResult] = []
    try:
        add_proc = subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "--detach", str(wt_dir), head_sha],
            capture_output=True,
            text=True,
            check=False,
        )
        if add_proc.returncode != 0:
            raise MutationVerificationError(f"git worktree add failed: {add_proc.stderr.strip()}")

        for m in mutations:
            # Reset worktree cleanly to head_sha before each surgical mutation
            subprocess.run(
                ["git", "-C", str(wt_dir), "checkout", "--force", head_sha],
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
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds,
                    check=False,
                )
                elapsed = time.monotonic() - started
                excerpt = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-600:]
                # Non-zero exit means tests caught (KILLED) the planted bug; 0 means bug SURVIVED!
                outcome: MutationOutcome = "KILLED" if proc.returncode != 0 else "SURVIVED"
                results.append(
                    MutationResult(
                        mutation=m,
                        outcome=outcome,
                        exit_code=proc.returncode,
                        duration_seconds=elapsed,
                        output_excerpt=excerpt,
                    )
                )
            except subprocess.TimeoutExpired as exc:
                elapsed = time.monotonic() - started
                results.append(
                    MutationResult(
                        mutation=m,
                        outcome="ERROR",
                        exit_code=-1,
                        duration_seconds=elapsed,
                        output_excerpt=f"timeout after {timeout_seconds}s: {exc}",
                    )
                )
        return MutationReport(head_sha=head_sha, results=tuple(results))
    finally:
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "remove", "--force", str(wt_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        shutil.rmtree(wt_root, ignore_errors=True)
