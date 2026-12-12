"""Host-Controller-only Guarded Paths & 3-Lane Merge Classifier.

Hard-stop security invariants:
- ALWAYS reads `guarded-paths.yaml` from a validated 40-hex git `base_sha`
  (`git show <base_sha>:guarded-paths.yaml`), NEVER from PR head or working tree.
- Derives diff facts (`changed_files`, `diff_lines`, `edited_or_deleted_existing_tests`,
  `diff_sha256`) DIRECTLY from git (`git diff <base_sha>..<head_sha>`), NEVER trusting
  caller-asserted diff summaries.
- Uses dotfile-safe recursive `matches_glob` (Python 3.14 `full_match`), so `.github/**`,
  `.claude/**`, `.codex/**`, `tools/*broker*/**`, and nested `**/auth/**` / `**/migrations/**`
  all match reliably.
- Semantic escalation (`critic_owner_approval_required=True`) promotes any change to `lane_2_guarded`.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import subprocess
from typing import Any

import yaml

from ce4_engine._paths import matches_glob, normalize_repo_relpath, require_hex40_sha


class GuardedPolicyError(RuntimeError):
    """Raised when base_sha guarded-paths.yaml or git diff facts cannot be verified."""


@dataclass(frozen=True)
class GitDiffFacts:
    base_sha: str
    head_sha: str
    changed_files: tuple[str, ...]
    added_files: tuple[str, ...]
    modified_or_deleted_files: tuple[str, ...]
    edited_or_deleted_existing_tests: tuple[str, ...]
    diff_lines: int
    diff_sha256: str


@dataclass(frozen=True)
class LaneDecision:
    lane: str  # lane_0_fast_path | lane_1_unguarded | lane_2_guarded
    base_sha: str
    guarded_hits: tuple[str, ...]
    dual_review_hits: tuple[str, ...]
    owner_approval_required: bool
    dual_review_required: bool
    reasons: tuple[str, ...]


def _is_existing_test_path(rel_path: str) -> bool:
    norm = normalize_repo_relpath(rel_path)
    name = Path(norm).name
    return (
        norm.startswith("tests/")
        or "/tests/" in norm
        or name.startswith("test_")
        or name.endswith(("_test.py", "_test.go", ".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx"))
    )


def compute_git_diff_facts(repo_path: str | Path, *, base_sha: str, head_sha: str) -> GitDiffFacts:
    """Derive tamper-proof diff facts directly from git between 40-hex base_sha and head_sha."""
    base = require_hex40_sha(base_sha, label="base_sha")
    head = require_hex40_sha(head_sha, label="head_sha")
    repo = str(repo_path)

    # Verify base_sha is an ancestor of head_sha (prevents arbitrary base spoofing)
    anc = subprocess.run(
        ["git", "-C", repo, "merge-base", "--is-ancestor", base, head],
        capture_output=True,
        text=True,
        check=False,
    )
    if anc.returncode != 0:
        raise GuardedPolicyError(f"base_sha {base} is not an ancestor of head_sha {head}")

    # Use -c core.quotePath=false and -z so non-ASCII filenames are NEVER C-quoted/mangled!
    ns = subprocess.run(
        ["git", "-C", repo, "-c", "core.quotePath=false", "diff", "-z", "--name-status", "--no-renames", f"{base}..{head}"],
        capture_output=True,
        check=False,
    )
    if ns.returncode != 0:
        raise GuardedPolicyError(f"git diff --name-status failed: {ns.stderr.decode('utf-8', errors='replace').strip()}")

    changed: list[str] = []
    added: list[str] = []
    mod_or_del: list[str] = []
    tokens = [t.decode("utf-8") for t in ns.stdout.split(b"\x00") if t]
    idx = 0
    while idx + 1 < len(tokens):
        status = tokens[idx].strip()
        rel = normalize_repo_relpath(tokens[idx + 1])
        idx += 2
        changed.append(rel)
        if status == "A":
            added.append(rel)
        else:
            mod_or_del.append(rel)

    num = subprocess.run(
        ["git", "-C", repo, "-c", "core.quotePath=false", "diff", "-z", "--numstat", f"{base}..{head}"],
        capture_output=True,
        check=False,
    )
    if num.returncode != 0:
        raise GuardedPolicyError(f"git diff --numstat failed: {num.stderr.decode('utf-8', errors='replace').strip()}")
    diff_lines = 0
    for entry in num.stdout.split(b"\x00"):
        if not entry:
            continue
        parts = entry.decode("utf-8", errors="replace").split("\t")
        if len(parts) >= 3:
            ins = int(parts[0]) if parts[0].isdigit() else 100
            dels = int(parts[1]) if parts[1].isdigit() else 100
            diff_lines += ins + dels

    patch = subprocess.run(
        ["git", "-C", repo, "diff", f"{base}..{head}"],
        capture_output=True,
        check=False,
    )
    if patch.returncode != 0:
        raise GuardedPolicyError("git diff patch generation failed")
    diff_sha256 = hashlib.sha256(patch.stdout).hexdigest()

    edited_tests = tuple(sorted(p for p in mod_or_del if _is_existing_test_path(p)))
    return GitDiffFacts(
        base_sha=base,
        head_sha=head,
        changed_files=tuple(sorted(set(changed))),
        added_files=tuple(sorted(set(added))),
        modified_or_deleted_files=tuple(sorted(set(mod_or_del))),
        edited_or_deleted_existing_tests=edited_tests,
        diff_lines=diff_lines,
        diff_sha256=diff_sha256,
    )


def load_guarded_policy_from_base_sha(
    repo_path: str | Path,
    base_sha: str,
    policy_relpath: str = "guarded-paths.yaml",
) -> dict[str, Any]:
    """Read guarded-paths.yaml strictly from 40-hex git object `<base_sha>:guarded-paths.yaml`."""
    base = require_hex40_sha(base_sha, label="base_sha")
    proc = subprocess.run(
        ["git", "-C", str(repo_path), "show", f"{base}:{policy_relpath}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise GuardedPolicyError(
            f"failed to read {policy_relpath} from protected base_sha={base!r}: {proc.stderr.strip()}"
        )
    parsed = yaml.safe_load(proc.stdout)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("guarded_globs"), list):
        raise GuardedPolicyError(f"malformed {policy_relpath} at base_sha={base!r}")
    return parsed


def classify_change_from_policy(
    *,
    policy: dict[str, Any],
    base_sha: str,
    changed_files: list[str] | tuple[str, ...],
    diff_lines: int = 0,
    critic_owner_approval_required: bool = False,
) -> LaneDecision:
    """Classify a PR diff into Lane 0 / Lane 1 / Lane 2 using host-loaded base_sha policy."""
    base = require_hex40_sha(base_sha, label="base_sha")
    guarded_globs = [str(g) for g in policy.get("guarded_globs", [])]
    exceptions = [str(g) for g in policy.get("unguarded_exceptions", [])]
    dual_globs = [
        str(g)
        for g in policy.get("lanes", {}).get("lane_2_guarded", {}).get("require_dual_review_globs", [])
    ]
    lane0_cfg = policy.get("lanes", {}).get("lane_0_fast_path", {})
    lane0_globs = [str(g) for g in lane0_cfg.get("allowed_globs", [])]
    lane0_max_files = int(lane0_cfg.get("max_changed_files", 3))
    lane0_max_lines = int(lane0_cfg.get("max_diff_lines", 40))

    norm_files = sorted({normalize_repo_relpath(f) for f in changed_files if f.strip()})
    guarded_hits: list[str] = []
    dual_hits: list[str] = []
    for path in norm_files:
        if any(matches_glob(path, ex) for ex in exceptions):
            continue
        if any(matches_glob(path, g) for g in guarded_globs):
            guarded_hits.append(path)
        if any(matches_glob(path, g) for g in dual_globs):
            dual_hits.append(path)

    reasons: list[str] = []
    if guarded_hits:
        reasons.append(f"touched guarded paths: {guarded_hits}")
    if critic_owner_approval_required:
        reasons.append("semantic escalation: critic raised owner_approval=required")
    if dual_hits:
        reasons.append(f"dual-review critical domain hit: {dual_hits}")

    if guarded_hits or critic_owner_approval_required:
        return LaneDecision(
            lane="lane_2_guarded",
            base_sha=base,
            guarded_hits=tuple(guarded_hits),
            dual_review_hits=tuple(dual_hits),
            owner_approval_required=True,
            dual_review_required=bool(dual_hits),
            reasons=tuple(reasons),
        )

    is_lane0 = (
        bool(norm_files)
        and len(norm_files) <= lane0_max_files
        and diff_lines <= lane0_max_lines
        and bool(lane0_globs)
        and all(any(matches_glob(f, g) for g in lane0_globs) for f in norm_files)
    )
    if is_lane0:
        return LaneDecision(
            lane="lane_0_fast_path",
            base_sha=base,
            guarded_hits=(),
            dual_review_hits=(),
            owner_approval_required=False,
            dual_review_required=False,
            reasons=("matches lane_0_fast_path small docs/non-guarded criteria",),
        )

    return LaneDecision(
        lane="lane_1_unguarded",
        base_sha=base,
        guarded_hits=(),
        dual_review_hits=(),
        owner_approval_required=False,
        dual_review_required=False,
        reasons=("unguarded code/test change; standard Lane 1 critic+mutation+Ed25519 gate",),
    )


def classify_change_from_base_sha(
    *,
    repo_path: str | Path,
    base_sha: str,
    changed_files: list[str] | tuple[str, ...],
    diff_lines: int = 0,
    critic_owner_approval_required: bool = False,
) -> LaneDecision:
    policy = load_guarded_policy_from_base_sha(repo_path, base_sha)
    return classify_change_from_policy(
        policy=policy,
        base_sha=base_sha,
        changed_files=changed_files,
        diff_lines=diff_lines,
        critic_owner_approval_required=critic_owner_approval_required,
    )


def validate_deploy_contracts(contract_path: str | Path) -> dict[str, Any]:
    """Validate cross-repo deploy-contracts.yaml (app repo <-> ops/edge proxy)."""
    p = Path(contract_path)
    data = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "contracts" not in data or not isinstance(data["contracts"], list):
        raise GuardedPolicyError(f"invalid deploy-contracts.yaml at {p}")
    for idx, c in enumerate(data["contracts"]):
        for req in ("service", "app_repo", "ops_repo", "healthcheck_path", "rollback_compatible"):
            if req not in c:
                raise GuardedPolicyError(f"deploy contract #{idx} missing required field {req!r}")
    return data
