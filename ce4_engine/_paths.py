"""Shared repo-relative path normalization and recursive glob matching (Python 3.14)."""

from __future__ import annotations

import os
from pathlib import PurePosixPath
import posixpath
import re

HEX40_RE = re.compile(r"^[0-9a-f]{40}$")


class PathValidationError(ValueError):
    """Raised when a repo-relative path or git SHA is malformed or escapes repo root."""


def require_hex40_sha(sha: str, *, label: str = "sha") -> str:
    cleaned = sha.strip().lower()
    if not HEX40_RE.match(cleaned):
        raise PathValidationError(f"{label} must be a 40-char lowercase hex commit SHA, got {sha!r}")
    return cleaned


def normalize_repo_relpath(raw_path: str) -> str:
    """Normalize a repo-relative POSIX path without stripping leading dots from dotfiles.

    Rejects empty paths, NUL bytes, absolute paths, drive letters, and `..` traversal.
    """
    if not isinstance(raw_path, str) or "\x00" in raw_path:
        raise PathValidationError(f"invalid path: {raw_path!r}")
    s = raw_path.strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    if not s or s.startswith("/") or (len(s) >= 2 and s[1] == ":"):
        raise PathValidationError(f"path must be repo-relative, got {raw_path!r}")
    norm = posixpath.normpath(s)
    if norm in {".", ".."} or norm.startswith("../") or "/../" in norm:
        raise PathValidationError(f"path traversal rejected: {raw_path!r}")
    return norm


def matches_glob(rel_path: str, pattern: str) -> bool:
    """Recursive, dotfile-safe, case-insensitive POSIX glob matcher using Python 3.14 full_match."""
    norm = normalize_repo_relpath(rel_path)
    pat = pattern.strip().replace("\\", "/")
    while pat.startswith("./"):
        pat = pat[2:]
    if not pat:
        return False

    p_lower = PurePosixPath(norm.lower())
    pat_lower = pat.lower()

    # Root-level patterns like "*.py" or "pyproject.toml" match ONLY at repo root
    if "/" not in pat_lower:
        return "/" not in norm and p_lower.full_match(pat_lower)

    # Full recursive match (supports tools/*broker*/**, .github/**, **/conftest.py, etc.)
    if p_lower.full_match(pat_lower):
        return True

    # Also match nested critical directories when pattern is "auth/**" -> "**/auth/**"
    if not pat_lower.startswith("**/") and pat_lower.endswith("/**") and pat_lower.count("/") == 1:
        if p_lower.full_match(f"**/{pat_lower}"):
            return True

    return False


def scrubbed_subprocess_env() -> dict[str, str]:
    """Build a child env stripped of FORBIDDEN_SEAT_ENV_KEYS with PYTHONDONTWRITEBYTECODE=1."""
    from ce4_core.launch_invariants import FORBIDDEN_SEAT_ENV_KEYS

    env = {
        k: v
        for k, v in os.environ.items()
        if k not in FORBIDDEN_SEAT_ENV_KEYS
        and not k.upper().endswith(("_PEM", "_PRIVATE_KEY", "_API_KEY", "_TOKEN"))
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env
