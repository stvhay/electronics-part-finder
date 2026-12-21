# Privacy, NDA Isolation & Terms-of-Service Boundaries

`electronics-part-finder` is designed to be safe for proprietary hardware designs, confidential vendor silicon under NDA, and strict distributor API Terms of Service.

## 1. Storage Topology: Global KB vs. Project Overlay

```text
Global KB (~/.local/share/epf/  or  $EPF_HOME / $XDG_DATA_HOME/epf/)
├── kb.sqlite                  # Public canonical parts, SpecClaims, PinMaps, offers cache, quota state
├── blobs/sha256/<aa>/<hash>   # Content-addressed public PDFs, BSDL/IBIS/pinmux, PNG slices
├── catalogs/jlcpcb.sqlite     # Optional offline JLCPCB/LCSC in-stock mirror
└── openness/upstream.sqlite   # Indexed Linux / libcamera / U-Boot / Coreboot / Zephyr / WHENCE

Hardware Project Repo (<project-root>/)
├── bom.yaml                   # Git-committable BOM definitions
├── constraints.yaml           # Git-committable electrical, mechanical & openness rules
├── bom.lock.json              # Git-committable reproducible snapshot
└── .epf/                      # GITIGNORED private NDA overlay
    ├── local.sqlite           # Custom/NDA parts, confidential SpecClaims, PinMaps, local errata
    └── blobs/sha256/...       # Confidential PDFs & vendor NDA BSDL/IBIS/pinmux files
```

## 2. NDA Zero-Leakage Invariants

1. **Isolated writes:** `epf part add-custom --scope project` (the default) writes exclusively to `<project-root>/.epf/local.sqlite` and `<project-root>/.epf/blobs/`.
   - **Important for new targets & collateral:** Passing `--project-root` / `project_root` alone only auto-routes *already-registered* project-owned targets to `.epf/`. For new or unrecognized targets in `pinmap_put`, `epf pinmap import`, `spec_put`, `epf curve import`, `epf model link`, or `datasheet_locate`, pass explicit `scope="project"` (`--scope project`) — or register the part first via `epf part add-custom --scope project` — otherwise writes default to global storage. For `epf collateral add`, even already-registered project collateral targets require explicit `--scope project` (the CLI defaults to `--scope global` and safely refuses implicit global writes for project-owned targets).
   - **Strictly offline discovery:** Search/get/compare/alternates default to `source="auto"`, which may contact configured external distributors on local cache misses. Pass `source="local"` (`--source local`) when querying confidential or NDA part numbers offline.
   - **Remote LLM guard:** `epf spec enrich` blocks sending project-scoped/NDA items to non-loopback HTTP(S) endpoints unless `--allow-remote-nda` is passed explicitly (exit `3`); `--dry-run` performs zero HTTP calls and zero DB writes.
2. **In-memory overlay merging:** Read operations inside a project merge `.epf/local.sqlite` **over** `kb.sqlite` strictly in memory. Project records are never copied or cached into the global KB.
3. **DB-backed blob ownership checks:** Global-scope operations verify blob ownership across all SHA-256-bearing tables before referencing or persisting artifacts, blocking cross-scope promotion of private blobs.
4. **Pre-persistence PinMap validation:** `epf pinmap import` validates project ownership, source digests, parsed content, and private-path checks on an immutable snapshot before opening writable global storage or copying blobs.
5. **Private-path scrubbing in exports:** BOM exports and lockfile helpers detect and scrub local absolute paths, `file://` URLs, `.epf/` references, `~/`, and UNC/drive paths so confidential filenames do not slip into shared outputs.
6. **Explicit public promotion only:** Moving a project-local part and its linked artifacts into `~/.local/share/epf/` requires an explicit user command:
   ```bash
   epf part promote <mpn> --confirm-public --project-root <dir>
   ```
7. **Always gitignore `.epf/`:** Keep `.epf/` in your hardware repository's `.gitignore` alongside any local secret files.

## 3. Zero-Plaintext Credential Architecture

