"""Broker 4: Sandbox Execution Broker (`sandbox-exec-broker`).

Honest trust boundary (Blueprint §7.3):
- Profile C (`--disallowedTools` on host) is an ACCIDENT SHIELD for trusted code only,
  NOT kernel containment against hostile code. Hostile code or Prod secrets require
  dedicated UID + KVM/microVM (Tier 2).
- Accepts ONLY structured `argv` + validated `rel_workdir` (NEVER shell strings).
- Unit mode: `--network=none --read-only --cap-drop=ALL --security-opt=no-new-privileges:true`
  with TCB paths (`.git`, `.claude`, `.codex`, `.ce4/state`) masked/RO and `ce4.run_id` label.
- E2E/DB mode: host-owned Compose template with `internal: true`, ZERO host ports,
  pre-baked offline image (`--pull=never`), and guaranteed `compose down -v --remove-orphans`.
- Wraps Profile C builder invocations with `systemd-run --user --scope` when available.
- Provides startup orphan reaper (`reap_orphan_sandboxes`) without ever wiping `/tmp` sockets.
"""

from __future__ import annotations

from dataclasses import dataclass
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
DIGEST_IMAGE_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9._/-]+(?:@sha256:[0-9a-f]{64}|:ce4-offline-local)$")
FORBIDDEN_BINARIES: Final[frozenset[str]] = frozenset(
    {"sh", "bash", "zsh", "dash", "fish", "csh", "ksh", "su", "sudo", "docker", "podman", "kubectl", "curl", "wget", "ssh", "nc", "ncat"}
)
MASKED_TCB_RELPATHS: Final[tuple[str, ...]] = (".git", ".claude", ".codex", ".ce4")


class SandboxExecRefused(ValueError):
    """Raised when a sandbox execution request violates argv, path, image, or TCB rules."""


@dataclass(frozen=True)
class SandboxRequest:
    run_id: str
    argv: tuple[str, ...]
    rel_workdir: str = "."
    mode: Literal["unit", "e2e_compose"] = "unit"
    image_ref: str = "ce4-sandbox:ce4-offline-local"
    timeout_seconds: float = 60.0
    task_id: str | None = None


@dataclass(frozen=True)
class SandboxResult:
    run_id: str
    mode: str
    exit_code: int
    stdout: str
    stderr: str
    reaped: bool
    trust_tier: str


def validate_sandbox_request(req: SandboxRequest) -> str:
    """Validate run_id, argv, image_ref, and rel_workdir fail-closed."""
    if not RUN_ID_RE.match(req.run_id):
        raise SandboxExecRefused(f"invalid run_id={req.run_id!r}")
    if not req.argv or any(not isinstance(a, str) or "\x00" in a for a in req.argv):
        raise SandboxExecRefused("argv must be a non-empty tuple of clean strings")
    binary = Path(req.argv[0]).name.lower()
    if binary in FORBIDDEN_BINARIES:
        raise SandboxExecRefused(f"forbidden shell/network/container binary in sandbox argv: {binary!r}")
    if not DIGEST_IMAGE_RE.match(req.image_ref):
        raise SandboxExecRefused(
            f"image_ref must be digest-pinned (@sha256:...) or pre-baked ':ce4-offline-local', got {req.image_ref!r}"
        )
    if req.rel_workdir.strip() in {"", "."}:
        return "."
    norm_wd = normalize_repo_relpath(req.rel_workdir)
    for masked in MASKED_TCB_RELPATHS:
        if norm_wd == masked or norm_wd.startswith(masked + "/"):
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
        "--pids-limit=128",
        "--memory=512m",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,size=64m",
        "--label",
        f"ce4.run_id={req.run_id}",
        "--label",
        "ce4.managed=true",
        "-e",
        "PYTHONDONTWRITEBYTECODE=1",
        "-v",
        f"{repo}:/workspace:ro",
    ]
    # Mask TCB directories inside container with empty read-only tmpfs mounts so secrets/hooks/git are invisible
    for masked in MASKED_TCB_RELPATHS:
        if (repo / masked).exists():
            cmd.extend(["--tmpfs", f"/workspace/{masked}:ro,noexec,nosuid,size=1m"])
    cmd.extend(["-w", container_wd, req.image_ref, *req.argv])
    return cmd


