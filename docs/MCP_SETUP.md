# MCP Server Setup (`epf-mcp`)

`epf-mcp` (equivalently `epf mcp serve`) exposes the shared `electronics-part-finder` service layer over the official Python **`mcp` 2.x SDK** (`MCPServer`). Every tool returns the same `{ok, data, warnings, meta}` structured JSON envelope as `epf ... --json`, bounded to a configurable byte ceiling with zero raw distributor dumps.

## Profiles

Select the smallest profile your agent needs to minimize tool-schema context overhead:

| Profile | Tool Count | Purpose |
|---|---:|---|
| `full` *(default)* | 14 | All sourcing, silicon truth, openness, BOM, and status tools |
| `sourcing` | 7 | Discovery, compare, alternates, openness gating, BOM evaluation, status |
| `silicon` | 10 | Datasheets, quote-verified specs, PinMaps, `verify-symbol`, openness gating, status |

## Tool Reference

| Tool | Profiles | Mode | Key Arguments & Purpose |
|---|---|---|---|
| `parts_search` | `full`, `sourcing` | RO / Net | `query`, `category`, `where`, `strict`, `include_unknown`, `include_failed`, `min_trust`, `openness`, `source`, `in_stock`, `pcba_basic`, `sort`, `limit`, `fields`, `project_root` — 3-valued SI part discovery. |
| `part_get` | `full`, `sourcing`, `silicon` | RO / Net | `mpn`, `source`, `fields`, `project_root` — canonical part, offers, active `SpecClaims`, conflicts. |
| `parts_compare` | `full`, `sourcing` | RO / Net | `mpns`, `where`, `min_trust`, `source`, `project_root` — side-by-side comparison. |
| `part_alternates` | `full`, `sourcing` | RO / Net | `mpn`, `bom_path`, `bom_line`, `constraints_path`, `where`, `openness`, `min_trust`, `source`, `limit`, `project_root` — PinMap-compatible alternate ranking. |
| `datasheet_locate` | `full`, `silicon` | W / Net | `target`, `query`, `limit`, `url`, `fetch_if_missing`, `scope`, `project_root` — FTS5 datasheet search (fetches/indexes only when `url` or `fetch_if_missing=true`). |
| `datasheet_slice` | `full`, `silicon` | W / Local | `target`, `pages`, `dpi`, `tables`, `render_png`, `project_root` — text, tables, and on-disk PNG paths (never inline base64). |
| `spec_put` | `full`, `silicon` | W / Local | `target`, `claims`, `require_verified`, `category`, `scope`, `strict`, `project_root` — validated, physics-checked, quote-verified claim write-back under trust ceilings. |
| `spec_conflicts` | `full`, `silicon` | RO / Local | `target`, `strict`, `project_root` — list active conflicted `SpecClaim` groups. |
| `pinmap_get` | `full`, `silicon` | RO / Local | `mpn`, `package`, `scope`, `include_pins`, `pin_limit` (default `200`), `pin_offset`, `project_root` — retrieve PinMap + PowerSequencing with paging. |
| `pinmap_put` | `full`, `silicon` | W / Local | `mpn`, `package`, `pinmap`, `scope`, `merge`, `project_root` — write/merge PinMap with quote verification and trust ceilings. |
| `symbol_verify` | `full`, `silicon` | RO / Local | `mpn`, `package`, `symbol_path`, `symbol_data`, `min_trust` (default `datasheet_verified`), `strict`, `ack_errata`, `symbol_name`, `scope`, `project_root` — verify KiCad `.kicad_sym` or `epf.symbol.v1` JSON (file path or inline dict). |
| `openness_check` | `full`, `sourcing`, `silicon` | RO / Local | `identifiers`, `policy` (default `open-phone-strict`), `category`, `strict`, `db_path` — evaluate upstream driver and `WHENCE` openness. |
| `bom_evaluate` | `full`, `sourcing` | RO / Local | `bom_path` (default `bom.yaml`), `constraints_path`, `build_quantities`, `pcba_profile`, `openness_policy`, `strict`, `include_pricing`, `include_audit`, `project_root` — read-only pricing ladders + risk audit. |
| `system_status` | `full`, `sourcing`, `silicon` | RO / Local | `project_root` — config health, quota budgets, JLCPCB catalog status, openness status (never invokes secret hooks). |

