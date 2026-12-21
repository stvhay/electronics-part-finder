# Changelog

All notable changes to `electronics-part-finder` (`epf` / `epf-mcp`) are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-21

Initial public release of the local-first Silicon Truth, Component Intelligence, Openness & BOM Engine (`epf` CLI and `epf-mcp` MCP server).

### Added
- **Core spine (`M0`):** Pydantic v2 canonical models (`DeviceFamily`, `CanonicalPart`, `DistributorOffer`, `SpecClaim`, 6-tier `SourceTier`, conflict tracking), deterministic EE SI-unit parser, SQLite WAL + FTS5 schema (Migrations v1–v3), content-addressed `BlobStore`, `EPF_*` + `[secrets.*]` redacted credential loader, and Typer CLI envelope with deterministic exit codes (`0`, `2`, `3`, `4`, `5`).
- **Sourcing & DigiKey v4 (`M1`):** `ProviderAdapter` protocol, DigiKey API v4 OAuth2 client with taxonomy/parameter mapping and packaging normalization (`CT`/`DKR`/`TR`/`TUBE`/`TRAY`/`BULK`), persistent rate-limit budgeter with 80% warn / 95% fallback and HTTP `429` degradation, 24h negative cache, three-valued (`PASS`/`FAIL`/`UNKNOWN_SPEC`) query engine with `enrich_hints`, and `epf search`, `epf part get|compare`, `epf config quota`.
- **Datasheet pipeline & NDA isolation (`M2a`):** Content-addressed PDF fetch/index/locate/slice (`PyMuPDF` + `pdfplumber`), `CORRUPTED_PDF_CMAP` guard, deterministic verbatim-quote verification for `spec put`, conflict audit/resolution (`spec verify|conflicts`), and gitignored `.epf/` project overlays with `part add-custom` and explicit `part promote --confirm-public`.
- **PinMap, PowerSequencing & `verify-symbol` (`M2b`):** Package-scoped `PinMap`/`PinRecord`/`PowerSequenceRule` store, native IEEE 1149.1 BSDL parser, IBIS (`ecdtools>=0.7.0`) parser, vendor pinmux CSV/XML parsers, KiCad `.kicad_sym` parser, `epf.symbol.v1` JSON contract, `epf pinmap import|get|put|verify|diff`, and deterministic `epf verify-symbol` gate (11 defect codes).
- **Multi-source & ECAD readiness (`M3`):** Offline SI-indexed JLCPCB/LCSC SQLite mirror (`epf catalog sync|status`), Mouser Search API v1 adapter (respecting 30 req/min, 1,000 req/day), cross-provider MPN deduplication, tiered search funnel (Local KB -> JLCPCB mirror -> live DigiKey/Mouser) with lazy secret-hook resolution, and `epf ecad check|link`.
- **Silicon Openness Gate (`M4`):** Upstream shallow/sparse indexer (`torvalds/linux`, `libcamera`, `linux-firmware/WHENCE`, `u-boot`, `coreboot`, `zephyr`) with full 40-char commit SHA provenance, 7-state Blob/NDA taxonomy, named policy presets (`open-phone-strict`, `open-phone-pragmatic`, `embedded-zephyr`), and `epf openness sync|check|put|status`.
- **Real-world BOM engine (`M5`):** `bom.yaml`, `constraints.yaml`, and deterministic `bom.lock.json` (`epf.bom.lock.v1`), `epf bom init|add|import|export|check|price|risk|lock|diff`, `epf part alternates`, packaging-aware pricing with SMT attrition & JLCPCB feeder fees, multi-quantity build ladders (`5/100/1000/10000`), 19 risk flags including I²C collision & voltage-domain checks, and private-path export scrubbing.
- **MCP server parity (`M6`):** `epf-mcp` / `epf mcp serve` (`mcp>=2.0`) exposing 14 cohesive tools across `full` (14), `sourcing` (7), and `silicon` (10) profiles over `stdio` or local Streamable HTTP, hard payload byte budgets (`4096`–`524288`, default `65536`), forbidden raw-key scrubbing, CLI-vs-MCP parity test suite, and client snippets in `docs/mcp/`.
- **Public release hardening (`M6b`):** Verbatim GNU `AGPL-3.0-or-later` `LICENSE`, PEP 639 package metadata, refreshed `EPF` icon, CI-capable `spikes/s1_digikey/leak_scan.py` (scanning `spikes/`, `tests/fixtures/`, and `docs/mcp/`), `.github/workflows/ci.yml`, `CONTRIBUTING.md`, `SECURITY.md`, and complete user documentation (`README.md`, `docs/QUICKSTART.md`, `docs/CLI_REFERENCE.md`, `docs/MCP_SETUP.md`, `docs/SYMBOL_CONTRACT.md`, `docs/PRIVACY_AND_NDA.md`).

### Fixed
- Eliminated quadratic `seg1` prefix slice copy in `_is_inline_prose_slash_pair` by tracking `seen_space` in O(1) inside `_has_embedded_posix_path`, with linear-time regression tests (`FU-019`).
