"""Host-side Elephant PM Context Renewal.

Extracts verified host facts (`git worktree list`, PR state via host `forge_read`
seam — zero `gh auth` in seat — and `.ce4/state/ports.json`) strictly separated
from unverified PM notes (`UNVERIFIED_PM_NOTE`), writes a clean renewal packet,
and archives the cold transcript.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from typing import Any


@dataclass(frozen=True)
class RenewalPacket:
    generated_at: str
    repo_root: str
    verified_worktrees: tuple[str, ...]
    verified_ports: dict[str, Any]
    verified_open_prs: tuple[dict[str, Any], ...]
    unverified_pm_notes: tuple[str, ...]
    archived_transcript_path: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "repo_root": self.repo_root,
            "VERIFIED_HOST_FACTS": {
                "worktrees": list(self.verified_worktrees),
                "ports": self.verified_ports,
                "open_prs": list(self.verified_open_prs),
            },
            "UNVERIFIED_PM_NOTE": list(self.unverified_pm_notes),
            "archived_transcript_path": self.archived_transcript_path,
        }


def _read_git_worktrees(repo_root: Path) -> tuple[str, ...]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return ()
    paths = [line.split(" ", 1)[1].strip() for line in proc.stdout.splitlines() if line.startswith("worktree ")]
    return tuple(paths)


def _read_broker_ports(repo_root: Path) -> dict[str, Any]:
    ports_file = repo_root / ".ce4" / "state" / "ports.json"
    if not ports_file.is_file():
        return {}
    try:
        data = json.loads(ports_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def build_elephant_renewal(
    *,
    repo_root: str | Path,
    pm_notes: list[str] | tuple[str, ...] = (),
    forge_read_prs: Callable[[], list[dict[str, Any]]] | None = None,
    cold_transcript_text: str | None = None,
    archive_dir: str | Path | None = None,
) -> RenewalPacket:
    """Assemble a host-verified context renewal packet cleanly isolated from PM prose."""
    root = Path(repo_root).resolve()
    now = datetime.now(timezone.utc)
    worktrees = _read_git_worktrees(root)
    ports = _read_broker_ports(root)
    open_prs = tuple(forge_read_prs()) if forge_read_prs is not None else ()

    archived_path: str | None = None
    if cold_transcript_text is not None:
        target_dir = Path(archive_dir) if archive_dir is not None else (root / ".ce4" / "archive")
        target_dir.mkdir(parents=True, exist_ok=True)
        fname = f"elephant-transcript-{now.strftime('%Y%m%dT%H%M%SZ')}.md"
        out = target_dir / fname
        out.write_text(cold_transcript_text, encoding="utf-8")
        archived_path = str(out)

    return RenewalPacket(
        generated_at=now.isoformat(),
        repo_root=str(root),
        verified_worktrees=worktrees,
        verified_ports=ports,
        verified_open_prs=open_prs,
        unverified_pm_notes=tuple(n.strip() for n in pm_notes if n.strip()),
        archived_transcript_path=archived_path,
    )
