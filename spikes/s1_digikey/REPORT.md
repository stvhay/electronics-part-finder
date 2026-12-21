# Spike S1 Report — Live DigiKey API v4 Probe

> **Base commit:** `main @ 53e60ac`  
> **Target host:** `https://api.digikey.com` (Production)  
> **Date:** 2026-12-21T01:49Z–01:50Z  
> **Artifacts:** [probe.py](probe.py), [leak_scan.py](leak_scan.py), [tests/fixtures/spikes/digikey/](../../tests/fixtures/spikes/digikey/) (`136,792 B` / `133.6 KiB` total, sanitized)

---

## 1. Re-Plan Trigger #1 Verdict (`docs/ROADMAP.md §6.3`)

**Verdict: GO — Re-Plan Trigger #1 did NOT fire.**

Trigger #1 asks whether DigiKey v4 blocks required parametric or `/substitutions` queries on standard free-tier accounts or alters daily rate limits materially. Live verification confirms:

- **2-legged OAuth2 (`client_credentials`)** succeeds cleanly (HTTP `200`, `expires_in: 599`).
- **Category taxonomy (`GET /products/v4/search/categories`)** returns the full live tree (HTTP `200`, 50 root categories / 1,201 nodes / 1,060 leaves).
- **Keyword search + `FilterOptionsRequest` + `ParameterFilterRequest`** all succeed (HTTP `200`), including combining `UnitOfMeasure` (`ParameterId: 2049`, `Id: "10 µF"`) and `String` (`ParameterId: 16`, `Id: "39158"`) filters.
- **`/productdetails` and `/substitutions`** succeed (HTTP `200`) for exact DKPN and exact MPN identifiers on the standard account.
- **Daily rate limit** remains **`1,000` requests/day** (`x-ratelimit-limit: 1000`), decrementing by exactly 1 per Product Info v4 API call (`999 → 990`). OAuth2 token calls do **not** consume the 1,000/day API bucket.

No `SPEC.md` or `ROADMAP.md` re-plan is required. Proceed to **M1** incorporating the quirks documented in §6–§7 below.

---

## 2. Endpoints Tested & Request Budget (`12 / 12` Total HTTP Requests)

- **Pass 1 (`probe.py`):** 10 HTTP requests (1 OAuth2 token + 9 Product Info v4 calls).
- **Pass 2 (`ParameterFilterRequest` live verification after fixing `ValueFilter` → `ValueName`):** 2 HTTP requests (1 fresh OAuth2 token + 1 `POST /products/v4/search/keyword`).
- **Total HTTP requests:** **`12 / 12`** (`10 / 1,000` daily API quota consumed; `x-ratelimit-remaining: 990` at exit).

