# System Specification — `electronics-part-finder` (`epf` / `epf-mcp`)

> **Status:** Canonical v1.0 planning specification (ready for implementation kickoff).  
> **Naming:** Project, repository, and PyPI package: **`electronics-part-finder`**; CLI binary: **`epf`**; MCP server entrypoint: **`epf-mcp`** (or `epf mcp serve`). DigiKey is Provider Adapter #1—no schema, package, or module name embeds DigiKey lock-in. See [Appendix A](#appendix-a--naming--path-conventions).  
> **Companion document:** [ROADMAP.md](ROADMAP.md)

---

## 1. Vision, Problem Statement & Prior-Art Diagnosis

### 1.1 Vision
Build a **local-first, agent-first Silicon Truth, Component Intelligence, Openness & BOM Engine** capable of supporting high-density, real-world PCB design under engineering, supply-chain, and API-quota pressure—specifically an AI agent designing an **open cell phone** (SoC/modem, camera sensor, OLED/LCD panel, touch IC, PMIC, RF front-end, USB-C PD, audio codec, Wi-Fi/BT, sensors, and 0201/0402 passives).

Every recommendation produced by the system must be:
- **Grounded in verifiable evidence** (citation-backed PDF pages, BSDL/IBIS/vendor pinmux files, or upstream git commit SHAs + file paths)—never LLM memory.
- **Honest about missing information** (three-valued `PASS` / `FAIL` / `UNKNOWN_*` evaluation instead of silent false negatives).
- **Aware of real-world manufacturing economics** (packaging variants, MOQ penalties, SMT attrition, PCBA feeder fees, stock cliffs, and multi-quantity build ladders).
- **Resilient under tight free-tier quotas** (tiered local-first lookup, persistent rate-limit tracking, negative caching, and graceful offline degradation).

### 1.2 Why Existing Tools Fall Short
Open-source electronics MCP servers and part search tools largely fall into two buckets:
- **Thin distributor API wrappers** (e.g., `bengineer19/digikey_mcp`, `simon-77/digikey-mcp`, `JPMarhefka/Partuno`): wrap DigiKey v4 and/or Mouser REST calls, return raw or lightly normalized catalog JSON, and perform basic BOM cost/stock/lifecycle checks.
- **PCBA-catalog indexes** (e.g., `Averyy/pcbparts-mcp`, `tscircuit/jlcsearch`): index JLCPCB/LCSC in-stock snapshots for fast parametric queries and Basic/Extended feeder optimization, with limited live Western-distributor spot lookups.

All existing approaches break down on complex, open-hardware PCB designs for five structural reasons:

