"""Guarded CE4 launch and review invariants (Layer A TCB).

This module lives in ``guarded_globs`` so an unguarded Lane-1 PR editing
``ce4-models.yaml`` can swap model IDs without ever weakening security
launch flags, cross-family review enforcement, review cycle caps, or the
hard stop against silent subscription-to-paid-API failover.
"""

from __future__ import annotations

from typing import Final

# Hard-stop security invariants (NEVER configurable from unguarded ce4-models.yaml)
ALLOW_SILENT_PAID_FAILOVER: Final[bool] = False
REQUIRE_CROSS_FAMILY_CRITIC: Final[bool] = True
MAX_REVIEW_CYCLES_DEFAULT: Final[int] = 2
MAX_REVIEW_CYCLES_CONVERGING: Final[int] = 3
METERED_API_FAILOVER_HTTP_STATUSES: Final[frozenset[int]] = frozenset({429, 500, 502, 503, 504})

# Ring-0 builder harness launch invariants (Profile C accident shield)
REQUIRED_CLAUDE_FLAGS: Final[tuple[str, ...]] = ("--strict-mcp-config",)
REQUIRED_CLAUDE_DISALLOWED_TOOLS: Final[tuple[str, ...]] = (
    "Bash",
    "WebFetch",
    "WebSearch",
)
FORBIDDEN_SEAT_ENV_KEYS: Final[frozenset[str]] = frozenset(
    {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENBAO_TOKEN",
        "BAO_TOKEN",
        "CE_APPROVAL_KEY",
        "CE4_ED25519_PRIVATE_KEY",
    }
)


class LaunchInvariantViolation(ValueError):
    """Raised when a launch or review configuration violates a guarded invariant."""


def infer_model_family(model_id: str) -> str:
    """Derive canonical model family from a model identifier (never trust self-declared YAML)."""
    lowered = model_id.strip().lower()
    if not lowered:
        raise LaunchInvariantViolation("model_id must be non-empty")
    if lowered.startswith(("claude-", "anthropic/")):
        return "claude"
    if lowered.startswith(("gemini-", "google/")):
        return "gemini"
    if lowered.startswith(("gpt-", "o1", "o3", "o4", "codex", "openai/")):
        return "openai"
    if lowered.startswith(("grok-", "xai/")):
        return "xai"
    if lowered.startswith(("llama", "meta/")):
        return "meta"
    raise LaunchInvariantViolation(f"cannot determine canonical model_family for unknown model_id={model_id!r}")


def enforce_cross_family_review(*, builder_model: str, critic_model: str) -> tuple[str, str]:
    """Fail closed unless critic and builder belong to strictly different model families."""
    builder_family = infer_model_family(builder_model)
    critic_family = infer_model_family(critic_model)
    if REQUIRE_CROSS_FAMILY_CRITIC and builder_family == critic_family:
        raise LaunchInvariantViolation(
            f"cross-family critic invariant violated: builder={builder_model!r} ({builder_family}) "
            f"and critic={critic_model!r} ({critic_family}) share a model family"
        )
    return builder_family, critic_family


def enforce_review_cycle_cap(cycle: int, *, open_round1_blockers: int) -> None:
    """Enforce max_review_cycles=2, or 3 strictly when Round-1 blockers converged to 0."""
    if cycle < 1:
        raise LaunchInvariantViolation(f"review cycle must be >= 1, got {cycle}")
    cap = MAX_REVIEW_CYCLES_CONVERGING if open_round1_blockers == 0 else MAX_REVIEW_CYCLES_DEFAULT
    if cycle > cap:
        raise LaunchInvariantViolation(
            f"review cycle {cycle} exceeds cap={cap} (open_round1_blockers={open_round1_blockers})"
        )


def enforce_no_silent_paid_failover(*, source_profile: str, target_profile: str, explicit_owner_opt_in: bool) -> None:
    """Forbid silent failover from Subscription Lane (Profile C) to Paid API (Profile A)."""
    if source_profile.upper() == "C" and target_profile.upper() == "A" and not explicit_owner_opt_in:
        raise LaunchInvariantViolation(
            "silent failover from Subscription Lane (Profile C) to Paid API (Profile A) is forbidden"
        )


def enforce_claude_launch_args(argv: tuple[str, ...] | list[str], *, profile: str) -> None:
    """Verify guarded Ring-0 flags are present on Claude builder invocations."""
    args = list(argv)
    for flag in REQUIRED_CLAUDE_FLAGS:
        if flag not in args:
            raise LaunchInvariantViolation(f"missing required guarded launch flag {flag!r}")
    if profile.upper() == "C":
        if "--disallowedTools" not in args:
            raise LaunchInvariantViolation("Profile C Claude launch requires --disallowedTools")
        idx = args.index("--disallowedTools")
        disallowed_val = args[idx + 1] if idx + 1 < len(args) else ""
        disallowed_set = {tok.strip() for tok in disallowed_val.split(",") if tok.strip()}
        missing = set(REQUIRED_CLAUDE_DISALLOWED_TOOLS) - disallowed_set
        if missing:
            raise LaunchInvariantViolation(
                f"Profile C --disallowedTools missing required tools: {sorted(missing)}"
            )
