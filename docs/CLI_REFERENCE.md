# CLI Reference (`epf`)

The `epf` CLI is the primary interface to `electronics-part-finder`. All commands support structured JSON envelopes for shell pipelines and AI coding agents, plus Rich tables for interactive terminal use.

## Global Options

| Option | Description |
|---|---|
| `--version` | Show `epf` version (`epf 0.1.0`) and exit `0`. |
| `--help` | Show root or subcommand help and exit `0`. |

## Output Envelope & Formatting

Most commands accept `--json` and `--format json|table`. When neither flag is supplied, JSON output is **automatically enabled** whenever `stdout` is not a TTY; interactive terminals render Rich tables by default. Exceptions: `epf openness put --json <str|path>` takes the JSON **input** payload (use `--format json|table` for output), and `epf mcp serve` reserves `stdout` for JSON-RPC frames (`--json` formats CLI validation errors only).

```json
{
  "ok": true,
  "data": {},
  "warnings": [],
  "meta": {
    "schema_version": "1",
    "cache_hit": false,
    "stale": false,
    "degraded": false,
    "quota": {},
    "timing_ms": 14
  }
}
```

## Deterministic Exit Codes

| Code | Name | Meaning |
|---:|---|---|
| `0` | `OK` | Success (in non-`--strict` discovery mode, `UNKNOWN_*` results still exit `0`). |
| `2` | `USAGE_ERROR` | CLI flag/argument error, SI-unit parse failure, missing part target, invalid JSON/YAML/symbol schema, or quote-verification rejection under `--require-verified`. |
| `3` | `GATE_FAIL` | Engineering or policy gate failure (`CONSTRAINT_FAIL`, `SYMBOL_PIN_MISMATCH`, `NO_MAINLINE_DRIVER`, `NDA_LOCKED_SILICON`, unresolved `SPEC_CONFLICT` with `--strict`, missing ECAD with `--strict`, breaking diff with `--fail-on-breaking`, or `UNKNOWN_*` under `--strict`). |
| `4` | `CONFIG_ERROR` | Missing or invalid configuration file, database init error, or missing/failed credentials. |
| `5` | `UPSTREAM_ERROR` | Upstream network failure or rate-limit exhaustion with no usable cache fallback. |

## Environment Variables

| Variable | Purpose |
|---|---|
| `EPF_CONFIG` | Override config file path (defaults to `$XDG_CONFIG_HOME/epf/config.toml` or `~/.config/epf/config.toml`). |
| `EPF_HOME` | Override global KB root directory (defaults to `$XDG_DATA_HOME/epf` or `~/.local/share/epf`). |
| `EPF_DEFAULT_LIMIT` | Override `EpfConfig.default_limit` (`1`–`100`, default `20`). Note: `epf search --limit` currently defaults to `20` directly unless passed explicitly. |
| `EPF_OFFER_TTL_SECONDS` | Commercial offer cache TTL in seconds (default `3600`). |
| `EPF_NEGATIVE_CACHE_TTL_SECONDS` | Negative MPN-miss cache TTL in seconds (default `86400`). |
| `EPF_TAXONOMY_CACHE_TTL_SECONDS` | Distributor taxonomy/parameter cache TTL in seconds (default `604800`). |
| `EPF_DIGIKEY_CLIENT_ID` | DigiKey API v4 OAuth2 client ID (overrides `[secrets.digikey_client_id]`). |
| `EPF_DIGIKEY_CLIENT_SECRET` | DigiKey API v4 OAuth2 client secret (overrides `[secrets.digikey_client_secret]`). |
| `EPF_DIGIKEY_ACCOUNT_ID` | Optional DigiKey `X-DIGIKEY-Account-Id` header for account pricing. |
| `EPF_MOUSER_API_KEY` | Mouser Search API v1 key (overrides `[secrets.mouser_api_key]`). |
| `EPF_ARROW_API_LOGIN` | Arrow Electronics API v4 login (overrides `[secrets.arrow_api_login]`). |
| `EPF_ARROW_API_KEY` | Arrow Electronics API v4 key (overrides `[secrets.arrow_api_key]`). |
| `EPF_NEXAR_CLIENT_ID` | Nexar/Octopart GraphQL OAuth2 client ID (overrides `[secrets.nexar_client_id]`). |
| `EPF_NEXAR_CLIENT_SECRET` | Nexar/Octopart GraphQL OAuth2 client secret (overrides `[secrets.nexar_client_secret]`). |
| `EPF_FARNELL_API_KEY` | Farnell/element14/Newark Catalog API key (overrides `[secrets.farnell_api_key]`). |
| `EPF_LLM_API_KEY` | Optional API key for `epf spec enrich --auto-enrich` (overrides `[secrets.llm_api_key]`; not needed for `--dry-run` or `--provider local`). |
| `XDG_CONFIG_HOME` | XDG base dir fallback for `epf/config.toml`. |
| `XDG_DATA_HOME` | XDG base dir fallback for `epf/`. |