| Failure Mode | Impact on Real PCB Design (e.g., Open Cell Phone) |
|---|---|
| **String-encoded distributor parameters** | DigiKey uses opaque category/parameter/value IDs and formatted strings (`"10 µF"`, `"0402 (1005 Metric)"`), not typed SI-unit ranges. Naive agents miss valid parts or compare mismatched units. |
| **Distributor spec cliff** | Distributors omit decisive design specs: MLCC effective capacitance under DC bias, MOSFET $R_{DS(on)}$ at $1.8\text{ V}$ gate drive, inductor $I_{sat}$ vs. $I_{rms}$, LDO PSRR/noise, thermal $R_{\theta JA}$, max Z-height, RF S-parameters, and fixed I²C addresses. |
| **Hallucinated pinouts & unread errata (#1 agentic EE failure mode)** | Catalog APIs return a PDF URL, not verified pin maps. Agents hallucinate BGA ballouts, swap MIPI/USB differential pair polarities (`P`/`N`), drop power-sequencing rules, and miss errata. |
| **Driverless / NDA-locked silicon (open-hardware killer)** | Committing to a camera sensor, OLED panel, touch IC, PMIC, or Wi-Fi/BT chip without mainline Linux/`libcamera`/DRM/U-Boot/Coreboot/Zephyr driver support or with an NDA-locked SDK kills an open phone late in design. |
| **Stateless proxies, naive pricing & no NDA parts** | Free-tier limits (DigiKey 1,000 req/day, Mouser 1,000 req/day @ 30 req/min; Nexar/Octopart evaluation capped at 100 parts *lifetime*) burn rapidly. Raw JSON blobs bloat context windows. Packaging variants (Cut Tape vs. Digi-Reel vs. 10k Tape & Reel) mislead naive BOM pricers. Unlisted/NDA parts (SoCs, cellular modems, custom connectors) have no representation at all. |

---

## 2. Scope, Explicit Non-Goals & Module Architecture

### 2.1 Unified Engine — Four Cohesive Domain Modules
Sourcing/BOM, silicon truth (pin maps, power sequencing, errata), and silicon openness share **one canonical MPN-centric knowledge base** inside a single repository. Unifying them enables joint queries such as *"find an in-stock MIPI camera sensor with a verified pin map, mainline `libcamera` driver, and no NDA blob"* without duplicating MPN normalization, PDF storage, or conflict tracking.

```text
src/epf/
├── core/            # Domain models, SI unit parser, SQLite WAL+FTS5 store, blobs, credentials, quota, JSON envelope
├── sourcing/        # ProviderAdapter protocol, DigiKey v4, JLCPCB/LCSC offline+live, Mouser, MPN dedup, tiered funnel
├── silicon_truth/   # Datasheet PDF indexer/slicer, quote-verified SpecClaims, PinMap, PowerSequencing, BSDL/IBIS/pinmux, verify-symbol, ECAD, curves, errata
├── openness/        # Upstream repo indexers (Linux, libcamera, U-Boot, Coreboot, Zephyr, linux-firmware/WHENCE), Blob/NDA classifier, policy presets
├── bom/             # Project workspace (bom.yaml, constraints.yaml, bom.lock.json), packaging-aware pricer, build ladders, risk audit, alternates, adapters
├── cli/             # Primary Typer CLI (`epf`)
└── mcp/             # Thin parity-tested MCP server (`epf-mcp` / `epf mcp serve`) with tool profiles
```

### 2.2 In Scope
- Multi-source parametric discovery & three-valued constraint filtering (`PASS` / `FAIL` / `UNKNOWN_SPEC` / `UNKNOWN_OPENNESS`).
- Opportunistic datasheet, manufacturer structured-file, ECAD, behavioral-curve, and design-collateral enrichment.
- First-class `PinMap`, `PowerSequencing`, and deterministic `verify-symbol` validation against KiCad `.kicad_sym` and open JSON symbol contracts (e.g., `sculta-variants`).
- Verifiable Silicon Openness & Driver-Availability Gate grounded in upstream repo commit SHAs and file paths.
- Evidence-backed `SpecClaim` storage with source trust ranking, verbatim-quote verification, and explicit conflict tracking.
- Local-first global KB plus git-committable per-project BOM/constraints/lockfile workspaces with strict NDA/project-local isolation.
- Packaging-aware BOM pricing, SMT attrition/feeder modeling, multi-quantity build ladders, supply/engineering/openness risk auditing, and pin-compatible alternate ranking.
- Open import/export adapters (KiCad, DigiKey, JLCPCB, `sculta-variants` JSON symbol contract, generic JSON/CSV).

### 2.3 Explicit Non-Goals
- Schematic capture or netlist authoring.
- PCB placement, routing, or DRC execution.
- SPICE, SI/PI, thermal, or RF circuit simulation execution (storing vendor simulation model files and reference curves *is* in scope).
- Automated purchasing, cart checkout, PO creation, or payment handling (strictly read-only toward ordering APIs so autonomous agents remain safe).
- Hosted multi-tenant SaaS, shared central API-key pooling, or cloud sync infrastructure.
- Bulk distributor catalog mirroring, scraping, or redistribution of raw distributor API data (violates DigiKey/Mouser ToS).

### 2.4 Provider-Neutral Naming Rule
All Python imports (`epf`), SQLite table names, config directories (`~/.config/epf/`, `~/.local/share/epf/`, `.epf/`), environment variable prefixes (`EPF_*`), and CLI/MCP surfaces (`epf`, `epf-mcp`) stay strictly provider-neutral with zero DigiKey lock-in.

---

## 3. Runtime Stack, Dual-Mode Interface & Credentials

### 3.1 Technical Stack
| Layer | Technology | Rationale |
|---|---|---|
| Language & packaging | **Python 3.12+** managed with **`uv`** (`uvx` / `uv tool install`) | Rapid iteration across PDF/table parsing, scientific/SI units, Pydantic validation, and MCP/CLI ergonomics; single-command local install. |
| Schemas & validation | **Pydantic v2** | Shared strict request/response/domain contracts across CLI, MCP, SQLite serialization, and LLM/agent write-back. |
| Storage & full-text search | **SQLite** (WAL mode, foreign keys on, **FTS5**) + content-addressed filesystem blobs (`blobs/sha256/...`) | Zero external daemon, local-first, atomic transactions, fast `< 50 ms` offline catalog queries. |
| CLI framework | **`typer`** | Clean subcommand tree, typed options, generated help; **primary interface** for coding agents and shell pipelines. |
| MCP server | Official Python **`mcp` SDK** (`stdio` default; optional Streamable HTTP) | Thin wrapper over the exact core service layer; parity-tested against CLI `--json`. |
| PDF indexing & slicing | **`PyMuPDF`** (`fitz`) + **`pdfplumber`** (optional **`Docling`** plugin) | `PyMuPDF` provides fast C-backed text/TOC/rendering; `pdfplumber` handles coordinate-tuned table grids; optional `Docling` handles complex borderless multi-column specs. |
| Machine-readable silicon files | **`ecdtools>=0.7.0`** (IBIS) + **native pure-Python IEEE 1149.1 BSDL parser** + stdlib `xml.etree.ElementTree`/`csv` (pinmux) | Validated in Spike S2 across real vendor files: `bsdl-parser` crashes on Python 3.12 (`grako` `collections.Mapping` import error) and PyPI `pybis` collides with `openBIS`; `ecdtools` + native BSDL cover `[Pin]`/`[Diff_pin]`/`[Diff Pin]` and BGA ballmaps deterministically. |
| JSON serialization | **`orjson`** | Fast, deterministic canonical JSON output for CLI envelopes and lockfiles. |
| Testing & QA | **`pytest`**, **`ruff`**, **`mypy`** (strict) | Deterministic fixture replay, type safety, and lint hygiene. |

### 3.2 Dual-Mode Surface (CLI-First, MCP Parity)
- **Single service layer:** Neither `cli/` nor `mcp/` contains business logic, SQL, HTTP calls, or formatting heuristics. Both call shared typed service functions returning Pydantic models.
- **CLI prioritized first:** Coding agents (CLI/IDE harnesses) compose CLI JSON commands with lower context overhead and richer piping (`jq`, files, exit codes) than MCP tool schemas.
- **MCP profiles:** `epf mcp serve` accepts `--profile full|sourcing|silicon` so downstream agents only load the tool definitions they need:
  - `sourcing`: search, part lookup, compare, alternates, catalog status, BOM price/risk/check.
  - `silicon`: datasheet locate/slice, spec get/put/verify/conflicts, pinmap get/put/import/diff, verify-symbol, openness check.
  - `full` (default): all ~14 cohesive task-oriented tools (never thin 1:1 distributor endpoint proxies).

### 3.3 Agent-Ergonomic CLI Contract
- **Structured JSON envelope** (`--json`, auto-enabled when `stdout` is not a TTY; `--format table` forces human output):
  ```json
  {
    "ok": true,
    "data": {},
    "warnings": [],
    "meta": {
      "schema_version": "1",
      "cache_hit": true,
      "stale": false,
      "degraded": false,
      "quota": {
        "digikey": { "remaining_day": 842, "limit_day": 1000, "reset_at": "2026-12-21T00:00:00Z" }
      },
      "timing_ms": 14
    }
  }
  ```
- **Deterministic exit codes:**
  - `0` — Success (all gates passed; `UNKNOWN_*` allowed only in non-`--strict` discovery mode).
  - `2` — Usage, CLI flag, SI-unit parse, or Pydantic/JSON schema validation error.
  - `3` — Engineering/policy gate failure (`CONSTRAINT_FAIL`, `SYMBOL_PIN_MISMATCH`, `NO_MAINLINE_DRIVER`, `NDA_LOCKED_SILICON`, unresolved `SPEC_CONFLICT`, or `--strict` `UNKNOWN_*` failure).
  - `4` — Missing or invalid configuration/credentials.
  - `5` — Upstream network failure or rate-limit exhaustion with no usable cache fallback.
- **Context-budget hygiene:** Bounded default page sizes (`--limit 20`, max `100`), compact summary projections by default, explicit `--fields` / `--expand`, and never emit raw distributor JSON blobs unless `--raw` is explicitly passed.

### 3.4 Credential Management
Credentials are loaded in deterministic priority order:
1. Standard environment variables (`EPF_DIGIKEY_CLIENT_ID`, `EPF_DIGIKEY_CLIENT_SECRET`, `EPF_DIGIKEY_ACCOUNT_ID`, `EPF_MOUSER_API_KEY`, `EPF_LLM_API_KEY`, etc.).
2. Configurable secret-command hook in user config (`~/.config/epf/config.toml`), e.g.:
   ```toml
   [secrets.digikey_client_id]
   command = "PASSWORD_STORE_DIR=$HOME/.local/share/dev-pass pass show projects/electronics-part-finder/digikey/client-id"
   ```
   Supports `pass`/`dev-pass`, OS keychain (`security find-generic-password`), or 1Password CLI without storing secrets on disk.
3. **Invariant:** Zero plaintext `.env` or credential files are generated, expected, or committed. Secrets are never logged, echoed, written to SQLite, or included in error envelopes.

---

## 4. Canonical Domain Model & Identity Hierarchy

### 4.1 Three-Tier Part Identity
```text
DeviceFamily (optional grouping: e.g., "TPS62840", "IMX219", "GRM155R6")
  └── CanonicalPart (keyed by (manufacturer_norm, mpn_norm))
        ├── base_electrical_key  ──► attaches durable Specs, PinMaps (per package),
        │                            PowerSequencing, Openness, Errata, ECAD refs
        └── DistributorOffer[] (keyed by (provider, distributor_sku))
              └── short-TTL commercial state: packaging, MOQ, stock, price_breaks, pcba_tier
```

1. **`DeviceFamily`** — Groups closely related silicon or passive series sharing a datasheet, driver binding, or application circuit (e.g., `TPS62840`, `IMX219`, `GRM155R6`).
2. **`CanonicalPart`** — Primary key `(manufacturer_norm, mpn_norm)` with manufacturer alias canonicalization (e.g., `TI` / `Texas Instruments` / `TEXAS INSTRUMENTS INC.` → `texas_instruments`; `MUR` / `Murata Electronics` → `murata`). Carries a `base_electrical_key` derived by manufacturer-specific suffix rules (with explicit override support) linking packaging-only orderable MPN variants—such as `TPS62840YBGR` (3,000-unit Tape & Reel) vs. `TPS62840YBGT` (250-unit mini-reel), or Murata packaging suffixes `D`/`J`/`K`—so electrical specs, pin maps, and openness claims attach once and propagate cleanly across orderable suffixes without duplication.
   - *Safety rule:* Suffix stripping never merges electrically distinct grades (temperature grade, voltage rating, tolerance, fixed output voltage option, or package code!). Ambiguous suffixes keep distinct `base_electrical_key` values until verified.
3. **`DistributorOffer`** — Primary key `(provider, distributor_sku)`, foreign-keyed to `CanonicalPart`:
   - `packaging_type`: `CT` | `DKR` | `TR` | `TUBE` | `TRAY` | `BULK` | `UNKNOWN`
   - `moq`, `order_multiple`, `stock_qty`, `lead_time_weeks`
   - `price_breaks[]`: `{ qty: int, unit_price: Decimal, currency: str }`
   - `reel_fee`: optional fixed surcharge (e.g., Digi-Reel fee)
   - `pcba_tier`: `basic` | `preferred` | `extended` | `none`
   - `product_url`, `fetched_at`, `ttl_seconds`, `is_stale` (computed)

### 4.2 Hard Separation of Truth vs. Commercial State
- **Durable engineering & openness truth** (`CanonicalPart`, `SpecClaim`, `PinMap`, `PowerSequencing`, `OpennessClaim`, `BehavioralCurve`, `DesignCollateral`, `EcadRef`) persists indefinitely, retains full provenance, and is shareable via user-initiated owned-spec packs.
- **Short-TTL commercial state** (`DistributorOffer`, `SearchCache`) expires rapidly (default TTL: `15–60 min`, configurable), is never represented as current without timestamp/staleness metadata, and is never exported/redistributed outside the local machine.

---

## 5. Trust, Provenance, Conflict Resolution & Three-Valued Semantics

### 5.1 Evidence-Backed `SpecClaim` Model
No engineering or openness attribute is stored as a bare overwritten scalar. Every fact is an immutable-history **`SpecClaim`**:

| Field | Type / Values | Purpose |
|---|---|---|
| `claim_id` | UUID / ULID | Referenced deterministically by `bom.lock.json` and `verify-symbol` reports. |
| `subject_key` | `(scope, base_electrical_key \| mpn_norm, package_code?)` | Attaches electrical facts to `base_electrical_key`, package-specific facts (pinouts, dims, $R_{\theta JA}$) to `(base_electrical_key, package_code)`. |
| `attr_key` | Canonical snake_case key | e.g., `rds_on_ohm`, `capacitance_eff_f`, `max_height_m`, `i2c_addresses`. |
| `value_type` | `scalar` \| `range` \| `enum` \| `bool` \| `list` \| `curve` \| `table` | Strongly typed representation. |
| `value_json` | SI-normalized payload | e.g., `{"value": 0.018, "unit": "ohm"}` or `{"min": -40, "max": 85, "unit": "C"}`. |
| `conditions_json` | Normalized SI condition map | e.g., `{"vgs_v": 1.8, "id_a": 1.0, "tj_c": 25.0}` or `{"vdc_v": 3.8}`. |
| `source_tier` | 6-level trust enum (below) | Deterministic precedence ranking. |
| `source_ref` | `source_doc_sha256` + `page_num` + `section_ref` **or** `repo_url` + `commit_sha` + `file_path` + `line_range` **or** `provider` + `fetched_at` | Exact auditable source anchor. |
| `verbatim_quote` | Exact substring from source document | Enables deterministic anti-hallucination verification. |
| `extractor_id` | e.g., `bsdl-v1`, `agent-tier2`, `digikey-v4`, `linux-dt-indexer-v1` | Reproducibility and targeted re-extraction when parsers improve. |
| `verification_status` | `unverified` \| `cross_checked` \| `human_verified` | Explicit gate status. |
| `confidence` | `0.0–1.0` | Secondary ranking signal within the same trust tier. |
| `has_conflict` | `bool` | Flagged whenever active claims disagree past category tolerance. |
| `created_at`, `superseded_by` | ISO-8601 UTC / nullable `claim_id` | Full audit trail; superseded claims are retained, not deleted. |

### 5.2 Source Trust Hierarchy (Highest → Lowest)
1. **`manufacturer_structured`** — Vendor-supplied machine-readable artifacts: BSDL, IBIS, pinmux CSV/XML, SPICE/S2P, SimSurfing/CCV/K-Sim CSV, official PIM API.
2. **`upstream_repo_verified`** — Deterministic match from a pinned git commit in `torvalds/linux`, `libcamera`, `linux-firmware` (`WHENCE`), `u-boot`, `coreboot`, or `zephyr`.
3. **`datasheet_verified`** — PDF extraction whose `verbatim_quote` deterministically matches normalized text on the cited `page_num` of `source_doc_sha256`, or that carries `human_verified` sign-off.
4. **`distributor_api`** — Parametric values returned by DigiKey, Mouser, or LCSC/JLCPCB.
5. **`datasheet_llm_unverified`** — LLM/VLM extraction pending quote verification or cross-check (never passes `--min-trust datasheet_verified`).
6. **`analytical_estimate`** — Physics/empirical estimator output (e.g., volumetric MLCC DC-bias derating fallback), explicitly flagged with uncertainty bounds.

### 5.3 Deterministic Anti-Hallucination Guard (`spec put` / `pinmap put`)
Before promoting any claim to `datasheet_verified`, the core validator runs three deterministic checks:
1. **Type & SI-unit check:** Parses values and conditions into canonical SI units; rejects malformed units, NaNs, or invalid enum labels.
2. **Physics & EE sanity invariants:** Category-specific checks, including:
   - `temp_min_c < temp_max_c`
   - `vgs_th_max_v < vgs_max_v`
   - `vrwm_v < vbr_v <= vclamp_v`
   - `i_sat_a > 0` and `dc_bias_cap_f <= nominal_cap_f * (1 + tol)`
   - Unique physical `pin_number` / `ball_coord` within a `PinMap`
   - Matching `P` and `N` halves for every `diff_pair_group`
   - `abs_max_min_v < abs_max_max_v`
3. **Quote-on-page verification:** Normalizes whitespace, Unicode dashes/micro signs (`µ`/`μ`/`u`, `Ω`/`ω`), Windows Symbol PUA glyphs, and hyphenated line wraps on the cited `page_num` of `source_doc_sha256`, verifying that `verbatim_quote` exists verbatim on that exact page. Failure blocks `datasheet_verified` promotion and records the claim as `datasheet_llm_unverified` (or rejects with exit code `2` under `--require-verified`). When a PDF exhibits broken `ToUnicode` CMap control bytes (`CORRUPTED_PDF_CMAP`, observed in Spike S2), affected claims route to high-DPI PNG crop verification (`epf datasheet slice --dpi 200`).

### 5.4 Conflict Detection & Resolution
When a new claim arrives for the same `(subject_key, attr_key, conditions_json)` and disagrees with an existing active claim beyond attribute tolerance (e.g., DigiKey reports `Cj = 0.3 pF` while the datasheet states `0.65 pF`, or BSDL disagrees with a PDF pin table):
- **Both claims remain active**; neither is silently overwritten.
- `has_conflict = true` is set on the claim group.
- Every query, `bom check`, and `verify-symbol` output surfaces both values with their trust tiers and source anchors.
- Resolution happens explicitly via `epf spec verify <claim_id> --accept|--reject --note "..."` (or `pinmap verify`), preserving the rejected claim in audit history.

### 5.5 Three-Valued Constraint & Gate Semantics
Every constraint in `search`, `constraints.yaml`, `bom check`, and `openness check` evaluates to one of three states:
- **`PASS`** — Active claim satisfies the constraint (and meets `--min-trust` when specified).
- **`FAIL`** — Active claim deterministically violates the constraint.
- **`UNKNOWN_SPEC` / `UNKNOWN_OPENNESS`** — No claim exists at the required trust tier/conditions (or unresolved conflict blocks certainty). Always emits `missing_attrs[]` and actionable `enrich_hints[]` (e.g., *"Datasheet SHA-256 present; run `epf datasheet locate <mpn> 'RDS(on)'`"*).

**Discovery vs. Gate behavior:**
- Default `epf search` ranks **`PASS` first**, then **`UNKNOWN_*`** (so good candidates are never silently hidden by blank distributor fields), omitting `FAIL` unless `--include-failed` is passed.
- `--strict` and BOM sign-off gates pass only `PASS`; any `FAIL` or `UNKNOWN_*` returns exit code `3`.

---

## 6. Three-Layer Parametric Schema & SI-Unit Normalization

### 6.1 Layer 1 — Universal Core (`parts` table)
Present on every `CanonicalPart`:
- Identity: `part_id`, `manufacturer_norm`, `manufacturer_display`, `mpn_norm`, `mpn_display`, `base_electrical_key`, `family_id`, `category`, `is_custom_nda`, `scope` (`global` | `project`).
- Lifecycle & compliance: `lifecycle_status` (`active` | `nrnd` | `ltb` | `eol` | `obsolete` | `preview` | `unknown`), `rohs_status`, `reach_status`, `aec_q_grade`, `msl_level`.
- Mechanical & thermal envelope: `package_code` (canonicalized, e.g., `0402_1005M`, `QFN-24_4x4`, `WLCSP-16`), `length_m`, `width_m`, `max_height_m`, `temp_min_c`, `temp_max_c`.
- Reference pointers & cached summaries: `primary_datasheet_sha256`, `primary_datasheet_url`, `ecad_readiness_summary`, `pinmap_status_summary`, `openness_class_summary`.

### 6.2 Layer 2 — Typed SI Category Profiles (12 Core PCB Families)
All numeric quantities are normalized to canonical SI base units (`Ω`, `F`, `H`, `V`, `A`, `W`, `Hz`, `m`, `°C`, `dB`, `s`) with optional operating-condition keys:

| Family | Representative Typed Attributes (SI + Conditions) |
|---|---|
| 1. **Resistors** | `resistance_ohm`, `tolerance_pct`, `power_w @ temp_c`, `tcr_ppm_per_c`, `max_working_v`, `current_sense_bool`, `pulse_rating_w` |
| 2. **Capacitors / MLCCs** | `capacitance_f`, `capacitance_eff_f @ {vdc_v, temp_c, freq_hz}`, `voltage_rated_v`, `dielectric` (`C0G`/`NP0`/`X5R`/`X7R`/`X6S`), `tolerance_pct`, `esr_ohm @ freq_hz`, `ripple_current_a` |
| 3. **Inductors / Ferrites** | `inductance_h @ freq_hz`, `i_sat_a @ drop_pct`, `i_rms_a @ temp_rise_c`, `dcr_ohm`, `srf_hz`, `impedance_ohm @ freq_hz` (ferrites), `shielded_bool` |
| 4. **Diodes / TVS / ESD** | `v_rwm_v`, `v_br_v`, `v_clamp_v @ ipp_a`, `esd_air_kv`, `esd_contact_kv`, `capacitance_j_f @ {vdc_v, freq_hz}`, `v_f_v @ if_a`, `i_f_max_a`, `t_rr_s`, `bidirectional_bool` |
| 5. **MOSFETs / BJTs** | `polarity` (`N`/`P`/`NPN`/`PNP`), `v_ds_max_v`, `v_gs_max_v`, `v_gs_th_v`, `rds_on_ohm @ {vgs_v, id_a, tj_c}`, `i_d_cont_a`, `q_g_c @ vgs_v`, `c_iss_f`, `r_theta_ja_c_per_w` |
| 6. **Power ICs (LDO / Buck / Boost / PMIC)** | `topology`, `v_in_min_v`, `v_in_max_v`, `v_out_min_v`, `v_out_max_v`, `i_out_max_a`, `i_q_a`, `f_sw_hz`, `v_dropout_v @ i_out_a`, `psrr_db @ freq_hz`, `output_noise_vrms`, `rail_count`, `required_ext_passives_json` |
| 7. **Op-Amps / Comparators** | `channel_count`, `v_supply_min_v`, `v_supply_max_v`, `gbw_hz`, `slew_rate_v_per_s`, `v_os_v`, `i_b_a`, `input_noise_v_per_sqrt_hz`, `rr_input_bool`, `rr_output_bool`, `i_q_a` |
| 8. **Crystals / Oscillators** | `freq_hz`, `freq_stability_ppm`, `freq_tolerance_ppm`, `load_cap_f`, `esr_ohm`, `drive_level_w`, `output_logic`, `jitter_rms_s`, `startup_time_s` |
| 9. **MCUs / SoCs / Memory** | `core_arch`, `clock_max_hz`, `flash_bytes`, `ram_bytes`, `v_core_v`, `v_io_min_v`, `v_io_max_v`, `gpio_count`, `interfaces_json` (`USB`, `MIPI_CSI`, `MIPI_DSI`, `PCIe`, `SDIO`, `I2C`, `SPI`, `UART`, `I2S`), `pkg_ball_pitch_m` |
| 10. **RF Front-End / Antennas** | `freq_min_hz`, `freq_max_hz`, `bands_json`, `gain_db`, `noise_figure_db`, `p1db_dbm`, `ip3_dbm`, `insertion_loss_db`, `vswr`, `impedance_ohm` |
| 11. **Sensors / MEMS / Cameras / Displays** | `sensor_type`, `interface` (`I2C`/`SPI`/`MIPI_CSI`/`MIPI_DSI`), `i2c_addresses_json` (fixed + strap-selectable), `v_dd_min_v`, `v_dd_max_v`, `v_io_min_v`, `v_io_max_v`, `i_active_a`, `i_sleep_a`, `resolution_json`, `mipi_lanes`, `panel_driver_ic` |
| 12. **Connectors** | `connector_family`, `pin_count`, `pitch_m`, `current_per_pin_a`, `voltage_max_v`, `data_rate_bps`, `mated_height_m`, `orientation`, `shielded_bool`, `mating_cycles`, `ip_rating` |

### 6.3 Layer 3 — Open Typed Extension (`extra_specs` table)
Any exotic cell-phone IC parameter not covered in Layer 2 (e.g., `sar_adc_enob`, `5g_nr_bands`, `mipi_dphy_version`, `haptic_resonant_freq_hz`, `codec_thd_plus_n_db`) is stored via the same `SpecClaim` pipeline and parsed through a deterministic **EE SI-unit parser** supporting standard prefixes and ASCII/Unicode synonyms:
- Resistance: `mΩ`/`mohm`, `Ω`/`ohm`/`R`, `kΩ`/`kohm`, `MΩ`/`Mohm`
- Capacitance: `pF`, `nF`, `µF`/`μF`/`uF`, `mF`, `F`
- Inductance: `pH`, `nH`, `µH`/`μH`/`uH`, `mH`, `H`
- Electrical/RF: `nV`, `µV`, `mV`, `V`, `kV`, `nA`, `µA`, `mA`, `A`, `mW`, `W`, `dB`, `dBm`, `Hz`, `kHz`, `MHz`, `GHz`, `Gbps`
- Thermal/Mech/Other: `°C`/`C`, `°C/W`/`K/W`, `ppm/°C`, `mm`, `µm`, `mil`, `in`, `%`, `ns`, `µs`, `ms`, `s`

No schema migration is ever required to ingest or query a new IC specification.

---

## 7. Silicon Truth: Structured `PinMap`, `PowerSequencing` & `verify-symbol` Gate

### 7.1 First-Class `PinMap` & `PinRecord` Schema
Pinouts are keyed by **`(base_electrical_key, package_code)`** because the same silicon die frequently ships in incompatible pinouts across packages (e.g., QFN-24 vs. WLCSP-16 vs. BGA-196).

**`PinMap` header:** `pinmap_id`, `base_electrical_key`, `package_code`, `pin_count`, `primary_source_tier`, `source_doc_sha256`, `verification_status`, `content_hash` (referenced by `bom.lock.json`).

**`PinRecord` fields (per physical pin/ball):**
| Field | Description |
|---|---|
| `pin_number` | Physical pin number (e.g., `"1"`, `"24"`). |
| `ball_coord` | Optional grid coordinate for BGA/WLCSP/LGA packages (e.g., `"A1"`, `"K12"`). |
| `pin_name` | Canonical datasheet pin name (e.g., `"CSI0_D0_P"`, `"VDDIO_1V8"`, `"EN"`). |
| `alt_functions[]` | Multiplexed peripheral functions (e.g., `["UART1_TX", "I2C2_SCL", "GPIO0_A4"]`). |
| `power_domain` | Supply rail domain governing I/O voltage (e.g., `"VDDIO_1V8"`, `"AVDD_2V8"`, `"CORE_0V9"`). |
| `abs_max_min_v`, `abs_max_max_v` | Per-pin absolute maximum voltage bounds (SI volts). |
| `direction` | `in` \| `out` \| `bidir` \| `power_in` \| `power_out` \| `open_drain` \| `passive` \| `nc` \| `dnc`. |
| `active_polarity` | `high` \| `low` \| `na`. |
| `diff_pair_group` | Logical pair ID (e.g., `"MIPI_CSI0_D0"`, `"USB_SS_TX1"`). |
| `diff_polarity` | `P` \| `N` \| `na` (validated in pairs). |
| `strapping_role` | Boot/address/configuration strap behavior + required external pull-up/down resistor value & rail. |
| `power_sequence_group` | Link to `PowerSequencing` rail stage. |
| `errata_notes[]` | Active silicon errata affecting this pin (links to Layer D `DesignCollateral`). |
| `source_tier`, `source_doc_sha256`, `pdf_page`, `verbatim_quote` | Exact per-pin citation so mixed sources (e.g., BSDL ballout + PDF abs-max/strapping) coexist cleanly. |

### 7.2 First-Class `PowerSequencing` Schema
Models rail bring-up and shutdown dependencies as an ordered DAG per `(base_electrical_key, package_code)`:
- `rail_name` (e.g., `"VDD_CORE"`, `"VDDIO_1V8"`, `"AVDD_2V8"`)
- `nominal_v`, `min_v`, `max_v`
- `direction_phase` (`power_up` | `power_down`)
- `order_index` (integer stage ordering)
- `dependency_rule` (e.g., `"after VDD_CORE >= 90%"`, `"before RESET_N deassert"`)
- `min_delay_s`, `max_delay_s`, `monotonic_required` (`bool`)
- `source_doc_sha256`, `pdf_page`, `verbatim_quote`

### 7.3 Preferred Machine-Readable Ingestion Order
Whenever machine-readable vendor files exist, deterministic parsers take precedence over PDF table scraping:
1. **BSDL** (IEEE 1149.1 `.bsd`/`.bsdl`/`.bsm`) → native pure-Python parser producing deterministic physical pin/ball map, port names, directions, JTAG/boundary-scan attributes, and `DESIGN_WARNING` notes.
2. **IBIS** (`.ibs`) → **`ecdtools>=0.7.0`** parser producing deterministic `[Pin]` list, signal names, `[Diff Pin]`/`[Diff_pin]`/`[Diff_Pin]` polarity pairs, and package RLC parasitics.
3. **Vendor pinmux CSV/XML** (STM32 CubeMX XML, TI SysConfig/pinmux CSV, NXP/Rockchip/Espressif pinout CSVs) → deterministic pin/ball mapping, `alt_functions`, `power_domain`.
4. **Citation-backed PDF pin tables** (via Section 8's 3-tier hybrid pipeline) → populates remaining gaps (`abs_max_*`, `strapping_role`, `power_sequence_group`, `errata_notes`) with verbatim-quote page verification.

### 7.4 Deterministic `verify-symbol` Gate
```sh
epf verify-symbol <mpn> --package <pkg> --symbol <path-to-symbol> [--min-trust datasheet_verified]
```
Supported symbol input formats:
- **KiCad `.kicad_sym`** (native S-expression symbol parser).
- **Open canonical JSON symbol contract** (`epf.symbol.v1`) designed for programmatic code-CAD/EDA agents such as **`sculta-variants`** (plus any KiCad/atopile/tscircuit generator):
  ```json
  {
    "schema": "epf.symbol.v1",
    "mpn": "EXAMPLE-SOC-BGA196",
    "package": "BGA-196",
    "pins": [
      {
        "pin_number": "1",
        "ball_coord": "A1",
        "name": "CSI0_D0_P",
        "direction": "in",
        "power_domain": "VDDIO_1V8",
        "diff_pair_group": "MIPI_CSI0_D0",
        "diff_polarity": "P",
        "strapping_role": null
      }
    ]
  }
  ```

Deterministic failure & warning codes:
- `PIN_COUNT_MISMATCH`
- `UNKNOWN_PIN_OR_BALL` (catches hallucinated BGA ballouts)
- `MISSING_PIN_OR_BALL`
- `PIN_NAME_MISMATCH`
- `DIFF_PAIR_POLARITY_SWAP` (catches swapped `P`/`N` polarities)
- `POWER_DOMAIN_MISMATCH`
- `DIRECTION_CONFLICT`
- `MISSING_STRAPPING_ANNOTATION` (warning or fail under `--strict`)
- `UNVERIFIED_PINMAP_GROUND_TRUTH` (fail when `--min-trust` exceeds available `PinMap` tier)
- `ACTIVE_ERRATA_ON_PIN` (warning unless acknowledged in project `constraints.yaml`)

`PinMap` comparison also powers **true pin-for-pin alternate classification** (`drop_in_pin_compatible` vs. `footprint_compatible_repin` vs. `re_layout`).

---

## 8. Opportunistic Enrichment Architecture (4 Layers × 3 Tiers)

### 8.1 Enrichment Priority Layers
1. **Layer A — Datasheet & Machine-Readable Silicon Truth (Priority 1):** Abs-max ratings, electrical tables, pin maps (BSDL/IBIS/pinmux/PDF), power sequencing, power rails & logic voltage domains, interfaces/fixed I²C addresses, thermal ($R_{\theta JA}$, $R_{\theta JC}$), mechanical dimensions/max Z-height, required external passives.
2. **Layer B — ECAD Readiness (Priority 2):** Symbol, footprint, and 3D STEP availability/metadata across KiCad official libraries, EasyEDA/LCSC, and SnapMagic/UltraLibrarian references, plus pad pitch, exposed-pad geometry, and pin-count parity checks against `PinMap`.
3. **Layer C — Behavioral & Derating Models (Priority 3):** Multi-point curves (`dc_bias_cap_vs_v`, `inductor_l_vs_i`, `efficiency_vs_iout`, `psrr_vs_freq`), vendor CSV exports (Murata SimSurfing, TDK CCV, KEMET K-Sim), content-addressed SPICE/IBIS/S2P model blobs, and a clearly tagged `analytical_estimate` MLCC DC-bias fallback when measured curves are absent.
4. **Layer D — Manufacturer Lifecycle & Design Collateral (Priority 4):** Errata sheets, PCNs/EOL notices, application notes, reference schematics / EVM BOM links, and pin- or part-level `design_warnings`.

### 8.2 Three-Tier Hybrid Extraction Pipeline
| Tier | Cost / Key Requirement | How It Works | Output Trust Tier |
|---|---|---|---|
| **Tier 1 — Deterministic local indexer** | Always on, zero LLM cost, zero extra keys | Downloads & SHA-256 content-addresses PDFs; builds `PyMuPDF` TOC/section/page FTS5 index; extracts tabular grids with `pdfplumber` (optional `Docling` plugin for complex borderless grids); runs deterministic BSDL/IBIS/pinmux parsers; renders targeted high-DPI page/table PNG crops (`datasheet locate`, `datasheet slice`). | `manufacturer_structured` (BSDL/IBIS/pinmux) or anchor/index metadata |
| **Tier 2 — Agent-mediated write-back** *(default interactive flow)* | Zero extra API keys (uses the calling agent's own multimodal intelligence) | CLI locates the 1–3 relevant pages, emits extracted text/tables + PNG crop paths + target Pydantic JSON schema; the calling agent extracts facts and submits via `spec put` / `pinmap put`, where the deterministic guard validates units, physics, and verbatim quotes on the cited page. | `datasheet_verified` if quote passes; otherwise `datasheet_llm_unverified` |
| **Tier 3 — Pluggable LLM/VLM batch enricher** (`--auto-enrich`) | Optional configured key + strict per-run token/cost cap | Calls a configured endpoint (OpenRouter, Gemini, Anthropic, OpenAI, or local VLM) across a candidate shortlist (e.g., *"extract `Rds(on) @ Vgs=1.8V` for these 15 MOSFETs"*). Never silently marks output verified—must still pass deterministic quote verification. | `datasheet_verified` if quote passes; otherwise `datasheet_llm_unverified` |

---

## 9. Silicon Openness & Driver-Availability Gate (`openness`)

### 9.1 Purpose
Before an agent commits to a SoC, camera sensor, OLED/LCD panel, touch IC, PMIC, audio codec, cellular modem, or Wi-Fi/BT chip for an open-hardware product (e.g., an open cell phone), `openness` deterministically verifies upstream driver availability and firmware/SDK openness—**zero LLM guessing**.

### 9.2 Verifiable Local Upstream Indexes (`epf openness sync`)
Synced via shallow/sparse git fetches (or pinned release tarballs) and compiled into a compact local metadata SQLite store (`openness/upstream.sqlite`, target `< 50 MB`, `< 20 ms` query latency):

| Upstream Source | Indexed Artifacts |
|---|---|
| **Mainline Linux (`torvalds/linux`)** | `Documentation/devicetree/bindings/` YAML `compatible` strings; `drivers/` `of_device_id`, `i2c_device_id`, `spi_device_id`, `pci_device_id`, `usb_device_id`, DRM panel drivers, and V4L2 camera sensor match tables; associated `Kconfig` symbols. |
| **`libcamera`** | Sensor properties database (`camera_sensor_properties.cpp`), ISP/IPA modules (`src/ipa/`), pipeline handlers. |
| **`U-Boot`, `Coreboot`, `Zephyr`** | Driver & Devicetree binding match tables for bootloader/MCU silicon evaluation. |
| **`linux-firmware` (`WHENCE`)** | Exact firmware filenames, driver-to-blob mapping, license & redistribution clauses. |
| **Curated / agent-verified claims (`openness put`)** | Optional community hardware matrices (e.g., postmarketOS component status) and manual overrides citing `{repo_url, commit_sha, file_path, line_range, compatible_string}`. |

Every indexed match carries exact provenance: `{repo, commit_sha, file_path, line_range, compatible_string, subsystem, driver_symbol}`.

### 9.3 Blob & NDA Classification Taxonomy
| Classification | Meaning | Open-Phone-Strict Verdict |
|---|---|---|
| `open_no_blob` | Mainline open driver; no proprietary runtime firmware/RTL blob required. | `PASS` |
| `open_driver_redistributable_blob` | Mainline open driver + redistributable signed firmware verified in `linux-firmware/WHENCE`. | `PASS` |
| `open_driver_vendor_blob` | Open/mainline driver exists, but requires non-redistributable vendor binary blob. | `FAIL` (or `PASS` in `open-phone-pragmatic`) |
| `out_of_tree_vendor_sdk` | Vendor BSP or downstream kernel fork only; no mainline driver. | `FAIL` |
| `nda_locked` | Datasheet, init sequence, ISP tuning, or SDK gated behind NDA. | `FAIL` |
| `unobtainable` | Closed consumer-only silicon with no public docs or distribution path. | `FAIL` |
| `unknown` | Not yet matched or audited in upstream indexes. | `UNKNOWN_OPENNESS` |

### 9.4 Named Policy Presets & Integration
- **`open-phone-strict`:** Requires mainline Linux driver match + `libcamera`/DRM support (for camera/display categories) + classification in `{open_no_blob, open_driver_redistributable_blob}`.
- **`open-phone-pragmatic`:** Requires mainline Linux driver match; allows `open_driver_vendor_blob` with explicit warning.
- **`embedded-zephyr`:** Requires Zephyr driver/DT binding match and public datasheet (`not nda_locked`).
- **`custom`:** Declared inline inside a project's `constraints.yaml` (e.g., per-category rules allowing a redistributable cellular modem blob while keeping SoC/PMIC/camera strict).

Usable everywhere: `epf search --openness open-phone-strict`, `epf openness check <mpn>`, and `constraints.yaml` / `bom check` / `bom risk`.

---

## 10. Storage Topology & NDA Isolation

### 10.1 Global Local Knowledge Base
Root resolved from `$EPF_HOME` → `$XDG_DATA_HOME/epf` → `~/.local/share/epf/`:
```text
~/.local/share/epf/
├── kb.sqlite                  # WAL + FTS5: canonical parts, SpecClaims, PinMaps, offers cache, rate limits
├── blobs/sha256/<aa>/<hash>   # Content-addressed public PDFs, BSDL/IBIS/pinmux files, SPICE/S2P, PNG slices
├── catalogs/jlcpcb.sqlite     # Optional offline JLCPCB/LCSC in-stock mirror (0 API calls)
└── openness/upstream.sqlite   # Indexed upstream Linux/libcamera/U-Boot/Coreboot/Zephyr/WHENCE metadata
```

### 10.2 Per-Project Workspace (Inside the Hardware Git Repo)
```text
<hardware-repo>/
├── bom.yaml                   # Committed: refdes lines, qty_per_board, primary MPN, approved alternates
├── constraints.yaml           # Committed: refdes/group SI electrical, Z-height, pin-truth & openness constraints
├── bom.lock.json              # Committed: timestamped reproducible snapshot (offers, ladders, claim/pinmap hashes, verdicts)
└── .epf/                   # GITIGNORED: private/NDA project overlay
    ├── local.sqlite           # NDA/custom parts, confidential SpecClaims, PinMaps, local errata
    └── blobs/sha256/...       # Confidential PDFs, vendor NDA BSDL/IBIS/pinmux files
```

### 10.3 NDA Isolation Invariant
- `epf part add-custom --datasheet ./nda_modem.pdf --scope project` writes **exclusively** to `.epf/local.sqlite` and `.epf/blobs/`.
- Queries run inside a project merge `project_local` **over** `global_kb` transparently in memory.
- **Zero leakage:** Project-scoped parts, PDF blobs, pin maps, and derived `SpecClaim` rows **never** copy or cache into `~/.local/share/epf/`, and are never sent to external distributor APIs or optional Tier-3 LLM endpoints unless explicitly opted in.
- Promoting a project-scoped part to the global KB requires an explicit user command: `epf part promote <mpn> --confirm-public`.

---

## 11. Multi-Source Providers, Quota Hygiene & ToS Compliance

### 11.1 `ProviderAdapter` Protocol
Every distributor backend implements a uniform internal interface:
- `search(query, category, filters, limit, cursor)` → normalized `PartCandidate[]` + rate-limit snapshot
- `get_part(mpn_or_sku)` → `CanonicalPart` patch + `DistributorOffer[]` + `SpecClaim[]` (`source_tier=distributor_api`)
- `get_pricing_stock(skus[])` → refreshed `DistributorOffer[]`
- `get_substitutions(mpn_or_sku)` → candidate substitute MPNs
- `rate_limit_status()` → persistent quota state

### 11.2 Provider Stack
| Phase | Provider | Auth / Limits | Role |
|---|---|---|---|
| **Initial #1** | **DigiKey API v4** | OAuth2 2-legged `client_credentials` (optional 3-legged / `X-DIGIKEY-Account-Id` for MyPricing); **120 req/min, 1,000 req/day** | Primary Western catalog, deep parametric filters, `Substitutions` endpoint, DKR/CT/TR packaging variants. |
| **Initial #2** | **JLCPCB / LCSC** | Zero-key offline SQLite mirror (`CDFER/jlcpcb-parts-database` / `jlcparts`, stock ≥ 5) + optional live refresh | Zero-API-call passive/jellybean screening + PCBA Basic/Preferred/Extended feeder optimization. |
| **Initial #3** | **Mouser Search API** | API key; **30 req/min, 1,000 req/day, 50 results/call** | NPI semiconductors, second-source Western stock & pricing parity. |
| **Extended Plugins** | **Arrow**, **Nexar/Octopart**, **Farnell** | BYO API keys (note: Nexar evaluation is 100 parts *lifetime*; paid plans required for production) | Plug in via `ProviderAdapter` with zero core schema changes. |

### 11.3 Quota-Preserving Tiered Search Funnel
1. **Tier 0 — Local KB (`kb.sqlite` + `.epf/local.sqlite`):** `0` API calls. Always queried first.
2. **Tier 1 — Offline JLCPCB/LCSC SQLite mirror (`catalogs/jlcpcb.sqlite`):** `0` API calls. Screens passives/jellybeans and Basic/Preferred PCBA candidates (`< 50 ms`).
3. **Tier 2 — Live Distributor APIs (DigiKey / Mouser):** Reserved for targeted parametric narrowing, Western-tier ICs, `Substitutions`, and exact stock/pricing refresh on shortlisted MPNs or active BOM lines.

### 11.4 Persistent Rate-Limit Hygiene & ToS Compliance
- **Persistent budget tracker:** Stored in `kb.sqlite` and synced after every response from `X-RateLimit-Limit`, `X-RateLimit-Remaining`, `X-RateLimit-Reset`, and `Retry-After` headers.
- **Thresholds:** Soft warning at **80%** daily quota; automatic graceful degradation to local KB / offline mirror / stale cache at **95%** or HTTP `429` (`meta.degraded = true`, warnings `RATE_LIMIT_EXHAUSTED` / `STALE_CACHE_USED`).
- **Negative & metadata caching:** `24h` TTL on MPN misses (prevents typo loops from burning quota); `7-day` TTL on DigiKey category taxonomy and parameter-ID maps; `15–60 min` default TTL on commercial stock/pricing (always surfaced with `fetched_at` and `is_stale`).
- **Terms of Service boundaries:** Strictly no bulk scraping or catalog-mirroring loops against DigiKey/Mouser APIs. Never export or redistribute raw distributor catalog dumps—only owned manufacturer/datasheet/pin-map/openness claims may be exported as shareable spec packs.

---

## 12. Real-World BOM Engine, Pricing Solver, Risk Audit & Open Adapters

### 12.1 Packaging-Aware Pricing Solver
For each BOM line and build quantity `build_qty`, the solver computes:
```text
base_qty = build_qty * qty_per_board
required_qty = base_qty + attrition(package_code, base_qty)
```
- Configurable **SMT feeder attrition rules** (defaults: `+5%` min `+10 pcs` for `0201`/`0402`/`0603`; `+2%` min `+2 pcs` for larger passives/discretes; `+0` for hand-placed/socketed/high-value ICs).
- Evaluates every in-stock offer across `CT`, `DKR` (adds fixed `reel_fee`), `TR` (rounds up to full-reel `moq` / `order_multiple`), `TUBE`, `TRAY`, and `BULK`.
- Adds **PCBA loading/feeder fees** (e.g., JLCPCB `extended` line fee vs. `basic`/`preferred` zero fee) when targeting a PCBA profile.
- Outputs **both** metrics clearly:
  - **Net amortized per-board BOM cost** (unit price × `qty_per_board` at the selected break)
  - **Actual cash purchase outlay** (order qty × break price + reel fees + PCBA feeder fees, explicitly exposing excess MOQ spend!)

### 12.2 Multi-Quantity Build Ladders
Prices and checks stock simultaneously across configurable tiers (default: **`5` proto / `100` EVT / `1,000` pilot / `10,000` production**), exposing stock cliffs where a part works at `5` units via Cut Tape but runs out or spikes in lead time at `1,000`.

### 12.3 Unified Supply + Engineering + Openness Risk Flags
| Domain | Flags |
|---|---|
| Supply & Lifecycle | `LIFECYCLE_NRND_EOL`, `SINGLE_SOURCE`, `STOCK_CLIFF`, `MOQ_PENALTY`, `LONG_LEAD_TIME`, `STALE_COMMERCIAL_DATA` |
| Electrical & Constraints | `UNVERIFIED_SPEC`, `CONSTRAINT_UNKNOWN`, `CONSTRAINT_FAIL`, `SPEC_CONFLICT` |
| Silicon Truth & ECAD | `UNVERIFIED_PINMAP`, `SYMBOL_PIN_MISMATCH`, `ERRATA_UNACKNOWLEDGED`, `MISSING_ECAD` |
| Openness | `NO_MAINLINE_DRIVER`, `NDA_LOCKED_SILICON`, `UNKNOWN_OPENNESS` |

Also supports cross-line **bus & rail consistency checks** in `bom check`: e.g., I²C fixed-address collisions on the same bus segment and I/O voltage-domain mismatches (e.g., `3.3 V` sensor wired to a `1.8 V`-only bus).

### 12.4 Constraint-Checked Alternate / Substitute Ranking
`epf part alternates <mpn>` merges:
1. DigiKey `/substitutions` results,
2. Local KB + offline JLCPCB parametric neighbors,
3. True `PinMap` comparison (`drop_in_pin_compatible` > `footprint_compatible_repin` > `re_layout`),
4. Full evaluation against the BOM line's `constraints.yaml` and active `--openness` policy.

### 12.5 Open Import / Export Adapters
- **KiCad:** Import BOM CSV/XML; check/export symbol & footprint property sync; validate `.kicad_sym` via `verify-symbol`.
- **`sculta-variants` / Open JSON symbol contract:** Validate `epf.symbol.v1` JSON symbols against verified `PinMap` ground truth.
- **DigiKey:** Export BOM / myLists CSV (exact DigiKey SKU + quantity + customer reference).
- **JLCPCB:** Export BOM CSV with LCSC `CXXXXXX` codes + Basic/Preferred/Extended feeder summary.
- **Generic canonical JSON / CSV:** Stable schema for any downstream EDA tool, ERP script, or agent pipeline.

---

## 13. CLI & MCP Command Contract

### 13.1 Primary CLI (`epf`)
| Command Group | Subcommands & Key Flags |
|---|---|
| `epf search` | Typed SI filters (`--where "rds_on_ohm@vgs=1.8 <= 0.025"`), `--category`, `--strict` / `--include-unknown`, `--min-trust`, `--openness <policy>`, `--source`, `--in-stock`, `--pcba-basic`, `--sort`, `--limit`, `--fields`, `--json` |
| `epf part` | `get <mpn>`, `compare <mpn...>`, `alternates <mpn> [--bom-line <refdes>]`, `add-custom --datasheet <pdf> --scope project\|global`, `promote <mpn> --confirm-public` |
| `epf datasheet` | `fetch <mpn>`, `index <mpn\|sha256>`, `locate <mpn> <query>`, `slice <mpn> --pages <range> [--dpi 200] [--tables]` |
| `epf spec` | `get <mpn>`, `put <mpn> --json <claims>`, `verify <claim_id> --accept\|--reject`, `conflicts [<mpn>]`, `enrich <mpn...> --auto-enrich [--max-cost-usd <n>]` |
| `epf pinmap` | `import <mpn> --package <pkg> --format bsdl\|ibis\|pinmux_csv\|pinmux_xml --file <path>`, `get <mpn> --package <pkg>`, `put <mpn> --package <pkg> --json <file>`, `verify <pinmap_id>`, `diff <mpn_a> <mpn_b>` |
| `epf verify-symbol` | `verify-symbol <mpn> --package <pkg> --symbol <kicad_sym\|symbol_json> [--min-trust datasheet_verified] [--strict]` |
| `epf openness` | `sync [--repos linux,libcamera,linux-firmware,uboot,coreboot,zephyr]`, `check <mpn...> [--policy open-phone-strict]`, `put <mpn> --json <claim>`, `status` |
| `epf ecad` | `check <mpn> [--package <pkg>]`, `link <mpn> --kicad-lib <ref>\|--step <path>\|--easyeda <id>` |
| `epf bom` | `init`, `add`, `import --format kicad\|csv\|json`, `export --format digikey\|jlcpcb\|kicad\|json\|csv`, `check [--strict] [--openness <policy>]`, `price --qty 5,100,1000,10000 [--pcba jlcpcb]`, `risk`, `lock`, `diff <old_lock> <new_lock>` |
| `epf catalog` | `sync --provider jlcpcb`, `status` |
| `epf config` | `init`, `doctor`, `quota` |
| `epf mcp` | `serve [--profile full\|sourcing\|silicon] [--transport stdio\|http]` |

### 13.2 MCP Server Tools (`epf-mcp`, ~14 Cohesive Tools)
| Tool Name | Profiles | Maps To |
|---|---|---|
| `parts_search` | `full`, `sourcing` | `epf search` |
| `part_get` | `full`, `sourcing`, `silicon` | `epf part get` |
| `parts_compare` | `full`, `sourcing` | `epf part compare` |
| `part_alternates` | `full`, `sourcing` | `epf part alternates` |
| `datasheet_locate` | `full`, `silicon` | `epf datasheet fetch` + `locate` |
| `datasheet_slice` | `full`, `silicon` | `epf datasheet slice` |
| `spec_put` | `full`, `silicon` | `epf spec put` |
| `spec_conflicts` | `full`, `silicon` | `epf spec conflicts` |
| `pinmap_get` | `full`, `silicon` | `epf pinmap get` |
| `pinmap_put` | `full`, `silicon` | `epf pinmap put` |
| `symbol_verify` | `full`, `silicon` | `epf verify-symbol` |
| `openness_check` | `full`, `sourcing`, `silicon` | `epf openness check` |
| `bom_evaluate` | `full`, `sourcing` | `epf bom check` + `price` + `risk` |
| `system_status` | `full`, `sourcing`, `silicon` | `epf config doctor` + `quota` + `catalog status` + `openness status` |

---

## 14. Reference Stress-Test Suite ("Open Cell Phone Design Pressure Benchmark")

All 8 end-to-end scenarios run deterministically in CI against recorded HTTP, PDF, BSDL/IBIS/pinmux, and pinned upstream-git fixtures, with an opt-in live smoke suite (`pytest -m live`):

| ID | Scenario | Verified Capabilities & Exit Assertion |
|---|---|---|
| **Scenario 1** | **Power tree + MLCC DC-bias derating** | 3.8 V Li-ion buck + 0402/0201 MLCCs requiring `>= 4.7 µF` effective @ `3.8 V DC` and `max_height <= 0.65 mm`. Nominal `10 µF` 6.3 V X5R parts that sag below `4.7 µF` under bias are rejected via vendor CSV curves (or explicitly flagged `analytical_estimate` with bounds when unmeasured). |
| **Scenario 2** | **1.8 V logic-level MOSFET enrichment loop** | Initial search returns `PASS` / `UNKNOWN_SPEC` on `rds_on_ohm @ vgs=1.8V`; `datasheet locate` + `slice` yields the target page/table crop; `spec put` passes deterministic verbatim-quote verification; re-running search promotes the verified part to `PASS` and rejects high-$R_{DS(on)}$ candidates. |
| **Scenario 3** | **1.8 V I²C sensor bus & domain audit** | Checks IMU + ALS + barometer + fuel gauge sharing `I2C1_1V8`. Deterministically flags both a fixed I²C address collision and a `3.3 V`-only sensor I/O domain mismatch. |
| **Scenario 4** | **USB-C PD + high-speed ESD conflict detection** | Targets `Cj <= 0.5 pF`, `IEC 61000-4-2 >= 15 kV`. Injects disagreement between distributor API value and manufacturer datasheet; verifies both claims persist, `has_conflict = true` surfaces in `search` & `bom check`, and `spec verify` resolves cleanly while preserving audit history. |
| **Scenario 5** | **BGA SoC/PMIC/MIPI `PinMap` & `verify-symbol` gate** | Ingests BSDL/IBIS/vendor pinmux + quote-verified PDF pin table (power sequencing + strapping). Runs `verify-symbol` on both a `sculta-variants` `epf.symbol.v1` JSON symbol and a KiCad `.kicad_sym` containing injected defects: hallucinated BGA ballout, swapped MIPI `D0_P`/`D0_N` diff-pair polarity, and missing power-sequencing group. Verifies exit code `3` and exact defect codes. |
| **Scenario 6** | **Open-phone Silicon Openness & Driver-Availability Gate** | Evaluates a camera sensor, OLED panel, Wi-Fi/BT chip, and SoC against synced Linux/`libcamera`/DRM/`linux-firmware WHENCE` indexes under `open-phone-strict`. Rejects NDA-locked / out-of-tree-only parts (`NO_MAINLINE_DRIVER` / `NDA_LOCKED_SILICON`) and passes mainline + redistributable-blob parts with exact commit-SHA and file-path provenance. |
| **Scenario 7** | **Mixed-source phone BOM ladder & NDA isolation** | Evaluates `5 / 100 / 1,000 / 10,000` build ladder combining DigiKey (`CT`/`DKR`/`TR`), JLCPCB (`basic`/`extended`), Mouser, and a project-scoped NDA cellular modem PDF in `.epf/local.sqlite`. Verifies MOQ penalties, SMT attrition, PCBA feeder fees, stock cliffs, pin-compatible alternate ranking, deterministic `bom.lock.json` diff, and **zero** NDA blob/claim leakage into `~/.local/share/epf/`. |
| **Scenario 8** | **Quota exhaustion & offline resilience** | Simulates HTTP `429` and `0` remaining daily DigiKey/Mouser quota. Verifies graceful fallback to local KB + offline JLCPCB mirror + local openness index with `meta.degraded = true`, `RATE_LIMIT_EXHAUSTED`, and `STALE_CACHE_USED` metadata (never crashes, never dumps raw tracebacks). |

---

## Appendix A — Naming & Path Conventions

| Concern | Canonical Value |
|---|---|
| Repository / PyPI package / T3 project | `electronics-part-finder` |
| CLI binary | `epf` |
| MCP server entrypoint | `epf-mcp` *(or `epf mcp serve`)* |
| Python source package | `src/epf/` |
| Environment variable prefix | `EPF_*` *(e.g., `EPF_HOME`, `EPF_DIGIKEY_CLIENT_ID`, `EPF_MOUSER_API_KEY`, `EPF_LLM_API_KEY`)* |
| Global config file | `~/.config/epf/config.toml` |
| Global local KB directory | `~/.local/share/epf/` *(`$EPF_HOME` → `$XDG_DATA_HOME/epf` → `~/.local/share/epf/`)* |
| Per-project private NDA overlay | `.epf/` *(`.epf/local.sqlite`, `.epf/blobs/`, gitignored)* |
| Open symbol JSON schema ID | `epf.symbol.v1` |
| `dev-pass` secret path example | `projects/electronics-part-finder/digikey/client-id` |
