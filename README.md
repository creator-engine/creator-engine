# CE4 Lean Dark Factory

Lean, 3-layer dark factory built on `creator-engine`'s hardened security brokers (`legacy/v0.3.6` @ `21e68582`).

- **Layer A (`ce4_core/`, `tools/*-broker/`)**: Isolated `SO_PEERCRED` brokers (`egress-broker`, `mint-broker`, `host-ops-broker`) + minimal TCB (`PyYAML`, `jsonschema`, `cryptography`).
- **Layer B (`ce4_engine/`)**: Deterministic 6-column Blueprint Cell, SQLite WAL SSOT, `Disprove-Done` cross-family critic, `Planted-Bug` mutation verifier, Ed25519/DSSE approval gate, host-evaluated `guarded-paths.yaml`, `sandbox-exec-broker`, Code-Mode MCP front-door, and deterministic FTS5 Brain.
- **Layer C (`ce4-ui/`)**: Localhost-only (`127.0.0.1`) Captain-style React 19 + Tailwind v4 Web Cockpit over FastAPI SSE.

## Quick Verification (WSL2 / Linux, Python 3.14)

```bash
uv run pytest tests/ -q
uv run ruff check ce4_core tools tests
```