> Note: `EPF_RUN_LIVE_TESTS=1` is a test-suite opt-in variable used with `pytest -m live`, not a runtime CLI option.

## Command Tree

### `epf config`

| Command | Key Options & Purpose |
|---|---|
| `epf config init` | Initialize default `config.toml` and `kb.sqlite` schema. Flags: `--force`, `--json`, `--format`. |
| `epf config doctor` | Inspect config health, SQLite schema version, env var presence, and configured secret hook names (never runs hooks). Flags: `--json`, `--format`. |
| `epf config quota` | Show persisted API rate-limit budgets and usage thresholds. Flags: `-p`/`--provider`, `--json`, `--format`. |

### `epf search [query]`

Search components across local KB, offline JLCPCB mirror, and live providers with three-valued SI filtering (`PASS` / `FAIL` / `UNKNOWN_SPEC` / `UNKNOWN_OPENNESS`).

Key options:
- `-w`/`--where <expr>` (repeatable): typed SI constraint, e.g. `'rds_on_ohm@vgs=1.8 <= 0.025'`
- `-c`/`--category <cat>`: component category filter
- `--strict`: require `PASS` on all constraints (exit `3` if none pass)
- `--include-unknown` / `--no-include-unknown` (default: include)
- `--include-failed`: include `FAIL` candidates in non-strict output
- `--min-trust <tier>`: minimum `SourceTier` required to satisfy constraints
- `--openness <policy>`: openness policy preset (e.g. `open-phone-strict`)
- `--source <src>`: `auto` (default), `local`, `jlcpcb`, `lcsc`, `digikey`, `mouser`, `arrow`, `nexar`, or `farnell`
- `--in-stock`, `--pcba-basic`
- `--sort <order>`: `verdict`, `price`, `stock`, or `mpn`
- `--limit <int>` (`1`–`100`, default `20`), `--fields <csv>`, `--raw`, `--json`, `--format`

### `epf part`

| Command | Arguments & Key Options |
|---|---|
| `epf part get <mpn>` | Inspect canonical part, offers, and active `SpecClaims`. Options: `--source`, `--fields`, `--raw`, `--json`, `--format`. |
| `epf part compare <mpns...>` | Side-by-side comparison across two or more MPNs/SKUs. Options: `-w`/`--where`, `--min-trust`, `--source`, `--json`, `--format`. |
| `epf part add-custom` | Register a custom/NDA part (defaults to isolated `.epf/`). Required: `--manufacturer`, `--mpn`. Options: `--datasheet`, `--category`, `--package`, `--description`, `--scope project\|global` (default `project`), `--project-root`, `--json`, `--format`. |
| `epf part promote <mpn>` | Promote a project-local/NDA part to the global KB. Requires `--confirm-public`. Options: `--project-root`, `--json`, `--format`. |
| `epf part alternates <mpn>` | Rank `PinMap`-compatible, constraint-checked alternates. Options: `--bom-line`, `--bom`, `--constraints`, `-w`/`--where`, `--openness`, `--min-trust`, `--source` (default `auto`), `--limit` (default `10`), `--project-root`, `--json`, `--format`. |

### `epf datasheet`

| Command | Arguments & Key Options |
|---|---|
| `epf datasheet fetch <source>` | Download/ingest a PDF URL, local file path, or MPN's `primary_datasheet_url` into content-addressed `BlobStore`. Options: `--mpn`, `--scope global\|project` (default `global`), `--project-root`, `--json`, `--format`. |
| `epf datasheet index <target>` | Index a fetched PDF (SHA-256 or MPN) into SQLite FTS5 tables. Options: `--scope global\|project`, `--project-root`, `--json`, `--format`. |
| `epf datasheet locate <target> <query>` | Locate matching pages and TOC sections via FTS5. Options: `--limit` (`1`–`50`, default `5`), `--project-root`, `--json`, `--format`. |
| `epf datasheet slice <target>` | Extract text, tables, and high-DPI PNG renders for selected pages. Required: `--pages <spec>` (e.g. `'2'` or `'1,3-5'`). Options: `--dpi` (`72`–`600`, default `200`), `--tables`/`--no-tables`, `--png`/`--no-png`, `--table-backend auto\|pdfplumber\|docling` (default `auto`; optional `docling` extra installed via `uv sync --extra docling`), `--project-root`, `--json`, `--format`. |

