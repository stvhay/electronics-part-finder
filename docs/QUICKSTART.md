# Quickstart & BYO Credentials

This guide takes you from a fresh machine to a working `epf` / `epf-mcp` environment, optional live distributor credentials, optional offline catalogs, and a verified offline BOM + symbol-check workflow.

## Prerequisites

- **Python 3.12+**
- **[`uv`](https://docs.astral.sh/uv/)** (recommended for reproducible installs and `uvx`)
- Optional: `git` (only needed for `epf openness sync` and installing from source)

## Installation

### Option 1 — Local Checkout (recommended for development)

```bash
git clone https://github.com/stvhay/electronics-part-finder.git
cd electronics-part-finder
uv sync --dev
uv run epf --version
uv run epf-mcp --version
```

### Option 2 — Install as a Global CLI Tool

```bash
uv tool install .
epf --version
epf-mcp --version
```

To run from a future PyPI publish or git URL without creating a project virtualenv:

```bash
uvx --from git+https://github.com/stvhay/electronics-part-finder.git epf --version
```

## Initialize Configuration & Knowledge Base

```bash
epf config init --json
epf config doctor --json
```

`epf config init` creates:
- User config: `~/.config/epf/config.toml` (override with `EPF_CONFIG` or `XDG_CONFIG_HOME`)
- Global SQLite KB: `~/.local/share/epf/kb.sqlite` (override with `EPF_HOME` or `XDG_DATA_HOME`)

`epf config doctor` verifies config syntax, SQLite schema version (`3`), Python runtime, and configured secret hook names **without** invoking any secret command hooks or emitting credential values.

## Bring-Your-Own (BYO) Credentials

`epf` never bundles shared API keys and never reads or generates plaintext `.env` files. Live DigiKey v4 and Mouser queries are optional; everything else runs offline.

### Method A — Environment Variables

```bash
export EPF_DIGIKEY_CLIENT_ID="your-client-id"
export EPF_DIGIKEY_CLIENT_SECRET="your-client-secret"
# Optional for account-specific DigiKey MyPricing:
export EPF_DIGIKEY_ACCOUNT_ID="your-account-id"

# Optional Mouser Search API v1 key:
export EPF_MOUSER_API_KEY="your-mouser-api-key"
```

### Method B — Zero-Plaintext `[secrets.*]` Command Hooks

Add commented or active command hooks in `~/.config/epf/config.toml` (line 1 of command `stdout` is used and wrapped in a redacted `SecretValue`):

```toml
# 1. pass / dev-pass (GPG-backed password store)
[secrets.digikey_client_id]
command = "PASSWORD_STORE_DIR=$HOME/.local/share/dev-pass pass show projects/electronics-part-finder/digikey/client-id"

[secrets.digikey_client_secret]
command = "PASSWORD_STORE_DIR=$HOME/.local/share/dev-pass pass show projects/electronics-part-finder/digikey/client-secret"

[secrets.mouser_api_key]
command = "PASSWORD_STORE_DIR=$HOME/.local/share/dev-pass pass show projects/electronics-part-finder/mouser/api-key"
```

Other compatible secret managers:

```toml
# 2. macOS Keychain
[secrets.mouser_api_key]
command = "security find-generic-password -s epf-mouser-api-key -w"

# 3. 1Password CLI
[secrets.digikey_client_secret]
command = "op read op://Engineering/DigiKey/client_secret"
```

Hooks are resolved **lazily** on `--source auto`: if the local KB or offline JLCPCB mirror satisfies a query, no secret hook is invoked. Check persisted API quotas at any time with:

```bash
epf config quota --json
```

## Optional Offline Indexes

### 1. Offline JLCPCB / LCSC Catalog Mirror (zero API calls)

Build a local SI-indexed SQLite catalog for `< 50 ms` passive and jellybean screening (and Basic/Preferred/Extended PCBA feeder tags):

```bash
epf catalog sync --provider jlcpcb --json
epf catalog status --json
```

For air-gapped environments or reproducible tests, pass `--source-file /path/to/jlcpcb-source.sqlite` to skip network access.

### 2. Upstream Silicon Openness Index (zero LLM guessing)

Perform shallow/sparse syncs of upstream open-source repositories and compile `openness/upstream.sqlite`:

```bash
epf openness sync --repos linux,libcamera,linux-firmware,u-boot,zephyr,coreboot --json
epf openness status --json
```

## Complete Offline End-to-End Walkthrough

This walkthrough runs cleanly with **zero API keys** and **zero network access** using a fixture included in the repository:

```bash
# Create a temporary workspace so your default ~/.local/share/epf stays untouched
WORK="$(mktemp -d)"
export EPF_HOME="$WORK/epf_home"
export EPF_CONFIG="$WORK/config.toml"
mkdir -p "$WORK/my-board"

# 1. Initialize config + global KB
epf config init --json
epf config doctor --json

# 2. Register a project-isolated NDA/custom part (writes only to $WORK/my-board/.epf/)
epf part add-custom \
  --manufacturer "Texas Instruments" \
  --mpn "DEMO-MCU-QFN16" \
  --package "QFN-16" \
  --scope project \
  --project-root "$WORK/my-board" \
  --json

# 3. Import a machine-readable vendor pinmux CSV into the project overlay
epf pinmap import DEMO-MCU-QFN16 \
  --package QFN-16 \
  --format pinmux_csv \
  --file tests/fixtures/spikes/silicon_truth/snippet_pinmux_ti_sysconfig.csv \
  --scope project \
  --project-root "$WORK/my-board" \
  --json

epf pinmap get DEMO-MCU-QFN16 \
  --package QFN-16 \
  --project-root "$WORK/my-board" \
  --json

# 4. Initialize a git-committable BOM workspace and add the component
epf bom init \
  --bom "$WORK/my-board/bom.yaml" \
  --constraints "$WORK/my-board/constraints.yaml" \
  --project-name demo-board \
  --json

epf bom add U1 DEMO-MCU-QFN16 \
  --manufacturer "Texas Instruments" \
  --package QFN-16 \
  --scope project \
  --bom "$WORK/my-board/bom.yaml" \
  --json

# 5. Audit constraints/risks, price a build ladder, and lock a snapshot
epf bom check \
  --bom "$WORK/my-board/bom.yaml" \
  --constraints "$WORK/my-board/constraints.yaml" \
  --project-root "$WORK/my-board" \
  --json

epf bom price \
  --bom "$WORK/my-board/bom.yaml" \
  --qty 5,100,1000,10000 \
  --project-root "$WORK/my-board" \
  --json

epf bom lock \
  --bom "$WORK/my-board/bom.yaml" \
  --constraints "$WORK/my-board/constraints.yaml" \
  --out "$WORK/my-board/bom.lock.json" \
  --project-root "$WORK/my-board" \
  --json

# 6. Optional: validate a user-supplied KiCad .kicad_sym or epf.symbol.v1 JSON symbol
# Replace path/to/symbol.json with your own symbol file (see SYMBOL_CONTRACT.md)
epf verify-symbol DEMO-MCU-QFN16 \
  --package QFN-16 \
  --symbol path/to/symbol.json \
  --project-root "$WORK/my-board" \
  --strict --json

# Clean up temporary workspace when finished
rm -rf "$WORK"
```

See [SYMBOL_CONTRACT.md](SYMBOL_CONTRACT.md) for the exact `epf.symbol.v1` schema and defect codes.

## Next Steps

- [CLI Reference](CLI_REFERENCE.md) — every command, flag, exit code, and environment variable
- [MCP Server Setup](MCP_SETUP.md) — wire `epf-mcp` into T3 Code, Claude Desktop, or Codex CLI
- [Privacy, NDA Isolation & ToS](PRIVACY_AND_NDA.md) — how `.epf/` isolation and zero-plaintext credentials work
