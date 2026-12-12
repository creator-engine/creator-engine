# CE4 Active State & Pointers

- **Branch:** `ce4` (clean cut from `main @ 21e68582`, archived at tag `legacy/v0.3.6`)
- **Current Phase:** Phase 0 (Clean Cut & Pre-Flight) -> Phase 1 (`ce4_engine/`)
- **Trust Tier:** `process_only` (Phase 0–1) -> `Profile C` (Phase 2)
- **Active Invariants:**
  - `ce4_core/`: 33 AST-verified modules + 4 minimal `__init__.py` + 6 YAML schemas
  - `tools/`: 32 isolated broker modules (`egress-broker`, `mint-broker`, `host-ops-broker`)
  - `guarded-paths.yaml`: host-evaluated from `base_sha` only
  - `ce4-models.yaml`: unguarded model routing; `launch_invariants.py` (Phase 1) is guarded
- **Key Pointers:**
  - Security core: [ce4_core/secret_identity.py](ce4_core/secret_identity.py), [ce4_core/disk_headroom.py](ce4_core/disk_headroom.py)
  - Brokers: [tools/egress-broker/egress_broker/orchestrator.py](tools/egress-broker/egress_broker/orchestrator.py)
  - CI Gate: [.github/workflows/verify.yml](.github/workflows/verify.yml)
  - Policy: [guarded-paths.yaml](guarded-paths.yaml), [ce4-models.yaml](ce4-models.yaml)