### `epf curve` & `epf model` (Layer C)

| Command | Arguments & Key Options |
|---|---|
| `epf curve import <mpn>` | Import a behavioral/derating curve CSV (Murata SimSurfing, TDK CCV, KEMET K-Sim, or generic SI) and content-address its raw blob. Required: `-f`/`--file`, `-t`/`--type` (`dc_bias_cap_vs_v`, `inductor_l_vs_i`, `efficiency_vs_iout`, `psrr_vs_freq`, `custom`). Options: `-F`/`--format` (`auto`, `murata`, `tdk`, `kemet`, `generic`), `-p`/`--package`, `--nominal-cap`, `--source-vendor` (**required** to grant `manufacturer_structured` trust; otherwise imports as `datasheet_llm_unverified`), `--scope global\|project`, `--project-root`, `--json`, `--output-format json\|table`. |
| `epf curve list <mpn>` | List behavioral curves stored for a component. Options: `-t`/`--type`, `-p`/`--package`, `--scope`, `--project-root`, `--json`, `--format`. |
| `epf curve get <curve_id>` | Inspect a full behavioral curve record and normalized SI points. Options: `--scope`, `--project-root`, `--json`, `--format`. |
| `epf curve eval <mpn>` | Evaluate a stored behavioral curve at an SI operating point. Required: `-t`/`--type`, `--at <value>`. Options: `-p`/`--package`, `--scope`, `--project-root`, `--json`, `--format`. |
| `epf model link <mpn>` | Content-address and link a SPICE, IBIS, S2P/S4P, or Touchstone simulation model. Required: `-t`/`--type` (`spice`, `ibis`, `s2p`, `s4p`, `touchstone`, `other`), `-f`/`--file`. Options: `-p`/`--package`, `--source-url`, `--scope`, `--project-root`, `--json`, `--format`. |
| `epf model list <mpn>` | List linked simulation models for a component. Options: `-p`/`--package`, `--scope`, `--project-root`, `--json`, `--format`. |

> Curve overlay scope: `epf search`, `epf part compare`, and `epf part alternates` overlay project-local curves on top of global parts, whereas `epf bom audit` strictly isolates each BOM line to its declared `scope`.

### `epf spec`

| Command | Arguments & Key Options |
|---|---|
| `epf spec get <target>` | Retrieve merged `SpecClaim` groups (project overlay over global KB). Options: `--attr`, `--package`, `--strict`, `--project-root`, `--json`, `--format`. |
| `epf spec put <target>` | Validate, physics-check, quote-verify, and store `SpecClaims`. Options: `--claims <json\|@path>`, `--file <path>`, `--require-verified`, `--category`, `--scope global\|project`, `--strict`, `--project-root`, `--json`, `--format`. |
| `epf spec verify <claim_id>` | Accept or reject a claim to resolve a conflict with full audit history. Options: `--accept`/`--reject` (default `--accept`), `--reject-id <id>` (repeatable), `--note`, `--scope global\|project`, `--project-root`, `--json`, `--format`. |
| `epf spec conflicts [target]` | List active conflicted `SpecClaim` groups. Options: `--strict` (exit `3` if conflicts exist), `--project-root`, `--json`, `--format`. |
| `epf spec enrich <targets...>` | Opt-in Tier-3 batch LLM/VLM extraction routed through `SpecService` quote verification. Requires `--auto-enrich` or `--dry-run` (exits `2` otherwise). Options: `--attr`, `--provider` (`openrouter`, `gemini`, `anthropic`, `openai`, `local`), `--model`, `--endpoint`, `--max-cost-usd`, `--max-tokens`, `--input-cost-per-1m` / `--output-cost-per-1m` (required when `--model` overrides the provider default on non-`local` providers), `--allow-remote-nda` (required to send project/NDA items to non-loopback endpoints; exits `3` when blocked), `--scope`, `--project-root`, `--json`, `--format`. |

### `epf pinmap`

