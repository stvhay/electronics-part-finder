# Spike S3 Report — Offline JLCPCB/LCSC SQLite Mirror Ingestion & Query Latency

> **Date:** 2026-12-20 (`checked_at_utc: 2026-12-21T01:50:55Z`)  
> **Probe script:** [`spikes/s3_jlcpcb/probe.py`](probe.py)  
> **Sanitized fixtures (`42,365` bytes total, `< 50 KB`):**  
> - [`tests/fixtures/spikes/jlcpcb/schema.json`](../../tests/fixtures/spikes/jlcpcb/schema.json) (`11,273` B)  
> - [`tests/fixtures/spikes/jlcpcb/sample_10_rows.json`](../../tests/fixtures/spikes/jlcpcb/sample_10_rows.json) (`15,566` B)  
> - [`tests/fixtures/spikes/jlcpcb/benchmark_results.json`](../../tests/fixtures/spikes/jlcpcb/benchmark_results.json) (`15,526` B)  
> **Verdict:** **PASS.** `CDFER/jlcpcb-parts-database` downloads over HTTP gzip in **12.1 s (`71.2 MB` wire / `515.0 MB` uncompressed)**, compacts into a **265.1 MB** (`252.9 MiB`) lean `epf` SQLite mirror with materialized SI columns and partial indexes in **8.23 s**, and executes realistic passive/MOSFET parametric queries in **`0.014–0.147 ms` P95** (`> 300×` faster than the `< 50 ms` target, `0` live API calls).

---

## 1. Live Mirror Metadata, Cadence, Licenses & Footprint

All three repositories use **MIT** licensing and publish **0 GitHub Releases** (artifacts are served via GitHub Pages or Cloudflare Workers/D1).

| Source | Artifact / Endpoint | License | Update Cadence (Last-Modified / Pushed) | Wire Size (Compressed) | Uncompressed Size | Notes |
|---|---|---|---|---:|---:|---|
| **`CDFER/jlcpcb-parts-database`** | `https://cdfer.github.io/jlcpcb-parts-database/jlcpcb-components.sqlite3` | MIT | Daily cron `45 5 * * *` UTC (`2026-12-20T05:55:53Z`) | **`71,209,751` B** (`67.91 MiB`, gzip) in **12.13 s** | **`514,994,176` B** (`491.14 MiB`) | In-stock only (`stock >= 5`), `meta.format = source-db-v2`, `611,138` rows. |
| **`CDFER/jlcpcb-parts-database`** | `https://cdfer.github.io/jlcpcb-parts-database/jlcpcb-components-basic-preferred.csv` | MIT | Daily cron `45 5 * * *` UTC (`2026-12-20T05:55:53Z`) | **`122,940` B** (`120.1 KiB`, gzip) in **0.03 s** | **`1,260,635` B** (`1.20 MiB`) | `1,587` rows (`1,561` unique `lcsc`, `26` duplicate rows from `pd.merge` — see §2). |
| **`yaqwsx/jlcparts`** | `https://yaqwsx.github.io/jlcparts/data/cache.z01`–`cache.z09` + `cache.zip` | MIT | 3× daily cron `0 3,11,19 * * *` UTC (`2026-12-20T23:12:12Z`) | **`490,002,931` B** (`467.30 MiB` across 10 split-zip volumes) | Multi-GB full catalog (includes out-of-stock) | Requires `7z` (`cache.z01`..`z09` + `cache.zip` legacy split-ZIP format; `7z` is not preinstalled on default macOS). |
| **`tscircuit/jlcsearch`** | `https://jlcsearch.tscircuit.com/{category}/list.json` | MIT | Repo pushed `2026-12-10T13:20:53Z` (10 days behind CDFER/jlcparts) | Live HTTP API (`cache-control: max-age=300`) | N/A (hosted D1 + R2) | Fast (`32–56 ms` Cloudflare edge hit), but online-only, `price1` only, and has SI parsing bugs (see §5). |

> **Correction to `ROADMAP.md` sizing assumption:** `ROADMAP.md §6.1` estimated `~1 GB` for the offline JLCPCB SQLite mirror. As of `2026-12-20`, the live CDFER SQLite file is **515.0 MB** (`491.1 MiB`), and our lean `epf` SI-materialized mirror (including partial indexes) is only **265.1 MB** (`252.9 MiB`).

---