- **No bundled keys, no `.env` files:** `epf` never embeds shared API keys and never generates or loads plaintext `.env` files.
- **Resolution order:**
  1. `EPF_*` environment variables (`EPF_DIGIKEY_CLIENT_ID`, `EPF_DIGIKEY_CLIENT_SECRET`, `EPF_DIGIKEY_ACCOUNT_ID`, `EPF_MOUSER_API_KEY`, `EPF_ARROW_API_LOGIN`, `EPF_ARROW_API_KEY`, `EPF_NEXAR_CLIENT_ID`, `EPF_NEXAR_CLIENT_SECRET`, `EPF_FARNELL_API_KEY`, `EPF_LLM_API_KEY`).
  2. `[secrets.*]` command hooks in `~/.config/epf/config.toml` (e.g., `pass`/`dev-pass`, macOS Keychain, or 1Password CLI).
- **Redacted wrapper:** Resolved credentials are wrapped in `SecretValue`, whose `__str__` and `__repr__` always return redacted strings (`***` / `SecretValue(***)`). Validation errors use `hide_input_in_errors=True` and redact secret hook keys.
- **Lazy hook execution:** Under `--source auto`, secret hooks are not invoked when Tier 0 (local KB) or Tier 1 (offline JLCPCB mirror) satisfies the query.
- **Hook-free diagnostics:** `epf config doctor` and MCP `system_status` never execute secret command hooks and never emit credential values.
- **No secret logging & OAuth2 token-cache exception:** Client secrets and API keys are never written to SQLite, logs, MCP responses, or CLI JSON envelopes. As an explicit runtime exception, short-lived OAuth2 bearer `access_token` (and `expires_at`) values are cached unencrypted in `$EPF_HOME/.digikey_token.json` (`src/epf/sourcing/digikey.py`) and `$EPF_HOME/.nexar_token.json` (`src/epf/sourcing/nexar.py`), written atomically with mode `0600` (loaded with regular-file/UID/no-symlink checks for Nexar). They never contain client secrets or API keys and are never stored in SQLite; keep `$EPF_HOME` private and out of git repositories or shared backups.

## 4. Distributor Terms-of-Service & Safety Boundaries

- **Strictly read-only toward ordering APIs:** `epf` has no checkout, cart, PO creation, or payment code paths. Autonomous agents cannot place orders.
- **No bulk catalog scraping or mirroring:** DigiKey and Mouser adapters respect rate-limit headers (`X-RateLimit-*`, `Retry-After`), warn at 80% daily quota, gracefully fall back to local/offline data at 95% or HTTP `429`, and cache MPN misses for 24 hours.
- **Short-TTL commercial data stays local:** `DistributorOffer` rows (stock, pricing breaks, lead times) carry explicit `fetched_at` timestamps and TTLs (`offer_ttl_seconds`, default `3600`s) and are kept separate from durable engineering truth (`SpecClaim`, `PinMap`, `OpennessClaim`, `BehavioralCurve`, `DesignCollateral`). Portable spec packs (`epf pack export` / `verify` / `import`, schema `epf.spec_pack.v1`) enforce strict `extra="forbid"` schemas that reject `distributor_api` claims, commercial pricing/stock keys, non-allowlisted metadata, and project-owned/private-path records.
- **Explicit curve provenance:** `epf curve import` detects CSV layout/units only; granting `manufacturer_structured` trust requires an explicit non-placeholder `--source-vendor` flag (otherwise curves import as `datasheet_llm_unverified`).
- **No raw distributor dumps:** MCP responses recursively strip raw distributor payload keys (`raw_payload`, `raw_json`, `raw_response`, `raw_product`, `ProductVariations`). CLI `--raw` is opt-in only and still excludes credentials and account-specific sensitive fields.
- **No telemetry:** `electronics-part-finder` makes zero analytics, crash-reporting, or phone-home network requests. Network access happens only when you explicitly invoke live distributor lookups, URL datasheet fetches, `epf catalog sync`, `epf openness sync`, or remote LLM enrichment (`epf spec enrich --auto-enrich`).