| Command | Arguments & Key Options |
|---|---|
| `epf pinmap import <mpn>` | Import a machine-readable pin map. Required: `-p`/`--package`, `-F`/`--format` (`bsdl`, `ibis`, `pinmux_csv`, `pinmux_xml`), `-f`/`--file`. Options: `--scope global\|project`, `--project-root`, `--merge`, `--component` (IBIS), `--pin-map-name` (BSDL), `--json`, `--output-format json\|table`. |
| `epf pinmap get <mpn>` | Retrieve stored `PinMap` and `PowerSequencing`. Required: `-p`/`--package`. Options: `--scope global\|project`, `--project-root`, `--json`, `--format`. |
| `epf pinmap put <mpn>` | Write/merge a structured PinMap / `power_sequencing` JSON payload. Required: `-p`/`--package`, `-f`/`--file`/`--json-file`. Options: `--scope global\|project`, `--project-root`, `--merge`, `--json`, `--format`. |
| `epf pinmap verify <pinmap_id>` | Update verification status (`human_verified` default, or `cross_checked`). Options: `--status`, `--note`, `--scope global\|project`, `--project-root`, `--json`, `--format`. |
| `epf pinmap diff <mpn_a> <mpn_b>` | Compare two stored PinMaps pin-for-pin and classify `drop_in_pin_compatible`, `footprint_compatible_repin`, or `re_layout`. Options: `-p`/`--package`, `--package-a`, `--package-b`, `--scope global\|project`, `--project-root`, `--json`, `--format`. |

> Note: `epf pinmap import` uses `-F`/`--format` for the **input** file format (`bsdl`, `ibis`, `pinmux_csv`, `pinmux_xml`) and `--output-format` for display formatting (`json` or `table`).

### `epf verify-symbol <mpn>`

Deterministically verify a KiCad `.kicad_sym` or `epf.symbol.v1` JSON symbol against stored `PinMap` ground truth. See [SYMBOL_CONTRACT.md](SYMBOL_CONTRACT.md).

- Required: `-p`/`--package <pkg>`, `-s`/`--symbol <path>`
- Optional: `--min-trust <tier>` (default `datasheet_verified`), `--strict`, `--ack-errata <item>` (repeatable), `--symbol-name <name>`, `--scope global\|project`, `--project-root`, `--json`, `--format`

### `epf catalog`

| Command | Key Options & Purpose |
|---|---|
| `epf catalog sync` | Build local SI-indexed JLCPCB/LCSC SQLite mirror. Options: `--provider jlcpcb\|lcsc` (default `jlcpcb`), `--source-file <sqlite>`, `--url <url>`, `--catalog-path <path>`, `--json`, `--format`. |
| `epf catalog status` | Read-only status, row counts, and staleness of offline catalog. Options: `--provider`, `--catalog-path`, `--json`, `--format`. |

### `epf ecad`

| Command | Arguments & Key Options |
|---|---|
| `epf ecad check <mpn>` | Read-only ECAD readiness and `PinMap` pin-count parity gate. Options: `-p`/`--package`, `--strict` (exit `3` on `MISSING_ECAD`), `--scope`, `--project-root`, `--json`, `--format`. |
| `epf ecad link <mpn>` | Link KiCad symbol/footprint, STEP 3D model, and/or EasyEDA ID. Options: `-p`/`--package`, `--kicad-lib`, `-s`/`--symbol`, `--footprint`, `--step`, `--step-url`, `--easyeda`, `--scope`, `--project-root`, `--json`, `--format`. |

### `epf openness`

| Command | Arguments & Key Options |
|---|---|
| `epf openness sync` | Shallow/sparse sync upstream repos and compile `openness/upstream.sqlite`. Options: `--repos <csv>` (default `linux,libcamera,linux-firmware,u-boot,zephyr,coreboot`), `--cache-dir`, `--db`, `--json`, `--format`. |
| `epf openness check <identifiers...>` | Evaluate MPNs, chip names, or compatible strings against an openness policy preset (`open-phone-strict` default, `open-phone-pragmatic`, `embedded-zephyr`, or aliases `strict`/`pragmatic`/`zephyr`). Options: `--policy`, `--category`, `--strict`, `--db`, `--json`, `--format`. |
| `epf openness put <identifier>` | Insert/update a verified manual `OpennessOverride`. Required: `--json <str\|path>`. Options: `--db`, `--format`. |
| `epf openness status` | Display sync metadata, entry counts, and SQLite size. Options: `--db`, `--json`, `--format`. |

### `epf bom`