## 2. Real SQLite Schema, Row Counts, Tiers & Critical Quirks

### 2.1 Tables & Indexes (`jlcpcb-components.sqlite3`)
- **`meta`**: `{'format': 'source-db-v2'}` (versioned schema marker we should assert during ingestion).
- **`jlc_components`** (`611,138` rows; **26 columns**; `lcsc INTEGER PRIMARY KEY`):
  - **All** `611,138` rows have `present = 1` and `stock >= 5`.
  - `stock >= 100`: **`417,573`** (`68.3%`).
  - `stock >= 1,000`: **`243,975`** (`39.9%`).
  - **Zero secondary indexes exist** — only `lcsc` PK and `sqlite_autoindex_meta_1`.
- **`jlc_components_fts`** (external-content FTS5 on `lcsc, mfr, package, description, datasheet`):
  - **BUG IN UPSTREAM `CDFER/generate-database.py`:** The virtual table is created with `content='jlc_components'` **without** running `INSERT INTO jlc_components_fts(jlc_components_fts) VALUES('rebuild')`. `SELECT COUNT(*)` falsely reports `611,138` (delegated to backing table), while `MATCH` queries return **`0` rows** for `'10uF'`, `'0402'`, and `'LM393'`. Do **not** rely on CDFER's prebuilt FTS5 index; rebuild or create `epf`'s own FTS5 index during ingest.
- **`lcsc_components`** (`75,360` rows):
  - Only **`7,831` rows (`1.28%`)** overlap with in-stock `jlc_components`. Dropping it in `epf`'s materialized mirror removes dead weight without hurting parametric screening.

### 2.2 PCBA Tier Breakdown (`jlc_components` vs. CSV)

| `library_type` | `preferred` | `basic` | Canonical `pcba_tier` | SQLite Rows | CSV Rows |
|---|---:|---:|---|---:|---:|
| `base` | `0` | `1` | `basic` | **351** | 352 *(1 dup)* |
| `expand` | `1` | `0` | `preferred` | **1,210** | 1,235 *(25 dups)* |
| `expand` | `0` | `0` | `extended` | **609,577** | 0 |
| **Total** | | | | **611,138** | **1,587** *(1,561 unique)* |

- `basic=1` vs. `library_type='base'` mismatches: **`0`** rows.
- CSV discrepancy (`1,587` vs. `1,561`): **`0` missing/extra LCSC IDs** (`in_csv_not_db_bp = 0`, `in_db_bp_not_csv = 0`), **`0` `0201` rows**, and **`26` duplicate `lcsc` rows** caused by `pd.merge(..., how="right")` against `scraped/assembly-details.csv` (e.g., `C41376098` `SMBJ43CA` appears twice with `Min Order Qty` `5` and `0`).
- **Row-level freshness skew:** Although the SQLite file was built `2026-12-20T05:55:53Z`, per-row `fetched_at` and `last_on_stock` span **`2026-09-14T16:53:30Z` to `2026-12-19T22:30:59Z`** (up to **~97 days old**!). M3 must store the **per-row `fetched_at`** into `DistributorOffer.fetched_at` rather than the snapshot download time.

### 2.3 Field Completeness (`jlc_components`, `n = 611,138`)

| Field | Non-Empty Count | Coverage |
|---|---:|---:|
| `mfr` (MPN) | 611,138 | **100.00%** |
| `package` | 611,138 | **100.00%** |
| `price` (`!= ''` and `!= '[]'`) | 611,136 | **100.00%** |
| `rohs = 1` | 608,605 | **99.59%** |
| `attrition` JSON | 593,641 | **97.14%** |
| `assembly_process` (`SMT`: 377,928; `THT`: 215,624; `NULL`: 17,586) | 593,552 | **97.12%** |
| `attributes` JSON | 568,385 | **93.00%** |
| `description` | 548,731 | **89.79%** |
| `datasheet` URL (`465,854` JLCPCB API / `40,187` vendor URL) | 506,041 | **82.80%** |
| `eccn` | 503,482 | **82.38%** |
| `category` / `subcategory` | 450,730 / 450,713 | **73.75%** |
| `manufacturer` | 409,930 | **67.08%** |

> **Important identity gotcha:** `32.92%` of rows (including Preferred part `C6952` `TJA1050T/CM,118`!) have `manufacturer = ""`. And `160,408` rows (`26.25%`) have `category = ""` (though `124,655` of those still carry structured `attributes` JSON). M3 cannot require non-empty `manufacturer` or single exact `category` strings during catalog ingestion.

