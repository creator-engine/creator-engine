"""Thin Stateless Code-Mode MCP Front-Door (ZERO secrets, ZERO PEMs).

Design (Cloudflare Code Mode / org-ops #2304):
- Exposes ONLY 3 narrow typed tools (~1k tokens instead of dozens of bloated schemas):
  1. `exec_sandbox`    -> routes to Broker 4 (`sandbox_exec_broker`)
  2. `ro_brain_query`  -> routes to Broker 5 (`ro_brain_proxy`)
  3. `request_action`  -> routes to `egress-broker` / `host-ops-broker` / JIT secret request
                          with automatic `withdraw` when task finishes or cancels (TSK-477)
- Auth comes strictly from kernel `SO_PEERCRED` peer UID (NEVER `params._meta`, telemetry only).
- Redacts token-shaped material in responses and stamps `trace_id` for `cmd -> REST` attribution (#2463).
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

_TOKEN_REDACT_RE = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9_.\-]{8,}|github_pat_[A-Za-z0-9_.\-]{8,}|"
    r"sk-[A-Za-z0-9_\-]{12,}|Bearer\s+[A-Za-z0-9._~+/=-]{16,})"
)

CODE_MODE_TOOL_SCHEMAS: Final[tuple[dict[str, Any], ...]] = (
    {
        "name": "exec_sandbox",
        "description": "Run structured argv inside offline --network=none or Compose internal:true sandbox.",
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
        "description": "Deterministic read-only FTS5 breadcrumb lookup (verify against HEAD before acting).",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["query", "repo_scope"],
            "properties": {
                "query": {"type": "string"},
                "repo_scope": {"type": "string"},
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


class FrontDoorAuthError(PermissionError):
    """Raised when SO_PEERCRED peer UID is not authorized for the requested tool."""


def _redact_payload(obj: Any) -> Any:
    if isinstance(obj, str):
        return _TOKEN_REDACT_RE.sub("[REDACTED]", obj)
    if isinstance(obj, list):
        return [_redact_payload(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _redact_payload(v) for k, v in obj.items()}
    return obj


@dataclass
class MCPFrontDoor:
    """Stateless secret-free front-door dispatching 3 Code-Mode tools to isolated brokers."""

    allowed_peer_uids: frozenset[int]
    host_repo_root: str
    store: StateStore
    brain_proxy: ROBrainProxy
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
        """Dispatch a tool call authorized STRICTLY by kernel peer_uid (meta is telemetry only)."""
        self._check_peer_uid(peer_uid)
        trace_id = f"ce4-{uuid.uuid4().hex[:12]}"
        # Never trust meta for auth; record trace_id only
        telemetry_meta = {"trace_id": trace_id, "peer_uid": peer_uid, "client_tag": str((meta or {}).get("client", ""))}

        if tool_name == "exec_sandbox":
            req = SandboxRequest(
                run_id=str(arguments["run_id"]),
                argv=tuple(str(x) for x in arguments["argv"]),
                rel_workdir=str(arguments.get("rel_workdir", ".")),
                mode=arguments.get("mode", "unit"),
                task_id=arguments.get("task_id"),
            )
            if self.sandbox_executor is not None:
                res = self.sandbox_executor(req)
            else:
                res = execute_sandbox(req, host_repo_root=self.host_repo_root, store=self.store)
            return _redact_payload(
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
            hits = self.brain_proxy.query(
                str(arguments["query"]),
                caller_repo=str(arguments["repo_scope"]),
                limit=int(arguments.get("limit", 5)),
            )
            return _redact_payload({"ok": True, "trace": telemetry_meta, "results": hits})

        if tool_name == "request_action":
            action = str(arguments["action"])
            payload = dict(arguments.get("payload") or {})
            if action == "jit_secret_request":
                req_id = str(payload.get("request_id") or f"sec-{uuid.uuid4().hex[:8]}")
                rec = self.store.create_secret_request(
                    request_id=req_id,
                    task_id=str(payload["task_id"]),
                    secret_name=str(payload["secret_name"]),
                    justification=str(payload["justification"]),
                )
                return _redact_payload({"ok": True, "trace": telemetry_meta, "secret_request": rec})
            if action == "withdraw_secret":
                rec = self.store.resolve_secret_request(str(payload["request_id"]), status="withdrawn")
                return _redact_payload({"ok": True, "trace": telemetry_meta, "secret_request": rec})
            if action == "publish_pr":
                if self.egress_publish_handler is None:
                    return {"ok": False, "trace": telemetry_meta, "error": "egress_broker_not_wired"}
                out = self.egress_publish_handler(payload, trace_id)
                return _redact_payload({"ok": True, "trace": telemetry_meta, "result": out})
            if action == "ops_status":
                if self.host_ops_handler is None:
                    return {"ok": False, "trace": telemetry_meta, "error": "host_ops_broker_not_wired"}
                out = self.host_ops_handler(payload, trace_id)
                return _redact_payload({"ok": True, "trace": telemetry_meta, "result": out})
            return {"ok": False, "trace": telemetry_meta, "error": f"unknown action={action!r}"}

        return {"ok": False, "trace": telemetry_meta, "error": f"unknown tool={tool_name!r}"}

    def auto_withdraw_task_secrets(self, task_id: str) -> list[str]:
        """Auto-withdraw all pending JIT secret requests when a task completes or cancels (TSK-477)."""
        withdrawn: list[str] = []
        for req in self.store.list_secret_requests(status="pending"):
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
    """Serve one JSON-line Code-Mode request over AF_UNIX authenticated strictly by SO_PEERCRED."""
    peer_uid = read_unix_peer_uid(conn)
    raw = b""
    while b"\n" not in raw:
        chunk = conn.recv(65536)
        if not chunk:
            break
        raw += chunk
    line = raw.decode("utf-8", errors="replace").splitlines()[0] if raw else "{}"
    try:
        req = json.loads(line)
        resp = front_door.dispatch(
            peer_uid=peer_uid,
            tool_name=str(req.get("tool", "")),
            arguments=dict(req.get("arguments") or {}),
            meta=req.get("_meta"),
        )
    except FrontDoorAuthError as exc:
        resp = {"ok": False, "status": 403, "error": str(exc)}
    except Exception as exc:
        resp = {"ok": False, "status": 400, "error": str(exc)}
    conn.sendall((json.dumps(resp, sort_keys=True) + "\n").encode("utf-8"))
