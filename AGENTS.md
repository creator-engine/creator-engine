# CE4 Lean Dark Factory — Permanent Agent Rules

1. **Architecture = Model + Deterministic Rails + Narrow Context + Adversarial Proof.**
2. **Three-Layer TCB Separation (Never Collapse):**
   - Layer A (`ce4_core/`, `tools/*-broker/`): minimal TCB (`PyYAML`, `jsonschema`, `cryptography`). Zero FastAPI or agent SDKs in PEM processes.
   - Layer B (`ce4_engine/`): SQLite WAL SSOT (host-owned, RO/masked from seats), deterministic 6-column state machine, `Disprove-Done` critic, `Planted-Bug` mutation verifier, Ed25519/DSSE approval gate.
   - Layer C (`ce4-ui/`): localhost-only (`127.0.0.1`) REST/SSE cockpit with zero secret access.
3. **Hard-Stop Security Invariants:**
   - NEVER approve or merge a pull request from a builder seat.
   - NEVER push tags (`refs/tags/*`) from `egress-broker` (`refs/heads/*` only).
   - NEVER evaluate `guarded-paths.yaml` from a PR head; Host Controller reads it from `base_sha` only.
   - NEVER silently fail over from a Subscription Lane (`Profile C`) to a metered Paid API (`Profile A`).
   - NEVER treat `Brain`/FTS5 recall as ground truth — breadcrumbs only; verify against `HEAD` code first.
   - NEVER modify shared append-only Git files on merge; write atomic `decisions/YYYY-MM-DD-slug.md` files with `supersedes:`.
4. **Cross-Family Review Invariant:** `model_family(critic) != model_family(builder)`. Critic uses `reviewer-app[bot]` bound to launch provenance; `max_review_cycles = 2` (`3` only with proven convergence).
5. **No Mock-Only Gates:** `MOCK PASS != LIVE PASS`. Every phase exit requires live E2E proof.
6. **Docs Budget:** `AGENTS.md <= 80` lines, `STATE.md <= 60` lines. Enforced by `docs_check.py`.