---

## 3. Source → `CanonicalPart` / `DistributorOffer` Mapping & Parse Rates

### 3.1 Column Mapping (`docs/SPEC.md §4`)

| Target Model & Field | Source Column (`jlc_components`) | Transform / Edge Cases |
|---|---|---|
| `DistributorOffer.provider` | constant | `"jlcpcb"` (or `"lcsc"` SKU alias) |
| `DistributorOffer.distributor_sku` | `lcsc` (`INTEGER`) | Format as `f"C{lcsc}"` (e.g., `15525` → `"C15525"`). |
| `CanonicalPart.mpn_display` / `mpn_norm` | `mfr` (`TEXT`) | 100% populated; watch trailing spaces (e.g., `"FRC0402J103 TS"`). |
| `CanonicalPart.manufacturer_display` / `_norm` | `manufacturer` (`TEXT`) | **Blank on 32.92% of rows.** Alias-normalize when present (`"UNI ROYAL Uniroyal Elec"`, `"FH Guangdong Fenghua Advanced Tech"`, `"Jiangsu Changjing Electronics Technology Co Ltd"`). Never overwrite a DigiKey/Mouser-verified manufacturer with `""`. |
| `CanonicalPart.package_code` | `package` (`TEXT`) | 100% populated; normalize prefix (`0402`, `SOT-23`, `SOIC-8`). |
| `CanonicalPart.category` | `category`, `subcategory` | **Alias-map required:** e.g., MOSFETs live under `'Transistors/Thyristors' / 'MOSFETs'` (20,751), `'Triode/MOS Tube/Transistor' / 'MOSFETs'` (489), and `'Silicon Carbide (SiC) Devices' / 'Silicon Carbide Field Effect Transistor (MOSFET)'` (134). Resistor shunts/arrays also have duplicate punctuation variants (`/` vs ` / `, `,` vs `&`). |
| `CanonicalPart.rohs_status` | `rohs` (`INTEGER`) | `1` → compliant (99.59%). |
| `CanonicalPart.primary_datasheet_url` | `datasheet` (`TEXT`) | 92.1% of non-empty URLs are `https://jlcpcb.com/api/file/downloadByFileSystemAccessId/<id>` (may need Referer/User-Agent or fallback to DigiKey/manufacturer URLs); 7.9% are direct vendor PDF URLs. |
| `DistributorOffer.pcba_tier` | `library_type`, `basic`, `preferred` | `basic==1 or library_type=='base'` → `"basic"`; `preferred==1` → `"preferred"`; `library_type=='expand'` → `"extended"`. |
| `DistributorOffer.stock_qty` | `stock` (`INTEGER`) | Guaranteed `>= 5` in CDFER mirror. |
| `DistributorOffer.price_breaks[]` | `price` (`TEXT`) | Compact CSV syntax `"1-999:0.0041,...,50200-:0.0017"` (not JSON!). Parsed cleanly on **9,881 / 9,881 (`100.00%`)** sampled rows. Open-ended last tier has empty `max_qty`. |
| `DistributorOffer.moq` / attrition hints | `attrition` (`TEXT` JSON) | Keys: `minPurchaseNum`, `leastNumber`, `leastPatchNumber`, `lossNumber`. Valid on **97.10%** (`9,594 / 9,881`) of sampled rows. |
| `DistributorOffer.fetched_at` | `fetched_at` (`INTEGER` epoch s) | Use **per-row** Unix timestamp (`2026-09-14`..`2026-12-19`), not download date. |
| `SpecClaim[]` (`source_tier=distributor_api`) | `attributes` (`TEXT` JSON) + `description` | Structured JSON key/value map (`93.0%` populated). See parse rates below. |
| *(Metadata)* `product_url` | `lcsc` (+ optional `lcsc_components.url_slug`) | Canonical `https://www.lcsc.com/product-detail/C{lcsc}.html` works without joining `lcsc_components` (1.28% overlap). |

### 3.2 Sampled Attribute SI-Unit Parse Rates

Deterministic prototype parser measured across stratified real rows (`probe.py`):

