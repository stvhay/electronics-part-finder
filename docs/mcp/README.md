# `epf-mcp` Client Configuration Snippets

`epf-mcp` (also available via `epf mcp serve`) exposes the shared EPF service
layer over the Model Context Protocol (`mcp` 2.x SDK). All responses return the
same structured `{ok, data, warnings, meta}` envelope as `epf ... --json`,
bounded by `--max-payload-bytes` (default `65536` bytes) with zero raw
distributor JSON dumps.

## Profiles

Select the smallest profile your agent needs to minimize tool-schema context:

| Profile | Tools | Included Tools |
|---|---:|---|
| `full` *(default)* | 14 | All tools below |
| `sourcing` | 7 | `parts_search`, `part_get`, `parts_compare`, `part_alternates`, `openness_check`, `bom_evaluate`, `system_status` |
| `silicon` | 10 | `part_get`, `datasheet_locate`, `datasheet_slice`, `spec_put`, `spec_conflicts`, `pinmap_get`, `pinmap_put`, `symbol_verify`, `openness_check`, `system_status` |

## Client Snippets

- **T3 Code:** [t3-code.json](t3-code.json)
- **Claude Desktop:** [claude-desktop.json](claude-desktop.json)
- **Codex CLI:** [codex.toml](codex.toml)

If `epf-mcp` is not on your `PATH`, replace `"command": "epf-mcp"` with
`uvx` and prepend `"--from", "electronics-part-finder", "epf-mcp"` to `args`
(or `"uv", "run", "--python", "3.12", "epf-mcp"` for a local checkout).

## Transports

- **`stdio` *(default)*:** Keeps `stdout` strictly reserved for JSON-RPC.
- **`http` (Streamable HTTP):** Local loopback by default (`127.0.0.1:8765`,
  endpoint `/mcp`):
  ```bash
  epf mcp serve --profile full --transport http --host 127.0.0.1 --port 8765
  ```

## Security & Credentials

- Configure distributor API credentials via environment variables (`EPF_*`) or
  command hooks in `~/.config/epf/config.toml` — never place literal secrets in
  MCP client configs.
- `system_status` never invokes secret command hooks or emits secret values.
- Pass `--project-root <dir>` (or per-call `project_root`) to enable
  the project-local `.epf/` NDA overlay; project records are never written into
  `~/.local/share/epf/kb.sqlite`.