| # | Method | Path | Status | Latency | Raw Bytes | `x-ratelimit-limit` | `x-ratelimit-remaining` | Fixture |
|---:|---|---|---:|---:|---:|---:|---:|---|
| 1 | `POST` | `/v1/oauth2/token` | `200` | 143.9 ms | 160 B | *(absent)* | *(absent)* | `01_oauth2_token_meta.json` |
| 2 | `GET` | `/products/v4/search/categories` | `200` | 615.1 ms | 119,887 B | `1000` | `999` | `02_categories_summary.json` |
| 3 | `POST` | `/products/v4/search/keyword` (MLCC `10uF 0402`) | `200` | 1,805.6 ms | 68,928 B | `1000` | `998` | `03_keyword_mlcc_0402_10uf.json` |
| 4 | `POST` | `/products/v4/search/keyword` (MOSFET logic N-ch) | `200` | 1,905.2 ms | 83,853 B | `1000` | `997` | `05_keyword_mosfet_logic_nch.json` |
| 5 | `POST` | `/products/v4/search/keyword` (`TPS62840`) | `200` | 874.3 ms | 25,532 B | `1000` | `996` | `06_keyword_tps62840.json` |
| 6 | `GET` | `/products/v4/search/296-TPS62840YBGRTR-ND/productdetails` | `200` | 3,861.8 ms | 7,733 B | `1000` | `995` | `07_productdetails_tps62840.json` |
| 7 | `GET` | `/products/v4/search/296-TPS62840YBGRTR-ND/substitutions` | `200` | 483.9 ms | 1,041 B | `1000` | `994` | `08_substitutions_tps62840_dkpn.json` |
| 8 | `GET` | `/products/v4/search/TPS62840YBGR/substitutions` | `200` | 421.1 ms | 1,041 B | `1000` | `993` | `09_substitutions_tps62840_mpn.json` |
| 9 | `GET` | `/products/v4/search/490-GRM155R60J106ME05DTR-ND/productdetails` | `200` | 2,879.0 ms | 6,367 B | `1000` | `992` | `10_productdetails_mlcc.json` |
| 10 | `GET` | `/products/v4/search/TPS62840/substitutions` *(base MPN)* | `404` | 221.5 ms | 222 B | `1000` | `991` | `11_substitutions_tps62840_base_error.json` |
| 11 | `POST` | `/v1/oauth2/token` *(pass 2)* | `200` | 109.2 ms | 160 B | *(absent)* | *(absent)* | *(in `probe_summary.json`)* |
| 12 | `POST` | `/products/v4/search/keyword` (`ParameterFilterRequest`) | `200` | 1,464.1 ms | 37,439 B | `1000` | `990` | `04_keyword_mlcc_param_filter.json` |

---

## 3. Observed OAuth2 & Header Contract

### OAuth2 (`POST /v1/oauth2/token`)
- **Request:** `application/x-www-form-urlencoded` body with `client_id`, `client_secret`, `grant_type=client_credentials`.
- **Response keys:** `["access_token", "expires_in", "token_type"]` (no `refresh_token`, no `scope`).
- **Token metadata:** `token_type: "Bearer"`, `expires_in: 599` (~10 min TTL). M1 must cache tokens in memory (or ephemeral secure cache) and refresh proactively before expiry (e.g., at `expires_in - 60s`).
- **Token endpoint headers:** Does **not** return `x-ratelimit-*` headers; sets a cookie header (redacted and unused by API calls).

### Product Info v4 Request Headers (verified working)
- `Authorization: Bearer <token>`
- `X-DIGIKEY-Client-Id: <client_id>`
- `X-DIGIKEY-Locale-Site: US`
- `X-DIGIKEY-Locale-Language: en`
- `X-DIGIKEY-Locale-Currency: USD`
- `Accept: application/json`, `Content-Type: application/json`

All responses echoed `"SearchLocaleUsed": {"Site": "US", "Language": "en", "Currency": "USD"}`.

### Observed Rate-Limit & Caching Headers
| Header | Observed on 200/404 API calls? | Value(s) |
|---|---|---|
| `x-ratelimit-limit` | **Yes** | `"1000"` |
| `x-ratelimit-remaining` | **Yes** | `"999"` → `"990"` (exact -1 per call, including `404`) |
| `x-ratelimit-reset` | **No** | *(absent on 200 and 404)* |
| `x-burstlimit-*` | **No** | *(absent on 200 and 404)* |
| `retry-after` | **No** | *(absent on 200 and 404; presumably 429-only)* |
| `cache-control` | `GET` endpoints only | `"no-cache, no-store, max-age=0"` |
| `server` / `cf-cache-status` | **Yes** | `"cloudflare"` / `"DYNAMIC"` |
| `x-digikey-request-id` | **Yes** *(name noted, value redacted)* | *(correlation ID)* |

**M1 implication:** Do not assume `X-RateLimit-Reset` or `X-BurstLimit-*` exist on healthy responses. Persist `x-ratelimit-limit` and `x-ratelimit-remaining` after every call (including `4xx`), use UTC midnight fallback when `reset_at` is absent, and still parse `Retry-After` / `X-RateLimit-Reset` defensively on `429` responses.