| Family (`n`) | Attribute | Parsed From `attributes` | Combined (w/ `description` fallback) | Main Failure Mode / Edge Case |
|---|---|---:|---:|---|
| **MLCCs** (`n = 1,000`) | Capacitance (`F`) | **97.9%** | **97.9%** | `21` rows (`2.1%`) have empty `attributes` **and** empty `description` (e.g., `C527992`). |
| | Voltage rating (`V`) | **97.7%** | **97.7%** | Same empty rows. |
| | Dielectric (`C0G`/`X5R`/`X7R`/…) | **92.8%** | **92.8%** | `C2170036` omits dielectric from both `attributes` and `description`. |
| | Tolerance (`%`) | **86.1%** | **86.1%** | Some ultra-low-cap C0G parts (e.g., `C2189344` `3.8pF`) omit tolerance (or use absolute `pF` tolerance on other SKUs). |
| | Package | **100.0%** | **100.0%** | Always present. |
| **Chip Resistors** (`n = 1,000`) | Resistance (`Ω`) | **99.9%** | **99.9%** | Only 1 shunt lacked resistance (`C25168645`). |
| | Power (`W`) | **99.8%** | **99.8%** | Handles `mW`, `W`, and fractional `1/10W` ratings. |
| | Tolerance (`%`) | **99.5%** | **99.5%** | `0Ω` jumpers omit tolerance (`C190119`, `C2074805`, `C1860676`). |
| | TCR (`ppm/°C`) | **98.3%** | **98.3%** | Omitted on jumpers/shunts. |
| | Max working voltage (`V`) | **87.8%** | **87.8%** | Often omitted on current-sense / low-ohm resistors. |
| | Package | **100.0%** | **100.0%** | Always present. |
| **MOSFETs** (`n = 500`) | Polarity (`N`/`P`/`NP`) | **99.6%** | — | `Type` populated on 435/500; fallback to `Number` (`"1 N-channel"`) brings it to 99.6%! |
| | `Vds(max)` (`V`) | **99.6%** | — | Clean scalar (`"60V"`, `"20V"`). |
| | `RDS(on)` (`Ω`) | **99.2%** | — | Embedded condition (`"12mΩ@10V"`, `"250mΩ@4.5V"`); `Vgs` parsed on **98.2%** (`491/500`). |
| | `Vgs(th)` (`V`) | **98.8%** | — | Handle `mV` (e.g., `"700mV"` on `IRLML2402TRPBF`) and ranges (`1V~2.5V` → store upper bound). |
| | `Id` continuous (`A`) | **97.4%** | — | Handles `mA` / `A`; occasional compound ratings need cleanup. |
| **Offers** (`n = 9,881`) | `price_breaks` | **100.0%** | — | Zero malformed rows across sample. |
| | `attrition` JSON | **97.1%** | — | Missing on 287/9,881 rows (mostly `assembly_process IS NULL`). |

> **Critical EE note:** JLCPCB MOSFET `RDS(on)` is usually given at a **single** `Vgs` (e.g., `10 V` or `4.5 V`), rarely `1.8 V`. In `epf`, querying `rds_on_ohm @ vgs=1.8` against the mirror must therefore return `UNKNOWN_SPEC` (with datasheet enrich hint) rather than silently matching the `10 V` figure!

---

## 4. Prototype Build & Query Latency Benchmarks

Measured on Apple Silicon macOS (SQLite `3.54.0`, Python `3.12`), warmed cache (`2` warmup runs + **`20` timed runs**), `PRAGMA mmap_size = 536870912`, `PRAGMA cache_size = -65536`, **`0` live API calls**.

### 4.1 Lean SI-Materialized Mirror Build (`epf-jlcpcb-proto.sqlite3`)
- **Rows ingested (`stock >= 5`):** `611,138`
  - Materialized MLCC rows (`capacitance_f IS NOT NULL`): `20,012`
  - Materialized Resistor rows (`resistance_ohm IS NOT NULL`): `77,282`
  - Materialized MOSFET rows (`rdson_ohm IS NOT NULL`): `21,122`
- **Build time:** **`8.23 s` total** (`6.54 s` Python ETL + `1.69 s` partial index creation & `ANALYZE`)
- **Disk footprint:**
  - Raw CDFER SQLite: **`514,994,176` B** (`491.14 MiB`)
  - Lean table only (no `lcsc_components`, no broken FTS5, no raw `attributes` JSON): **`234,663,936` B** (`223.79 MiB`)
  - Added partial SI + MPN + tier/stock indexes: **`30,478,336` B** (`29.07 MiB`)
  - **Final indexed DB:** **`265,142,272` B** (`252.86 MiB`) — **`-48.5%` smaller than raw CDFER!**

