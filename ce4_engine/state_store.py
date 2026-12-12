"""SQLite WAL single-source-of-truth (SSOT) for CE4 Layer B.

Hardened against TOCTOU concurrency races:
- Every write runs in a single `BEGIN IMMEDIATE` transaction with proper connection closing.
- `in_flight_file_overlap` checks BOTH `running` and `ready` in-flight tasks atomically inside
  the `BEGIN IMMEDIATE` transition transaction.
- `record_bot_hop` increments atomically in SQL (`bot_hop_count = bot_hop_count + 1`).
- `record_head_push` invalidates prior `owner_approved_head_sha` AND demotes `ready` -> `running`.
- `record_owner_approval` requires exact match with the task's current pushed `head_sha`.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, Final

from ce4_engine._paths import normalize_repo_relpath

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

# Tightened transitions: tasks must pass through `ready` before `done`,
# and `needs_you` may update its stop card or resume to `running`.
ALLOWED_TRANSITIONS: Final[dict[str, frozenset[str]]] = {
    "to_do": frozenset({"needs_you", "running", "canceled"}),
    "needs_you": frozenset({"needs_you", "running", "to_do", "canceled"}),
    "running": frozenset({"needs_you", "ready", "canceled"}),
    "ready": frozenset({"needs_you", "running", "done", "canceled"}),
    "done": frozenset(),
    "canceled": frozenset(),
}

ALERT_LEVELS: Final[frozenset[str]] = frozenset({"info", "warning", "critical"})


class StateTransitionError(ValueError):
    """Raised when an invalid 6-column state machine transition is attempted."""


class FileOverlapError(RuntimeError):
    """Raised when launching a task whose claimed files overlap an in-flight task."""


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

    @contextmanager
    def _tx(self, *, write: bool = False) -> Generator[sqlite3.Connection, None, None]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=10000;")
            if write:
                conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                if write and conn.in_transaction:
                    conn.execute("COMMIT;")
            except BaseException:
                if write and conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._tx(write=False) as conn:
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

                CREATE TABLE IF NOT EXISTS dsse_attestations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL REFERENCES tasks(task_id),
                    head_sha TEXT NOT NULL,
                    envelope_json TEXT NOT NULL,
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

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["claimed_files"] = json.loads(data.pop("claimed_files_json") or "[]")
        raw_ny = data.pop("needs_you_payload_json")
        data["needs_you_payload"] = json.loads(raw_ny) if raw_ny else None
        return data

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
        files = sorted({normalize_repo_relpath(f) for f in claimed_files if f.strip()})
        with self._tx(write=True) as conn:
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
        with self._tx(write=False) as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown task_id={task_id!r}")
            return self._row_to_task(row)

    def list_tasks(self, *, column_name: str | None = None) -> list[dict[str, Any]]:
        with self._tx(write=False) as conn:
            if column_name is not None:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE column_name = ? ORDER BY updated_at DESC",
                    (column_name,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM tasks ORDER BY updated_at DESC").fetchall()
            return [self._row_to_task(r) for r in rows]

    @staticmethod
    def _find_overlaps_in_conn(
        conn: sqlite3.Connection,
        *,
        task_id: str,
        candidate_files: list[str] | tuple[str, ...],
    ) -> list[OverlapConflict]:
        norm_candidates = {normalize_repo_relpath(f) for f in candidate_files if f.strip()}
        if not norm_candidates:
            return []
        rows = conn.execute(
            "SELECT task_id, claimed_files_json FROM tasks WHERE column_name IN ('running', 'ready') AND task_id != ?",
            (task_id,),
        ).fetchall()
        conflicts: list[OverlapConflict] = []
        for row in rows:
            active_files = {normalize_repo_relpath(str(p)) for p in json.loads(row["claimed_files_json"] or "[]")}
            overlap = sorted(norm_candidates & active_files)
            if overlap:
                conflicts.append(
                    OverlapConflict(running_task_id=str(row["task_id"]), overlapping_files=tuple(overlap))
                )
        return conflicts

    def in_flight_file_overlap(
        self,
        *,
        task_id: str,
        candidate_files: list[str] | tuple[str, ...],
    ) -> list[OverlapConflict]:
        with self._tx(write=False) as conn:
            return self._find_overlaps_in_conn(conn, task_id=task_id, candidate_files=candidate_files)

    def transition(
        self,
        task_id: str,
        target_column: str,
        *,
        needs_you_reason: str | None = None,
        needs_you_payload: dict[str, Any] | None = None,
        claimed_files: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Atomically validate and execute a 6-column state transition under BEGIN IMMEDIATE."""
        if target_column not in COLUMNS:
            raise StateTransitionError(f"unknown column {target_column!r}")
        if target_column == "needs_you" and needs_you_reason not in NEEDS_YOU_REASONS:
            raise StateTransitionError(
                f"needs_you requires reason in {sorted(NEEDS_YOU_REASONS)}, got {needs_you_reason!r}"
            )

        now = _utc_now()
        with self._tx(write=True) as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown task_id={task_id!r}")
            task = self._row_to_task(row)
            current = task["column_name"]
            if target_column not in ALLOWED_TRANSITIONS[current]:
                raise StateTransitionError(f"invalid transition {current!r} -> {target_column!r} for {task_id}")

            files_to_check = claimed_files if claimed_files is not None else task["claimed_files"]
            norm_files = sorted({normalize_repo_relpath(f) for f in files_to_check if f.strip()})
            if target_column == "running":
                conflicts = self._find_overlaps_in_conn(conn, task_id=task_id, candidate_files=norm_files)
                if conflicts:
                    summary = ", ".join(f"{c.running_task_id}:{list(c.overlapping_files)}" for c in conflicts)
                    raise FileOverlapError(f"in-flight file overlap blocks launch of {task_id}: {summary}")

            ny_since = now if target_column == "needs_you" else None
            ny_reason = needs_you_reason if target_column == "needs_you" else None
            ny_json = json.dumps(needs_you_payload or {}, sort_keys=True) if target_column == "needs_you" else None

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
            # TSK-477: Automatically withdraw ALL pending & granted JIT secret requests on terminal transition!
            if target_column in {"done", "canceled"}:
                cur_sec = conn.execute(
                    """
                    UPDATE secret_requests
                    SET status = 'withdrawn', resolved_at = ?
                    WHERE task_id = ? AND status IN ('pending', 'granted')
                    """,
                    (now, task_id),
                )
                if cur_sec.rowcount > 0:
                    self._emit_event(
                        conn,
                        "secrets_auto_withdrawn",
                        task_id,
                        {"count": cur_sec.rowcount, "terminal_column": target_column},
                    )
            updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            assert updated is not None
            return self._row_to_task(updated)

    def record_head_push(self, task_id: str, new_head_sha: str, *, pr_number: int | None = None) -> dict[str, Any]:
        """Atomically record a pushed head SHA, invalidate stale owner approval, and demote `ready`."""
        now = _utc_now()
        with self._tx(write=True) as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown task_id={task_id!r}")
            old_head = row["head_sha"]
            old_approved = row["owner_approved_head_sha"]
            old_col = row["column_name"]
            head_changed = old_head != new_head_sha
            invalidated = old_approved is not None and old_approved != new_head_sha
            new_col = "running" if (head_changed and old_col == "ready") else old_col

            conn.execute(
                """
                UPDATE tasks
                SET head_sha = ?,
                    pr_number = COALESCE(?, pr_number),
                    column_name = ?,
                    owner_approved_head_sha = CASE WHEN owner_approved_head_sha = ? THEN owner_approved_head_sha ELSE NULL END,
                    updated_at = ?
                WHERE task_id = ?
                """,
                (new_head_sha, pr_number, new_col, new_head_sha, now, task_id),
            )
            self._emit_event(
                conn,
                "head_pushed",
                task_id,
                {"head_sha": new_head_sha, "owner_approval_invalidated": invalidated, "demoted_from_ready": new_col != old_col},
            )
            updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            assert updated is not None
            return self._row_to_task(updated)

    def record_owner_approval(self, task_id: str, head_sha: str) -> dict[str, Any]:
        """Record exact-head owner approval ONLY for the task's currently pushed head_sha."""
        now = _utc_now()
        with self._tx(write=True) as conn:
            row = conn.execute("SELECT head_sha FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown task_id={task_id!r}")
            if not row["head_sha"] or row["head_sha"] != head_sha:
                raise StateTransitionError(
                    f"cannot approve head_sha={head_sha!r}: task current head_sha is {row['head_sha']!r}"
                )
            conn.execute(
                "UPDATE tasks SET owner_approved_head_sha = ?, updated_at = ? WHERE task_id = ?",
                (head_sha, now, task_id),
            )
            self._emit_event(conn, "owner_approved", task_id, {"head_sha": head_sha})
            updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            assert updated is not None
            return self._row_to_task(updated)

    def record_bot_hop(self, task_id: str, *, max_hops: int = 6) -> int:
        """Atomically increment bot-to-bot hop counter under BEGIN IMMEDIATE and trip breaker if exceeded."""
        now = _utc_now()
        tripped = False
        with self._tx(write=True) as conn:
            row = conn.execute("SELECT bot_hop_count FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown task_id={task_id!r}")
            new_count = int(row["bot_hop_count"]) + 1
            conn.execute(
                "UPDATE tasks SET bot_hop_count = ?, updated_at = ? WHERE task_id = ?",
                (new_count, now, task_id),
            )
            if new_count > max_hops:
                tripped = True
                conn.execute(
                    "INSERT INTO alerts(level, task_id, message, delivered, retry_count, created_at) VALUES ('critical', ?, ?, 0, 0, ?)",
                    (task_id, f"bot-to-bot hop breaker tripped ({new_count}>{max_hops})", now),
                )
                self._emit_event(
                    conn,
                    "alert",
                    task_id,
                    {"level": "critical", "message": f"bot-to-bot hop breaker tripped ({new_count}>{max_hops})"},
                )
        if tripped:
            raise BotHopBreakerTripped(f"bot-to-bot hop count {new_count} exceeds max_hops={max_hops} for {task_id}")
        return new_count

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
        with self._tx(write=True) as conn:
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
        with self._tx(write=True) as conn:
            row = conn.execute("SELECT task_id FROM plans WHERE plan_sha256 = ?", (plan_sha256,)).fetchone()
            if row is None:
                raise KeyError(f"unknown plan_sha256={plan_sha256!r}")
            conn.execute(
                "UPDATE plans SET approved = 1, approved_by = ?, approved_at = ? WHERE plan_sha256 = ?",
                (approved_by, now, plan_sha256),
            )
            self._emit_event(conn, "plan_approved", str(row["task_id"]), {"plan_sha256": plan_sha256, "by": approved_by})

    def get_latest_plan(self, task_id: str) -> dict[str, Any] | None:
        with self._tx(write=False) as conn:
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
        with self._tx(write=True) as conn:
            conn.execute(
                "INSERT INTO proof_bundles(task_id, head_sha, status, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
                (task_id, head_sha, status, json.dumps(payload, sort_keys=True), now),
            )
            self._emit_event(conn, "proof_bundle_saved", task_id, {"head_sha": head_sha, "status": status})

    def save_dsse_attestation(self, *, task_id: str, head_sha: str, envelope: dict[str, Any]) -> None:
        now = _utc_now()
        with self._tx(write=True) as conn:
            conn.execute(
                "INSERT INTO dsse_attestations(task_id, head_sha, envelope_json, created_at) VALUES (?, ?, ?, ?)",
                (task_id, head_sha, json.dumps(envelope, sort_keys=True), now),
            )
            self._emit_event(conn, "dsse_signed", task_id, {"head_sha": head_sha})

    def get_latest_dsse_attestation(self, task_id: str) -> dict[str, Any] | None:
        with self._tx(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM dsse_attestations WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if row is None:
                return None
            out = dict(row)
            out["envelope"] = json.loads(out.pop("envelope_json"))
            return out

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
        with self._tx(write=True) as conn:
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
        with self._tx(write=False) as conn:
            rows = conn.execute(
                "SELECT * FROM review_cards WHERE task_id = ? ORDER BY id DESC", (task_id,)
            ).fetchall()
            return [{**dict(r), "payload": json.loads(r["payload_json"])} for r in rows]

    def create_secret_request(self, *, request_id: str, task_id: str, secret_name: str, justification: str) -> dict[str, Any]:
        now = _utc_now()
        with self._tx(write=True) as conn:
            trow = conn.execute("SELECT column_name FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if trow is None:
                raise KeyError(f"unknown task_id={task_id!r}")
            if str(trow["column_name"]) in {"done", "canceled"}:
                raise StateTransitionError(
                    f"cannot create secret request for terminal task {task_id!r} ({trow['column_name']})"
                )
            conn.execute(
                """
                INSERT INTO secret_requests(request_id, task_id, secret_name, justification, status, created_at)
                VALUES (?, ?, ?, ?, 'pending', ?)
                """,
                (request_id, task_id, secret_name, justification, now),
            )
            self._emit_event(conn, "secret_requested", task_id, {"request_id": request_id, "secret_name": secret_name})
        return self.get_secret_request(request_id)

    def resolve_secret_request(
        self,
        request_id: str,
        *,
        status: str,
        expected_task_id: str | None = None,
        require_current_status: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        if status not in {"granted", "denied", "withdrawn"}:
            raise ValueError(f"invalid secret request resolution status={status!r}")
        now = _utc_now()
        with self._tx(write=True) as conn:
            row = conn.execute(
                "SELECT task_id, status FROM secret_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown secret request_id={request_id!r}")
            if expected_task_id is not None and str(row["task_id"]) != expected_task_id:
                raise PermissionError(
                    f"secret request {request_id!r} belongs to another task, not {expected_task_id!r}"
                )
            if require_current_status is not None and str(row["status"]) not in require_current_status:
                raise StateTransitionError(
                    f"cannot transition secret request {request_id!r} from {row['status']!r} to {status!r}"
                )
            conn.execute(
                "UPDATE secret_requests SET status = ?, resolved_at = ? WHERE request_id = ?",
                (status, now, request_id),
            )
            self._emit_event(conn, "secret_request_resolved", str(row["task_id"]), {"request_id": request_id, "status": status})
        return self.get_secret_request(request_id)

    def get_secret_request(self, request_id: str) -> dict[str, Any]:
        with self._tx(write=False) as conn:
            row = conn.execute("SELECT * FROM secret_requests WHERE request_id = ?", (request_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown secret request_id={request_id!r}")
            return dict(row)

    def list_secret_requests(self, *, status: str | None = None) -> list[dict[str, Any]]:
        with self._tx(write=False) as conn:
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
        with self._tx(write=True) as conn:
            conn.execute(
                """
                INSERT INTO container_journal(run_id, task_id, event, container_ref, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (run_id, task_id, event, container_ref, json.dumps(detail or {}, sort_keys=True), _utc_now()),
            )

    def list_container_events(self, *, run_id: str | None = None) -> list[dict[str, Any]]:
        with self._tx(write=False) as conn:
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
        with self._tx(write=True) as conn:
            cur = conn.execute(
                "INSERT INTO alerts(level, task_id, message, delivered, retry_count, created_at) VALUES (?, ?, ?, 0, 0, ?)",
                (level, task_id, message, now),
            )
            self._emit_event(conn, "alert", task_id, {"level": level, "message": message})
            return int(cur.lastrowid or 0)

    def pending_alerts(self) -> list[dict[str, Any]]:
        with self._tx(write=False) as conn:
            rows = conn.execute("SELECT * FROM alerts WHERE delivered = 0 ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def mark_alert_delivered(self, alert_id: int) -> None:
        with self._tx(write=True) as conn:
            conn.execute("UPDATE alerts SET delivered = 1 WHERE id = ?", (alert_id,))

    def increment_alert_retry(self, alert_id: int) -> None:
        with self._tx(write=True) as conn:
            conn.execute("UPDATE alerts SET retry_count = retry_count + 1 WHERE id = ?", (alert_id,))

    def list_sse_events(self, *, after_id: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        with self._tx(write=False) as conn:
            rows = conn.execute(
                "SELECT * FROM sse_events WHERE id > ? ORDER BY id ASC LIMIT ?",
                (after_id, limit),
            ).fetchall()
            return [{**dict(r), "payload": json.loads(r["payload_json"])} for r in rows]
