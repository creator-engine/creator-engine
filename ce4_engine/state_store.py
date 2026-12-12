"""SQLite WAL single-source-of-truth (SSOT) for CE4 Layer B.

Host-owned only (RO/masked from builder seats). Implements:
- Deterministic 6-column task state machine (To do -> Needs you -> Running -> Ready -> Done / Canceled)
- Strict 3-reason Needs-you stop gate with blast radius, 1-pick recommendation, and auto-withdraw
- in_flight_file_overlap lock before Builder launch (~30 LOC guard)
- Bot-to-bot hop/rate breaker
- Plans, Proof Bundles, Review Cards, Secret Requests, Container Journal, 3-level Alerts, SSE Events
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, Final

COLUMNS: Final[tuple[str, ...]] = (
    "to_do",
    "needs_you",
    "running",
    "ready",
    "done",
    "canceled",
)

NEEDS_YOU_REASONS: Final[frozenset[str]] = frozenset(
    {
        "plan_ready_for_review",
        "builder_question",
        "guarded_or_secret_or_decision",
    }
)

ALLOWED_TRANSITIONS: Final[dict[str, frozenset[str]]] = {
    "to_do": frozenset({"needs_you", "running", "canceled"}),
    "needs_you": frozenset({"running", "ready", "to_do", "canceled"}),
    "running": frozenset({"needs_you", "ready", "done", "canceled"}),
    "ready": frozenset({"needs_you", "running", "done", "canceled"}),
    "done": frozenset(),
    "canceled": frozenset(),
}

ALERT_LEVELS: Final[frozenset[str]] = frozenset({"info", "warning", "critical"})


class StateTransitionError(ValueError):
    """Raised when an invalid 6-column state machine transition is attempted."""


class FileOverlapError(RuntimeError):
    """Raised when launching a task whose claimed files overlap an in-flight running task."""


class BotHopBreakerTripped(RuntimeError):
    """Raised when bot-to-bot hops exceed the configured safety ceiling."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class OverlapConflict:
    running_task_id: str
    overlapping_files: tuple[str, ...]


