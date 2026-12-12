"""CE4 Documentation Budget & Multi-Language tree-sitter Reference Checker.

Hardened against R1 P2 findings:
- Enforces line AND byte budgets (`AGENTS.md <= 80` lines & `<= 16 KiB`, `STATE.md <= 60` lines & `<= 12 KiB`).
- Handles optional markdown link titles `[x](gone.py "title")`, skips both ``` and ~~~ fences
  and inline backticks, and supports dotted `Class.method` symbol refs.
- Uses iterative AST walk (zero `RecursionError`) covering TS `enum`, `abstract_class_declaration`,
  `public_field_definition`, `interface`, `type_alias`, `function`, `class`, `method`.
"""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
from pathlib import Path
import re
import sys
from typing import Any, Final

AGENTS_MAX_LINES: Final[int] = 80
STATE_MAX_LINES: Final[int] = 60
AGENTS_MAX_BYTES: Final[int] = 16_384
STATE_MAX_BYTES: Final[int] = 12_288

_MD_LINK_RE = re.compile(r'\[[^\]]+\]\(([^)\s]+)(?:\s+"[^"]*")?\)')
_SYMBOL_REF_RE = re.compile(r"\bref:([A-Za-z0-9_./-]+)#([A-Za-z_][A-Za-z0-9_.]*)\b")
_INLINE_CODE_RE = re.compile(r"`[^`]*`")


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

    # Iterative stack traversal (immune to RecursionError on deeply nested files)
    stack: list[tuple[Any, str | None]] = [(tree.root_node, None)]
    while stack:
        node, current_class = stack.pop()
        next_class = current_class
        if node.type == "class_definition":
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                cls_name = source[name_node.start_byte : name_node.end_byte].decode("utf-8", errors="ignore")
                symbols.add(cls_name)
                next_class = cls_name
        elif node.type == "function_definition":
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                fn_name = source[name_node.start_byte : name_node.end_byte].decode("utf-8", errors="ignore")
                symbols.add(fn_name)
                if current_class:
                    symbols.add(f"{current_class}.{fn_name}")
        elif node.type == "assignment" and node.parent is not None and node.parent.type in {"expression_statement", "module"}:
            # Top-level module constants/variables only (avoids matching local variables!)
            if node.parent.parent is None or node.parent.parent.type == "module":
                left = node.child_by_field_name("left")
                if left is not None and left.type == "identifier":
                    symbols.add(source[left.start_byte : left.end_byte].decode("utf-8", errors="ignore"))
        for child in reversed(node.children):
            stack.append((child, next_class))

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

    stack: list[tuple[Any, str | None]] = [(tree.root_node, None)]
    while stack:
        node, current_class = stack.pop()
        next_class = current_class
        if node.type in {"class_declaration", "abstract_class_declaration"}:
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                cls_name = source[name_node.start_byte : name_node.end_byte].decode("utf-8", errors="ignore")
                symbols.add(cls_name)
                next_class = cls_name
        elif node.type in {
            "function_declaration",
            "interface_declaration",
            "type_alias_declaration",
            "enum_declaration",
            "method_definition",
            "public_field_definition",
        }:
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                sym = source[name_node.start_byte : name_node.end_byte].decode("utf-8", errors="ignore")
                symbols.add(sym)
                if current_class and node.type in {"method_definition", "public_field_definition"}:
                    symbols.add(f"{current_class}.{sym}")
        elif node.type == "variable_declarator":
            name_node = node.child_by_field_name("name")
            if name_node is not None and name_node.type == "identifier":
                symbols.add(source[name_node.start_byte : name_node.end_byte].decode("utf-8", errors="ignore"))
        for child in reversed(node.children):
            stack.append((child, next_class))

    return symbols


def extract_defined_symbols(file_path: Path) -> set[str]:
    """Extract defined symbol names using tree-sitter (with AST fallback for .py)."""
    raw = file_path.read_bytes()
    suffix = file_path.suffix.lower()
    if suffix == ".py":
        ts_syms = _extract_symbols_python_treesitter(raw)
        if ts_syms is not None:
            return ts_syms
        tree = ast.parse(raw.decode("utf-8"), filename=str(file_path))
        syms: set[str] = set()
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                syms.add(node.name)
            elif isinstance(node, ast.ClassDef):
                syms.add(node.name)
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        syms.add(item.name)
                        syms.add(f"{node.name}.{item.name}")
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
        return set(re.findall(r"\b(?:function|class|interface|type|enum|const|let|var)\s+([A-Za-z_][A-Za-z0-9_]*)", txt))

    txt = raw.decode("utf-8", errors="ignore")
    return set(re.findall(r"\b(?:fn|func|struct|type|enum|trait)\s+([A-Za-z_][A-Za-z0-9_]*)", txt))


def check_docs(repo_root: str | Path) -> list[DocViolation]:
    """Run docs line+byte budget & explicit structural link + tree-sitter symbol checks."""
    root = Path(repo_root).resolve()
    violations: list[DocViolation] = []

    for fname, max_lines, max_bytes in (
        ("AGENTS.md", AGENTS_MAX_LINES, AGENTS_MAX_BYTES),
        ("STATE.md", STATE_MAX_LINES, STATE_MAX_BYTES),
    ):
        p = root / fname
        if not p.is_file():
            violations.append(DocViolation(fname, 1, "DOC_MISSING", f"required doc {fname} is missing"))
            continue
        raw_bytes = p.read_bytes()
        lines = raw_bytes.decode("utf-8").splitlines()
        if len(lines) > max_lines:
            violations.append(
                DocViolation(fname, len(lines), "DOC_BUDGET_EXCEEDED", f"{fname} has {len(lines)} lines (limit {max_lines})")
            )
        if len(raw_bytes) > max_bytes:
            violations.append(
                DocViolation(fname, 1, "DOC_BYTE_BUDGET_EXCEEDED", f"{fname} is {len(raw_bytes)} bytes (limit {max_bytes})")
            )

    md_files: list[Path] = []
    for top in ("AGENTS.md", "STATE.md", "DECISIONS.md", "README.md"):
        p = root / top
        if p.is_file() and not p.is_symlink():
            md_files.append(p)
    decisions_dir = root / "decisions"
    if decisions_dir.is_dir() and not decisions_dir.is_symlink():
        md_files.extend(p for p in sorted(decisions_dir.glob("*.md")) if not p.is_symlink())

    symbol_cache: dict[Path, set[str]] = {}
    for md in md_files:
        rel_src = str(md.relative_to(root)).replace("\\", "/")
        fence_char: str | None = None
        for lineno, line in enumerate(md.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("```") or stripped.startswith("~~~"):
                marker = stripped[:3]
                if fence_char is None:
                    fence_char = marker
                elif fence_char == marker:
                    fence_char = None
                continue
            if fence_char is not None:
                continue

            # Strip inline code spans so backticked CLI flags/examples never trigger false positives
            scan_line = _INLINE_CODE_RE.sub("", line)

            for m in _MD_LINK_RE.finditer(scan_line):
                target_raw = m.group(1).strip()
                if target_raw.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                target_path_str, _, frag = target_raw.partition("#")
                if not target_path_str:
                    continue
                target = (md.parent / target_path_str).resolve()
                if not target.is_relative_to(root) or not target.exists():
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

            for m in _SYMBOL_REF_RE.finditer(scan_line):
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
