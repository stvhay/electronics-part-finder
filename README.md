<img src="assets/icon.svg" width="64" height="64" alt="electronics-part-finder">

# electronics-part-finder (`epf` / `epf-mcp`)

Local-first, agent-first **Silicon Truth, Component Intelligence, Openness & BOM Engine** for real-world PCB design (`epf` CLI and `epf-mcp` MCP server).

> Built to help engineering agents design high-density open hardware — like an open cell phone — without hallucinated pinouts, blind distributor spec gaps, NDA leakage, or burned API quotas.

## Why Existing Part Tools Fall Short

Most electronics part MCP servers are either thin DigiKey/Mouser JSON proxies or static JLCPCB indexes. They break down on real PCB designs for five structural reasons:

| Failure Mode | What `epf` Does Differently |
|---|---|
| **String-encoded distributor parameters** (`"10 µF"`, opaque IDs) | Deterministic EE SI-unit parser & 3-valued constraint engine (`PASS` / `FAIL` / `UNKNOWN_SPEC`) with explicit `enrich_hints`. |
| **Distributor spec cliff** (no $R_{DS(on)}$ at 1.8 V, no $I_{sat}$, no Z-height) | Local datasheet PDF indexer & slicer (`PyMuPDF` + `pdfplumber`) with verbatim-quote verification on cited pages before `datasheet_verified` promotion. |
| **Hallucinated pinouts & unread errata** | First-class package-scoped `PinMap` & `PowerSequencing` from BSDL, IBIS, and vendor pinmux CSV/XML, plus deterministic `verify-symbol` gating (KiCad `.kicad_sym` and `epf.symbol.v1` JSON). |
| **Driverless / NDA-locked silicon** | Verifiable local upstream driver & `linux-firmware/WHENCE` index citing full 40-char commit SHAs, file paths, and line ranges (`open-phone-strict`, `open-phone-pragmatic`, `embedded-zephyr`). |
| **Stateless proxies, naive pricing & no NDA isolation** | Tiered funnel (Local KB -> offline JLCPCB mirror -> live DigiKey/Mouser), persistent quota tracker, packaging-aware build ladders (`CT`/`DKR`/`TR`, MOQ, attrition, feeder fees), and gitignored `.epf/` project overlays. |

## Architecture

```mermaid
flowchart TD
    CLI["epf CLI (Typer, --json auto on non-TTY)"] --> SVC["Shared Service Layer"]
    MCP["epf-mcp (MCP 2.x, full | sourcing | silicon)"] --> SVC
    SVC --> SRC["sourcing (DigiKey v4, Mouser, Arrow, Nexar, Farnell, JLCPCB mirror)"]
    SVC --> SIL["silicon_truth (PDF/Docling, PinMap, Curves, Collateral, Enricher, Spec Packs)"]
    SVC --> OPN["openness (Linux, libcamera, U-Boot, Coreboot, Zephyr, WHENCE)"]
    SVC --> BOM["bom (bom.yaml, constraints.yaml, bom.lock.json, ladders, risk, alternates)"]
    SRC --> CORE["core (Pydantic v2, SI units, SQLite WAL+FTS5, BlobStore, Quota, Secrets)"]
    SIL --> CORE
    OPN --> CORE
    BOM --> CORE
    CORE --> GKB["Global KB (~/.local/share/epf/)"]
    CORE --> PROJ["Project Overlay (.epf/, gitignored NDA isolation)"]
```

## 60-Second Quickstart