class StateStore:
    """Host-owned SQLite WAL store for CE4 orchestration state and SSE events."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    repo TEXT NOT NULL,
                    lane TEXT NOT NULL DEFAULT 'lane_1_unguarded',
                    column_name TEXT NOT NULL DEFAULT 'to_do',
                    head_sha TEXT,
                    base_sha TEXT,
                    pr_number INTEGER,
                    branch TEXT,
                    claimed_files_json TEXT NOT NULL DEFAULT '[]',
                    needs_you_reason TEXT,
                    needs_you_payload_json TEXT,
                    needs_you_since TEXT,
                    owner_approved_head_sha TEXT,
                    review_cycle INTEGER NOT NULL DEFAULT 0,
                    bot_hop_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS plans (
                    plan_sha256 TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL REFERENCES tasks(task_id),
                    payload_json TEXT NOT NULL,
                    approved INTEGER NOT NULL DEFAULT 0,
                    approved_by TEXT,
                    approved_at TEXT,
                    milestone_id TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS proof_bundles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL REFERENCES tasks(task_id),
                    head_sha TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS review_cards (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL REFERENCES tasks(task_id),
                    head_sha TEXT NOT NULL,
                    cycle INTEGER NOT NULL,
                    verdict TEXT NOT NULL,
                    risk_score INTEGER NOT NULL,
                    owner_approval TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS secret_requests (
                    request_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL REFERENCES tasks(task_id),
                    secret_name TEXT NOT NULL,
                    justification TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    resolved_at TEXT
                );

                CREATE TABLE IF NOT EXISTS container_journal (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    task_id TEXT,
                    event TEXT NOT NULL,
                    container_ref TEXT,
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    level TEXT NOT NULL,
                    task_id TEXT,
                    message TEXT NOT NULL,
                    delivered INTEGER NOT NULL DEFAULT 0,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sse_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    task_id TEXT,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )

    def _emit_event(self, conn: sqlite3.Connection, event_type: str, task_id: str | None, payload: dict[str, Any]) -> None:
        conn.execute(
            "INSERT INTO sse_events(event_type, task_id, payload_json, created_at) VALUES (?, ?, ?, ?)",
            (event_type, task_id, json.dumps(payload, sort_keys=True), _utc_now()),
        )

    def create_task(
        self,
        *,
        task_id: str,
        title: str,
        repo: str,
        lane: str = "lane_1_unguarded",
        base_sha: str | None = None,
        branch: str | None = None,
        claimed_files: list[str] | tuple[str, ...] = (),
    ) -> dict[str, Any]:
        now = _utc_now()
        files = sorted({f.strip().lstrip("./") for f in claimed_files if f.strip()})
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tasks(
                    task_id, title, repo, lane, column_name, base_sha, branch,
                    claimed_files_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'to_do', ?, ?, ?, ?, ?)
                """,
                (task_id, title, repo, lane, base_sha, branch, json.dumps(files), now, now),
            )
            self._emit_event(conn, "task_created", task_id, {"column": "to_do", "title": title, "lane": lane})
        return self.get_task(task_id)

    def get_task(self, task_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown task_id={task_id!r}")
            return self._row_to_task(row)

    def list_tasks(self, *, column_name: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if column_name is not None:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE column_name = ? ORDER BY updated_at DESC",
                    (column_name,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM tasks ORDER BY updated_at DESC").fetchall()
            return [self._row_to_task(r) for r in rows]

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["claimed_files"] = json.loads(data.pop("claimed_files_json") or "[]")
        raw_ny = data.pop("needs_you_payload_json")
        data["needs_you_payload"] = json.loads(raw_ny) if raw_ny else None
        return data

    def in_flight_file_overlap(
        self,
        *,
        task_id: str,
        candidate_files: list[str] | tuple[str, ...],
    ) -> list[OverlapConflict]:
        """Return any running tasks claiming files that overlap ``candidate_files``."""
        norm_candidates = {f.strip().lstrip("./") for f in candidate_files if f.strip()}
        if not norm_candidates:
            return []
        conflicts: list[OverlapConflict] = []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT task_id, claimed_files_json FROM tasks WHERE column_name = 'running' AND task_id != ?",
                (task_id,),
            ).fetchall()
        for row in rows:
            active_files = {str(p).strip().lstrip("./") for p in json.loads(row["claimed_files_json"] or "[]")}
            overlap = sorted(norm_candidates & active_files)
            if overlap:
                conflicts.append(
                    OverlapConflict(running_task_id=str(row["task_id"]), overlapping_files=tuple(overlap))
                )
        return conflicts

    def transition(
        self,
        task_id: str,
        target_column: str,
        *,
        needs_you_reason: str | None = None,
        needs_you_payload: dict[str, Any] | None = None,
        claimed_files: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        if target_column not in COLUMNS:
            raise StateTransitionError(f"unknown column {target_column!r}")
        task = self.get_task(task_id)
        current = task["column_name"]
        if target_column not in ALLOWED_TRANSITIONS[current]:
            raise StateTransitionError(f"invalid transition {current!r} -> {target_column!r} for {task_id}")
        if target_column == "needs_you":
            if needs_you_reason not in NEEDS_YOU_REASONS:
                raise StateTransitionError(
                    f"needs_you requires reason in {sorted(NEEDS_YOU_REASONS)}, got {needs_you_reason!r}"
                )
        files_to_check = claimed_files if claimed_files is not None else task["claimed_files"]
        if target_column == "running":
            conflicts = self.in_flight_file_overlap(task_id=task_id, candidate_files=files_to_check)
            if conflicts:
                summary = ", ".join(f"{c.running_task_id}:{list(c.overlapping_files)}" for c in conflicts)
                raise FileOverlapError(f"in-flight file overlap blocks launch of {task_id}: {summary}")

        now = _utc_now()
        ny_since = now if target_column == "needs_you" else None
        ny_reason = needs_you_reason if target_column == "needs_you" else None
        ny_json = json.dumps(needs_you_payload or {}, sort_keys=True) if target_column == "needs_you" else None
        norm_files = sorted({f.strip().lstrip("./") for f in files_to_check if f.strip()})

        with self._connect() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET column_name = ?,
                    claimed_files_json = ?,
                    needs_you_reason = ?,
                    needs_you_payload_json = ?,
                    needs_you_since = ?,
                    updated_at = ?
                WHERE task_id = ?
                """,
                (target_column, json.dumps(norm_files), ny_reason, ny_json, ny_since, now, task_id),
            )
            self._emit_event(
                conn,
                "task_transition",
                task_id,
                {"from": current, "to": target_column, "needs_you_reason": ny_reason},
            )
        return self.get_task(task_id)

    def record_head_push(self, task_id: str, new_head_sha: str, *, pr_number: int | None = None) -> dict[str, Any]:
        """Record a new PR head commit and invalidate any prior owner approval bound to an older head."""
        task = self.get_task(task_id)
        old_approved = task["owner_approved_head_sha"]
        invalidated = old_approved is not None and old_approved != new_head_sha
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET head_sha = ?,
                    pr_number = COALESCE(?, pr_number),
                    owner_approved_head_sha = CASE WHEN owner_approved_head_sha = ? THEN owner_approved_head_sha ELSE NULL END,
                    updated_at = ?
                WHERE task_id = ?
                """,
                (new_head_sha, pr_number, new_head_sha, now, task_id),
            )
            self._emit_event(
                conn,
                "head_pushed",
                task_id,
                {"head_sha": new_head_sha, "owner_approval_invalidated": invalidated},
            )
        return self.get_task(task_id)

    def record_owner_approval(self, task_id: str, head_sha: str) -> dict[str, Any]:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                "UPDATE tasks SET owner_approved_head_sha = ?, updated_at = ? WHERE task_id = ?",
                (head_sha, now, task_id),
            )
            self._emit_event(conn, "owner_approved", task_id, {"head_sha": head_sha})
        return self.get_task(task_id)

    def record_bot_hop(self, task_id: str, *, max_hops: int = 6) -> int:
        """Increment bot-to-bot hop counter and trip breaker if ceiling exceeded."""
        task = self.get_task(task_id)
        new_count = int(task["bot_hop_count"]) + 1
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                "UPDATE tasks SET bot_hop_count = ?, updated_at = ? WHERE task_id = ?",
                (new_count, now, task_id),
            )
        if new_count > max_hops:
            self.raise_alert_and_trip(task_id, new_count, max_hops)
        return new_count

    def raise_alert_and_trip(self, task_id: str, count: int, max_hops: int) -> None:
        self.add_alert(level="critical", task_id=task_id, message=f"bot-to-bot hop breaker tripped ({count}>{max_hops})")
        raise BotHopBreakerTripped(f"bot-to-bot hop count {count} exceeds max_hops={max_hops} for {task_id}")

    def save_plan(
        self,
        *,
        task_id: str,
        plan_sha256: str,
        payload: dict[str, Any],
        approved: bool = False,
        approved_by: str | None = None,
        milestone_id: str | None = None,
    ) -> None:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO plans(
                    plan_sha256, task_id, payload_json, approved, approved_by, approved_at, milestone_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    plan_sha256,
                    task_id,
                    json.dumps(payload, sort_keys=True),
                    1 if approved else 0,
                    approved_by,
                    now if approved else None,
                    milestone_id,
                    now,
                ),
            )
            self._emit_event(conn, "plan_saved", task_id, {"plan_sha256": plan_sha256, "approved": approved})

    def approve_plan(self, plan_sha256: str, *, approved_by: str) -> None:
        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute("SELECT task_id FROM plans WHERE plan_sha256 = ?", (plan_sha256,)).fetchone()
            if row is None:
                raise KeyError(f"unknown plan_sha256={plan_sha256!r}")
            conn.execute(
                "UPDATE plans SET approved = 1, approved_by = ?, approved_at = ? WHERE plan_sha256 = ?",
                (approved_by, now, plan_sha256),
            )
            self._emit_event(conn, "plan_approved", str(row["task_id"]), {"plan_sha256": plan_sha256, "by": approved_by})

    def get_latest_plan(self, task_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM plans WHERE task_id = ? ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if row is None:
                return None
            out = dict(row)
            out["payload"] = json.loads(out.pop("payload_json"))
            out["approved"] = bool(out["approved"])
            return out

    def save_proof_bundle(self, *, task_id: str, head_sha: str, status: str, payload: dict[str, Any]) -> None:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO proof_bundles(task_id, head_sha, status, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
                (task_id, head_sha, status, json.dumps(payload, sort_keys=True), now),
            )
            self._emit_event(conn, "proof_bundle_saved", task_id, {"head_sha": head_sha, "status": status})

    def save_review_card(
        self,
        *,
        task_id: str,
        head_sha: str,
        cycle: int,
        verdict: str,
        risk_score: int,
        owner_approval: str,
        payload: dict[str, Any],
    ) -> None:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO review_cards(
                    task_id, head_sha, cycle, verdict, risk_score, owner_approval, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (task_id, head_sha, cycle, verdict, risk_score, owner_approval, json.dumps(payload, sort_keys=True), now),
            )
            conn.execute(
                "UPDATE tasks SET review_cycle = ?, updated_at = ? WHERE task_id = ?",
                (cycle, now, task_id),
            )
            self._emit_event(
                conn,
                "review_card_saved",
                task_id,
                {"head_sha": head_sha, "cycle": cycle, "verdict": verdict, "risk_score": risk_score},
            )

    def list_review_cards(self, task_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM review_cards WHERE task_id = ? ORDER BY id DESC", (task_id,)
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["payload"] = json.loads(d.pop("payload_json"))
                out.append(d)
            return out

    def create_secret_request(self, *, request_id: str, task_id: str, secret_name: str, justification: str) -> dict[str, Any]:
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO secret_requests(request_id, task_id, secret_name, justification, status, created_at)
                VALUES (?, ?, ?, ?, 'pending', ?)
                """,
                (request_id, task_id, secret_name, justification, now),
            )
            self._emit_event(conn, "secret_requested", task_id, {"request_id": request_id, "secret_name": secret_name})
        return self.get_secret_request(request_id)

    def resolve_secret_request(self, request_id: str, *, status: str) -> dict[str, Any]:
        if status not in {"granted", "denied", "withdrawn"}:
            raise ValueError(f"invalid secret request resolution status={status!r}")
        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute("SELECT task_id FROM secret_requests WHERE request_id = ?", (request_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown secret request_id={request_id!r}")
            conn.execute(
                "UPDATE secret_requests SET status = ?, resolved_at = ? WHERE request_id = ?",
                (status, now, request_id),
            )
            self._emit_event(conn, "secret_request_resolved", str(row["task_id"]), {"request_id": request_id, "status": status})
        return self.get_secret_request(request_id)

    def get_secret_request(self, request_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM secret_requests WHERE request_id = ?", (request_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown secret request_id={request_id!r}")
            return dict(row)

    def list_secret_requests(self, *, status: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status is not None:
                rows = conn.execute(
                    "SELECT * FROM secret_requests WHERE status = ? ORDER BY created_at DESC", (status,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM secret_requests ORDER BY created_at DESC").fetchall()
            return [dict(r) for r in rows]

    def log_container_event(
        self, *, run_id: str, event: str, task_id: str | None = None, container_ref: str | None = None, detail: dict[str, Any] | None = None
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO container_journal(run_id, task_id, event, container_ref, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (run_id, task_id, event, container_ref, json.dumps(detail or {}, sort_keys=True), _utc_now()),
            )

    def list_container_events(self, *, run_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if run_id is not None:
                rows = conn.execute(
                    "SELECT * FROM container_journal WHERE run_id = ? ORDER BY id ASC", (run_id,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM container_journal ORDER BY id DESC LIMIT 100").fetchall()
            return [{**dict(r), "detail": json.loads(r["detail_json"])} for r in rows]

    def add_alert(self, *, level: str, message: str, task_id: str | None = None) -> int:
        if level not in ALERT_LEVELS:
            raise ValueError(f"alert level must be in {sorted(ALERT_LEVELS)}, got {level!r}")
        now = _utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO alerts(level, task_id, message, delivered, retry_count, created_at) VALUES (?, ?, ?, 0, 0, ?)",
                (level, task_id, message, now),
            )
            self._emit_event(conn, "alert", task_id, {"level": level, "message": message})
            return int(cur.lastrowid or 0)

    def pending_alerts(self) -> list[dict[str, Any]]:
        """Return undelivered alerts (survives process restarts for guaranteed retry)."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM alerts WHERE delivered = 0 ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def mark_alert_delivered(self, alert_id: int) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE alerts SET delivered = 1 WHERE id = ?", (alert_id,))

    def increment_alert_retry(self, alert_id: int) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE alerts SET retry_count = retry_count + 1 WHERE id = ?", (alert_id,))

    def list_sse_events(self, *, after_id: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sse_events WHERE id > ? ORDER BY id ASC LIMIT ?",
                (after_id, limit),
            ).fetchall()
            return [{**dict(r), "payload": json.loads(r["payload_json"])} for r in rows]
