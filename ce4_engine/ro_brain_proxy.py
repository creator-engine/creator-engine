r"""Broker 5 (Read-Only Query Proxy): Per-repo isolated FTS5 breadcrumb proxy.

Hardened against R1 P1/P2 findings:
- Read-only SQLite (`mode=ro`).
- Unicode-safe FTS5 query tokenizer (`\w+` + `_-/`) so non-ASCII queries work safely without FTS injection.
- Cross-repo results frame EVERY doc-derived field (`title`, `rel_path`, `decision_id`, `supersedes`, `excerpt`)
  with a per-query cryptographic nonce tag and `<`/`>` escaping so `</UNTRUSTED_DATA>` cannot break out!
"""

from __future__ import annotations

from pathlib import Path
import re
import secrets
import sqlite3
from typing import Any, Final

BREADCRUMB_NOTICE: Final[str] = (
    "BREADCRUMB ONLY — Brain/FTS5 recall is never ground truth; verify against HEAD code before acting."
)

_FTS_TOKEN_RE = re.compile(r"[\w/-]+", re.UNICODE)


def _safe_fts_query(raw_query: str) -> str:
    tokens = [t for t in _FTS_TOKEN_RE.findall(raw_query) if t.strip("/-")]
    if not tokens:
        return ""
    return " AND ".join(f'"{t}"' for t in tokens[:12])


def _frame_untrusted(value: str | None, *, repo: str, nonce: str) -> str | None:
    if value is None:
        return None
    escaped = value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return f"<UNTRUSTED_DATA_{nonce} repo={repo!r}>{escaped}</UNTRUSTED_DATA_{nonce}>"


class ROBrainProxy:
    """Read-only FTS5 query proxy enforcing per-repo isolation and nonce-framed UNTRUSTED_DATA."""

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

        nonce = secrets.token_hex(6)
        results: list[dict[str, Any]] = []
        for r in rows:
            repo_val = str(r["repo"])
            is_foreign = repo_val != caller_repo
            rel_path = str(r["rel_path"])
            title = str(r["title"])
            status_val = str(r["status"])
            decision_id = str(r["decision_id"]) if r["decision_id"] is not None else None
            supersedes = str(r["supersedes"]) if r["supersedes"] is not None else None
            excerpt = str(r["excerpt"])
            if is_foreign:
                rel_path = _frame_untrusted(rel_path, repo=repo_val, nonce=nonce) or ""
                title = _frame_untrusted(title, repo=repo_val, nonce=nonce) or ""
                status_val = _frame_untrusted(status_val, repo=repo_val, nonce=nonce) or ""
                decision_id = _frame_untrusted(decision_id, repo=repo_val, nonce=nonce)
                supersedes = _frame_untrusted(supersedes, repo=repo_val, nonce=nonce)
                excerpt = _frame_untrusted(excerpt, repo=repo_val, nonce=nonce) or ""
            results.append(
                {
                    "repo": repo_val,
                    "rel_path": rel_path,
                    "decision_id": decision_id,
                    "title": title,
                    "status": status_val,
                    "supersedes": supersedes,
                    "excerpt": excerpt,
                    "cross_repo_untrusted": is_foreign,
                    "frame_nonce": nonce if is_foreign else None,
                    "notice": BREADCRUMB_NOTICE,
                }
            )
        return results
