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

If `epf-mcp` is not on your `PATH`, replace `"command": "epf-mcp"` with `uvx` and
prepend `"--from", "git+https://github.com/stvhay/electronics-part-finder.git@v0.1.0", "epf-mcp"`
to `args` (bare `"electronics-part-finder"` applies once published to PyPI), or
use `"uv"` with `"--directory", "/path/to/electronics-part-finder", "run", "--python", "3.12", "epf-mcp"`
for a local checkout so it launches reliably from any client working directory.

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
- Pass `--project-root <dir>` (or per-call `project_root`) to mount the
  project-local `.epf/` NDA overlay. For **new or unrecognized** confidential
  targets, also pass explicit `scope="project"` (or register the part first via
  `epf part add-custom --scope project`) because unrecognized write targets
  default to global scope. For strictly offline confidential discovery, pass
  `source="local"` (default `source="auto"` may contact configured distributors
  on cache misses).
