"""Thin Stateless Code-Mode MCP Front-Door (ZERO secrets, ZERO PEMs).

Hardened against R1 P0/P1/P2 findings:
- Server-bound `bound_repo` and `bound_task_id`: seat CANNOT spoof `repo_scope` or tamper
  with another task's JIT secret requests!
- Strict argument key enforcement matching `CODE_MODE_TOOL_SCHEMAS` (rejects unexpected keys).
- Checks `SO_PEERCRED` peer UID BEFORE reading any bytes from socket; caps request size (64 KiB)
  and socket timeout (5s); splits strictly on `\\n` (never `splitlines()`).
- Comprehensive secret redaction (GitHub, Stripe `sk_test_`/`sk_live_`, AWS `AKIA`, Slack `xox`,
  Vault `hvs.`, JWTs, PEM private keys) applied to BOTH success AND error responses!
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import re
import socket
import struct
import uuid
from typing import Any, Final

from ce4_engine.ro_brain_proxy import ROBrainProxy
from ce4_engine.sandbox_exec_broker import SandboxRequest, SandboxResult, execute_sandbox
from ce4_engine.state_store import StateStore

MAX_REQUEST_BYTES: Final[int] = 65_536

_TOKEN_REDACT_RE = re.compile(
    r"(?:-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
    r"|gh[pousr]_[A-Za-z0-9_.\-]{8,}"
    r"|github_pat_[A-Za-z0-9_.\-]{8,}"
    r"|(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{8,}"
    r"|sk-[A-Za-z0-9_\-]{12,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|xox[baprs]-[A-Za-z0-9\-]{10,}"
    r"|hvs\.[A-Za-z0-9_\-]{12,}"
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r"|Bearer\s+[A-Za-z0-9._~+/=-]{16,})"
)

CODE_MODE_TOOL_SCHEMAS: Final[tuple[dict[str, Any], ...]] = (
    {
        "name": "exec_sandbox",
        "description": "Run allowlisted argv inside offline --network=none or Compose internal:true sandbox.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["run_id", "argv"],
            "properties": {
                "run_id": {"type": "string"},
                "argv": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "rel_workdir": {"type": "string", "default": "."},
                "mode": {"type": "string", "enum": ["unit", "e2e_compose"], "default": "unit"},
            },
        },
    },
    {
        "name": "ro_brain_query",
        "description": "Deterministic read-only FTS5 breadcrumb lookup scoped to this seat's bound repo.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["query"],
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
            },
        },
    },
    {
        "name": "request_action",
        "description": "Submit value-only broker action (publish_pr, jit_secret_request, withdraw_secret, ops_status).",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["action", "payload"],
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["publish_pr", "jit_secret_request", "withdraw_secret", "ops_status"],
                },
                "payload": {"type": "object"},
            },
        },
    },
)

_ALLOWED_TOOL_KEYS: Final[dict[str, frozenset[str]]] = {
    "exec_sandbox": frozenset({"run_id", "argv", "rel_workdir", "mode"}),
    "ro_brain_query": frozenset({"query", "limit"}),
    "request_action": frozenset({"action", "payload"}),
}


class FrontDoorAuthError(PermissionError):
    """Raised when SO_PEERCRED peer UID is not authorized for the requested tool."""


def redact_payload(obj: Any) -> Any:
    if isinstance(obj, str):
        return _TOKEN_REDACT_RE.sub("[REDACTED]", obj)
    if isinstance(obj, list):
        return [redact_payload(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): redact_payload(v) for k, v in obj.items()}
    return obj


@dataclass
class MCPFrontDoor:
    """Stateless secret-free front-door bound to a specific repo & optional task_id."""

    allowed_peer_uids: frozenset[int]
    bound_repo: str
    host_repo_root: str
    store: StateStore
    brain_proxy: ROBrainProxy
    bound_task_id: str | None = None
    instance_id: str = "default"
    sandbox_executor: Callable[[SandboxRequest], SandboxResult] | None = None
    egress_publish_handler: Callable[[dict[str, Any], str], dict[str, Any]] | None = None
    host_ops_handler: Callable[[dict[str, Any], str], dict[str, Any]] | None = None

    def list_tools(self) -> list[dict[str, Any]]:
        return list(CODE_MODE_TOOL_SCHEMAS)

    def _check_peer_uid(self, peer_uid: int) -> None:
        if peer_uid not in self.allowed_peer_uids:
            raise FrontDoorAuthError(f"SO_PEERCRED peer_uid={peer_uid} not in allowed_peer_uids")

    def dispatch(
        self,
        *,
        peer_uid: int,
        tool_name: str,
        arguments: dict[str, Any],
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Dispatch a tool call authorized STRICTLY by kernel peer_uid and server-bound repo/task."""
        self._check_peer_uid(peer_uid)
        trace_id = f"ce4-{uuid.uuid4().hex[:12]}"
        telemetry_meta = {"trace_id": trace_id, "peer_uid": peer_uid, "client_tag": str((meta or {}).get("client", ""))}

        allowed_keys = _ALLOWED_TOOL_KEYS.get(tool_name)
        if allowed_keys is None:
            return redact_payload({"ok": False, "trace": telemetry_meta, "error": f"unknown tool={tool_name!r}"})
        extra_keys = set(arguments.keys()) - allowed_keys
        if extra_keys:
            return redact_payload(
                {"ok": False, "trace": telemetry_meta, "error": f"unexpected arguments for {tool_name}: {sorted(extra_keys)}"}
            )

        if tool_name == "exec_sandbox":
            mode_val = str(arguments.get("mode", "unit"))
            if mode_val not in {"unit", "e2e_compose"}:
                return {"ok": False, "trace": telemetry_meta, "error": f"invalid sandbox mode={mode_val!r}"}
            raw_run_id = str(arguments["run_id"])
            namespaced_run_id = f"{self.instance_id}-{trace_id}-{raw_run_id}"[:63]
            req = SandboxRequest(
                run_id=namespaced_run_id,
                argv=tuple(str(x) for x in arguments["argv"]),
                rel_workdir=str(arguments.get("rel_workdir", ".")),
                mode=mode_val,  # type: ignore[arg-type]
                task_id=self.bound_task_id,
                instance_id=self.instance_id,
            )
            if self.sandbox_executor is not None:
                res = self.sandbox_executor(req)
            else:
                res = execute_sandbox(req, host_repo_root=self.host_repo_root, store=self.store)
            return redact_payload(
                {
                    "ok": res.exit_code == 0,
                    "trace": telemetry_meta,
                    "run_id": res.run_id,
                    "exit_code": res.exit_code,
                    "stdout": res.stdout,
                    "stderr": res.stderr,
                    "reaped": res.reaped,
                    "trust_tier": res.trust_tier,
                }
            )

        if tool_name == "ro_brain_query":
            # Strictly scoped to server-bound `self.bound_repo` (caller cannot pass repo_scope!)
            hits = self.brain_proxy.query(
                str(arguments["query"]),
                caller_repo=self.bound_repo,
                allow_cross_repo=False,
                limit=int(arguments.get("limit", 5)),
            )
            return redact_payload({"ok": True, "trace": telemetry_meta, "results": hits})

        if tool_name == "request_action":
            action = str(arguments["action"])
            payload = dict(arguments.get("payload") or {})
            if action == "jit_secret_request":
                if self.bound_task_id is None:
                    return {"ok": False, "trace": telemetry_meta, "error": "front_door has no bound_task_id; refusing secret request"}
                if payload.get("task_id") not in (None, self.bound_task_id):
                    return {"ok": False, "trace": telemetry_meta, "error": "cannot request secret for another task"}
                req_id = str(payload.get("request_id") or f"sec-{uuid.uuid4().hex[:8]}")
                rec = self.store.create_secret_request(
                    request_id=req_id,
                    task_id=self.bound_task_id,
                    secret_name=str(payload["secret_name"]),
                    justification=str(payload["justification"]),
                )
                return redact_payload({"ok": True, "trace": telemetry_meta, "secret_request": rec})
            if action == "withdraw_secret":
                if self.bound_task_id is None:
                    return {"ok": False, "trace": telemetry_meta, "error": "front_door has no bound_task_id; refusing withdraw"}
                rec = self.store.resolve_secret_request(
                    str(payload["request_id"]),
                    status="withdrawn",
                    expected_task_id=self.bound_task_id,
                    require_current_status=frozenset({"pending"}),
                )
                return redact_payload({"ok": True, "trace": telemetry_meta, "secret_request": rec})
            if action == "publish_pr":
                if self.egress_publish_handler is None:
                    return {"ok": False, "trace": telemetry_meta, "error": "egress_broker_not_wired"}
                out = self.egress_publish_handler(payload, trace_id)
                return redact_payload({"ok": True, "trace": telemetry_meta, "result": out})
            if action == "ops_status":
                if self.host_ops_handler is None:
                    return {"ok": False, "trace": telemetry_meta, "error": "host_ops_broker_not_wired"}
                out = self.host_ops_handler(payload, trace_id)
                return redact_payload({"ok": True, "trace": telemetry_meta, "result": out})
            return redact_payload({"ok": False, "trace": telemetry_meta, "error": f"unknown action={action!r}"})

        return redact_payload({"ok": False, "trace": telemetry_meta, "error": f"unknown tool={tool_name!r}"})

    def auto_withdraw_task_secrets(self, task_id: str) -> list[str]:
        """Withdraw both pending AND granted JIT secret requests for a task (TSK-477)."""
        withdrawn: list[str] = []
        for status in ("pending", "granted"):
            for req in self.store.list_secret_requests(status=status):
                if req["task_id"] == task_id:
                    self.store.resolve_secret_request(req["request_id"], status="withdrawn")
                    withdrawn.append(req["request_id"])
        return withdrawn