| Command | Arguments & Key Options |
|---|---|
| `epf bom init` | Create starter `bom.yaml` and `constraints.yaml`. Options: `--bom` (default `bom.yaml`), `--constraints` (default `constraints.yaml`), `--project-name`, `--revision` (default `rev-a`), `--force`, `--json`, `--format`. |
| `epf bom add <refdes> <mpn>` | Append a component line to `bom.yaml`. Options: `--qty`, `--manufacturer`, `--package`, `--category`, `--value`, `--group`, `--bus`, `--i2c-addr`, `--io-voltage`, `--scope` (default `global`), `--dnp`, `--bom`, `--json`, `--format`. |
| `epf bom import <source_file>` | Import KiCad CSV/XML, generic CSV, or JSON BOM into `bom.yaml`. Options: `--format kicad\|csv\|json` (default `kicad`), `--bom`, `--project-name`, `--merge`, `--json`. |
| `epf bom export` | Export `bom.yaml` (read-only on DBs). Options: `--format digikey\|jlcpcb\|kicad\|json\|csv` (default `json`), `--qty` (default `1`), `--no-attrition`, `--out`, `--bom`, `--project-root`, `--json`. |
| `epf bom check` | Audit lines against constraints, bus/domain rules, pin-truth, ECAD, and openness. Options: `--strict`, `--openness`, `--bom`, `--constraints`, `--project-root`, `--json`, `--format`. |
| `epf bom price` | Packaging-aware pricing and build ladders (read-only). Options: `--qty <csv>` (e.g. `5,100,1000,10000`), `--pcba none\|jlcpcb` (default `none`), `--bom`, `--project-root`, `--json`, `--format`. |
| `epf bom risk` | Unified supply + engineering + silicon-truth + openness risk audit. Options: `--strict`, `--openness`, `--qty <csv>`, `--pcba none\|jlcpcb`, `--bom`, `--constraints`, `--project-root`, `--json`, `--format`. |
| `epf bom lock` | Write a deterministic `bom.lock.json` snapshot (read-only on DBs). Options: `--out` (default `bom.lock.json`), `--qty <csv>`, `--pcba none\|jlcpcb`, `--openness`, `--bom`, `--constraints`, `--project-root`, `--json`, `--format`. |
| `epf bom diff <old_lock> <new_lock>` | Diff two `bom.lock.json` snapshots. Options: `--fail-on-breaking` (exit `3`), `--json`, `--format`. |

### `epf collateral` & `epf pack` (Layer D & Spec Packs)

| Command | Arguments & Key Options |
|---|---|
| `epf collateral add <mpn>` | Record Layer-D design collateral (`errata`, `pcn`, `eol_notice`, `app_note`, `evm_bom`, `ref_schematic`). Required: `--type`, `--title`. Options: `-m`/`--manufacturer` (for unresolved bare MPNs), `--doc-code`, `--summary`, `--severity` (`info`, `warning`, `error`, `critical`), `--pin` (repeatable), `--package`, `--source-url`, `--file`, `--scope global\|project`, `--project-root`, `--json`, `--format`. |
| `epf collateral list <mpn>` | List Layer-D design collateral for a canonical target (rejects unresolved bare MPNs with exit `2`). Options: `-m`/`--manufacturer`, `--package`, `--type`, `--scope`, `--project-root`, `--json`, `--format`. |
| `epf collateral get <collateral_id>` | Fetch a single collateral record by ID. Options: `--scope`, `--project-root`, `--json`, `--format`. |
| `epf pack export` | Export ToS-safe, NDA-safe durable engineering knowledge (`epf.spec_pack.v1`) to `.json` or `.tar.gz`. Required: `--out`. Options: `--pack-format json\|tar.gz`, `--mpn` (repeatable), `--openness-db`, `--project-root` (NDA ownership guard), `--json`, `--format`. |
| `epf pack verify <pack_path>` | Verify integrity checksums, tar/decompression bounds, ToS hygiene (rejects `distributor_api` claims and commercial keys), and NDA safety. Options: `--json`, `--format`. |
| `epf pack import <pack_path>` | Strictly verify and import a spec pack into the global KB atomically. Options: `--dry-run`, `--openness-db`, `--project-root`, `--json`, `--format`. |

### `epf mcp`

| Command | Key Options & Purpose |
|---|---|
| `epf mcp serve` | Run the `epf-mcp` server. Options: `--profile full\|sourcing\|silicon` (default `full`), `--transport stdio\|http` (default `stdio`), `--host` (default `127.0.0.1`), `--port` (`1`–`65535`, default `8765`), `--project-root`, `--max-payload-bytes` (`4096`–`524288`, default `65536`), `--json`, `--format`. |