### 4.2 Query Latency: Raw CDFER vs. Prototype SI-Indexed (ms, 20 Warmed Runs)

| Scenario | Query | Rows | Min | Median | P95 | Max | Query Plan | Target `< 50 ms` |
|---|---|---:|---:|---:|---:|---:|---|---|
| **(a) Raw CDFER** | `0402 10 µF` Basic/Preferred (`stock >= 100`) | 1 | 114.402 | **115.361** | **118.623** | 119.724 | `SCAN jlc_components` | **FAIL (2.4× over)** |
| **(a) Raw CDFER** | `0402 10 µF` any tier (`stock >= 100`) | 40 | 116.085 | **118.158** | **123.346** | 126.064 | `SCAN jlc_components` | **FAIL (2.5× over)** |
| **(a) Raw CDFER** | `0402 10 kΩ 1%` Basic (`stock >= 100`) | 1 | 116.920 | **120.809** | **126.261** | 128.506 | `SCAN jlc_components` | **FAIL (2.5× over)** |
| **(a) Raw CDFER** | `N-MOSFET` in-stock (`LIMIT 50`, unsorted) | 50 | 0.195 | 0.200 | 0.207 | 0.207 | `SCAN jlc_components` (early stop) | Pass *(unsorted only)* |
| **(b) SI-Indexed** | `0402 10 µF >= 10 V X5R/X7R` Basic/Preferred | 0* | 0.013 | **0.014** | **0.016** | 0.016 | `SEARCH idx_parts_mlcc` + temp B-tree | **PASS (3,125× under)** |
| **(b) SI-Indexed** | `0402 10 µF >= 10 V X5R/X7R` any tier | 14 | 0.045 | **0.046** | **0.047** | 0.051 | `SEARCH idx_parts_mlcc` + temp B-tree | **PASS (1,064× under)** |
| **(b) SI-Indexed** | `0402 10 kΩ 1%` Basic (`stock >= 100`) | 1 | 0.028 | **0.028** | **0.029** | 0.034 | `SEARCH idx_parts_res` + temp B-tree | **PASS (1,724× under)** |
| **(b) SI-Indexed** | Logic-level N-MOSFET (`Vgs(th)<=2V`, `RDS(on)<=50mΩ`, sorted) | 50 | 0.141 | **0.143** | **0.147** | 0.150 | `SEARCH idx_parts_mosfet` | **PASS (340× under)** |
| **(b) SI-Indexed** | Exact MPN lookup (`CL05A106MQ5NUNC`) | 1 | 0.006 | **0.006** | **0.007** | 0.007 | `SEARCH idx_parts_mpn` | **PASS (7,143× under)** |

*\* Verified real catalog fact: the sole `0402 10 µF` Basic/Preferred MLCC in the snapshot is `C15525` (`CL05A106MQ5NUNC`, **`6.3 V`** `X5R ±20%`, 10.77M in stock). Requiring `>= 10 V` correctly yields `0` Basic/Preferred and `14` Extended parts (e.g., `C7472949` `HGC0402R5106M100NTEJ`, `10 V X5R ±20%`, 1.69M in stock).*

---

## 5. Comparison: `CDFER` vs. `jlcparts` vs. `jlcsearch`

| Criterion | `CDFER/jlcpcb-parts-database` | `yaqwsx/jlcparts` | `tscircuit/jlcsearch` |
|---|---|---|---|
| **Offline / Zero-API-Call** | **Yes** (single SQLite file over HTTP gzip) | Yes (10-part split ZIP, needs `7z`) | No (Cloudflare Worker API, online only) |
| **Download footprint** | **`71.2 MB`** wire / `515 MB` raw / **`265 MB`** indexed | `490.0 MB` compressed / multi-GB raw | N/A |
| **Freshness** | Daily (`05:45 UTC`), lags `jlcparts` by ~3 h | 3× daily (`03/11/19 UTC`) | Repo pushed `2026-12-10` (10 days stale) |
| **Commercial depth** | Full `price_breaks`, `stock`, `attrition`, `basic`/`preferred` | Full (upstream source of CDFER) | `price1` only in list JSON |
| **Parametric correctness** | Raw `attributes` JSON preserved cleanly | Raw `attributes` JSON | **Live bugs observed (2026-12-21):** `resistance=10k` returns `10 Ω` parts; `capacitance=10uF` returns `0` results; `power_watts: 62.5` for a `62.5 mW` part (`1,000×` unit bug!); `voltage_rating: null` on `CGA0402X5R106M100GT` |
| **Best role in `epf`** | **Primary Tier-1 offline mirror** | **Upstream fallback** if CDFER Pages disappears | Do **not** use as data source; optional inspiration for derived-table categories (`lib/db/derivedtables/`) |