*Mode legend:* `RO` = read-only hint, `W` = may write local cache/KB/blobs, `Local` = offline only, `Net` = `open_world_hint=true` (may contact configured APIs or fetch a specified PDF URL).

## CLI Flags (`epf-mcp` / `epf mcp serve`)

| Flag | Default | Description |
|---|---|---|
| `--profile` | `full` | Tool profile: `full`, `sourcing`, or `silicon`. |
| `--transport` | `stdio` | Transport: `stdio` or `http` (Streamable HTTP). |
| `--host` | `127.0.0.1` | Bind host for `--transport http`. |
| `--port` | `8765` | Bind port for `--transport http` (`1`–`65535`). |
| `--project-root` | *(none)* | Default hardware project root containing `.epf/` overlay. |
| `--max-payload-bytes` | `65536` | Hard ceiling for serialized MCP response size (`4096`–`524288`). |
| `--version` | — | Print `epf-mcp 0.1.0` and exit (standalone `epf-mcp` only; for the CLI wrapper, use `epf --version`). |

## Transports

- **`stdio` *(default)*:** Standard JSON-RPC over `stdin`/`stdout`; `stdout` is strictly reserved for protocol frames.
- **`http` (Streamable HTTP):** Local loopback server on `/mcp`:
  ```bash
  epf mcp serve --profile full --transport http --host 127.0.0.1 --port 8765
  ```

## Client Configuration Snippets

Ready-to-copy configs live in [docs/mcp/](mcp/README.md):
- **T3 Code:** [docs/mcp/t3-code.json](mcp/t3-code.json)
- **Claude Desktop:** [docs/mcp/claude-desktop.json](mcp/claude-desktop.json)
- **Codex CLI:** [docs/mcp/codex.toml](mcp/codex.toml)

If `epf-mcp` is not on your `PATH`, pass `--directory` to `uv` so the launch works from any client working directory:

```json
{
  "mcpServers": {
    "electronics-part-finder": {
      "command": "uv",
      "args": ["--directory", "/path/to/electronics-part-finder", "run", "--python", "3.12", "epf-mcp", "--profile", "sourcing", "--transport", "stdio"]
    }
  }
}
```

Or run from the tagged Git release via `uvx` (bare `electronics-part-finder` applies once published to PyPI):

```json
{
  "mcpServers": {
    "electronics-part-finder": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/stvhay/electronics-part-finder.git@v0.1.0", "epf-mcp", "--profile", "full", "--transport", "stdio"]
    }
  }
}
```

## Context-Budget & Safety Guarantees

- **Hard byte cap:** Every response is enforced against `--max-payload-bytes` (`4096`–`524288`, default `65536`). When trimming is required, responses set `truncated: true` and list `truncated_fields`. Preserving identity keys is **best-effort** during normal trimming; if an envelope still exceeds a tight budget (e.g. `4096` bytes with oversized warnings or metadata), the emergency fallback prioritizes enforcing the hard byte cap and may drop fields or identity keys.
- **No raw distributor dumps:** Forbidden keys (`raw_payload`, `raw_json`, `raw_response`, `raw_product`, `ProductVariations`) are stripped recursively before serialization.
- **No inline image bloat:** `datasheet_slice` returns on-disk PNG file paths — never base64 payloads — and inline `data:image/...` URIs are scrubbed.
- **Paged PinMaps:** `pinmap_get` defaults to `pin_limit=200` with `pin_offset`, `pin_total`, `pins_truncated`, and `next_pin_offset`.
- **Safe credentials & NDA overlay:** Never place API keys in MCP client configs. Use `EPF_*` env vars or `[secrets.*]` hooks in `~/.config/epf/config.toml`; `system_status` never executes secret hooks. Pass `--project-root` (or per-call `project_root`) to mount the `.epf/` overlay — **and** pass explicit `scope="project"` for new/unrecognized confidential targets in `pinmap_put`, `spec_put`, or `datasheet_locate` (otherwise unrecognized targets default to global scope unless first registered via `epf part add-custom --scope project`). Pass `source="local"` on `parts_search`, `part_get`, `parts_compare`, and `part_alternates` when querying confidential targets offline, because default `source="auto"` may contact configured distributors on cache misses.
