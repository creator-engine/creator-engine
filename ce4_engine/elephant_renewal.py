"""Host-side Elephant PM Context Renewal.

Hardened:
- Surfaces git / forge-read failures explicitly as status='ERROR' / 'UNAVAILABLE'
  instead of silently claiming verified empty lists.
- Reads `ports.json` from an explicit host-owned broker state path (never trusts an
  arbitrary file inside the agent's writable git tree).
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
    worktrees_status: str
    verified_worktrees: tuple[str, ...]
    ports_status: str
    verified_ports: dict[str, Any]
    prs_status: str
    verified_open_prs: tuple[dict[str, Any], ...]
    unverified_pm_notes: tuple[str, ...]
    archived_transcript_path: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "repo_root": self.repo_root,
            "VERIFIED_HOST_FACTS": {
                "worktrees_status": self.worktrees_status,
                "worktrees": list(self.verified_worktrees),
                "ports_status": self.ports_status,
                "ports": self.verified_ports,
                "prs_status": self.prs_status,
                "open_prs": list(self.verified_open_prs),
            },
            "UNVERIFIED_PM_NOTE": list(self.unverified_pm_notes),
            "archived_transcript_path": self.archived_transcript_path,
        }


def _read_git_worktrees(repo_root: Path) -> tuple[str, tuple[str, ...]]:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return f"ERROR:{proc.stderr.strip() or proc.returncode}", ()
    paths = [line.split(" ", 1)[1].strip() for line in proc.stdout.splitlines() if line.startswith("worktree ")]
    return "VERIFIED", tuple(paths)


def _read_broker_ports(host_state_dir: Path) -> tuple[str, dict[str, Any]]:
    ports_file = host_state_dir / "ports.json"
    if not ports_file.is_file():
        return "UNAVAILABLE", {}
    try:
        data = json.loads(ports_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return "ERROR:malformed_json", {}
        return "VERIFIED", data
    except (OSError, json.JSONDecodeError) as exc:
        return f"ERROR:{exc}", {}


def build_elephant_renewal(
    *,
    repo_root: str | Path,
    host_state_dir: str | Path | None = None,
    pm_notes: list[str] | tuple[str, ...] = (),
    forge_read_prs: Callable[[], list[dict[str, Any]]] | None = None,
    cold_transcript_text: str | None = None,
    archive_dir: str | Path | None = None,
) -> RenewalPacket:
    """Assemble a host-verified context renewal packet cleanly isolated from PM prose."""
    root = Path(repo_root).resolve()
    state_dir = Path(host_state_dir).resolve() if host_state_dir is not None else (root / ".ce4" / "state")
    now = datetime.now(timezone.utc)
    wt_status, worktrees = _read_git_worktrees(root)
    ports_status, ports = _read_broker_ports(state_dir)

    if forge_read_prs is None:
        prs_status, open_prs = "UNAVAILABLE", ()
    else:
        try:
            prs_status, open_prs = "VERIFIED", tuple(forge_read_prs())
        except Exception as exc:
            prs_status, open_prs = f"ERROR:{exc}", ()

    archived_path: str | None = None
    if cold_transcript_text is not None:
        target_dir = Path(archive_dir) if archive_dir is not None else (state_dir / "archive")
        target_dir.mkdir(parents=True, exist_ok=True)
        fname = f"elephant-transcript-{now.strftime('%Y%m%dT%H%M%SZ')}.md"
        out = target_dir / fname
        out.write_text(cold_transcript_text, encoding="utf-8")
        archived_path = str(out)

    return RenewalPacket(
        generated_at=now.isoformat(),
        repo_root=str(root),
        worktrees_status=wt_status,
        verified_worktrees=worktrees,
        ports_status=ports_status,
        verified_ports=ports,
        prs_status=prs_status,
        verified_open_prs=open_prs,
        unverified_pm_notes=tuple(n.strip() for n in pm_notes if n.strip()),
        archived_transcript_path=archived_path,
    )
