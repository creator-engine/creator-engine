# CE4 Active State & Pointers

- **Branch:** `ce4` (clean cut from `main @ 21e68582`, archived at tag `legacy/v0.3.6`)
- **Current Phase:** Phase 0 (Clean Cut & Live CI Gate) -> Phase 1–3
- **Trust Tier:** `process_only` (Phase 0–1) -> `Profile C` (Phase 2)
- **Active Inventory:**
  - `ce4_core/`: 34 modules (33 AST-kept + `launch_invariants.py`) + 4 minimal `__init__.py` + 9 YAML schemas (6 core + 3 transitive)
  - `tools/`: 32 isolated broker modules (`egress-broker`, `mint-broker`, `host-ops-broker`)
- **Local-Host Deferred (`DEFERRED_UNTIL_OWNER_LOCAL_OPT_IN`):**
  - Local WSL2 `/etc/wsl.conf` hardening, local Docker install, and local live GitHub Apps setup (all Linux/Docker/`SO_PEERCRED` gates verified live on GitHub Actions Linux runners).
- **Key Pointers:**
  - Security core: [ce4_core/launch_invariants.py](ce4_core/launch_invariants.py), [ce4_core/secret_identity.py](ce4_core/secret_identity.py), [ce4_core/disk_headroom.py](ce4_core/disk_headroom.py)
  - Brokers: [tools/egress-broker/egress_broker/orchestrator.py](tools/egress-broker/egress_broker/orchestrator.py)
  - CI Gate: [.github/workflows/verify.yml](.github/workflows/verify.yml)
  - Policy: [guarded-paths.yaml](guarded-paths.yaml), [ce4-models.yaml](ce4-models.yaml)
