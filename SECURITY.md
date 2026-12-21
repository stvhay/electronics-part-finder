# Security Policy

## Supported Versions

| Version | Supported |
|---|---|
| `0.1.x` | Yes |

## Reporting a Vulnerability

Please do **not** open public GitHub issues for security vulnerabilities, credential leaks, or NDA isolation bypasses.

Report vulnerabilities privately via GitHub Security Advisories:
<https://github.com/stvhay/electronics-part-finder/security/advisories/new>

Include:
- Affected version or commit SHA
- Minimal offline reproduction steps (never include real API keys or NDA vendor files)
- Expected vs. actual isolation, redaction, or validation behavior

## Security Boundaries & Guarantees

- **Zero-plaintext long-lived credentials (with explicit token-cache exception):** `epf` reads client secrets and API keys only from `EPF_*` environment variables or user-configured `[secrets.*]` command hooks, wrapped in redacted `SecretValue` objects, and never writes credentials to SQLite, logs, or JSON outputs. As an explicit runtime exception, DigiKey's short-lived OAuth2 bearer `access_token` and `expires_at` are cached unencrypted in `$EPF_HOME/.digikey_token.json` (default `~/.local/share/epf/.digikey_token.json`) written atomically with mode `0600` (no client secrets, never in SQLite). Treat `$EPF_HOME` as sensitive local state and keep it out of git repositories and shared backups.
- **NDA project isolation:** Project-scoped parts, PDF blobs, `SpecClaims`, and `PinMaps` stay inside gitignored `.epf/` overlays and never promote to `~/.local/share/epf/` without explicit `epf part promote --confirm-public`. Always pass `scope="project"` for new/unrecognized confidential targets (or register them first via `epf part add-custom --scope project`) and `source="local"` for offline-only discovery.
- **Read-only ordering posture:** Distributor adapters never create carts, submit purchase orders, or perform payment operations.
- **Local MCP defaults:** `epf-mcp --transport http` binds to `127.0.0.1` by default, caps response bytes (`--max-payload-bytes`), and strips raw distributor payload keys.
- **No unverified trust elevation:** Callers cannot self-elevate unquoted claims to `datasheet_verified`; deterministic quote verification gates promotion.
