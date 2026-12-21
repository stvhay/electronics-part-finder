# Implementation Roadmap — `electronics-part-finder` (`epf` / `epf-mcp`)

> **Status:** Canonical v1.1 planning roadmap (adds M6b Public Release & AGPL-3.0-or-later licensing).  
> **Companion specification:** [SPEC.md](SPEC.md)  
> **Naming:** Repository/package `electronics-part-finder`, CLI `epf`, MCP server `epf-mcp` (see [SPEC.md Appendix A](SPEC.md#appendix-a--naming--path-conventions)).

---

## 1. Empirical Calibration Basis & Estimation Legend

Because `electronics-part-finder` has `< 5` historical local sessions, all estimates below use the empirically anchored **`global_fallback` tiers** from `effort-calibration` (`baseline.md`, generated `2026-12-18` from **506** real sessions across `antigravity`, `claude`, and `codex`, `2026-06-24` to `2026-12-18`):

| Tier | Scope Class | Active Agent Min (`P50–P85`) | LLM Calls (`P50–P85`) | Tool Calls (`P50–P85`) | Output+Think (`P50–P85`) | Fresh Input+CW (`P50–P85`) | Cache Reads (`P50–P85`) | Peak Ctx (`P50`) |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| **S** | Small bounded spike / fix | 3.8–6.9m | 18–25 | 24–59 | 15.5k–42.8k | 100.7k–298.1k | 1.14M–2.84M | 93.8k |
| **M** | Feature / multi-file slice | 11.8–18.9m | 40–59 | 70–120 | 47.9k–90.2k | 344.3k–655.6k | 5.78M–11.91M | 215.9k |
| **L** | Deep subsystem milestone | 32.7–57.7m | 99–141 | 146–228 | 89.7k–169.1k | 737.4k–1.36M | 18.73M–35.26M | 342.6k |
| **XL** | Multi-hour campaign (always split) | 122.8–367.4m | 300–767 | 532–1049 | 356.5k–733.7k | 2.67M–6.26M | 76.37M–196.75M | 517.0k |

**Estimation rules applied throughout:**
- **No human calendar effort units:** Estimates measure active agent execution (`P50–P85` minutes) separately from external/human waits (API-key approvals, network downloads, human design reviews).
- **No unsplit `XL` milestones:** Every milestone is scoped to `M` or `L` to keep peak context below `~350k` tokens and allow clean verification gates.
- **Multi-agent scaling:** When independent slices run in parallel, **active wall time** `≈ max(worker_active_mins) + coordinator_overhead`, while **total tokens** equal the sum across all workers plus `+15–25%` for independent non-author critic/verifier review passes.

---

## 2. Dependency Graph & Parallelization Map

```mermaid
flowchart LR
    S1["S1: DigiKey v4 Probe"] --> M1["M1: DigiKey + Quota + 3-Valued Search"]
    S2["S2: PDF/BSDL/IBIS Spike"] --> M2a["M2a: Datasheet Pipeline & NDA Isolation"]
    S2 --> M2b["M2b: PinMap, PowerSeq & verify-symbol"]
    S3["S3: JLCPCB Mirror Spike"] --> M3["M3: JLCPCB + Mouser + ECAD"]
    S4["S4: Upstream Driver Index Spike"] --> M4["M4: Silicon Openness Gate"]

    M0["M0: Core, SI Engine & SQLite Spine"] --> M1
    M0 --> M2a
    M0 --> M2b
    M1 --> M3
    M0 --> M4
    M2a --> M5["M5: BOM Solver, Ladders & Alternates"]
    M2b --> M5
    M3 --> M5
    M4 --> M5
    M5 --> M6["M6: MCP Parity & Profiles"]
    M6 --> M6b["M6b: Docs, CI & Public Release (AGPL-3.0)"]
    M6 --> M7a["M7a: Behavioral Curves (Layer C)"]
    M6 --> M7b["M7b: Tier-3 LLM/VLM & Docling"]
    M6 --> M7c["M7c: Collateral (Layer D) & Extended Providers"]
```

Independent lanes that can run in parallel after **M0** (with disjoint module ownership):
- **Spikes S1–S4** can all run concurrently before **M1–M4**.
- **M2a (`silicon_truth` PDFs)** and **M4 (`openness`)** are completely independent of **M1/M3 (`sourcing`)** once **M0** domain models land.
- **M7a**, **M7b**, and **M7c** are three independent post-MCP slices.
- **M6b (Public Release)** gates the public v0.1.0 GitHub launch after **M6** and can run ahead of or alongside **M7a–M7c**.

---

## 3. Pre-Milestone Spikes (Time-Boxed Risk Reducers)

### Spike S1 — DigiKey API v4 Taxonomy & Parameter-ID Mechanics
- **Core question:** How do live `GET /search/categories`, `FilterOptionsRequest` parameter/value IDs, packaging variations (`CT`/`DKR`/`TR`), and `X-RateLimit-*` headers behave on real capacitor, MOSFET, and PMIC queries?
- **Exit criteria:** Working probe script + sanitized golden JSON fixtures saved for M1 offline replay; exact DigiKey header/retry fields verified.
- **Calibrated Effort:**
  1. **Tier & Parallelism:** `S` (1 bounded worker; parallelizable with S2–S4).
  2. **Active Time vs. Waits:** `3.8–6.9m` active (`P50–P85`) + external wait: human DigiKey Developer Portal registration / credential provisioning into `dev-pass`.
  3. **Turn & Context Budget:** `18–25` LLM calls, `24–59` tool calls, `~94k` peak ctx.
  4. **Token Range & Variance Drivers:** Output+think `15.5k–42.8k`; fresh input `100.7k–298.1k`; cache reads `1.14M–2.84M`. *Drivers:* OAuth2 header/account-ID quirks and ambiguous MPN `/substitutions` responses.

### Spike S2 — Datasheet Quote-Verification & BSDL/IBIS/Pinmux Parsing
- **Core question:** What deterministic verbatim-quote verification rate do `PyMuPDF` + `pdfplumber` achieve on real multi-column datasheets, and which Python parsers cleanly handle real BSDL, IBIS (`[Pin]`/`[Diff Pin]`), and vendor pinmux CSV/XML files?
- **Exit criteria:** Benchmark across 8–10 real vendor files (TI buck/PMIC, Infineon MOSFET, ST/NXP sensor, Murata MLCC, USB-C ESD, BGA SoC/codec) confirming `>= 95%` quote match on digital PDFs and zero silent column misalignment in BSDL/IBIS/pinmux parsing.
- **Calibrated Effort:**
  1. **Tier & Parallelism:** `S–M` (1 bounded worker; parallelizable with S1, S3, S4).
  2. **Active Time vs. Waits:** `6.0–15.0m` active (`P50–P85`) + external wait: downloading sample public vendor PDFs/BSDL/IBIS files.
  3. **Turn & Context Budget:** `25–48` LLM calls, `40–95` tool calls, `~150k` peak ctx.
  4. **Token Range & Variance Drivers:** Output+think `28.0k–70.0k`; fresh input `200.0k–500.0k`; cache reads `2.80M–8.50M`. *Drivers:* Unicode normalization edge cases (`µ`/`μ`, `Ω`, hyphen wraps) and vendor BSDL dialect quirks.

### Spike S3 — Offline JLCPCB/LCSC SQLite Mirror Ingestion & Query Latency
- **Core question:** How cleanly do `CDFER/jlcpcb-parts-database` / `jlcparts` SQLite schemas map into `CanonicalPart` + `DistributorOffer` (including `basic`/`preferred`/`extended` tags), and what disk size + parametric query latency result locally?
- **Exit criteria:** Schema mapping note + prototype benchmark confirming `< 50 ms` filtered passive queries across in-stock parts (`stock >= 5`) with `0` live API calls.
- **Calibrated Effort:**
  1. **Tier & Parallelism:** `S` (1 bounded worker; parallelizable with S1, S2, S4).
  2. **Active Time vs. Waits:** `3.8–6.9m` active (`P50–P85`) + external wait: network download of compressed JLCPCB SQLite mirror.
  3. **Turn & Context Budget:** `18–25` LLM calls, `24–59` tool calls, `~94k` peak ctx.
  4. **Token Range & Variance Drivers:** Output+think `15.5k–42.8k`; fresh input `100.7k–298.1k`; cache reads `1.14M–2.84M`. *Drivers:* Unstructured string attributes inside JLCPCB descriptions needing SI parser tuning.

### Spike S4 — Upstream Mainline Driver & `linux-firmware/WHENCE` Indexer Sizing
- **Core question:** Can shallow/sparse syncs of `torvalds/linux` (`Documentation/devicetree/bindings/`, `drivers/`), `libcamera`, `U-Boot`, `Coreboot`, `Zephyr`, and `linux-firmware/WHENCE` compile into a compact SQLite index (`< 50 MB`, `< 20 ms` lookup)?
- **Exit criteria:** Prototype parser timing + index size measurement confirming exact `{repo, commit_sha, file_path, line_range, compatible_string}` extraction and `WHENCE` license/redistribution parsing.
- **Calibrated Effort:**
  1. **Tier & Parallelism:** `S` (1 bounded worker; parallelizable with S1–S3).
  2. **Active Time vs. Waits:** `3.8–6.9m` active (`P50–P85`) + external wait: git clone/sparse-checkout bandwidth.
  3. **Turn & Context Budget:** `18–25` LLM calls, `24–59` tool calls, `~94k` peak ctx.
  4. **Token Range & Variance Drivers:** Output+think `15.5k–42.8k`; fresh input `100.7k–298.1k`; cache reads `1.14M–2.84M`. *Drivers:* Diverse C macro match-table patterns across DRM/V4L2/I²C/SPI drivers and `WHENCE` free-form license stanzas.

---

## 4. Implementation Milestones (`M0`–`M7c`)

### M0 — Repository Bootstrap, Unified Domain Core, SI Unit Engine & Storage Spine
- **Deliverables:**
  - `pyproject.toml` (`uv`), `src/epf/{core,sourcing,silicon_truth,openness,bom,cli,mcp}/` layout, `epf` & `epf-mcp` script entrypoints.
  - Pydantic v2 models for `DeviceFamily`, `CanonicalPart`, `DistributorOffer`, `SpecClaim`, 6-tier trust hierarchy, conflict flags, and 3-layer parametric schema (universal core, 12 typed SI families, `extra_specs`).
  - Deterministic EE SI-unit parser & condition normalizer (handles `µ`/`μ`/`u`, `Ω`/`ohm`/`R`, `mm`/`mil`, `ppm/°C`, `°C/W`, etc.).
  - SQLite WAL + FTS5 schema & versioned migrations, content-addressed `blobs/sha256/` store.
  - Credential loader (env vars + configurable `dev-pass`/command hook; zero plaintext secret files).
  - `typer` CLI skeleton (`config init|doctor`), standardized JSON envelope, deterministic exit codes (`0, 2, 3, 4, 5`).
  - `pytest`, `ruff`, and strict `mypy` baseline config.
- **Verification / Exit Gate:** `uv run pytest`, `uv run ruff check`, `uv run mypy` all pass; unit tests verify SI-unit edge cases, `SpecClaim` conflict retention, and SQLite migration idempotency.
- **Calibrated Effort:**
  1. **Tier & Parallelism:** `M` (single worker; unlocks parallel M1/M2a/M2b/M4 lanes).
  2. **Active Time vs. Waits:** `11.8–18.9m` active (`P50–P85`) + human review wait at milestone gate.
  3. **Turn & Context Budget:** `40–59` LLM calls, `70–120` tool calls, `~216k` peak ctx.
  4. **Token Range & Variance Drivers:** Output+think `47.9k–90.2k`; fresh input `344.3k–655.6k`; cache reads `5.78M–11.91M`. *Drivers:* Designing strict SQLite FTS5 triggers and manufacturer-alias / SI-unit regex edge cases cleanly.

### M1 — DigiKey API v4 Adapter, Quota Budgeter & Three-Valued Parametric Search
- **Deliverables:**
  - `ProviderAdapter` protocol.
  - DigiKey API v4 OAuth2 client (2-legged `client_credentials`, optional 3-legged/`X-DIGIKEY-Account-Id`), token cache.
  - Taxonomy/parameter mapper with `7-day` SQLite cache, `KeywordSearch`, `ProductDetails`, `ProductPricing`, and `Substitutions` adapters.
  - Packaging-variant normalizer (`CT`, `DKR` + reel fee, `TR`, `TUBE`, `TRAY`, `BULK`).
  - Persistent rate-limit budgeter synced from `X-RateLimit-*` / `Retry-After` headers, 80% warn / 95% fallback, `24h` negative caching, short-TTL commercial offer storage.
  - Three-valued (`PASS` / `FAIL` / `UNKNOWN_SPEC`) query engine + `enrich_hints`.
  - CLI commands: `epf search`, `epf part get|compare`, `epf config quota`.
- **Verification / Exit Gate:** Recorded HTTP fixture suite passes offline; **Stress-Test Scenario 8** (HTTP `429` / exhausted quota graceful fallback) passes; optional `-m live` smoke test passes with real DigiKey credentials.
- **Calibrated Effort:**
  1. **Tier & Parallelism:** `L` (1 lead worker + non-author verification pass; parallelizable with M2a/M4).
  2. **Active Time vs. Waits:** `32.7–57.7m` active (`P50–P85`) + external wait: live DigiKey API credentials for optional smoke test.
  3. **Turn & Context Budget:** `99–141` LLM calls, `146–228` tool calls, `~343k` peak ctx (keep close to ceiling; split live-fixture capture if needed).
  4. **Token Range & Variance Drivers:** Output+think `89.7k–169.1k`; fresh input `737.4k–1.36M`; cache reads `18.73M–35.26M`. *Drivers:* Mapping DigiKey's dynamic per-category parameter/value IDs to SI ranges and handling multi-account/locale header edge cases.

### M2a — Opportunistic Datasheet Pipeline (Tier 1 Indexer, Tier 2 Write-Back) & NDA Isolation
- **Deliverables:**
  - Content-addressed PDF fetcher (`datasheet fetch`).
  - `PyMuPDF` + `pdfplumber` TOC/section/page FTS5 indexer & table extractor (`datasheet index`).
  - Targeted section locator & high-DPI PNG/table slicer (`datasheet locate`, `datasheet slice`).
  - `spec get|put|verify|conflicts` with deterministic anti-hallucination guard (SI type check, physics sanity invariants, normalized verbatim-quote verification on cited `page_num`).
  - `part add-custom --scope project|global` + `.epf/local.sqlite` & `.epf/blobs/` private overlay + `part promote --confirm-public`.
- **Verification / Exit Gate:** **Stress-Test Scenarios 2 & 4** pass (1.8 V MOSFET `UNKNOWN_SPEC` → slice → quote-verified write-back → re-filter; USB-C ESD distributor-vs-datasheet conflict retained & resolved via `spec verify`); isolation test asserts zero NDA blob/claim leakage into `~/.local/share/epf/`.
- **Calibrated Effort:**
  1. **Tier & Parallelism:** `L` (1 worker; parallelizable with M1 after M0).
  2. **Active Time vs. Waits:** `32.7–57.7m` active (`P50–P85`) + human review wait.
  3. **Turn & Context Budget:** `99–141` LLM calls, `146–228` tool calls, `~343k` peak ctx.
  4. **Token Range & Variance Drivers:** Output+think `89.7k–169.1k`; fresh input `737.4k–1.36M`; cache reads `18.73M–35.26M`. *Drivers:* Multi-page electrical table continuation parsing and strict Unicode quote-matching invariants across diverse PDF generators.

### M2b — First-Class `PinMap`, `PowerSequencing`, BSDL/IBIS/Pinmux Parsers & `verify-symbol` Gate
- **Deliverables:**
  - `PinMap`, `PinRecord`, and `PowerSequencing` SQLite tables + Pydantic schemas keyed by `(base_electrical_key, package_code)`.
  - Deterministic importers for **BSDL** (IEEE 1149.1), **IBIS** (`[Pin]` / `[Diff Pin]`), and **vendor pinmux CSV/XML** (STM32 CubeMX, TI SysConfig/CSV, generic CSV) + quote-verified PDF pin-table write-back.
  - CLI commands: `epf pinmap import|get|put|verify|diff` (supports true pin-for-pin alternate diffing).
  - Deterministic **`epf verify-symbol`** gate validating both **KiCad `.kicad_sym`** and the open **`epf.symbol.v1` JSON symbol contract** (for `sculta-variants` and other EDA agents), emitting exact defect codes (`PIN_COUNT_MISMATCH`, `UNKNOWN_PIN_OR_BALL`, `DIFF_PAIR_POLARITY_SWAP`, `POWER_DOMAIN_MISMATCH`, etc.).
- **Verification / Exit Gate:** **Stress-Test Scenario 5** passes (catches injected hallucinated BGA ballout, swapped MIPI `D0_P`/`D0_N` diff-pair polarity, and missing power-sequencing group on both KiCad `.kicad_sym` and `sculta-variants` JSON symbols).
- **Calibrated Effort:**
  1. **Tier & Parallelism:** `L` (1 worker; depends on M0 + S2, overlaps cleanly with M1/M3/M4).
  2. **Active Time vs. Waits:** `32.7–57.7m` active (`P50–P85`) + human review wait.
  3. **Turn & Context Budget:** `99–141` LLM calls, `146–228` tool calls, `~343k` peak ctx.
  4. **Token Range & Variance Drivers:** Output+think `89.7k–169.1k`; fresh input `737.4k–1.36M`; cache reads `18.73M–35.26M`. *Drivers:* Dialect variations in real vendor BSDL/IBIS/CubeMX/SysConfig exports and KiCad S-expression multi-unit symbol parsing.

### M3 — Multi-Source Expansion (Offline JLCPCB/LCSC Catalog + Mouser Adapter) & ECAD Readiness
- **Deliverables:**
  - `epf catalog sync|status` ingesting the offline JLCPCB/LCSC SQLite mirror (`stock >= 5`) with `basic`/`preferred`/`extended` PCBA tags and indexed SI columns.
  - Mouser Search API adapter respecting `30 req/min`, `1,000 req/day`, and `50 results/call` limits.
  - Cross-provider MPN alias & `base_electrical_key` deduplication (merging DigiKey, Mouser, and LCSC offers onto one `CanonicalPart`).
  - Tiered search funnel wired end-to-end: Local KB → Offline JLCPCB → Live DigiKey/Mouser.
  - `epf ecad check|link` (KiCad official library index, EasyEDA/LCSC footprint & 3D STEP metadata, pin-count parity check against `PinMap`).
- **Verification / Exit Gate:** Offline passive/jellybean screening completes in `< 50 ms` with `0` live API calls; cross-provider merge deduplicates DigiKey + Mouser + LCSC offers cleanly on shared MPNs; ECAD pin-count mismatch test fails deterministically.
- **Calibrated Effort:**
  1. **Tier & Parallelism:** `L` (can shard JLCPCB catalog worker + Mouser adapter worker in parallel across disjoint files).
  2. **Active Time vs. Waits:** `32.7–57.7m` active (`P50–P85`, `~20–30m` wall if 2 workers run in parallel + coordinator overhead) + external wait: Mouser API key approval & JLCPCB mirror download.
  3. **Turn & Context Budget:** `99–141` LLM calls, `146–228` tool calls, `~343k` peak ctx (lower per worker when sharded).
  4. **Token Range & Variance Drivers:** Output+think `89.7k–169.1k`; fresh input `737.4k–1.36M`; cache reads `18.73M–35.26M`. *Drivers:* Unsafe suffix-stripping edge cases during cross-provider MPN deduplication and inconsistent JLCPCB attribute formatting.

### M4 — Silicon Openness & Driver-Availability Gate (`openness`)
- **Deliverables:**
  - `openness/upstream.sqlite` indexer & `epf openness sync|check|put|status`.
  - Parsers for mainline **Linux** (`Documentation/devicetree/bindings/` YAML `compatible` strings, `drivers/` `of_device_id`/I²C/SPI/PCI/USB/DRM-panel/V4L2 match tables, `Kconfig`), **`libcamera`** (sensor DB, ISP/IPA, pipelines), **`U-Boot` / `Coreboot` / `Zephyr`**, and **`linux-firmware` (`WHENCE`)** license/redistribution records.
  - 7-state Blob & NDA classification taxonomy (`open_no_blob` through `unknown`) with exact `{repo, commit_sha, file_path, line_range, compatible_string}` provenance.
  - Named policy presets (`open-phone-strict`, `open-phone-pragmatic`, `embedded-zephyr`, `custom`) integrated into `epf search --openness <policy>` with three-valued `PASS`/`FAIL`/`UNKNOWN_OPENNESS` gating.
- **Verification / Exit Gate:** **Stress-Test Scenario 6** passes (rejects NDA-locked/out-of-tree camera & panel, passes mainline + redistributable-blob parts with exact commit-SHA + file-path citations; `< 20 ms` local lookup latency).
- **Calibrated Effort:**
  1. **Tier & Parallelism:** `M–L` (1 worker; parallelizable with M1–M3 after M0).
  2. **Active Time vs. Waits:** `22.3–38.3m` active (`P50–P85`) + external wait: upstream shallow/sparse git repo fetches.
  3. **Turn & Context Budget:** `70–100` LLM calls, `108–174` tool calls, `~280k` peak ctx.
  4. **Token Range & Variance Drivers:** Output+think `68.8k–129.7k`; fresh input `540.9k–1.01M`; cache reads `12.26M–23.59M`. *Drivers:* Mapping fuzzy commercial MPNs (with ordering suffixes) to kernel `compatible` strings and parsing `WHENCE` exceptions accurately.

### M5 — Real-World BOM Engine, Packaging-Aware Pricing, Build Ladders & Pin-Compatible Alternates
- **Deliverables:**
  - Git-committable project schemas: `bom.yaml`, `constraints.yaml`, and reproducible `bom.lock.json`.
  - CLI commands: `epf bom init|add|import|export|check|price|risk|lock|diff` and `epf part alternates`.
  - Packaging-aware cost solver (`CT`/`DKR`/`TR`/`TUBE`/`TRAY`/`BULK`, MOQ rounding, reel fees, configurable SMT attrition, JLCPCB Basic/Preferred/Extended feeder fees) outputting both amortized per-board cost and actual purchase outlay.
  - Multi-quantity build ladders (`5 / 100 / 1,000 / 10,000`).
  - Unified supply + electrical + pin-truth + openness risk auditor (all 17 risk flags from [SPEC.md §12.3](SPEC.md#123-unified-supply--engineering--openness-risk-flags)), including I²C bus address-collision and voltage-domain mismatch checks.
  - Constraint-checked, `PinMap`-compared alternate ranking (`drop_in_pin_compatible` > `footprint_compatible_repin` > `re_layout`).
  - Open import/export adapters: KiCad BOM CSV/XML, DigiKey BOM/myLists CSV, JLCPCB BOM CSV, generic JSON/CSV.
- **Verification / Exit Gate:** **Stress-Test Scenarios 3 & 7** pass (I²C collision & 1.8 V domain mismatch caught; mixed-source `5/100/1k/10k` phone BOM ladder with attrition/MOQ/extended fees, stock cliffs, pin-compatible alternates, deterministic `bom.lock.json` diff, and zero NDA leakage).
- **Calibrated Effort:**
  1. **Tier & Parallelism:** `L` (1 lead worker + non-author verification pass).
  2. **Active Time vs. Waits:** `32.7–57.7m` active (`P50–P85`) + human review wait.
  3. **Turn & Context Budget:** `99–141` LLM calls, `146–228` tool calls, `~343k` peak ctx.
  4. **Token Range & Variance Drivers:** Output+think `89.7k–169.1k`; fresh input `737.4k–1.36M`; cache reads `18.73M–35.26M`. *Drivers:* Corner cases in packaging MOQ/reel-fee math, multi-currency rounding (`Decimal`), and deterministic lockfile serialization/diffing.

### M6 — MCP Server Parity (`--profile full|sourcing|silicon`) & Agent Context Ergonomics
- **Deliverables:**
  - `epf-mcp` (`epf mcp serve --profile full|sourcing|silicon --transport stdio|http`) wrapping the shared service layer across ~14 cohesive tools.
  - Automated CLI-vs-MCP parity test suite confirming identical structured outputs.
  - Payload-size / context-budget regression tests ensuring bounded MCP responses with zero accidental raw distributor JSON dumps.
  - Configuration snippets for T3 Code, Claude Desktop, and Codex/CLI MCP clients.
- **Verification / Exit Gate:** Full parity suite passes; every tool schema validates cleanly under the official Python `mcp` SDK; payload-cap tests pass across all 8 stress-test fixture responses.
- **Calibrated Effort:**
  1. **Tier & Parallelism:** `M` (1 worker).
  2. **Active Time vs. Waits:** `11.8–18.9m` active (`P50–P85`) + human client-setup smoke test.
  3. **Turn & Context Budget:** `40–59` LLM calls, `70–120` tool calls, `~216k` peak ctx.
  4. **Token Range & Variance Drivers:** Output+think `47.9k–90.2k`; fresh input `344.3k–655.6k`; cache reads `5.78M–11.91M`. *Drivers:* MCP client schema-ergonomics quirks and keeping tool descriptions tight for context efficiency.

### M6b — Documentation, CI, Audit & Public GitHub Release (v0.1.0, AGPL-3.0)
- **License:** `AGPL-3.0-or-later` (aligns with `pymupdf`'s AGPL-3.0 open-source license and all MIT/BSD-3-Clause/Apache-2.0/MPL-2.0 dependencies; user-generated BOMs, lockfiles, and `epf.symbol.v1` JSON files remain user data).
- **Deliverables:**
  - `LICENSE` (GNU AGPL v3.0) + `pyproject.toml` metadata (`license = "AGPL-3.0-or-later"`, `urls`, `classifiers`, `keywords`).
  - Rewritten user-facing `README.md` (problem statement, 60-second quickstart, verified CLI workflow examples, architecture diagram, MCP client setup snippets, status/roadmap).
  - Focused user docs complementing `docs/SPEC.md` and `docs/ROADMAP.md`: `docs/QUICKSTART.md` (install + BYO DigiKey/Mouser key hooks), `docs/CLI_REFERENCE.md` (command tree, JSON envelope, exit codes `0, 2, 3, 4, 5`), `docs/MCP_SETUP.md` (`full`/`sourcing`/`silicon` profiles, `stdio`/`http`, T3 Code/Claude Desktop/Codex configs), `docs/SYMBOL_CONTRACT.md` (standalone `epf.symbol.v1` JSON & KiCad `.kicad_sym` `verify-symbol` contract), and `docs/PRIVACY_AND_NDA.md` (`.epf/` vs `~/.local/share/epf/` zero-leakage guarantees, zero-plaintext-secret policy, distributor ToS boundaries).
  - Public repo hygiene & automation: `.github/workflows/ci.yml` (`pytest`, `ruff check`, `mypy`, `leak_scan.py`, wheel build check), `CONTRIBUTING.md`, `SECURITY.md`, `CHANGELOG.md`.
  - Pre-public full-history secret/PII audit (`gitleaks` / `leak_scan.py` over all commits and fixtures) and public GitHub repo launch (`github.com/stvhay/electronics-part-finder`, description, topics, social preview from `assets/icon.svg`, `v0.1.0` tag). *(An optional private repo may be created earlier for backup/CI and flipped to `PUBLIC` here.)*
- **Verification / Exit Gate:** Clean-venv quickstart walk-through passes all documented CLI & MCP commands; GitHub Actions CI passes green on `main`; full git-history secret/PII scan reports `0` findings; `LICENSE` & `pyproject.toml` SPDX metadata validate cleanly; `v0.1.0` published publicly.
- **Calibrated Effort:**
  1. **Tier & Parallelism:** `M` (1 worker + non-author doc/secret-audit pass; runs after `M6` and can overlap with `M7a–M7c`).
  2. **Active Time vs. Waits:** `11.8–18.9m` active (`P50–P85`) + human waits: final README/docs review and GitHub repo creation / visibility flip.
  3. **Turn & Context Budget:** `40–59` LLM calls, `70–120` tool calls, `~216k` peak ctx.
  4. **Token Range & Variance Drivers:** Output+think `47.9k–90.2k`; fresh input `344.3k–655.6k`; cache reads `5.78M–11.91M`. *Drivers:* Capturing real verified CLI/MCP examples across all modules and auditing full git history/fixtures for stray PII or absolute paths.

### M7 — Deep Engineering Intelligence (3 Independent Slices)

#### M7a — Behavioral & Derating Curves (Layer C)
- **Deliverables:** Multi-point curve storage & interpolation (`dc_bias_cap_vs_v`, `inductor_l_vs_i`, `efficiency_vs_iout`, `psrr_vs_freq`), vendor CSV importers (Murata SimSurfing, TDK CCV, KEMET K-Sim), content-addressed SPICE/IBIS/S2P model blob links, and explicitly tagged `analytical_estimate` MLCC DC-bias fallback with uncertainty bounds.
- **Verification / Exit Gate:** **Stress-Test Scenario 1** passes (3.8 V Li-ion buck + 0402/0201 MLCCs `>= 4.7 µF` effective @ 3.8 V, `max_height <= 0.65 mm`; sagging 6.3 V X5R parts rejected accurately).
- **Calibrated Effort:**
  1. **Tier & Parallelism:** `M–L` (1 worker; parallelizable with M7b/M7c).
  2. **Active Time vs. Waits:** `22.3–38.3m` active (`P50–P85`).
  3. **Turn & Context Budget:** `70–100` LLM calls, `108–174` tool calls, `~280k` peak ctx.
  4. **Token Range & Variance Drivers:** Output+think `68.8k–129.7k`; fresh input `540.9k–1.01M`; cache reads `12.26M–23.59M`. *Drivers:* Divergent header formats across Murata/TDK/KEMET CSV exports and calibrating uncertainty bounds on the analytical fallback.

#### M7b — Optional Tier-3 Pluggable Batch LLM/VLM Enricher & `Docling` Backend
- **Deliverables:** `epf spec enrich --auto-enrich` supporting OpenRouter, Gemini, Anthropic, OpenAI, or local VLM endpoints with strict per-run token/USD cost caps (still subject to deterministic quote verification before `datasheet_verified` promotion), plus optional `Docling` layout-parser plugin (`uv sync --extra docling`) for dense borderless multi-column PDFs.
- **Verification / Exit Gate:** Mocked-endpoint batch test verifies cost-cap halt, unverified-vs-verified trust tagging, and NDA guard (refuses to send `scope=project` PDFs to remote LLMs unless explicitly overridden).
- **Calibrated Effort:**
  1. **Tier & Parallelism:** `M` (1 worker; parallelizable with M7a/M7c).
  2. **Active Time vs. Waits:** `11.8–18.9m` active (`P50–P85`) + external wait: optional LLM/VLM key & `Docling` model-weight download.
  3. **Turn & Context Budget:** `40–59` LLM calls, `70–120` tool calls, `~216k` peak ctx.
  4. **Token Range & Variance Drivers:** Output+think `47.9k–90.2k`; fresh input `344.3k–655.6k`; cache reads `5.78M–11.91M`. *Drivers:* Multi-provider structured-output quirks and keeping `Docling` strictly optional/lazy-imported.

#### M7c — Design Collateral (Layer D) & Extended Provider Plugins
- **Deliverables:** Errata/PCN/app-note/EVM-BOM records linked to parts & specific `PinRecord.errata_notes`, `ERRATA_UNACKNOWLEDGED` BOM gating, pluggable adapter packages for **Arrow**, **Nexar/Octopart**, and **Farnell** (BYO keys), and exportable owned-spec/pin-map/openness packs (hard-blocking any raw distributor catalog fields for ToS compliance).
- **Verification / Exit Gate:** Recorded fixture tests pass for Arrow/Nexar/Farnell adapter contract; spec-pack exporter test verifies zero distributor commercial fields appear in exported archives; unacknowledged errata triggers exit code `3` under `bom check --strict`.
- **Calibrated Effort:**
  1. **Tier & Parallelism:** `M` (1 worker; parallelizable with M7a/M7b).
  2. **Active Time vs. Waits:** `11.8–18.9m` active (`P50–P85`) + external wait: optional Arrow/Nexar/Farnell developer credentials.
  3. **Turn & Context Budget:** `40–59` LLM calls, `70–120` tool calls, `~216k` peak ctx.
  4. **Token Range & Variance Drivers:** Output+think `47.9k–90.2k`; fresh input `344.3k–655.6k`; cache reads `5.78M–11.91M`. *Drivers:* Differing pagination/auth models across Arrow/Nexar GraphQL/Farnell APIs.

---

## 5. Cumulative Effort Rollup (`P50–P85`, Sequential Baseline)

| Phase Group | Items | Active Min (`P50–P85`) | LLM Calls (`P50–P85`) | Tool Calls (`P50–P85`) | Output+Think (`P50–P85`) | Fresh Input+CW (`P50–P85`) | Cache Reads (`P50–P85`) | External / Human Waits |
|---|---|---:|---:|---:|---:|---:|---:|---|
| **Spikes** | `S1`–`S4` | 17.4–35.7m | 79–123 | 112–272 | 74.5k–198.4k | 0.50M–1.39M | 6.22M–17.02M | DigiKey key setup, PDF/mirror/git downloads |
| **Core Engine** | `M0`–`M6` | 209.4–364.6m | 645–923 | 978–1,554 | 613.1k–1.16M | 4.92M–9.12M | 117.47M–223.71M | Mouser key setup, human milestone reviews |
| **Public Release** | `M6b` | 11.8–18.9m | 40–59 | 70–120 | 47.9k–90.2k | 0.34M–0.66M | 5.78M–11.91M | Final README review, GitHub repo publish |
| **Extended Slices** | `M7a`–`M7c` | 45.9–76.1m | 150–218 | 248–414 | 164.6k–310.1k | 1.23M–2.32M | 23.82M–47.41M | Optional LLM/VLM/Arrow/Nexar/Farnell keys |
| **Grand Total** | **`S1`–`M7c`** | **284.5–495.3m** | **914–1,323** | **1,408–2,360** | **900.1k–1.75M** | **6.99M–13.49M** | **153.29M–300.05M** | *Tracked separately above* |

- **Parallel wall-time compression:** Running independent slices concurrently (`S1`–`S4`; `M2a`/`M2b`/`M4` alongside `M1`/`M3`; `M7a`/`M7b`/`M7c`) reduces active wall time substantially, while adding **`+15–25%`** total tokens for independent non-author Critic/Verifier passes after each `L`-tier milestone.
- **Scenario 1 sequencing:** `M0`–`M6` delivers Scenarios 2–8 end-to-end; **Scenario 1** (MLCC DC-bias curve verification) closes in `M7a`.

---

## 6. Explicit Assumptions, Residual Risks & Re-Plan Triggers

### 6.1 Assumptions
- Operator holds (or registers) personal BYO API credentials for DigiKey v4 and Mouser; no hosted shared keys exist.
- Local workstation has Python 3.12+, `uv`, and sufficient disk for optional offline JLCPCB SQLite (`~265 MB` lean SI-indexed; `~515 MB` raw CDFER download uncompressed), compact upstream openness metadata (`< 50 MB` after indexing), and cached datasheets.
- Most modern silicon datasheets are digital-native PDFs with selectable text; vendor BSDL/IBIS/pinmux exports are used whenever publicly available.
- Canonical naming and filesystem paths follow [SPEC.md Appendix A](SPEC.md#appendix-a--naming--path-conventions) (`electronics-part-finder`, `epf`, `epf-mcp`, `src/epf/`, `EPF_*`, `~/.local/share/epf/`, `.epf/`).
- Repository license is `AGPL-3.0-or-later` (compatible with `pymupdf`'s AGPL-3.0 tier and all MIT/BSD-3-Clause/Apache-2.0/MPL-2.0 dependencies); user project BOMs, lockfiles, and `epf.symbol.v1` JSON outputs remain user data.

### 6.2 Residual Risks
| Risk | Mitigation Built Into Design |
|---|---|
| **Scanned / image-only legacy datasheets** (no text layer for quote verification) | Tier 2 high-DPI PNG crops + optional Tier 3 VLM extraction; explicitly held at `datasheet_llm_unverified` until human sign-off rather than silently trusted. |
| **Upstream kernel/`libcamera` naming drift vs. commercial MPNs** (e.g., `ov5640` vs. full ordering SKU) | `DeviceFamily` grouping + alias table + exact `commit_sha` citation + `openness put` verified overrides; unresolved parts stay `UNKNOWN_OPENNESS`. |
| **DigiKey / Mouser API schema, quota, or ToS changes** | Strict `ProviderAdapter` boundary, recorded fixture suite, persistent rate-limit tracking, zero bulk-export of raw distributor data. |
| **Aggressive MPN suffix stripping causing false merges** | Conservative manufacturer-specific suffix rules; unknown suffixes stay distinct `base_electrical_key` values until explicitly verified. |
| **Upstream JLCPCB mirror format/availability churn** | Mirror ingestion lives behind a versioned schema adapter; last-good `catalogs/jlcpcb.sqlite` stays usable offline with staleness metadata. |

### 6.3 Re-Plan Triggers
Pause implementation and revisit `SPEC.md` / `ROADMAP.md` if any of the following occur:
1. **Spike S1** discovers DigiKey v4 blocks required parametric or `/substitutions` queries on standard free-tier accounts or alters daily rate limits materially.
2. **Spike S2** measures `< 90%` deterministic quote-verification accuracy on clean digital semiconductor PDFs (triggers moving `Docling` or structured PDF-layout parsing earlier than `M7b`).
3. **Spike S4** shows upstream openness indexing exceeds `250 MB` SQLite or `> 100 ms` query latency (triggers narrower subsystem whitelists or pre-compiled release index artifacts).
4. A downstream tool (`sculta-variants` or KiCad plugin) changes its symbol JSON contract requirements before **M2b** starts.
