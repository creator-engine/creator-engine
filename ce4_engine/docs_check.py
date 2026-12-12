"""CE4 Documentation Budget & Multi-Language AST/tree-sitter Reference Checker.

Rules enforced:
- Line budgets: `AGENTS.md <= 80` lines, `STATE.md <= 60` lines.
- Scans markdown ONLY for explicit structural references:
  1. Markdown file links: `[label](relative/path)` (ignores http/https/mailto/#anchors)
  2. Explicit symbol refs: `ref:relative/path#SymbolName`
  (ZERO false positives on CLI commands or inline prose!)
- Verifies referenced file exists AND — when `#Symbol` is given — parses target file
  with `tree-sitter` (Python / TypeScript / JavaScript) to prove the symbol exists at HEAD!
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
from pathlib import Path
import re
import sys
from typing import Final

AGENTS_MAX_LINES: Final[int] = 80
STATE_MAX_LINES: Final[int] = 60

_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)\s]+)\)")
_SYMBOL_REF_RE = re.compile(r"\bref:([A-Za-z0-9_./-]+)#([A-Za-z_][A-Za-z0-9_]*)\b")


@dataclass(frozen=True)
class DocViolation:
    source_file: str
    line: int
    code: str
    message: str


def _extract_symbols_python_treesitter(source: bytes) -> set[str] | None:
    try:
        import tree_sitter
        import tree_sitter_python as tspython
    except ModuleNotFoundError:
        return None
    lang = tree_sitter.Language(tspython.language())
    parser = tree_sitter.Parser(lang)
    tree = parser.parse(source)
    symbols: set[str] = set()

    def _walk(node) -> None:
        if node.type in {"function_definition", "class_definition"}:
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                symbols.add(source[name_node.start_byte : name_node.end_byte].decode("utf-8", errors="ignore"))
        elif node.type == "assignment":
            left = node.child_by_field_name("left")
            if left is not None and left.type == "identifier":
                symbols.add(source[left.start_byte : left.end_byte].decode("utf-8", errors="ignore"))
        for child in node.children:
            _walk(child)

    _walk(tree.root_node)
    return symbols


def _extract_symbols_ts_treesitter(source: bytes, *, tsx: bool = False) -> set[str] | None:
    try:
        import tree_sitter
        import tree_sitter_typescript as tstypescript
    except ModuleNotFoundError:
        return None
    raw_lang = tstypescript.language_tsx() if tsx else tstypescript.language_typescript()
    lang = tree_sitter.Language(raw_lang)
    parser = tree_sitter.Parser(lang)
    tree = parser.parse(source)
    symbols: set[str] = set()

    def _walk(node) -> None:
        if node.type in {
            "function_declaration",
            "class_declaration",
            "interface_declaration",
            "type_alias_declaration",
            "method_definition",
        }:
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                symbols.add(source[name_node.start_byte : name_node.end_byte].decode("utf-8", errors="ignore"))
        elif node.type == "variable_declarator":
            name_node = node.child_by_field_name("name")
            if name_node is not None and name_node.type == "identifier":
                symbols.add(source[name_node.start_byte : name_node.end_byte].decode("utf-8", errors="ignore"))
        for child in node.children:
            _walk(child)

    _walk(tree.root_node)
    return symbols


def extract_defined_symbols(file_path: Path) -> set[str]:
    """Extract defined symbol names from Python/TS/JS/Go/Rust files using tree-sitter (or AST fallback)."""
    raw = file_path.read_bytes()
    suffix = file_path.suffix.lower()
    if suffix == ".py":
        ts_syms = _extract_symbols_python_treesitter(raw)
        if ts_syms is not None:
            return ts_syms
        tree = ast.parse(raw.decode("utf-8"), filename=str(file_path))
        syms: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                syms.add(node.name)
            elif isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        syms.add(tgt.id)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                syms.add(node.target.id)
        return syms

    if suffix in {".ts", ".tsx", ".js", ".jsx"}:
        ts_syms = _extract_symbols_ts_treesitter(raw, tsx=suffix in {".tsx", ".jsx"})
        if ts_syms is not None:
            return ts_syms
        txt = raw.decode("utf-8", errors="ignore")
        return set(re.findall(r"\b(?:function|class|interface|type|const|let|var)\s+([A-Za-z_][A-Za-z0-9_]*)", txt))

    txt = raw.decode("utf-8", errors="ignore")
    return set(re.findall(r"\b(?:fn|func|struct|type|enum|trait)\s+([A-Za-z_][A-Za-z0-9_]*)", txt))


def check_docs(repo_root: str | Path) -> list[DocViolation]:
    """Run docs budget + explicit structural link & tree-sitter symbol checks."""
    root = Path(repo_root).resolve()
    violations: list[DocViolation] = []

    for fname, budget in (("AGENTS.md", AGENTS_MAX_LINES), ("STATE.md", STATE_MAX_LINES)):
        p = root / fname
        if not p.is_file():
            violations.append(DocViolation(fname, 1, "DOC_MISSING", f"required doc {fname} is missing"))
            continue
        lines = p.read_text(encoding="utf-8").splitlines()
        if len(lines) > budget:
            violations.append(
                DocViolation(fname, len(lines), "DOC_BUDGET_EXCEEDED", f"{fname} has {len(lines)} lines (limit {budget})")
            )

    md_files: list[Path] = []
    for top in ("AGENTS.md", "STATE.md", "DECISIONS.md", "README.md"):
        p = root / top
        if p.is_file():
            md_files.append(p)
    decisions_dir = root / "decisions"
    if decisions_dir.is_dir():
        md_files.extend(sorted(decisions_dir.glob("*.md")))

    symbol_cache: dict[Path, set[str]] = {}
    for md in md_files:
        rel_src = str(md.relative_to(root)).replace("\\", "/")
        in_fence = False
        for lineno, line in enumerate(md.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue

            for m in _MD_LINK_RE.finditer(line):
                target_raw = m.group(1).strip()
                if target_raw.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                target_path_str, _, frag = target_raw.partition("#")
                if not target_path_str:
                    continue
                target = (md.parent / target_path_str).resolve()
                if not target.is_relative_to(root) or not target.exists():
                    # Also try resolving from repo root
                    alt = (root / target_path_str).resolve()
                    if alt.is_relative_to(root) and alt.exists():
                        target = alt
                    else:
                        violations.append(
                            DocViolation(rel_src, lineno, "BROKEN_LINK", f"broken link target {target_raw!r}")
                        )
                        continue
                if frag and target.is_file() and target.suffix.lower() in {".py", ".ts", ".tsx", ".js", ".go", ".rs"}:
                    if not re.match(r"^L\d+(?:-L\d+)?$", frag):
                        syms = symbol_cache.setdefault(target, extract_defined_symbols(target))
                        if frag not in syms:
                            violations.append(
                                DocViolation(
                                    rel_src,
                                    lineno,
                                    "MISSING_SYMBOL",
                                    f"symbol {frag!r} not found in {target_path_str}",
                                )
                            )

            for m in _SYMBOL_REF_RE.finditer(line):
                rel_target, sym = m.group(1), m.group(2)
                target = (root / rel_target).resolve()
                if not target.is_relative_to(root) or not target.is_file():
                    violations.append(
                        DocViolation(rel_src, lineno, "BROKEN_SYMBOL_REF", f"missing file in ref:{rel_target}#{sym}")
                    )
                    continue
                syms = symbol_cache.setdefault(target, extract_defined_symbols(target))
                if sym not in syms:
                    violations.append(
                        DocViolation(
                            rel_src,
                            lineno,
                            "MISSING_SYMBOL",
                            f"symbol {sym!r} not defined in {rel_target}",
                        )
                    )

    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="docs_check", description="CE4 docs budget & tree-sitter symbol check")
    parser.add_argument("--repo", default=".", help="Repository root")
    args = parser.parse_args(argv)
    violations = check_docs(args.repo)
    if violations:
        for v in violations:
            print(f"{v.source_file}:{v.line}: [{v.code}] {v.message}", file=sys.stderr)
        return 1
    print("docs_check: PASS (0 violations)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
