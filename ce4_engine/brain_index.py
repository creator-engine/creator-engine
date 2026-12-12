"""Broker 5 (Indexer): Deterministic SQLite FTS5 Brain + Atomic Decision Files.

Hardened against R1 P1/P2 findings:
- Skips ALL symlinks and enforces `path.resolve().is_relative_to(root)` (prevents Lane-0 symlink exfil!).
- Catches `yaml.YAMLError` per file so one malformed markdown file NEVER poisons or aborts reconcile.
- Restricts `supersedes:` authority strictly to `decisions/*.md` (never `docs/*.md`), supports scalar or list.
- `write_atomic_decision` validates `YYYY-MM-DD`, uses `O_CREAT | O_EXCL` atomic create, writes LF only.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import hashlib
import os
from pathlib import Path
import re
import sqlite3
from typing import Any

import yaml

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,64}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class ReconcileStats:
    added: int
    updated: int
    deleted: int
    superseded_ids: tuple[str, ...]
    skipped_unsafe: int = 0


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    normalized = text.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return {}, normalized
    end = normalized.find("\n---\n", 4)
    if end == -1:
        return {}, normalized
    raw_fm = normalized[4:end]
    body = normalized[end + 5 :]
    try:
        parsed = yaml.safe_load(raw_fm)
    except yaml.YAMLError:
        return {}, body
    return (parsed if isinstance(parsed, dict) else {}), body


def _extract_supersedes_ids(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    s = str(raw).strip()
    return [s] if s and s.lower() != "none" else []


def write_atomic_decision(
    *,
    repo_root: str | Path,
    slug: str,
    decision_id: str,
    title: str,
    body_markdown: str,
    commit_sha: str,
    decision_date: str | None = None,
    supersedes: str | list[str] | None = None,
) -> Path:
    """Atomically create `decisions/YYYY-MM-DD-slug.md` via O_CREAT|O_EXCL with LF line endings."""
    if not _SLUG_RE.match(slug):
        raise ValueError(f"invalid decision slug {slug!r}; must match [a-z0-9-]+")
    day = decision_date or date.today().isoformat()
    if not _DATE_RE.match(day):
        raise ValueError(f"decision_date must match YYYY-MM-DD, got {day!r}")
    decisions_dir = (Path(repo_root).resolve() / "decisions").resolve()
    decisions_dir.mkdir(parents=True, exist_ok=True)
    target = (decisions_dir / f"{day}-{slug}.md").resolve()
    if not target.is_relative_to(decisions_dir):
        raise ValueError("decision target escaped decisions/ directory")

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
    data = content.replace("\r\n", "\n").encode("utf-8")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY  # type: ignore[attr-defined]
    fd = os.open(str(target), flags, 0o644)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    return target


class BrainIndex:
    """Deterministic SQLite FTS5 index with per-repo scoping, symlink protection, and reconcile."""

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
        skipped_unsafe = 0

        def _is_safe_regular_file(p: Path) -> bool:
            if p.is_symlink():
                return False
            try:
                resolved = p.resolve()
                return resolved.is_file() and resolved.is_relative_to(root)
            except OSError:
                return False

        for top in ("AGENTS.md", "STATE.md", "DECISIONS.md", "README.md"):
            p = root / top
            if p.exists() or p.is_symlink():
                if _is_safe_regular_file(p):
                    candidates.append(p)
                else:
                    skipped_unsafe += 1
        for sub in ("decisions", "docs"):
            d = root / sub
            if d.is_symlink():
                skipped_unsafe += 1
                continue
            if d.is_dir():
                for p in sorted(d.rglob("*.md")):
                    if _is_safe_regular_file(p):
                        candidates.append(p)
                    else:
                        skipped_unsafe += 1

        disk_docs: dict[str, dict[str, Any]] = {}
        superseded_ids: set[str] = set()
        for path in candidates:
            rel = str(path.relative_to(root)).replace("\\", "/")
            try:
                raw = path.read_text(encoding="utf-8")
            except OSError:
                skipped_unsafe += 1
                continue
            fm, body = _parse_frontmatter(raw)
            is_decision_file = rel.startswith("decisions/")
            decision_id = str(fm.get("id")) if (is_decision_file and fm.get("id")) else None
            sup_list = _extract_supersedes_ids(fm.get("supersedes")) if is_decision_file else []
            superseded_ids.update(sup_list)
            title = str(fm.get("title") or rel)
            status = str(fm.get("status") or "active") if is_decision_file else "active"
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            doc_key = f"{repo_name}::{rel}"
            disk_docs[doc_key] = {
                "doc_key": doc_key,
                "repo": repo_name,
                "rel_path": rel,
                "decision_id": decision_id,
                "title": title,
                "status": status,
                "supersedes": ",".join(sup_list) if sup_list else None,
                "content_sha256": digest,
                "content": body.strip() or raw.strip(),
            }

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

            for gone_key in set(existing) - set(disk_docs):
                conn.execute("DELETE FROM brain_docs WHERE doc_key = ?", (gone_key,))
                conn.execute("DELETE FROM brain_fts WHERE doc_key = ?", (gone_key,))
                deleted += 1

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
            skipped_unsafe=skipped_unsafe,
        )
