"""Broker 4: Sandbox Execution Broker (`sandbox-exec-broker`).

Hardened against R1 P1/P2 findings:
- Strict allowlist `ALLOWED_SANDBOX_BINARIES` (replaces porous denylist!).
- Strict `mode in {"unit", "e2e_compose"}` validation (no silent fallthrough!).
- Leading-dash-safe `DIGEST_IMAGE_RE` (`^[a-z0-9]...`).
- Case-insensitive TCB path guard + `.git` file-vs-dir safe masking (`/dev/null:ro` for file, tmpfs for dir).
- Escapes `$` -> `$$` in Compose YAML strings so Compose NEVER interpolates host env vars!
- Adds `pids_limit: 128`, `mem_limit: "512m"`, bounded output truncation (`MAX_OUTPUT_BYTES`),
  instance-scoped labels (`ce4.instance_id`), and timeouts on all reaper/cleanup calls.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any, Final, Literal

import yaml

from ce4_engine._paths import normalize_repo_relpath, scrubbed_subprocess_env
from ce4_engine.state_store import StateStore

TRUST_BOUNDARY_STATEMENT: Final[str] = (
    "Profile C (--disallowedTools) is an accident shield for trusted code only, "
    "not kernel containment against hostile code."
)

RUN_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{1,63}$")
DIGEST_IMAGE_RE: Final[re.Pattern[str]] = re.compile(
    r"^[a-z0-9][a-z0-9._/-]*(?:@sha256:[0-9a-f]{64}|:ce4-offline-local)$"
)
ALLOWED_SANDBOX_BINARIES: Final[frozenset[str]] = frozenset(
    {"pytest", "python", "python3", "ruff", "ty", "uv", "node", "npm", "vitest", "go", "cargo"}
)
VALID_MODES: Final[frozenset[str]] = frozenset({"unit", "e2e_compose"})
MASKED_TCB_RELPATHS: Final[tuple[str, ...]] = (".git", ".claude", ".codex", ".ce4")
MAX_OUTPUT_BYTES: Final[int] = 262_144


class SandboxExecRefused(ValueError):
    """Raised when a sandbox execution request violates argv, mode, path, image, or TCB rules."""


@dataclass(frozen=True)
class SandboxRequest:
    run_id: str
    argv: tuple[str, ...]
    rel_workdir: str = "."
    mode: Literal["unit", "e2e_compose"] = "unit"
    image_ref: str = "ce4-sandbox:ce4-offline-local"
    timeout_seconds: float = 60.0
    task_id: str | None = None
    instance_id: str = "default"


@dataclass(frozen=True)
class SandboxResult:
    run_id: str
    mode: str
    exit_code: int
    stdout: str
    stderr: str
    reaped: bool
    trust_tier: str


def _escape_compose_dollar(val: str) -> str:
    return val.replace("$", "$$")


def _truncate_output(text: str) -> str:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= MAX_OUTPUT_BYTES:
        return text
    return raw[:MAX_OUTPUT_BYTES].decode("utf-8", errors="replace") + "\n...[TRUNCATED]"


def validate_sandbox_request(req: SandboxRequest) -> str:
    """Validate run_id, mode, argv allowlist, image_ref, and case-insensitive rel_workdir fail-closed."""
    if not RUN_ID_RE.match(req.run_id):
        raise SandboxExecRefused(f"invalid run_id={req.run_id!r}")
    if not RUN_ID_RE.match(req.instance_id):
        raise SandboxExecRefused(f"invalid instance_id={req.instance_id!r}")
    if req.mode not in VALID_MODES:
        raise SandboxExecRefused(f"invalid sandbox mode={req.mode!r}; must be one of {sorted(VALID_MODES)}")
    if not req.argv or any(not isinstance(a, str) or "\x00" in a for a in req.argv):
        raise SandboxExecRefused("argv must be a non-empty tuple of clean strings")
    raw_bin = req.argv[0]
    if "/" in raw_bin or "\\" in raw_bin:
        raise SandboxExecRefused(f"sandbox argv[0] must be a bare allowlisted command name, got path {raw_bin!r}")
    binary = raw_bin.lower()
    if binary not in ALLOWED_SANDBOX_BINARIES:
        raise SandboxExecRefused(
            f"binary {binary!r} not in ALLOWED_SANDBOX_BINARIES={sorted(ALLOWED_SANDBOX_BINARIES)}"
        )
    if not DIGEST_IMAGE_RE.match(req.image_ref):
        raise SandboxExecRefused(
            f"image_ref must be digest-pinned (@sha256:...) or pre-baked ':ce4-offline-local', got {req.image_ref!r}"
        )
    if req.rel_workdir.strip() in {"", "."}:
        return "."
    norm_wd = normalize_repo_relpath(req.rel_workdir)
    norm_low = norm_wd.lower()
    for masked in MASKED_TCB_RELPATHS:
        if norm_low == masked or norm_low.startswith(masked + "/"):
            raise SandboxExecRefused(f"rel_workdir cannot target masked TCB path {masked!r}")
    return norm_wd


def build_unit_docker_argv(
    req: SandboxRequest,
    *,
    host_repo_root: str | Path,
) -> list[str]:
    """Build hardened offline `docker run` argv with --network=none and masked TCB paths."""
    norm_wd = validate_sandbox_request(req)
    repo = Path(host_repo_root).resolve()
    container_wd = "/workspace" if norm_wd == "." else f"/workspace/{norm_wd}"
    cmd = [
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--user",
        "10001:10001",
        "--pids-limit=128",
        "--memory=512m",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=64m",
        "--label",
        f"ce4.run_id={req.run_id}",
        "--label",
        f"ce4.instance_id={req.instance_id}",
        "--label",
        "ce4.managed=true",
        "-e",
        "PYTHONDONTWRITEBYTECODE=1",
        "-v",
        f"{repo}:/workspace:ro",
    ]
    for masked in MASKED_TCB_RELPATHS:
        p = repo / masked
        if p.is_dir():
            cmd.extend(["--tmpfs", f"/workspace/{masked}:ro,noexec,nosuid,size=1m"])
        elif p.is_file():
            # Git worktrees use a `.git` file: mask file with /dev/null:ro
            cmd.extend(["-v", f"/dev/null:/workspace/{masked}:ro"])
    cmd.extend(["-w", container_wd, req.image_ref, *req.argv])
    return cmd


def render_internal_compose_yaml(
    req: SandboxRequest,
    *,
    host_repo_root: str | Path,
) -> dict[str, Any]:
    """Generate a host-owned Docker Compose v2 spec with internal:true, zero host ports, and $$ escaping."""
    norm_wd = validate_sandbox_request(req)
    repo = Path(host_repo_root).resolve()
    container_wd = "/workspace" if norm_wd == "." else f"/workspace/{norm_wd}"
    volumes = [f"{_escape_compose_dollar(str(repo))}:/workspace:ro"]
    tmpfs_mounts = ["/tmp:rw,noexec,nosuid,size=64m"]
    for masked in MASKED_TCB_RELPATHS:
        p = repo / masked
        if p.is_dir():
            tmpfs_mounts.append(f"/workspace/{masked}:ro,noexec,nosuid,size=1m")
        elif p.is_file():
            volumes.append(f"/dev/null:/workspace/{masked}:ro")
    return {
        "networks": {
            "ce4_isolated": {
                "driver": "bridge",
                "internal": True,
            }
        },
        "services": {
            "sandbox": {
                "image": _escape_compose_dollar(req.image_ref),
                "pull_policy": "never",
                "read_only": True,
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "pids_limit": 128,
                "mem_limit": "512m",
                "networks": ["ce4_isolated"],
                "ports": [],
                "working_dir": _escape_compose_dollar(container_wd),
                "volumes": volumes,
                "tmpfs": tmpfs_mounts,
                "environment": {"PYTHONDONTWRITEBYTECODE": "1"},
                "labels": {
                    "ce4.run_id": _escape_compose_dollar(req.run_id),
                    "ce4.instance_id": _escape_compose_dollar(req.instance_id),
                    "ce4.managed": "true",
                },
                "command": [_escape_compose_dollar(a) for a in req.argv],
            }
        },
    }


def wrap_with_systemd_user_scope(argv: list[str] | tuple[str, ...], *, unit_name: str) -> list[str]:
    """Wrap a Profile C Builder invocation in `systemd-run --user --scope` when systemd user bus is active."""
    if not RUN_ID_RE.match(unit_name):
        raise SandboxExecRefused(f"invalid systemd scope unit_name={unit_name!r}")
    if shutil.which("systemd-run") is None:
        return list(argv)
    probe = subprocess.run(
        ["systemd-run", "--user", "--scope", "--quiet", "true"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if probe.returncode != 0:
        return list(argv)
    return ["systemd-run", "--user", "--scope", "--quiet", f"--unit=ce4-{unit_name}", "--", *argv]


def reap_orphan_sandboxes(*, instance_id: str = "default", store: StateStore | None = None) -> list[str]:
    """Instance-scoped startup orphan reaper: removes ONLY containers for `ce4.instance_id`.

    NEVER deletes `/tmp` blindly (preserves live AF_UNIX broker sockets).
    """
    if shutil.which("docker") is None:
        return []
    ps = subprocess.run(
        [
            "docker",
            "ps",
            "-aq",
            "--filter",
            "label=ce4.managed=true",
            "--filter",
            f"label=ce4.instance_id={instance_id}",
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if ps.returncode != 0:
        return []
    ids = [cid.strip() for cid in ps.stdout.splitlines() if cid.strip()]
    reaped: list[str] = []
    for cid in ids:
        rm = subprocess.run(["docker", "rm", "-f", "-v", cid], capture_output=True, text=True, timeout=15, check=False)
        if rm.returncode == 0:
            reaped.append(cid)
            if store is not None:
                store.log_container_event(run_id="startup-reaper", event="orphan_reaped", container_ref=cid)
    return reaped


def execute_sandbox(
    req: SandboxRequest,
    *,
    host_repo_root: str | Path,
    store: StateStore | None = None,
) -> SandboxResult:
    """Execute a validated SandboxRequest via Docker (--network=none or Compose internal:true)."""
    validate_sandbox_request(req)
    if shutil.which("docker") is None:
        raise SandboxExecRefused("docker binary not available on host (DEFERRED_UNTIL_OWNER_LOCAL_OPT_IN)")

    if store is not None:
        store.log_container_event(
            run_id=req.run_id,
            task_id=req.task_id,
            event="sandbox_start",
            detail={"mode": req.mode, "image": req.image_ref, "argv0": req.argv[0]},
        )

    child_env = scrubbed_subprocess_env()
    if req.mode == "unit":
        cmd = build_unit_docker_argv(req, host_repo_root=host_repo_root)
        try:
            proc = subprocess.run(
                cmd,
                env=child_env,
                capture_output=True,
                text=True,
                timeout=req.timeout_seconds,
                check=False,
            )
            rc, out, err = proc.returncode, _truncate_output(proc.stdout), _truncate_output(proc.stderr)
        except subprocess.TimeoutExpired as exc:
            rc, out, err = -1, "", f"timeout after {req.timeout_seconds}s: {exc}"
        finally:
            ps = subprocess.run(
                [
                    "docker",
                    "ps",
                    "-aq",
                    "--filter",
                    f"label=ce4.run_id={req.run_id}",
                    "--filter",
                    f"label=ce4.instance_id={req.instance_id}",
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            for cid in [x.strip() for x in ps.stdout.splitlines() if x.strip()]:
                subprocess.run(["docker", "rm", "-f", "-v", cid], capture_output=True, timeout=15, check=False)
        if store is not None:
            store.log_container_event(
                run_id=req.run_id,
                task_id=req.task_id,
                event="sandbox_reaped",
                detail={"exit_code": rc},
            )
        return SandboxResult(
            run_id=req.run_id,
            mode=req.mode,
            exit_code=rc,
            stdout=out,
            stderr=err,
            reaped=True,
            trust_tier="container_network_none",
        )

    # E2E/DB mode: host-owned Compose internal:true with unique hash project name + guaranteed compose down -v
    spec = render_internal_compose_yaml(req, host_repo_root=host_repo_root)
    digest_suffix = hashlib.sha256(f"{req.instance_id}:{req.run_id}".encode("utf-8")).hexdigest()[:12]
    project_name = f"ce4-{digest_suffix}"
    tmp_dir = Path(tempfile.mkdtemp(prefix="ce4-compose-"))
    compose_file = tmp_dir / "docker-compose.yml"
    compose_file.write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
    try:
        proc = subprocess.run(
            ["docker", "compose", "-p", project_name, "-f", str(compose_file), "run", "--rm", "--no-deps", "sandbox"],
            env=child_env,
            capture_output=True,
            text=True,
            timeout=req.timeout_seconds,
            check=False,
        )
        rc, out, err = proc.returncode, _truncate_output(proc.stdout), _truncate_output(proc.stderr)
    except subprocess.TimeoutExpired as exc:
        rc, out, err = -1, "", f"compose timeout after {req.timeout_seconds}s: {exc}"
    finally:
        subprocess.run(
            ["docker", "compose", "-p", project_name, "-f", str(compose_file), "down", "-v", "--remove-orphans"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        shutil.rmtree(tmp_dir, ignore_errors=True)
    if store is not None:
        store.log_container_event(
            run_id=req.run_id,
            task_id=req.task_id,
            event="compose_down_reaped",
            detail={"project": project_name, "exit_code": rc},
        )
    return SandboxResult(
        run_id=req.run_id,
        mode=req.mode,
        exit_code=rc,
        stdout=out,
        stderr=err,
        reaped=True,
        trust_tier="compose_internal_true",
    )


def probe_profile_c_disallowed_tools(*, cli_binary: str = "claude") -> dict[str, Any]:
    """Live-probe whether the local harness CLI supports --disallowedTools; recommend fallback if absent."""
    path = shutil.which(cli_binary)
    if path is None:
        return {
            "binary": cli_binary,
            "available": False,
            "supports_disallowed_tools": False,
            "recommended_profile": "A",
            "trust_note": TRUST_BOUNDARY_STATEMENT,
        }
    proc = subprocess.run([path, "--help"], capture_output=True, text=True, timeout=10, check=False)
    help_text = (proc.stdout or "") + (proc.stderr or "")
    supports = "--disallowedTools" in help_text or "--disallowed-tools" in help_text
    return {
        "binary": cli_binary,
        "path": path,
        "available": True,
        "supports_disallowed_tools": supports,
        "recommended_profile": "C" if supports else "A",
        "trust_note": TRUST_BOUNDARY_STATEMENT,
    }
