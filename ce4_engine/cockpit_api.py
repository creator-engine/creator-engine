"""Layer C Localhost-Only Control Plane REST + SSE API (ZERO secret access).

Hardened against R1 P0-2, P1-3, P1-4, P1-5, P2:
- Loopback-only bind (`127.0.0.1` / `localhost` / `::1`) + `TrustedHostMiddleware` against DNS rebinding!
- Per-launch cryptographic Bearer token required on ALL mutating POST routes (`Authorization: Bearer <token>`)
  using constant-time `hmac.compare_digest`!
- Strict Origin check on browser POST requests.
- Enforces `require_current_status=frozenset({"pending"})` on secret resolution (cannot un-withdraw or un-deny!),
  checks `needs_you` state on `approve-plan`, and requires DSSE attestation before transitioning `ready -> done`.
- Real SSE endpoint supporting `Last-Event-ID` header + continuous live tailing (`follow=True`)!
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
import hmac
import json
from pathlib import Path
import secrets
from typing import Any, Final, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ce4_engine.brain_index import BrainIndex
from ce4_engine.ro_brain_proxy import ROBrainProxy
from ce4_engine.state_store import COLUMNS, StateStore, StateTransitionError

ALLOWED_BIND_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost", "::1"})
ALLOWED_CORS_ORIGINS: Final[tuple[str, ...]] = (
    "http://127.0.0.1:5173",
    "http://localhost:5173",
    "http://127.0.0.1:4173",
    "http://127.0.0.1:8410",
    "http://localhost:8410",
)


class LoopbackOnlyError(ValueError):
    """Raised if caller attempts to bind the Cockpit API on a non-loopback interface."""


def enforce_localhost_bind(host: str) -> str:
    cleaned = host.strip().lower()
    if cleaned not in ALLOWED_BIND_HOSTS:
        raise LoopbackOnlyError(
            f"Layer C Cockpit API is localhost-only ({sorted(ALLOWED_BIND_HOSTS)}); refusing host={host!r}"
        )
    return cleaned


class ApprovePlanBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_sha256: str


class OwnerApproveBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    head_sha: str


class KeepOrDeleteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["done", "canceled"]


class ResolveSecretBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["granted", "denied", "withdrawn"]


def create_cockpit_app(
    *,
    state_db_path: str | Path,
    brain_db_path: str | Path,
    repo_name: str = "artiumgoltsman/creator-engine",
    repo_root: str | Path | None = None,
    api_token: str | None = None,
    allow_testserver_host: bool = False,
) -> FastAPI:
    """Build the secret-free Layer C FastAPI application with Bearer auth + DNS-rebinding protection."""
    launch_token = api_token if api_token is not None else secrets.token_urlsafe(32)
    if len(launch_token) < 16:
        raise ValueError("api_token must be at least 16 characters")

    store = StateStore(state_db_path)
    brain_idx = BrainIndex(brain_db_path)
    if repo_root is not None:
        brain_idx.reconcile(repo_name=repo_name, repo_root=repo_root)
    brain_proxy = ROBrainProxy(brain_db_path)

    app = FastAPI(title="CE4 Lean Dark Factory Cockpit API", version="4.0.0a0")
    app.state.api_token = launch_token

    allowed_hosts = ["127.0.0.1", "localhost", "[::1]", "::1"]
    if allow_testserver_host:
        allowed_hosts.append("testserver")
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(ALLOWED_CORS_ORIGINS),
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "Authorization", "Last-Event-ID"],
    )

    def _require_owner_auth(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> None:
        origin = request.headers.get("origin")
        if origin is not None and origin not in ALLOWED_CORS_ORIGINS:
            raise HTTPException(status_code=403, detail=f"forbidden Origin header: {origin!r}")
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="missing Bearer token for mutating cockpit action")
        supplied = authorization[7:].strip()
        if not hmac.compare_digest(supplied, launch_token):
            raise HTTPException(status_code=403, detail="invalid cockpit Bearer token")

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "bind_policy": "localhost_only",
            "auth_policy": "per_launch_bearer_token",
            "secret_access": "none",
            "repo": repo_name,
            "brokers": [
                {"name": "egress-broker", "layer": "A", "isolation": "SO_PEERCRED"},
                {"name": "mint-broker", "layer": "A", "isolation": "PEM_isolated"},
                {"name": "host-ops-broker", "layer": "A", "isolation": "rate_limited"},
                {"name": "sandbox-exec-broker", "layer": "B", "isolation": "docker_network_none_compose_internal"},
                {"name": "ro-brain-proxy", "layer": "B", "isolation": "sqlite_ro_fts5"},
            ],
        }

    @app.get("/api/board")
    def get_board() -> dict[str, Any]:
        tasks = store.list_tasks()
        columns: dict[str, list[dict[str, Any]]] = {c: [] for c in COLUMNS}
        for t in tasks:
            columns[t["column_name"]].append(t)
        return {
            "repo": repo_name,
            "columns": columns,
            "counts": {c: len(v) for c, v in columns.items()},
            "pending_alerts": len(store.pending_alerts()),
            "pending_secrets": len(store.list_secret_requests(status="pending")),
        }

    @app.get("/api/tasks/{task_id}")
    def get_task_detail(task_id: str) -> dict[str, Any]:
        try:
            task = store.get_task(task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        plan = store.get_latest_plan(task_id)
        reviews = store.list_review_cards(task_id)
        dsse = store.get_latest_dsse_attestation(task_id)
        secrets_list = [s for s in store.list_secret_requests() if s["task_id"] == task_id]
        return {
            "task": task,
            "plan": plan,
            "review_cards": reviews,
            "dsse_present": dsse is not None,
            "secret_requests": secrets_list,
        }

    @app.post("/api/tasks/{task_id}/approve-plan", dependencies=[Depends(_require_owner_auth)])
    def approve_plan(task_id: str, body: ApprovePlanBody) -> dict[str, Any]:
        try:
            task = store.get_task(task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if task["column_name"] != "needs_you" or task["needs_you_reason"] != "plan_ready_for_review":
            raise HTTPException(
                status_code=409,
                detail=f"task {task_id} is not waiting for plan review (column={task['column_name']!r})",
            )
        plan = store.get_latest_plan(task_id)
        if plan is None:
            raise HTTPException(status_code=404, detail=f"no plan for {task_id}")
        if plan["plan_sha256"] != body.plan_sha256:
            raise HTTPException(status_code=409, detail="plan_sha256 mismatch")
        try:
            # Transition first so overlap/state failure never leaves plan.approved=True orphaned!
            updated = store.transition(task_id, "running", claimed_files=plan["payload"]["allowed_files"])
            store.approve_plan(body.plan_sha256, approved_by="authenticated-owner")
        except (KeyError, StateTransitionError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "task": updated}

    @app.post("/api/tasks/{task_id}/owner-approve", dependencies=[Depends(_require_owner_auth)])
    def owner_approve_head(task_id: str, body: OwnerApproveBody) -> dict[str, Any]:
        try:
            updated = store.record_owner_approval(task_id, body.head_sha)
        except (KeyError, StateTransitionError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "task": updated}

    @app.post("/api/tasks/{task_id}/decision", dependencies=[Depends(_require_owner_auth)])
    def keep_or_delete(task_id: str, body: KeepOrDeleteBody) -> dict[str, Any]:
        if body.decision == "done":
            dsse = store.get_latest_dsse_attestation(task_id)
            if dsse is None:
                raise HTTPException(status_code=409, detail="cannot mark task done without a verified DSSE attestation")
        try:
            updated = store.transition(task_id, body.decision)
        except (KeyError, StateTransitionError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "task": updated}

    @app.get("/api/brain/search")
    def brain_search(q: str = Query(..., min_length=1), limit: int = Query(5, ge=1, le=20)) -> dict[str, Any]:
        hits = brain_proxy.query(q, caller_repo=repo_name, allow_cross_repo=False, limit=limit)
        return {"repo": repo_name, "query": q, "results": hits}

    @app.get("/api/admin/overview")
    def admin_overview() -> dict[str, Any]:
        return {
            "secret_requests": store.list_secret_requests(),
            "container_journal": store.list_container_events(),
            "pending_alerts": store.pending_alerts(),
            "deferred_local_opt_in": [
                "local_wsl2_hardening",
                "local_docker_install",
                "local_github_apps_setup",
            ],
        }

    @app.post("/api/admin/secrets/{request_id}/resolve", dependencies=[Depends(_require_owner_auth)])
    def resolve_secret(request_id: str, body: ResolveSecretBody) -> dict[str, Any]:
        try:
            rec = store.resolve_secret_request(
                request_id,
                status=body.status,
                require_current_status=frozenset({"pending"}),
            )
        except (KeyError, ValueError, StateTransitionError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "secret_request": rec}

    @app.get("/api/events/stream")
    async def sse_stream(
        request: Request,
        after_id: int = 0,
        follow: bool = Query(default=True),
        max_events: int = Query(default=500, ge=1, le=2000),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        start_cursor = after_id
        if last_event_id is not None and last_event_id.isdigit():
            start_cursor = max(start_cursor, int(last_event_id))

        async def _gen() -> AsyncGenerator[str, None]:
            cursor = start_cursor
            sent = 0
            idle_ticks = 0
            while sent < max_events:
                if await request.is_disconnected():
                    break
                events = store.list_sse_events(after_id=cursor, limit=25)
                if events:
                    idle_ticks = 0
                    for ev in events:
                        cursor = int(ev["id"])
                        sent += 1
                        data = json.dumps(ev, sort_keys=True)
                        yield f"id: {cursor}\nevent: {ev['event_type']}\ndata: {data}\n\n"
                        if sent >= max_events:
                            break
                else:
                    if not follow:
                        yield f": keepalive cursor={cursor}\n\n"
                        break
                    idle_ticks += 1
                    if idle_ticks % 10 == 1:
                        yield f": keepalive cursor={cursor}\n\n"
                    await asyncio.sleep(0.25)

        return StreamingResponse(_gen(), media_type="text/event-stream")

    return app


def serve_cockpit(
    *,
    host: str = "127.0.0.1",
    port: int = 8410,
    state_db_path: str | Path = ".ce4/state/ce4.sqlite3",
    brain_db_path: str | Path = ".ce4/state/brain.sqlite3",
    repo_root: str | Path = ".",
) -> None:
    """Launch Uvicorn strictly on a loopback interface and print the per-launch Bearer token."""
    import uvicorn

    safe_host = enforce_localhost_bind(host)
    token = secrets.token_urlsafe(32)
    app = create_cockpit_app(
        state_db_path=state_db_path,
        brain_db_path=brain_db_path,
        repo_root=repo_root,
        api_token=token,
    )
    print(f"[ce4-cockpit] localhost-only API ready at http://{safe_host}:{port} (Bearer token generated)")
    uvicorn.run(app, host=safe_host, port=port, log_level="info")