---

## 4. Category Taxonomy Snapshot

`GET /products/v4/search/categories` returned **50** root categories, **1,201** total nodes, and **1,060** leaf nodes (119.9 KB raw JSON). Top-level `ProductCount: 50` actually counts the **root categories**, not total SKUs!

| Target Family | Category ID | Full Path | Live `ProductCount` |
|---|---:|---|---:|
| MLCCs (Ceramic Capacitors) | **`60`** | `Capacitors (3) > Ceramic Capacitors (60)` | 958,757 |
| MOSFETs (Single) | **`278`** | `Discrete Semiconductor Products (19) > Transistors (2045) > FETs, MOSFETs (2088) > Single FETs, MOSFETs (278)` | 48,109 |
| DC-DC Switching Regulators | **`739`** | `Integrated Circuits (ICs) (32) > Power Management (PMIC) (2025) > Voltage Regulators - DC DC Switching Regulators (739)` | 37,229 |
| LDO Regulators *(bonus)* | `699` | `... > Power Management (PMIC) (2025) > Voltage Regulators - Linear, Low Drop Out (LDO) Regulators (699)` | 67,421 |
| Linear + Switching *(bonus)* | `776` | `... > Power Management (PMIC) (2025) > Voltage Regulators - Linear + Switching (776)` | 1,505 |

Cache this entire tree locally with a 7-day TTL as planned in `SPEC.md §11.4`.

---

## 5. Observed JSON Shapes

