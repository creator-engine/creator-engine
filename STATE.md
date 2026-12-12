# CE4 Active State & Pointers

- **Branch:** `ce4` (clean cut from `main @ 21e68582`, archived at tag `legacy/v0.3.6`)
- **Current Phase:** Phase 0–3 implemented (`ce4_core/`, `tools/*-broker/`, `ce4_engine/`, `ce4-ui/`, `docker/`)
- **Trust Tier:** `Profile C` (accident shield for trusted code; Docker `--network=none` + Compose `internal: true`, `SO_PEERCRED`, `sshsig`, and `ce4-ui` build verified live on Linux CI)
- **Active Inventory:**
  - `ce4_core/`: 34 Layer-A modules + 4 minimal `__init__.py` + 9 YAML schemas
  - `tools/`: 32 isolated broker modules (`egress-broker`, `mint-broker`, `host-ops-broker`)
  - `ce4_engine/`: 18 Layer-B/C Python modules (state store, blueprint cell, plan contract, Ed25519/DSSE, base_sha guarded paths, Planted-Bug mutation, Prover, Disprove-Done critic, Profile A, Elephant renewal, sandbox broker, Code-Mode MCP, tree-sitter docs check, FTS5 Brain + RO proxy, sshsig release gate, localhost FastAPI SSE cockpit)
  - `ce4-ui/`: React 19 + TypeScript strict + Vite + Tailwind v4 Captain-style Cockpit (`127.0.0.1`)
- **Local-Host Deferred (`DEFERRED_UNTIL_OWNER_LOCAL_OPT_IN`):**
  - Local WSL2 `/etc/wsl.conf` hardening, local Docker install, local GitHub Apps creation, and Gate #3 `main` cutover / owner `sshsig` key population.
- **Key Pointers:**
  - Core & Engine: [ce4_core/launch_invariants.py](ce4_core/launch_invariants.py), [ce4_engine/ce4_cell.py](ce4_engine/ce4_cell.py), [ce4_engine/release_tag_verify.py](ce4_engine/release_tag_verify.py)
  - Cockpit & CI: [ce4_engine/cockpit_api.py](ce4_engine/cockpit_api.py), [ce4-ui/src/App.tsx](ce4-ui/src/App.tsx), [.github/workflows/verify.yml](.github/workflows/verify.yml)
  - Policy: [guarded-paths.yaml](guarded-paths.yaml), [ce4-models.yaml](ce4-models.yaml)
