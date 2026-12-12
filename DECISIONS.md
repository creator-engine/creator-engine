# CE4 Architecture Decisions Index

> Atomic decisions live under `decisions/YYYY-MM-DD-slug.md` (with `supersedes:`) starting in Phase 2 so merges never contend on a shared append-only file.

- **2026-12-12 | ADR-0001 | Clean Cut (`89.1%`) from `legacy/v0.3.6` (`21e68582`)**
  - `valid_from`: `2026-12-12` | `status`: `active` | `commit`: `21e68582`
  - Archived full `creator-engine` v0.3.6 history at annotated tag `legacy/v0.3.6`.
  - Kept 65 production files (33 `ce4_core` + 32 broker modules), 4 minimal `__init__.py`, 6 YAML schemas, and 45 clean security tests; decoupled `orchestrator.py` work-class constants into `ce4_core/work_sizing.py` and `openbao_p3` into Tier-2 plugin hook.