### `POST /products/v4/search/keyword`
- Top-level keys: `AppliedParametricFiltersDto`, `ExactMatches` *(**omitted** on #12 when `ParameterFilterRequest` was used!)*, `FilterOptions`, `Products`, `ProductsCount`, `SearchLocaleUsed`.
- `FilterOptions` contains: `Manufacturers`, `Packaging`, `Status`, `Series` (each `{Id, Value, ProductCount}`), and `ParametricFilters` (each `{Category: {Id, Value}, ParameterId, ParameterName, ParameterType, FilterValues: [{ProductCount, ValueId, ValueName}]}`).
- **Note the field-name difference:** `FilterOptions.ParametricFilters[].FilterValues[]` uses **`ValueName`**, whereas `Product.Parameters[]` uses **`ParameterText`** / **`ValueText`**!
- `ParameterFilterRequest` syntax verified live:
  ```json
  {
    "CategoryFilter": { "Id": "60" },
    "ParameterFilters": [
      { "ParameterId": 2049, "FilterValues": [{ "Id": "10 µF" }] },
      { "ParameterId": 16, "FilterValues": [{ "Id": "39158" }] }
    ]
  }
  ```
  Narrowed `ProductsCount` from `45` (free-text keyword) to **`42`** (strict parametric match), dropping `10000 pF`, `0.1 µF`, and `"-"` package entries.

### `GET /products/v4/search/{productNumber}/productdetails`
- Outer envelope keys: **`AccountIdUsed`, `CustomerIdUsed`**, `Product`, `SearchLocaleUsed`.
  - **Security:** `AccountIdUsed` and `CustomerIdUsed` MUST be stripped/ignored before persisting or logging in M1.
- **`Product` key parity:** On `TPS62840YBGR`, `Product` in `KeywordSearch` and `ProductDetails` had **100% identical keys** (zero keys only in KW, zero keys only in PD). M1 can avoid burning a follow-up `/productdetails` call when a part was already returned by `KeywordSearch`!

### `GET /products/v4/search/{productNumber}/substitutions`
- Top-level keys: `ProductSubstitutes`, `ProductSubstitutesCount`, `SearchLocaleUsed`.
- Each item in `ProductSubstitutes[]`: `SubstituteType` (`"Similar"`), `ProductUrl`, `Description` (plain string, unlike `KeywordSearch`'s nested dict!), `Manufacturer` (`{Id, Name}`), `ManufacturerProductNumber`, `UnitPrice` (**string** `"1.17"`, not float!), `QuantityAvailable` *(optional — omitted on TR/DKR items!)*, `DigiKeyProductNumber`.
- **Identifier comparison:**
  - Exact DKPN (`296-TPS62840YBGRTR-ND`) → HTTP `200`, 3 rows.
  - Exact MPN (`TPS62840YBGR`) → HTTP `200`, **byte-for-byte identical** 3 rows.
  - Base/ambiguous MPN (`TPS62840`) → HTTP **`404`** RFC 7807 JSON (`"detail": "Requested Product TPS62840 Not Found"`).

### `ProductVariations[]` (Packaging, MOQ, Reel Fee, Pricing)
Observed live on `TPS62840YBGR` and `GRM155R60J106ME05D`/`J`:
- `PackageType.Id` / `Name`:
  - `1` = `"Tape & Reel (TR)"` (`MOQ: 3000` for TPS62840, `10000` for GRM155...D, `40000` for GRM155...J; `DigiReelFee: 0.0`)
  - `2` = `"Cut Tape (CT)"` (`MOQ: 1`, `DigiReelFee: 0.0`)
  - `243` = `"Digi-Reel®"` (`MOQ: 1`, **`DigiReelFee: 7.0`**)
  - `3` = `"Bulk"` — **NOT always loose MOQ=1!** Observed `NVMFS4C05NWFET1G` with `Bulk` at **`MOQ: 1500`**!
- `StandardPricing[]`: `{BreakQuantity, UnitPrice, TotalPrice}` (numeric JSON floats).
- `MyPricing`: redacted; treat as private/account-scoped.
- `MaxQuantityForDistribution`: uses `999999999` as an "unlimited" sentinel on some SKUs.
- `ManufacturerLeadWeeks`: encoded as a **string** (`"26"`, `"17"`).

---

## 6. Concrete `ParameterId` → SI Mapping Strategy for M1

DigiKey exposes **three** distinct `ParameterType` encodings in v4:
1. **`UnitOfMeasure`** — `ValueId` is the literal formatted string with Unicode unit (e.g., `"10 µF"` with U+00B5 `µ`, `"40 V"`). Parse directly via `epf`'s SI parser for range queries; preserve literal `ValueId` when sending `ParameterFilterRequest`.
2. **`CoupledUnitOfMeasure`** — `ValueId` is a literal coupled string (e.g., `"8.8 nC @ 10 V"`, `"423 pF @ 25 V"`). Split on `@` into `(value_json, conditions_json)`.
3. **`String`** — `ValueId` is an opaque integer-as-string (e.g., `"252155"` → `"6.3V"`), and **`ValueId: "1"` (`"-"`) universally denotes blank/N/A** (emit no `SpecClaim` → triggers `UNKNOWN_SPEC` cleanly!).

### Verified `ParameterId` Map (Category-Scoped)

| Family (Cat ID) | `ParameterId` | DigiKey `ParameterText` | `ParameterType` | `epf` `attr_key` / Target | Parsing / Condition Notes |
|---|---:|---|---|---|---|
| **MLCC (`60`)** | `2049` | `Capacitance` | `UnitOfMeasure` | `capacitance_f` | Literal `ValueId` (e.g., `"10 µF"`) |
| MLCC (`60`) | `3` | `Tolerance` | `String` | `tolerance_pct` | Strip `±`, `%` |
| MLCC (`60`) | `14` | `Voltage - Rated` | `String` | `voltage_rated_v` | Parse voltage |
| MLCC (`60`) | `17` | `Temperature Coefficient` | `String` | `dielectric` | `X5R`, `X6S`, `X7R`, `X7T`, etc. |
| MLCC (`60`) | `252` | `Operating Temperature` | `String` | `temp_min_c`, `temp_max_c` | Split `"~"` |
| MLCC (`60`) | `707` | `Ratings` | `String` | `aec_q_grade` | `"AEC-Q200"`, `"-"` → null |
| MLCC (`60`) | `16` | `Package / Case` | `String` | `package_code` | `"0402 (1005 Metric)"` → `0402_1005M` |
| MLCC (`60`) | `46` | `Size / Dimension` | `String` | `length_m`, `width_m` | Extract metric `(1.00mm x 0.50mm)` |
| MLCC (`60`) | `1500` | `Height - Seated (Max)` | `String` | `max_height_m` *(primary)* | Often `"-"` (`42/45` MLCCs!) |
| MLCC (`60`) | `1501` | `Thickness (Max)` | `String` | `max_height_m` *(fallback)* | Extract metric `(0.70mm)` — populated on `44/45`! |
| **MOSFET (`278`)** | `606` | `FET Type` | `String` | `polarity` | `"N-Channel"` → `N` |
| MOSFET (`278`) | `2068` | `Drain to Source Voltage (Vdss)` | `UnitOfMeasure` | `v_ds_max_v` | Literal `ValueId` (e.g., `"40 V"`) |
| MOSFET (`278`) | `608` | `Current - Continuous Drain (Id) @ 25°C` | `String` | `i_d_cont_a` | May hold dual `(Ta), (Tc)` values! |
| MOSFET (`278`) | `1993` | `Drive Voltage (Max Rds On, Min Rds On)` | `String` | *(hint only)* | Comma list, e.g., `"2.5V, 4.5V"`; none had `1.8V` |
| MOSFET (`278`) | `612` | `Rds On (Max) @ Id, Vgs` | `String` | `rds_on_ohm` | Single condition point only; parse `@ Id, Vgs` defensively |
| MOSFET (`278`) | `1236` | `Vgs(th) (Max) @ Id` | `String` | `v_gs_th_v` | `@ Id` condition |
| MOSFET (`278`) | `2262` | `Gate Charge (Qg) (Max) @ Vgs` | `CoupledUnitOfMeasure` | `q_g_c` | `@ Vgs` condition |
| MOSFET (`278`) | `1994` | `Vgs (Max)` | `String` | `v_gs_max_v` | Strip `±` |
| MOSFET (`278`) | `2263` | `Input Capacitance (Ciss) (Max) @ Vds` | `CoupledUnitOfMeasure` | `c_iss_f` | `@ Vds` condition |
| MOSFET (`278`) | `959` | `FET Feature` | `String` | *(hint / tag)* | Often `"-"` even on logic-level FETs! |
| MOSFET (`278`) | `252` | `Operating Temperature` | `String` | `temp_min_c`, `temp_max_c` | May append `(TJ)` |
| **DC-DC (`739`)** | `1098` | `Topology` | `String` | `topology` | `"Buck"`, etc. |
| DC-DC (`739`) | `87` | `Number of Outputs` | `String` | `rail_count` | Integer |
| DC-DC (`739`) | `1471` | `Voltage - Input (Min)` | `String` | `v_in_min_v` | Parse voltage |
| DC-DC (`739`) | `573` | `Voltage - Input (Max)` | `String` | `v_in_max_v` | Parse voltage |
| DC-DC (`739`) | `1779` | `Voltage - Output (Min/Fixed)` | `String` | `v_out_min_v` | Parse voltage |
| DC-DC (`739`) | `1429` | `Voltage - Output (Max)` | `String` | `v_out_max_v` | Parse voltage |
| DC-DC (`739`) | `129` | `Current - Output` | `String` | `i_out_max_a` | Parse current |
| DC-DC (`739`) | `384` | `Frequency - Switching` | `String` | `f_sw_hz` | Parse frequency |
| DC-DC (`739`) | `16` / `1291` | `Package / Case` / `Supplier Device Package` | `String` | `package_code` | Preserve both for package disambiguation |

---

## 7. Quirks & Gotchas Discovered (Must Handle in M1)

1. **Missing MOSFET `Rds(on) @ 1.8V`:** Zero of the 10 returned logic-level N-ch MOSFETs listed `1.8V` in `Drive Voltage` (`1993`) or `Rds On` (`612`). This empirically validates `epf`'s three-valued `UNKNOWN_SPEC` + datasheet-enrichment design (`SPEC.md §5.5`).
2. **Malformed DigiKey value strings:** Live MOSFET filter `ParameterId: 612`, `ValueId: "726739"` literally reads **`"11mOhm @ 35A, 10"`** (missing trailing `V`!). Parsers must degrade gracefully (`UNKNOWN_SPEC` + warning) rather than raise.
3. **MLCC Z-height lives in `1501` (`Thickness (Max)`), not `1500` (`Height - Seated (Max)`):** `42/45` MLCCs had `"-"` for `1500` and a real metric thickness in `1501`.
4. **Missing PMIC `I_q` & `R_theta_ja`:** `TPS62840` (famous for its `60 nA` quiescent current) exposes **no `I_q`**, no `R_theta_ja`, and no Z-height parameter in DigiKey v4.
5. **`/substitutions` returns duplicate MPNs across packaging SKUs:** All 3 rows returned for `TPS62840YBGR` were the single substitute **`RT5707AWSC`** repeated for `TR`, `CT`, and `DKR`, with `QuantityAvailable` omitted on `TR`/`DKR` and `UnitPrice` returned as a **string** (`"1.17"`). Deduplicate by `(mfr_norm, mpn_norm)`.
6. **`/substitutions` rejects base/ambiguous MPNs with HTTP `404`:** Querying `TPS62840` returned RFC 7807 `404`. Always resolve to an exact orderable MPN or DKPN before calling `/substitutions` (and negative-cache `404` misses for 24h!).
7. **`AppliedParametricFiltersDto` returned `[]`** even when `ParameterFilterRequest` actively filtered the result set (`45 → 42`, facet counts collapsed to `1`). Track applied filters client-side; do not rely on DigiKey echoing them.
8. **`ExactMatches` is omitted entirely** (not `[]`) in some `KeywordSearch` responses (observed in #12). Default with `.get("ExactMatches", [])`.
9. **Do NOT trust DigiKey's `BaseProductNumber` as `epf`'s `base_electrical_key` on passives:** For `GRM155R60J106ME05D`, DigiKey returns `BaseProductNumber.Name = "GRM155R60J"` (a whole capacitance/thickness family!), whereas `GRM155R60J106ME05D` (`0.70 mm`, 10k TR) and `GRM155R60J106ME15D` (`0.65 mm`, 10k TR) are mechanically distinct.
10. **Categories `ProductCount` equals root count (`50`)**, not total catalog items; ignore it for UI stats or sum leaves.
11. **`AccountIdUsed`, `CustomerIdUsed`, `MyPricing`** appear on responses — always strip/exclude from shared caches, fixtures, and logs.
12. **Unicode micro sign (`µ`, U+00B5)** appears verbatim inside `UnitOfMeasure` `ValueId` strings (e.g., `"10 µF"`). Do not normalize away `µ` when passing cached `ValueId`s back to `ParameterFilterRequest`!

---

## 8. Security & Leak-Scan Status

- Credentials were read exclusively at runtime from `dev-pass` (`projects/electronics-part-finder/digikey/client-id`, `projects/electronics-part-finder/digikey/client-secret`).
- All saved JSON artifacts redact `access_token`, `MyPricing`, `AccountIdUsed`, `CustomerIdUsed`, cookies, `x-digikey-request-id`, and UUID/email/bearer/JWT patterns.
- Fixture directory total size: **`136,792 B` (`133.6 KiB`)** across 12 JSON files.
- Automated leak scan (`uv run --python 3.12 python spikes/s1_digikey/leak_scan.py`): run after final edits (checks exact runtime `client-id`/`client-secret` values + JWT/bearer/UUID/email/auth-header patterns across `spikes/s1_digikey/` and `tests/fixtures/spikes/digikey/`).