def read_unix_peer_uid(conn: socket.socket) -> int:
    """Extract kernel-verified peer UID from an AF_UNIX connection via SO_PEERCRED."""
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", creds)
    return int(uid)


def handle_unix_connection(conn: socket.socket, front_door: MCPFrontDoor) -> None:
    """Serve one JSON-line Code-Mode request over AF_UNIX with pre-read SO_PEERCRED & size cap."""
    conn.settimeout(5.0)
    peer_uid = read_unix_peer_uid(conn)
    # Fail closed BEFORE reading any bytes from an unauthorized peer!
    if peer_uid not in front_door.allowed_peer_uids:
        resp: dict[str, Any] = {"ok": False, "status": 403, "error": f"SO_PEERCRED peer_uid={peer_uid} unauthorized"}
        conn.sendall((json.dumps(resp, sort_keys=True) + "\n").encode("utf-8"))
        return

    raw = b""
    while b"\n" not in raw:
        chunk = conn.recv(min(16_384, MAX_REQUEST_BYTES - len(raw) + 1))
        if not chunk:
            break
        raw += chunk
        if len(raw) > MAX_REQUEST_BYTES:
            resp = {"ok": False, "status": 413, "error": "request exceeds 64 KiB cap"}
            conn.sendall((json.dumps(resp, sort_keys=True) + "\n").encode("utf-8"))
            return

    line = raw.split(b"\n", 1)[0].decode("utf-8", errors="replace") if raw else "{}"
    try:
        req = json.loads(line)
        resp = front_door.dispatch(
            peer_uid=peer_uid,
            tool_name=str(req.get("tool", "")),
            arguments=dict(req.get("arguments") or {}),
            meta=req.get("_meta"),
        )
    except FrontDoorAuthError as exc:
        resp = redact_payload({"ok": False, "status": 403, "error": str(exc)})
    except Exception as exc:
        resp = redact_payload({"ok": False, "status": 400, "error": str(exc)})
    conn.sendall((json.dumps(resp, sort_keys=True) + "\n").encode("utf-8"))