---

## 6. Concrete Ingestion Architecture Recommendation for M3

1. **Primary source in `epf catalog sync --provider jlcpcb`:**
   - Download `https://cdfer.github.io/jlcpcb-parts-database/jlcpcb-components.sqlite3` with `Accept-Encoding: gzip` + conditional `ETag`/`If-None-Match` (`304 Not Modified` skips re-download on unchanged days).
   - Verify `meta.format == 'source-db-v2'` before ETL; fail cleanly with exit code `5` (keeping the last-good `catalogs/jlcpcb.sqlite` intact) if the upstream schema version drifts.
   - Do **not** depend on the Basic/Preferred CSV (redundant with SQLite and contains `26` duplicate rows).
2. **Atomic ETL & compaction into `~/.local/share/epf/catalogs/jlcpcb.sqlite` (~8 s, ~265 MB):**
   - Stream `jlc_components WHERE stock >= 5` into a temp DB file (`jlcpcb.sqlite.tmp`), parse `price` breaks, `attrition`, `pcba_tier`, and normalized `package_norm`, and materialize typed SI columns using `epf.core`'s canonical SI-unit parser (adding **inductor**, **diode/TVS**, and **power IC** columns beyond the 3 passive/MOSFET families probed here — keep `attributes_raw` only if needed for non-indexed families, or store compact zstd/trimmed JSON; benchmark showed dropping unused tables/blobs halves disk size).
   - Create **partial covering indexes** (`WHERE <si_col> IS NOT NULL`) plus `idx_parts_mpn`, `idx_parts_tier_stock`, and a **properly rebuilt** `epf` FTS5 table (never copy CDFER's empty `jlc_components_fts`).
   - Run `ANALYZE`, then `os.replace()` atomically over `catalogs/jlcpcb.sqlite`.
3. **Preserve `epf` truthfulness invariants:**
   - Always copy **per-row** `fetched_at` (not DB download timestamp) into `DistributorOffer.fetched_at` so staleness checks honestly reflect 1-day vs. 90-day-old LCSC crawls.
   - Tag `rds_on_ohm` with its exact parsed `rdson_vgs_v` condition (`conditions_json`), so `vgs=1.8V` queries honestly return `UNKNOWN_SPEC` instead of falsely comparing against `10V` specs.
   - Handle `manufacturer == ""` (`32.9%` of rows) and duplicate category punctuation (`/` vs ` / `, `,` vs `&`, `Triode/MOS Tube/Transistor`) explicitly via alias maps.
   - Treat `jlcpcb.com/api/file/downloadByFileSystemAccessId/...` datasheet URLs with graceful fallback (check content-type/PDF magic bytes; don't assume anonymous curl always succeeds without headers).

### Loose Ends / Risks to Track for M3
- **Single upstream chain:** CDFER depends on `yaqwsx/jlcparts` (`cache.zip` + `cache.zNN`). If CDFER breaks or stalls, M3 may eventually want a fallback ingestor (or mirror health check comparing `Last-Modified` age > 7 days → warning `STALE_CATALOG_MIRROR`).
- **Missing `manufacturer` (32.92%) & `category` (26.25%):** Cross-provider dedup in M3 should key on normalized `mpn_norm` + conservative fallback when one side lacks `manufacturer`, without falsely merging colliding short MPNs across vendors.
- **Unprobed families:** Inductors (`I_sat`/`I_rms`/`DCR`), diodes/TVS (`V_rwm`/`C_j`), and power ICs (`V_in`/`V_out`/`I_out`) were not sampled for SI parse rates in S3; verify those parsers during M3 implementation.
- **Optional live refresh:** `jlcparts` uses undocumented/rate-limited JLCPCB endpoints (`selectSmtComponentList/v2`); keep live refresh strictly optional/off by default so `epf` stays ToS-clean and zero-auth.
