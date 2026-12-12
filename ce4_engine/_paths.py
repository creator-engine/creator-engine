"""Shared repo-relative path normalization, recursive glob matching, and allowlisted env."""

from __future__ import annotations

import os
from pathlib import PurePosixPath
import posixpath
import re
from typing import Final

HEX40_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{40}$")

# Strict allowlist of non-secret host env vars passed to sandboxed / prover / compose children
ALLOWED_CHILD_ENV_KEYS: Final[frozenset[str]] = frozenset(
    {
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TERM",
        "TMPDIR",
        "TEMP",
        "TMP",
        "USER",
        "LOGNAME",
        "VIRTUAL_ENV",
        "PYTHONPATH",
        "SYSTEMROOT",
        "COMSPEC",
        "WINDIR",
    }
)


class PathValidationError(ValueError):
    """Raised when a repo-relative path or git SHA is malformed or escapes repo root."""


def require_hex40_sha(sha: str, *, label: str = "sha") -> str:
    cleaned = sha.strip().lower()
    if not HEX40_RE.match(cleaned):
        raise PathValidationError(f"{label} must be a 40-char lowercase hex commit SHA, got {sha!r}")
    return cleaned


def normalize_repo_relpath(raw_path: str) -> str:
    """Normalize a repo-relative POSIX path without stripping leading dots from dotfiles.

    Rejects empty paths, control chars, quotes, absolute paths, drive letters, and `..` traversal.
    """
    if not isinstance(raw_path, str):
        raise PathValidationError(f"invalid path type: {type(raw_path).__name__}")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_path) or '"' in raw_path or "'" in raw_path:
        raise PathValidationError(f"forbidden control char or quote in path: {raw_path!r}")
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

    if p_lower.full_match(pat_lower):
        return True

    if not pat_lower.startswith("**/") and pat_lower.endswith("/**") and pat_lower.count("/") == 1:
        if p_lower.full_match(f"**/{pat_lower}"):
            return True

    return False


def scrubbed_subprocess_env() -> dict[str, str]:
    """Build a strictly allowlisted child env (drops all secrets: AWS, DB, Stripe, SSH, GH, API keys)."""
    env = {k: v for k, v in os.environ.items() if k in ALLOWED_CHILD_ENV_KEYS}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env