def render_internal_compose_yaml(
    req: SandboxRequest,
    *,
    host_repo_root: str | Path,
) -> dict[str, Any]:
    """Generate a host-owned Docker Compose v2 spec with internal:true and ZERO host ports."""
    norm_wd = validate_sandbox_request(req)
    repo = Path(host_repo_root).resolve()
    container_wd = "/workspace" if norm_wd == "." else f"/workspace/{norm_wd}"
    tmpfs_mounts = ["/tmp:rw,noexec,nosuid,size=64m"]
    for masked in MASKED_TCB_RELPATHS:
        if (repo / masked).exists():
            tmpfs_mounts.append(f"/workspace/{masked}:ro,noexec,nosuid,size=1m")
    return {
        "networks": {
            "ce4_isolated": {
                "driver": "bridge",
                "internal": True,
            }
        },
        "services": {
            "sandbox": {
                "image": req.image_ref,
                "pull_policy": "never",
                "read_only": True,
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "networks": ["ce4_isolated"],
                "ports": [],
                "working_dir": container_wd,
                "volumes": [f"{repo}:/workspace:ro"],
                "tmpfs": tmpfs_mounts,
                "environment": {"PYTHONDONTWRITEBYTECODE": "1"},
                "labels": {
                    "ce4.run_id": req.run_id,
                    "ce4.managed": "true",
                },
                "command": list(req.argv),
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
        check=False,
    )
    if probe.returncode != 0:
        return list(argv)
    return ["systemd-run", "--user", "--scope", "--quiet", f"--unit=ce4-{unit_name}", "--", *argv]


def reap_orphan_sandboxes(*, store: StateStore | None = None) -> list[str]:
    """Startup orphan reaper: removes ONLY containers labeled `ce4.managed=true`.

    NEVER deletes `/tmp` blindly (preserves live AF_UNIX broker sockets).
    """
    if shutil.which("docker") is None:
        return []
    ps = subprocess.run(
        ["docker", "ps", "-aq", "--filter", "label=ce4.managed=true"],
        capture_output=True,
        text=True,
        check=False,
    )
    if ps.returncode != 0:
        return []
    ids = [cid.strip() for cid in ps.stdout.splitlines() if cid.strip()]
    reaped: list[str] = []
    for cid in ids:
        rm = subprocess.run(["docker", "rm", "-f", "-v", cid], capture_output=True, text=True, check=False)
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
            rc, out, err = proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired as exc:
            rc, out, err = -1, "", f"timeout after {req.timeout_seconds}s: {exc}"
        finally:
            # Stop-line guarantee: force-remove any lingering container with this ce4.run_id
            ps = subprocess.run(
                ["docker", "ps", "-aq", "--filter", f"label=ce4.run_id={req.run_id}"],
                capture_output=True,
                text=True,
                check=False,
            )
            for cid in [x.strip() for x in ps.stdout.splitlines() if x.strip()]:
                subprocess.run(["docker", "rm", "-f", "-v", cid], capture_output=True, check=False)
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

    # E2E/DB mode: host-owned Compose internal:true with zero host ports + guaranteed compose down -v
    spec = render_internal_compose_yaml(req, host_repo_root=host_repo_root)
    project_name = f"ce4-{re.sub(r'[^a-z0-9_-]', '', req.run_id.lower())}"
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
        rc, out, err = proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as exc:
        rc, out, err = -1, "", f"compose timeout after {req.timeout_seconds}s: {exc}"
    finally:
        subprocess.run(
            ["docker", "compose", "-p", project_name, "-f", str(compose_file), "down", "-v", "--remove-orphans"],
            capture_output=True,
            text=True,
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
