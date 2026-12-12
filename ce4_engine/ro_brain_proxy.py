"""Broker 5 (Read-Only Query Proxy): Per-repo isolated FTS5 breadcrumb proxy.

Hard-stop invariants (AGENTS.md rule 3 & Blueprint §2.2, §7.4):
- Read-only SQLite connection (`mode=ro`) — seat can NEVER mutate the Brain index.
- Every result carries the mandatory breadcrumb disclaimer: verify against HEAD code first!
- Enforces per-repo isolation; optional cross-repo results are strictly wrapped in
  `UNTRUSTED_DATA` framing so prompt injection from another repo cannot hijack the seat.
"""

from __future__ import annotations

from pathlib import Path
import re
import sqlite3
from typing import Any, Final

BREADCRUMB_NOTICE: Final[str] = (
    "BREADCRUMB ONLY — Brain/FTS5 recall is never ground truth; verify against HEAD code before acting."
)

_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_/-]+")


def _safe_fts_query(raw_query: str) -> str:
    tokens = _FTS_TOKEN_RE.findall(raw_query)
    if not tokens:
        return ""
    return " AND ".join(f'"{t}"' for t in tokens[:12])


class ROBrainProxy:
    """Read-only FTS5 query proxy enforcing per-repo isolation and UNTRUSTED_DATA framing."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).resolve()

    def _connect_ro(self) -> sqlite3.Connection:
        uri = f"file:{self.db_path.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def query(
        self,
        raw_query: str,
        *,
        caller_repo: str,
        allow_cross_repo: bool = False,
        include_superseded: bool = False,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        fts_expr = _safe_fts_query(raw_query)
        if not fts_expr:
            return []
        bounded_limit = max(1, min(int(limit), 20))

        conn = self._connect_ro()
        try:
            sql = """
                SELECT d.repo, d.rel_path, d.decision_id, d.title, d.status, d.supersedes,
                       snippet(brain_fts, 5, '[', ']', '...', 24) AS excerpt,
                       bm25(brain_fts) AS rank
                FROM brain_fts
                JOIN brain_docs d ON d.doc_key = brain_fts.doc_key
                WHERE brain_fts MATCH ?
            """
            params: list[Any] = [fts_expr]
            if not allow_cross_repo:
                sql += " AND d.repo = ?"
                params.append(caller_repo)
            if not include_superseded:
                sql += " AND d.status != 'superseded'"
            sql += " ORDER BY rank ASC LIMIT ?"
            params.append(bounded_limit)

            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()

        results: list[dict[str, Any]] = []
        for r in rows:
            is_foreign = str(r["repo"]) != caller_repo
            excerpt = str(r["excerpt"])
            if is_foreign:
                excerpt = f"<UNTRUSTED_DATA repo={r['repo']!r}>{excerpt}</UNTRUSTED_DATA>"
            results.append(
                {
                    "repo": str(r["repo"]),
                    "rel_path": str(r["rel_path"]),
                    "decision_id": r["decision_id"],
                    "title": str(r["title"]),
                    "status": str(r["status"]),
                    "supersedes": r["supersedes"],
                    "excerpt": excerpt,
                    "cross_repo_untrusted": is_foreign,
                    "notice": BREADCRUMB_NOTICE,
                }
            )
        return results
