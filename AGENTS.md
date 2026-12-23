# `electronics-part-finder` Temporary Pre-Work Instructions

## ONE-TIME PRE-WORK GATE: Structural Audit & Ratchet Setup *(delete `AGENTS.md` & `CLAUDE.md` once complete)*

> **Before proceeding with new feature work** (unless the user explicitly asks to skip/defer this gate for an urgent task), run this one-time structural audit and guardrail setup:
>
> 1. **Read-only structural audit (`docs/plans/structural-audit.md`):** Consult `~/.agents/knowledge/skills/vendor/community/codebase-design/SKILL.md` and produce a concise architecture map ranking the repo's 38 `>1,000L` files by `LOC × churn`, separating:
>    - **Pass A (mechanical / test consolidation):** Split and deduplicate high-churn test monoliths (`tests/integration/test_mcp_parity.py` 3.3kL, `tests/unit/test_collateral_and_packs.py` 3.1kL, `tests/unit/test_curves.py` 2.7kL, `tests/unit/test_extended_providers.py` 2.6kL, `tests/unit/test_enricher_docling.py` 2.4kL) and flag overfitted (internal-pinned) or redundant tests to **merge or delete** (tests currently represent 44% of repo LOC).
>    - **Pass B (production seams, 1 hotspot per slice):** Proposed deep-module splits and shared extractions for high-churn production monoliths (`src/epf/sourcing/jlcpcb.py` 3.1kL, `src/epf/silicon_truth/spec_pack.py` 2.8kL, `src/epf/silicon_truth/curves.py` 2.5kL, plus any cross-provider sourcing duplication).
> 2. **Zero-Day-1-error size ratchet:** Add a lightweight ratchet baseline (e.g., `.size-ratchet.json` + check wired into CI / `pyproject.toml` workflow) enforcing `new files <= 800 LOC` and `existing allowlisted files cannot grow past recorded LOC` (ratcheting down automatically as files shrink).
> 3. **Confirm scope & execute cleanly:** Present the audit map and proposed Pass A / Pass B slices to the user for go-ahead (never mix structural refactors with feature work).
> 4. **Self-removal (mandatory):** Once the audit map and ratchet baseline are committed to `main` (and any approved one-time cleanup passes are finished or scheduled as follow-ups), **delete both `AGENTS.md` and `CLAUDE.md`** (or replace `AGENTS.md` with concise permanent repo invariants if desired) in the completion commit.
