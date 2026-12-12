# CE4 Active State & Pointers

- **Branch:** `ce4` (clean cut from `main @ 21e68582`, archived at tag `legacy/v0.3.6`)
- **Current Phase:** Phase 2 complete (`Profile C` sandbox broker, Code-Mode MCP, `tree-sitter` `docs_check`, FTS5 Brain) -> R1 Review -> Phase 3
- **Trust Tier:** `Profile C` (accident shield for trusted code; Docker `--network=none` + Compose `internal: true` verified live on Linux CI)
- **Active Inventory:**
  - `ce4_core/`: 34 modules + 4 minimal `__init__.py` + 9 YAML schemas
  - `tools/`: 32 isolated broker modules (`egress-broker`, `mint-broker`, `host-ops-broker`)
  - `ce4_engine/`: Phase 1 core (10 modules) + Phase 2 (`sandbox_exec_broker`, `mcp_front_door`, `docs_check`, `brain_index`, `ro_brain_proxy`)
  - `docker/`: pre-baked offline [docker/ce4-sandbox.Dockerfile](docker/ce4-sandbox.Dockerfile)
- **Local-Host Deferred (`DEFERRED_UNTIL_OWNER_LOCAL_OPT_IN`):**
  - Local WSL2 `/etc/wsl.conf` hardening, local Docker install, local GitHub Apps creation (all Linux/Docker/`SO_PEERCRED` gates verified live on GitHub Actions Linux runners).
- **Key Pointers:**
  - Core & Engine: [ce4_core/launch_invariants.py](ce4_core/launch_invariants.py), [ce4_engine/ce4_cell.py](ce4_engine/ce4_cell.py), [ce4_engine/sandbox_exec_broker.py](ce4_engine/sandbox_exec_broker.py)
  - CI Gate: [.github/workflows/verify.yml](.github/workflows/verify.yml)
  - Policy: [guarded-paths.yaml](guarded-paths.yaml), [ce4-models.yaml](ce4-models.yaml)
