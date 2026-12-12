# CE4 Active State & Pointers

- **Branch:** `ce4` (clean cut from `main @ 21e68582`, archived at tag `legacy/v0.3.6`)
- **Current Phase:** Phase 1 complete (`ce4_engine/` core + `Profile A` + Live E2E) -> R1 Review -> Phase 2
- **Trust Tier:** `process_only` (Phase 1) -> `Profile C` (Phase 2)
- **Active Inventory:**
  - `ce4_core/`: 34 modules + 4 minimal `__init__.py` + 9 YAML schemas
  - `tools/`: 32 isolated broker modules (`egress-broker`, `mint-broker`, `host-ops-broker`)
  - `ce4_engine/`: `state_store`, `plan_contract`, `approval_ed25519`, `guarded_paths`, `mutation_verifier`, `prover`, `critic_gate`, `profile_a_runner`, `elephant_renewal`, `ce4_cell`
- **Local-Host Deferred (`DEFERRED_UNTIL_OWNER_LOCAL_OPT_IN`):**
  - Local WSL2 `/etc/wsl.conf` hardening, local Docker install, local GitHub Apps creation (Linux/Docker/`SO_PEERCRED` gates run live on GitHub Actions Linux runners).
- **Key Pointers:**
  - Core & Engine: [ce4_core/launch_invariants.py](ce4_core/launch_invariants.py), [ce4_engine/ce4_cell.py](ce4_engine/ce4_cell.py)
  - CI Gate: [.github/workflows/verify.yml](.github/workflows/verify.yml)
  - Policy: [guarded-paths.yaml](guarded-paths.yaml), [ce4-models.yaml](ce4-models.yaml)
