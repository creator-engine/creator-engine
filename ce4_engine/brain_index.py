"""Broker 5 (Indexer): Deterministic SQLite FTS5 Brain + Atomic Decision Files.

Design (Blueprint §2.2, §5.5, §7.4):
- Zero LLM write-time extraction (never blocks in `Needs you`, <1ms, 100% Top-1 exact-ID recall).
- Indexes markdown docs & atomic `decisions/YYYY-MM-DD-slug.md` files with YAML frontmatter
  (`id`, `date`, `valid_from`, `status`, `supersedes`).
- Startup `reconcile()`: deterministically adds, updates, AND deletes removed files/chunks!
- Atomic decision writer (`write_atomic_decision`): writes a new per-decision file in `decisions/`
  (NEVER modifies a shared append-only Git file on merge -> eliminates Rebase Hell!).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import hashlib
from pathlib import Path
import re
import sqlite3
from typing import Any

import yaml

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,64}$")


@dataclass(frozen=True)
class ReconcileStats:
    added: int
    updated: int
    deleted: int
    superseded_ids: tuple[str, ...]


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end == -1:
        return {}, text
    raw_fm = text[4:end]
    body = text[end + 5 :]
    parsed = yaml.safe_load(raw_fm)
    return (parsed if isinstance(parsed, dict) else {}), body


def write_atomic_decision(
    *,
    repo_root: str | Path,
    slug: str,
    decision_id: str,
    title: str,
    body_markdown: str,
    commit_sha: str,
    decision_date: str | None = None,
    supersedes: str | None = None,
) -> Path:
    """Write an atomic `decisions/YYYY-MM-DD-slug.md` file (fails if already exists)."""
    if not _SLUG_RE.match(slug):
        raise ValueError(f"invalid decision slug {slug!r}; must match [a-z0-9-]+")
    day = decision_date or date.today().isoformat()
    decisions_dir = Path(repo_root).resolve() / "decisions"
    decisions_dir.mkdir(parents=True, exist_ok=True)
    target = decisions_dir / f"{day}-{slug}.md"
    if target.exists():
        raise FileExistsError(f"atomic decision file already exists: {target}")
    fm = {
        "id": decision_id,
        "title": title,
        "date": day,
        "valid_from": day,
        "status": "active",
        "commit": commit_sha,
        "supersedes": supersedes,
    }
    content = "---\n" + yaml.safe_dump(fm, sort_keys=False).strip() + "\n---\n\n" + body_markdown.strip() + "\n"
    target.write_text(content, encoding="utf-8")
    return target


class BrainIndex:
    """Deterministic SQLite FTS5 index with per-repo scoping and startup reconcile."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS brain_docs (
                    doc_key TEXT PRIMARY KEY,
                    repo TEXT NOT NULL,
                    rel_path TEXT NOT NULL,
                    decision_id TEXT,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    supersedes TEXT,
                    content_sha256 TEXT NOT NULL,
                    content TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS brain_fts USING fts5(
                    doc_key UNINDEXED,
                    repo UNINDEXED,
                    rel_path,
                    decision_id,
                    title,
                    content,
                    tokenize = "unicode61 tokenchars '_-/'"
                );
                """
            )
            conn.commit()
        finally:
            conn.close()

    def reconcile(self, *, repo_name: str, repo_root: str | Path) -> ReconcileStats:
        """Deterministically sync disk markdown + atomic decisions into SQLite FTS5 (add/update/delete)."""
        root = Path(repo_root).resolve()
        candidates: list[Path] = []
        for top in ("AGENTS.md", "STATE.md", "DECISIONS.md", "README.md"):
            p = root / top
            if p.is_file():
                candidates.append(p)
        for sub in ("decisions", "docs"):
            d = root / sub
            if d.is_dir():
                candidates.extend(sorted(d.rglob("*.md")))

        disk_docs: dict[str, dict[str, Any]] = {}
        superseded_ids: set[str] = set()
        for path in candidates:
            rel = str(path.relative_to(root)).replace("\\", "/")
            raw = path.read_text(encoding="utf-8")
            fm, body = _parse_frontmatter(raw)
            decision_id = str(fm.get("id")) if fm.get("id") else None
            supersedes = str(fm.get("supersedes")) if fm.get("supersedes") else None
            if supersedes:
                superseded_ids.add(supersedes)
            title = str(fm.get("title") or rel)
            status = str(fm.get("status") or "active")
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            doc_key = f"{repo_name}::{rel}"
            disk_docs[doc_key] = {
                "doc_key": doc_key,
                "repo": repo_name,
                "rel_path": rel,
                "decision_id": decision_id,
                "title": title,
                "status": status,
                "supersedes": supersedes,
                "content_sha256": digest,
                "content": body.strip() or raw.strip(),
            }

        # Apply supersedes status deterministically across atomic decision files
        for doc in disk_docs.values():
            if doc["decision_id"] and doc["decision_id"] in superseded_ids:
                doc["status"] = "superseded"

        added = updated = deleted = 0
        conn = self._connect()
        try:
            existing_rows = conn.execute(
                "SELECT doc_key, content_sha256, status FROM brain_docs WHERE repo = ?",
                (repo_name,),
            ).fetchall()
            existing = {str(r["doc_key"]): (str(r["content_sha256"]), str(r["status"])) for r in existing_rows}

            # Delete chunks/docs removed from disk
            for gone_key in set(existing) - set(disk_docs):
                conn.execute("DELETE FROM brain_docs WHERE doc_key = ?", (gone_key,))
                conn.execute("DELETE FROM brain_fts WHERE doc_key = ?", (gone_key,))
                deleted += 1

            # Add or update changed docs
            for key, doc in disk_docs.items():
                prev = existing.get(key)
                if prev is None:
                    added += 1
                elif prev != (doc["content_sha256"], doc["status"]):
                    updated += 1
                    conn.execute("DELETE FROM brain_fts WHERE doc_key = ?", (key,))
                else:
                    continue
                conn.execute(
                    """
                    INSERT OR REPLACE INTO brain_docs(
                        doc_key, repo, rel_path, decision_id, title, status, supersedes, content_sha256, content
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        doc["doc_key"],
                        doc["repo"],
                        doc["rel_path"],
                        doc["decision_id"],
                        doc["title"],
                        doc["status"],
                        doc["supersedes"],
                        doc["content_sha256"],
                        doc["content"],
                    ),
                )
                conn.execute(
                    "INSERT INTO brain_fts(doc_key, repo, rel_path, decision_id, title, content) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        doc["doc_key"],
                        doc["repo"],
                        doc["rel_path"],
                        doc["decision_id"] or "",
                        doc["title"],
                        doc["content"],
                    ),
                )
            conn.commit()
        finally:
            conn.close()

        return ReconcileStats(
            added=added,
            updated=updated,
            deleted=deleted,
            superseded_ids=tuple(sorted(superseded_ids)),
        )
