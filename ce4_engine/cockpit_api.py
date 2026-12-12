"""Layer C Localhost-Only Control Plane REST + SSE API (ZERO secret access).

Hard-stop invariants (AGENTS.md rule 2 & Blueprint §2.3):
- Strictly localhost-only (`127.0.0.1` / `::1` / `localhost`); refuses binding any non-loopback host!
- Zero access to PEM keys, GitHub tokens, or Ed25519 private keys.
- Reads/writes ONLY to host `StateStore` (SQLite WAL) and `ROBrainProxy` (mode=ro FTS5).
- Serves REST + SSE (`text/event-stream`) powering all 4 Captain-style Cockpit screens.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
import json
from pathlib import Path
from typing import Any, Final, Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict

from ce4_engine.brain_index import BrainIndex
from ce4_engine.ro_brain_proxy import ROBrainProxy
from ce4_engine.state_store import COLUMNS, StateStore, StateTransitionError

ALLOWED_BIND_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost", "::1"})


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
    approved_by: str = "owner"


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
) -> FastAPI:
    """Build the secret-free Layer C FastAPI application backed by SQLite WAL + RO FTS5 Brain."""
    store = StateStore(state_db_path)
    brain_idx = BrainIndex(brain_db_path)
    if repo_root is not None:
        brain_idx.reconcile(repo_name=repo_name, repo_root=repo_root)
    brain_proxy = ROBrainProxy(brain_db_path)

    app = FastAPI(title="CE4 Lean Dark Factory Cockpit API", version="4.0.0a0")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://127.0.0.1:5173", "http://localhost:5173", "http://127.0.0.1:4173"],
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type"],
    )

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "bind_policy": "localhost_only",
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

    @app.post("/api/tasks/{task_id}/approve-plan")
    def approve_plan(task_id: str, body: ApprovePlanBody) -> dict[str, Any]:
        plan = store.get_latest_plan(task_id)
        if plan is None:
            raise HTTPException(status_code=404, detail=f"no plan for {task_id}")
        if plan["plan_sha256"] != body.plan_sha256:
            raise HTTPException(status_code=409, detail="plan_sha256 mismatch")
        try:
            store.approve_plan(body.plan_sha256, approved_by=body.approved_by)
            updated = store.transition(task_id, "running", claimed_files=plan["payload"]["allowed_files"])
        except (KeyError, StateTransitionError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "task": updated}

    @app.post("/api/tasks/{task_id}/owner-approve")
    def owner_approve_head(task_id: str, body: OwnerApproveBody) -> dict[str, Any]:
        try:
            updated = store.record_owner_approval(task_id, body.head_sha)
        except (KeyError, StateTransitionError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "task": updated}

    @app.post("/api/tasks/{task_id}/decision")
    def keep_or_delete(task_id: str, body: KeepOrDeleteBody) -> dict[str, Any]:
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

    @app.post("/api/admin/secrets/{request_id}/resolve")
    def resolve_secret(request_id: str, body: ResolveSecretBody) -> dict[str, Any]:
        try:
            rec = store.resolve_secret_request(request_id, status=body.status)
        except (KeyError, ValueError, StateTransitionError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "secret_request": rec}

    @app.get("/api/events/stream")
    async def sse_stream(after_id: int = 0, max_events: int = Query(10, ge=1, le=200)) -> StreamingResponse:
        async def _gen() -> AsyncGenerator[str, None]:
            cursor = after_id
            sent = 0
            while sent < max_events:
                events = store.list_sse_events(after_id=cursor, limit=25)
                if not events:
                    yield f": keepalive cursor={cursor}\n\n"
                    break
                for ev in events:
                    cursor = int(ev["id"])
                    sent += 1
                    data = json.dumps(ev, sort_keys=True)
                    yield f"id: {cursor}\nevent: {ev['event_type']}\ndata: {data}\n\n"
                    if sent >= max_events:
                        break
                await asyncio.sleep(0.01)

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
    """Launch Uvicorn strictly on a loopback interface."""
    import uvicorn

    safe_host = enforce_localhost_bind(host)
    app = create_cockpit_app(
        state_db_path=state_db_path,
        brain_db_path=brain_db_path,
        repo_root=repo_root,
    )
    uvicorn.run(app, host=safe_host, port=port, log_level="info")