Requires **Python 3.12+** and [`uv`](https://docs.astral.sh/uv/).

```bash
# Install from a local checkout
git clone https://github.com/stvhay/electronics-part-finder.git
cd electronics-part-finder
uv sync

# Or install the CLI + MCP server globally from source
uv tool install .

# Initialize user config (~/.config/epf/config.toml) and global KB (~/.local/share/epf/kb.sqlite)
uv run epf config init --json
uv run epf config doctor --json
```

No API keys are required to explore the local KB, datasheet pipeline, `PinMap`/`verify-symbol` gate, offline JLCPCB catalog mirror, upstream openness index, or BOM engine. To enable live DigiKey v4 or Mouser queries, supply your own keys via `EPF_*` environment variables or zero-plaintext `[secrets.*]` command hooks — see [docs/QUICKSTART.md](docs/QUICKSTART.md).

## Verified CLI Workflow Examples

Most commands emit a deterministic `{ok, data, warnings, meta}` JSON envelope with `--json` (and automatically when `stdout` is not a TTY; pass `--format table` for Rich terminal output) and fixed exit codes (`0` OK, `2` usage/validation, `3` gate failure, `4` config/credential error, `5` upstream/quota exhaustion). Exceptions: `epf openness put --json <str|path>` consumes JSON input (use `--format json|table` for output), and `epf mcp serve` reserves `stdout` for JSON-RPC frames (`--json` formats CLI validation errors only).

```bash
# 1. Three-valued parametric discovery (never hides UNKNOWN_SPEC candidates by default)
epf search "MOSFET N-CH" \
  --category mosfets \
  --where "rds_on_ohm@vgs=1.8 <= 0.025" \
  --in-stock --json

# 2. Opportunistic datasheet enrichment with verbatim-quote verification
epf datasheet fetch https://example.com/datasheet.pdf --mpn EXAMPLE-MOSFET
epf datasheet index EXAMPLE-MOSFET
epf datasheet locate EXAMPLE-MOSFET "RDS(on) 1.8V"
epf datasheet slice EXAMPLE-MOSFET --pages 4-5 --dpi 200 --tables
epf spec put EXAMPLE-MOSFET --file claims.json --require-verified --json

# 3. Project-isolated NDA part + machine-readable PinMap + verify-symbol gate
epf part add-custom \
  --manufacturer "Texas Instruments" \
  --mpn "DEMO-MCU-QFN16" \
  --package "QFN-16" \
  --scope project --project-root ./my-board --json

epf pinmap import DEMO-MCU-QFN16 \
  --package QFN-16 \
  --format pinmux_csv \
  --file tests/fixtures/spikes/silicon_truth/snippet_pinmux_ti_sysconfig.csv \
  --scope project --project-root ./my-board --json

# Supply your own KiCad .kicad_sym or epf.symbol.v1 JSON symbol file
epf verify-symbol DEMO-MCU-QFN16 --package QFN-16 --symbol path/to/symbol.kicad_sym --project-root ./my-board --strict --json

# 4. Verifiable silicon openness check (requires local index built via `epf openness sync`)
epf openness check ov5640 imx219 --policy open-phone-strict --strict --json

# 5. Layer-C behavioral curves (--source-vendor required for manufacturer_structured trust)
epf curve import tdk:C1005X5R1A106M050BC \
  --type dc_bias_cap_vs_v \
  --file tests/fixtures/curves/tdk_c1005x5r1a106m_dc_bias.csv \
  --package 0402 --source-vendor tdk --json

# 6. Layer-D errata collateral & ToS-safe/NDA-safe spec pack export/verify
epf collateral add TI:TPS62840YBGR --type errata --doc-code ES01 --title "Startup timing note" --severity critical --json
epf pack export --out /tmp/epf_pack.tar.gz --json
epf pack verify /tmp/epf_pack.tar.gz --json

# 7. Opt-in Tier-3 batch LLM enrichment preview (no API key or network call in --dry-run)
epf spec enrich EXAMPLE-MOSFET --attr rds_on_ohm --dry-run --json

# 8. Reproducible BOM workspace, constraint audit, build ladder, and lockfile
epf bom init --bom ./my-board/bom.yaml --constraints ./my-board/constraints.yaml --project-name demo-board --json
epf bom add U1 DEMO-MCU-QFN16 --manufacturer "Texas Instruments" --package QFN-16 --scope project --bom ./my-board/bom.yaml --json
epf bom check --bom ./my-board/bom.yaml --constraints ./my-board/constraints.yaml --project-root ./my-board --json
epf bom price --bom ./my-board/bom.yaml --qty 5,100,1000,10000 --pcba jlcpcb --project-root ./my-board --json
epf bom lock --bom ./my-board/bom.yaml --constraints ./my-board/constraints.yaml --out ./my-board/bom.lock.json --project-root ./my-board --json
```

Sample verified output from `epf config doctor --json` (isolated workspace):

```json
{
  "ok": true,
  "data": {
    "config_exists": true,
    "config_valid": true,
    "configured_secret_hooks": [],
    "default_limit": 20,
    "global_db_exists": true,
    "global_schema_version": 4,
    "python_version": "3.12.9",
    "version": "0.1.0"
  },
  "warnings": [],
  "meta": {
    "schema_version": "1",
    "cache_hit": false,
    "stale": false,
    "degraded": false,
    "quota": {},
    "timing_ms": 1
  }
}
```

## MCP Server (`epf-mcp`)

`epf-mcp` (or `epf mcp serve`) wraps the exact same shared service layer over the official Python `mcp` 2.x SDK with bounded JSON payloads (default `65536` bytes) and zero raw distributor dumps. Choose the smallest profile your agent needs:

| Profile | Tools | Use Case |
|---|---:|---|
| `full` *(default)* | 14 | Complete sourcing, silicon truth, openness, and BOM evaluation |
| `sourcing` | 7 | Discovery, compare, alternates, openness check, BOM evaluation, status |
| `silicon` | 10 | Datasheets, quote-verified specs, PinMaps, `verify-symbol`, openness check, status |

Minimal MCP client config (see [docs/mcp/](docs/mcp/README.md) for T3 Code, Claude Desktop, and Codex CLI snippets):

```json
{
  "mcpServers": {
    "electronics-part-finder": {
      "command": "epf-mcp",
      "args": ["--profile", "full", "--transport", "stdio"]
    }
  }
}
```

## Status & Roadmap

**`v0.1.0` (latest tagged release)** shipped `M0`–`M6b`; **`M7a`–`M7c`** are now integrated on `main` (unreleased) with Stress-Test Scenarios 1–8 passing offline in the automated test suite.

| Area | Status |
|---|---|
| `M0`–`M1` Core, SI units, SQLite WAL+FTS5, DigiKey v4 adapter, quota budgeter, 3-valued search | Shipped (`v0.1.0`) |
| `M2a`–`M2b` Datasheet pipeline, quote verification, NDA isolation, `PinMap`, BSDL/IBIS/pinmux, `verify-symbol` | Shipped (`v0.1.0`) |
| `M3`–`M4` Offline JLCPCB/LCSC mirror, Mouser adapter, ECAD readiness, Silicon Openness Gate | Shipped (`v0.1.0`) |
| `M5`–`M6` BOM engine, build ladders, risk audit, alternates, lockfiles, `epf-mcp` parity & profiles | Shipped (`v0.1.0`) |
| `M6b` Docs, CI, `AGPL-3.0-or-later` license, secret/PII audit, `v0.1.0` public release | Shipped (`v0.1.0`) |
| `M7a` Behavioral & derating curves (Layer C; closes Scenario 1), explicit `--source-vendor` CSV trust | Integrated (post-`v0.1.0`) |
| `M7b` Opt-in Tier-3 batch LLM/VLM enricher & lazy `Docling` table backend | Integrated (post-`v0.1.0`) |
| `M7c` Design collateral (Layer D), errata gating, spec packs & Arrow/Nexar/Farnell adapters | Integrated (post-`v0.1.0`) |

See [docs/ROADMAP.md](docs/ROADMAP.md) for full details and effort calibration.

## Documentation

- [Quickstart & BYO Credentials](docs/QUICKSTART.md)
- [CLI Reference](docs/CLI_REFERENCE.md)
- [MCP Server Setup](docs/MCP_SETUP.md) & [Client Config Snippets](docs/mcp/README.md)
- [Symbol Verification Contract (`epf.symbol.v1` & KiCad)](docs/SYMBOL_CONTRACT.md)
- [Privacy, NDA Isolation & ToS Boundaries](docs/PRIVACY_AND_NDA.md)
- [System Specification](docs/SPEC.md)
- [Implementation Roadmap](docs/ROADMAP.md)
- [Contributing](CONTRIBUTING.md) · [Security Policy](SECURITY.md) · [Changelog](CHANGELOG.md)

## License

`electronics-part-finder` is licensed under the **GNU Affero General Public License v3.0 or later (`AGPL-3.0-or-later`)** — see [LICENSE](LICENSE). This aligns with `PyMuPDF`'s AGPL-3.0 license while remaining compatible with all other dependencies.

Your generated hardware project files — `bom.yaml`, `constraints.yaml`, `bom.lock.json`, exported BOM CSV/JSON files, and `epf.symbol.v1` JSON symbols — remain **your data**.
