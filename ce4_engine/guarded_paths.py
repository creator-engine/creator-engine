"""Host-Controller-only Guarded Paths & 3-Lane Merge Classifier.

Hard-stop security invariant:
- ALWAYS loads `guarded-paths.yaml` from git `base_sha` (`git show <base_sha>:guarded-paths.yaml`),
  NEVER from a PR head or working tree.
- Supports semantic escalation (`critic_owner_approval_required=True`) so a critic flagging
  a risk cannot simultaneously pass auto-merge.
- Detects dual-review critical domains (migrations, auth, rbac, billing, security, launch_invariants, brokers).
- Validates explicit cross-repo `deploy-contracts.yaml` when present.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import subprocess
from typing import Any

import yaml


class GuardedPolicyError(RuntimeError):
    """Raised when base_sha guarded-paths.yaml cannot be read or parsed."""


@dataclass(frozen=True)
class LaneDecision:
    lane: str  # lane_0_fast_path | lane_1_unguarded | lane_2_guarded
    base_sha: str
    guarded_hits: tuple[str, ...]
    dual_review_hits: tuple[str, ...]
    owner_approval_required: bool
    dual_review_required: bool
    reasons: tuple[str, ...]


def _matches_glob(rel_path: str, pattern: str) -> bool:
    norm = rel_path.strip().lstrip("./").replace("\\", "/")
    p = PurePosixPath(norm)
    # Match root-level patterns like "*.py" ONLY at root, and "**" globs anywhere
    if "/" not in pattern and not pattern.startswith("**/"):
        return "/" not in norm and p.match(pattern)
    if pattern.endswith("/**"):
        prefix = pattern[:-3]
        if norm == prefix or norm.startswith(prefix + "/"):
            return True
    if pattern.startswith("**/"):
        suffix = pattern[3:]
        if p.name == suffix or p.match(suffix):
            return True
    return p.match(pattern)


def load_guarded_policy_from_base_sha(repo_path: str | Path, base_sha: str, policy_relpath: str = "guarded-paths.yaml") -> dict[str, Any]:
    """Read guarded-paths.yaml strictly from git object `<base_sha>:guarded-paths.yaml`."""
    if not base_sha or any(ch.isspace() for ch in base_sha) or base_sha.startswith("-"):
        raise GuardedPolicyError(f"invalid base_sha={base_sha!r}")
    proc = subprocess.run(
        ["git", "-C", str(repo_path), "show", f"{base_sha}:{policy_relpath}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise GuardedPolicyError(
            f"failed to read {policy_relpath} from protected base_sha={base_sha!r}: {proc.stderr.strip()}"
        )
    parsed = yaml.safe_load(proc.stdout)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("guarded_globs"), list):
        raise GuardedPolicyError(f"malformed {policy_relpath} at base_sha={base_sha!r}")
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

    norm_files = sorted({f.strip().lstrip("./").replace("\\", "/") for f in changed_files if f.strip()})
    guarded_hits: list[str] = []
    dual_hits: list[str] = []
    for path in norm_files:
        if any(_matches_glob(path, ex) for ex in exceptions):
            continue
        if any(_matches_glob(path, g) for g in guarded_globs):
            guarded_hits.append(path)
        if any(_matches_glob(path, g) for g in dual_globs):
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
            base_sha=base_sha,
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
        and all(any(_matches_glob(f, g) for g in lane0_globs) for f in norm_files)
    )
    if is_lane0:
        return LaneDecision(
            lane="lane_0_fast_path",
            base_sha=base_sha,
            guarded_hits=(),
            dual_review_hits=(),
            owner_approval_required=False,
            dual_review_required=False,
            reasons=("matches lane_0_fast_path small docs/non-guarded criteria",),
        )

    return LaneDecision(
        lane="lane_1_unguarded",
        base_sha=base_sha,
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
