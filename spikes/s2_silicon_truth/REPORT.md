# Spike S2 Report — Datasheet Quote-Verification & BSDL/IBIS/Pinmux Parser Benchmark

- **Date:** 2026-12-20
- **Branch:** `t3/silicon-truth-benchmark` (base `main @ 53e60ac`)
- **Runtime:** Python 3.12 (`uv run`), `pymupdf 2.3`, `pdfplumber 0.11.11`, `ecdtools 0.7.0`
- **Repro script:** [benchmark.py](benchmark.py) | **Raw metrics:** [results.json](results.json) | **Manifest & fixtures:** [tests/fixtures/spikes/silicon_truth/](../../tests/fixtures/spikes/silicon_truth/)

---

## Executive Summary & Re-Plan Trigger #2 Verdict

> **Re-Plan Trigger #2 Verdict: `NO-GO` (Do NOT pull `Docling` earlier than `M7b`).**
>
> Trigger criterion ([ROADMAP.md §6.3](../../docs/ROADMAP.md#63-re-plan-triggers)): *"`< 90%` deterministic quote-verification accuracy on clean digital semiconductor PDFs."*
>
> - **`PyMuPDF` + M2a normalization** achieves **`27/30` (`90.0%`)** across *all* quotes including a vendor PDF with broken font CMaps, and **`26/26` (`100.0%`)** across all 6 clean-font PDFs (and **`27/27` (`100.0%`)** across every quote whose target glyphs have a valid `ToUnicode` CMap).
> - All 3 misses (`Q23`, `Q24`, `Q26`) occur in a single PDF (`ntd18n06l-d.pdf`, onsemi Acrobat Distiller 24.0, July 2024 Rev. 9) whose embedded Symbol font emits raw control bytes (`\x02` for both `Ω` and `≤`, `\x04` for `θ`) in `PyMuPDF` and `(cid:2)` / `(cid:4)` in `pdfplumber`. **A layout parser like `Docling` cannot recover missing `ToUnicode` CMap glyphs via text extraction alone**; M2a should instead detect corrupted CMap bytes (`CORRUPTED_PDF_CMAP`) and route those claims to high-DPI PNG visual verification (`datasheet slice --dpi 200`).
> - **`pdfplumber` must NOT be used for quote verification or full-document indexing:** it achieved only **`15/30` (`50.0%`)** overall (`14/26 = 53.8%` clean-font) due to horizontal Y-coordinate column interleaving, and was **`26.6×` slower** (`22,962.0 ms` vs. `862.9 ms` across 315 pages). Conversely, **`pdfplumber.extract_tables()`** is **`1.4–7.1×` faster** than `PyMuPDF.find_tables()` on dense single-page tables and should remain targeted to table slicing (with `PyMuPDF.find_tables()` fallback on fragmented borderless tables).

---

## 1. Source Manifest

Raw vendor PDFs and full machine-readable files were downloaded strictly into `/tmp/epf-spike-s2/` (deleted after recording hashes and running benchmarks; never committed to git).

| File | Type | Vendor & Part | Bytes | Pages | SHA-256 | Source URL |
|---|---|---|---:|---:|---|---|
| `tps62840.pdf` | `pdf` | Texas Instruments (TPS62840) | 3,178,504 | 45 | `b715ae80beb8f08b5c4a417537c5f52e01ad0a52f3791c240146b72fec5f3214` | https://www.ti.com/lit/ds/symlink/tps62840.pdf |
| `tpd4e05u06.pdf` | `pdf` | Texas Instruments (TPD4E05U06) | 2,800,803 | 39 | `798ab5d3cf58d18abb1de446de304b402e794f10dbdba0d04bc40ea256002df8` | https://www.ti.com/lit/ds/symlink/tpd4e05u06.pdf |
| `tmp102.pdf` | `pdf` | Texas Instruments (TMP102) | 1,151,760 | 33 | `c9da6620ef95f75ce94372f670a84d168e05922dd32cebfaa6517083f15ebfaf` | https://www.ti.com/lit/ds/symlink/tmp102.pdf |
| `tlv320aic3104.pdf` | `pdf` | Texas Instruments (TLV320AIC3104) | 3,189,462 | 103 | `17ce38b2b2b35e44fedaad6c44fcb9c2133722dccfd5ef80e9ec2e3b8f281e9a` | https://www.ti.com/lit/ds/symlink/tlv320aic3104.pdf |
| `lis2dw12.pdf` | `pdf` | STMicroelectronics (LIS2DW12) | 3,215,600 | 65 | `5208623aa91c63a33be0e930518c20f5210c4eb76932350f35369687ae1d0dd5` | https://www.st.com/resource/en/datasheet/lis2dw12.pdf |
| `ntd18n06l-d.pdf` | `pdf` | onsemi (NTD18N06L) | 317,959 | 9 | `173e3fe90b5f17d37838ab070d5af4754489ac7866e56981cee07e61759bcb37` | https://www.onsemi.com/pdf/datasheet/ntd18n06l-d.pdf |
| `KEM_C1006_X5R_SMD.pdf` | `pdf` | KEMET / Yageo Group (C1006_X5R) | 2,797,980 | 21 | `9847c2d168995a12120b7d3c0c9b94a0f85d4ca669bc47618949ca87ec103b76` | https://content.kemet.com/datasheets/KEM_C1006_X5R_SMD.pdf |
| `STM32G431_441_UFBGA64.bsd` | `bsdl` | STMicroelectronics (STM32G431/441 UFBGA64) | 26,285 | — | `80b0e37ac82670c307225e57233539d2cd435e0c8586c7a775a7049e17dd9fdf` | https://raw.githubusercontent.com/chriesibaum/cb_bsdl_db/main/bsdl_file_db/stm32g4_bsdl/STM32G431_441_UFBGA64.bsd |
| `lae5um25fcsfbga285.bsm` | `bsdl` | Lattice Semiconductor (LAE5UM-25F csFBGA285) | 41,151 | — | `d0f9d9402ec7bb931fefa41246b8d9d853f918e4964af763fe83024e6722aaf7` | https://raw.githubusercontent.com/opengateware-labs/BSDL/main/Lattice/ECP5/lae5um25fcsfbga285.bsm |
| `90cr288.ibs` | `ibis` | TI / National Semiconductor (DS90CR288MTD) | 24,253 | — | `23f4a084908be887ad7067c6ef1531cae70be8be08611ced75530ac3e089575a` | https://www.ti.com/lit/mo/snlm039/snlm039.zip (contains `90cr288.ibs`) |
| `diff_pecl_term.ibs` | `ibis` | IBIS Open Forum sample (DIFF_PECL_TERM) | 6,084 | — | `78561960f90673d0ba9d07971b1c7b05a2b216b36fefc586a64bf7bd31fa6278` | https://raw.githubusercontent.com/russdill/pybis/master/samples/diff_pecl_term.ibs |
| `sample2.ibs` | `ibis` | IBIS Open Forum sample (XYZ123) | 161,443 | — | `054751b13840cdf922f65d5185bb21a4661c87ac4bba3f9c9438cc1237f6dc6e` | https://raw.githubusercontent.com/russdill/pybis/master/samples/sample2.ibs |
| `STM32G031Fx.xml` | `pinmux_xml` | STMicroelectronics (STM32G031F(4-6-8)Px) | 13,339 | — | `73990654d1843ac7764948675638723faca06f0742f651a2ce0516723ec316b2` | https://raw.githubusercontent.com/STMicroelectronics/STM32_open_pin_data/master/mcu/STM32G031F(4-6-8)Px.xml |
| `STM32F405RGTx.xml` | `pinmux_xml` | STMicroelectronics (STM32F405RGTx) | 23,077 | — | `3e965c28403876ea586deaf403f5cff069bb127341913fadb58985ddc135b6d3` | https://raw.githubusercontent.com/STMicroelectronics/STM32_open_pin_data/master/mcu/STM32F405RGTx.xml |

**PDF producers covered (4 distinct generators):** `iText 2.1.7 by 1T3XT` (4 TI PDFs), `Antenna House PDF Output Library 7.2.1732` (ST), `Acrobat Distiller 24.0 (Windows)` (onsemi), and `Adobe PDF Library 18.0` (KEMET/Yageo).

**Blocked / unavailable URLs encountered (no anti-bot bypass attempted):**
- `https://assets.nexperia.com/documents/data-sheet/BSS138BK.pdf` → HTTP `403` (switched to onsemi `NTD18N06L`).
- `https://product.tdk.com/system/files/dam/doc/product/capacitor/ceramic/mlcc/catalog/mlcc_commercial_general_en.pdf` → HTTP `403` AkamaiGHost (switched to KEMET/Yageo `C1006_X5R`).
- `https://www.murata.com/en-us/api/pdfdownloadapi?cate=&partno=GRM155R60J106ME15%23` → HTTP `301` to HTML PIM print view (not a raw PDF).
- `https://search.murata.co.jp/Ceramy/image/img/A01X/G101/ENG/GRM155R60J106ME15-01.pdf` → HTTP `404`.
- `https://www.yageo.com/upload/media/product/productsearch/datasheet/mlcc/UPY-GPHC_X5R_4V-to-50V_26.pdf` → HTTP `301` → `yageogroup.com` `404`.

---

## 2. `PyMuPDF` vs. `pdfplumber` Benchmark

### 2.1 Deterministic Quote-Verification Pass Rate (30 Real Quotes)

30 ground-truth quotes spanning all 7 PDFs (features, absolute maximum ratings, electrical characteristics, pinout tables, thermal tables, mechanical dimensions, and footnotes) — including mixed Unicode micro/mu/PUA glyphs, Ohm/Omega signs, Celsius ligatures, en/em/minus dashes, Latin `f`-with-hook, wrapped table cells, hyphenated line wraps, and corrupted CMap glyphs.

| Engine | Raw Exact (`n=30`) | Whitespace Norm (`n=30`) | M2a Norm (`n=30`, all) | M2a + Punct (`n=30`) | Clean-Font PDFs (`n=26`) | Non-Corrupted Glyphs (`n=27`) |
|---|---:|---:|---:|---:|---:|---:|
| **`PyMuPDF 2.3`** | `11/30` (36.7%) | `17/30` (56.7%) | **`27/30` (90.0%)** | `27/30` (90.0%) | **`26/26` (100.0%)** | **`27/27` (100.0%)** |
| **`pdfplumber 0.11.11`** | `9/30` (30.0%) | `9/30` (30.0%) | `15/30` (50.0%) | `15/30` (50.0%) | `14/26` (53.8%) | `15/27` (55.6%) |
| **Union (`PyMuPDF OR pdfplumber`)** | — | — | `27/30` (90.0%) | — | `26/26` (100.0%) | `27/27` (100.0%) |

*Note on `ntd18n06l-d.pdf` (`Q23`–`Q26`):* `Q25` (`±15 Vdc`) passed because `±` and `−` had valid CMap entries; `Q23` (`10 MΩ`), `Q24` (`RθJA 100`), and `Q26` (`65 mΩ`) failed in **both** engines because onsemi's embedded Symbol font omits `ToUnicode` CMap entries for `Ω` (`\x02` / `(cid:2)`), `µ` (`\x03` / `(cid:3)`), and `θ` (`\x04` / `(cid:4)`).

**Why `pdfplumber.extract_text()` dropped 12 clean-font quotes:**
- **`reading_order_or_column_interleave` (7 quotes: `Q02`, `Q03`, `Q04`, `Q05`, `Q12`, `Q14`, `Q22`):** Default horizontal sweep merges adjacent multi-column cells/prose lines sharing a Y coordinate (e.g., `"Thermal Resistance °C/W this data sheet.."` in `ntd18n06l-d.pdf` p1).
- **Partial token / glyph split (5 quotes: `Q01`, `Q09`, `Q10`, `Q13`, `Q17`):** Spacing differences around table cell boundaries, superscripts, and hyphenated wraps broke contiguous substring checks.

### 2.2 Full-Document Text Extraction Latency (315 Pages Total)

| PDF | Pages | `PyMuPDF` Total (ms) | `PyMuPDF` ms/page | `pdfplumber` Total (ms) | `pdfplumber` ms/page | Speedup Ratio |
|---|---:|---:|---:|---:|---:|---:|
| `tps62840.pdf` | 45 | 165.1 | 3.67 | 4,630.0 | 102.89 | 28.0× |
| `tpd4e05u06.pdf` | 39 | 113.0 | 2.90 | 4,149.7 | 106.40 | 36.7× |
| `tmp102.pdf` | 33 | 92.1 | 2.79 | 2,389.6 | 72.41 | 26.0× |
| `tlv320aic3104.pdf` | 103 | 279.8 | 2.72 | 6,287.8 | 61.05 | 22.5× |
| `lis2dw12.pdf` | 65 | 134.0 | 2.06 | 3,710.5 | 57.08 | 27.7× |
| `ntd18n06l-d.pdf` | 9 | 23.9 | 2.65 | 440.9 | 48.99 | 18.5× |
| `KEM_C1006_X5R_SMD.pdf` | 21 | 55.0 | 2.62 | 1,353.5 | 64.45 | 24.6× |
| **Total / Avg** | **315** | **862.9** | **2.74** | **22,962.0** | **72.90** | **26.6×** |

### 2.3 Table Extraction Latency & Structural Fidelity (4 Dense Tables)

| Table (PDF, Page) | `PyMuPDF.find_tables()` | `pdfplumber.extract_tables()` | Observations |
|---|---|---|---|
| `tps62840.pdf` p7 (Electrical Characteristics, horizontal rules) | `324.7 ms` — 1 table, 22 rows, cols `[7]`, 37.7% empty | **`64.8 ms`** — 1 table, 22 rows, cols `[7]`, 37.7% empty | Identical grid; `pdfplumber` is **5.0× faster**. |
| `tlv320aic3104.pdf` p5 (Pin Functions, 32-pin QFN) | `258.5 ms` — 1 table, 25 rows, cols `[4]`, 3.0% empty | **`108.7 ms`** — 1 table, 25 rows, cols `[4]`, 3.0% empty | Identical grid; `pdfplumber` is **2.4× faster**. |
| `lis2dw12.pdf` p4 (Pin description, 12-pin LGA, merged cells) | `92.0 ms` — **1 table, 13 rows, cols `[3]`, 0.0% empty** | `67.5 ms` — 2 tables, 15 rows, cols `[3]`, 11.1% empty | `PyMuPDF` kept merged cells intact; `pdfplumber` split into 2 tables. |
| `ntd18n06l-d.pdf` p2 (Electrical Characteristics, onsemi) | `472.6 ms` — **2 tables, 34 rows, cols `[3, 6]`** | `66.7 ms` — 8 tables, 27 rows, cols `[3, 6, 7]` | `pdfplumber` **7.1× faster** but severely fragmented borderless sections. |

**Takeaway for M2a:** Run `PyMuPDF` for indexing/FTS5/quote-verification/PNG rendering. Run `pdfplumber.extract_tables()` on targeted sliced pages for speed, falling back to `PyMuPDF.find_tables()` when `pdfplumber` returns `> 3` fragmented single-row/sub-tables or mismatched column counts.

---

## 3. Exact Normalization Algorithm Specification for M2a

Real semiconductor PDFs contain far more Unicode inconsistency than naive specs anticipate:
- **Mixed codepoints inside the *same* PDF:** `tps62840.pdf` mixes `µ` (`U+00B5`) and `μ` (`U+03BC`), plus `Ω` (`U+03A9`) and `Ω` (`U+2126`) **on the same page** (p6).
- **Single-codepoint Celsius ligature:** `tpd4e05u06.pdf` p6 uses `℃` (`U+2103`).
- **Latin `f`-with-hook for frequency:** `tpd4e05u06.pdf` p7 uses `ƒ` (`U+0192`) in `ƒ = 1 MHz`.
- **Windows Symbol font PUA bytes:** `tmp102.pdf` contains `U+F06D` (`µ`) and `U+F0B0` (`°`).
- **Missing `ToUnicode` CMap:** 5 of 7 PDFs (`tps62840`, `tpd4e05u06`, `tmp102`, `tlv320aic3104`, `ntd18n06l-d`) contain ASCII control bytes `U+0001`–`U+001D` somewhere in the document.
- **Merged footnote superscripts:** `KEM_C1006_X5R_SMD.pdf` p3 glues footnote digits onto headers (`3Dissipation Factor`, `4Insulation Resistance`).

### Canonical `normalize_for_quote_match(text: str) -> str`

1. Strip zero-width & soft-hyphen codepoints: `[\u200b\u200c\u200d\ufeff\u00ad]` → `""`.
2. Normalize line endings (`\r\n` / `\r` → `\n`).
3. Repair wrapped slashes and hyphenated line breaks **before** collapsing newlines:
   - `/\s*\n\s*/` → `"/"` (fixes `ANSI/ESDA/\nJEDEC`).
   - `(?<=[A-Za-z0-9/])-\s*\n\s*(?=[A-Za-z0-9])` → `"-"` (fixes `JESD22-\nC101` while preserving numeric/part-number hyphens).
4. Apply explicit EE character map (`CHAR_MAP`):
   - `\u00b5`, `\u03bc`, `\uf06d` → `"u"`
   - `\u2126`, `\u03a9` → `"ohm"`
   - `\u2103` → `"\u00b0C"`
   - `\uf0b0` → `"\u00b0"`
   - `\u0192` → `"f"`
   - `\u2010`, `\u2011`, `\u2012`, `\u2013`, `\u2014`, `\u2212` → `"-"`
   - `\u2018`, `\u2019` → `"'"`; `\u201c`, `\u201d` → `'"'`
   - `\u00a0` → `" "`
5. Apply `unicodedata.normalize("NFKC", s)` (folds ligatures, fullwidth chars, superscripts/subscripts).
6. Re-apply `CHAR_MAP` once (catches any glyph canonicalized by NFKC).
7. Collapse `\s+` → `" "`, `.strip().lower()`.

### Corrupted-CMap Safety Guard (Mandatory in M2a)
Never loosen quote matching to ignore missing bytes (that would weaken anti-hallucination guarantees). Instead, when `normalize_for_quote_match(quote)` fails on `page_text`:
1. Scan `page_text` for `(?:\(cid:\d+\)|[\x00-\x08\x0b\x0c\x0e-\x1f])`.
2. If present **and** `>= 50%` of the quote's `>= 3`-char tokens appear on the page, emit warning code `CORRUPTED_PDF_CMAP`, keep claim at `datasheet_llm_unverified`, and include an `enrich_hint` pointing to `epf datasheet slice <mpn> --pages <p> --dpi 200` for visual/human sign-off.

---

## 4. BSDL / IBIS / Pinmux Parser Evaluation & M2b Recommendation

### 4.1 Third-Party PyPI Library Traps Found

| Package | PyPI Status | Python 3.12 Result | Verdict |
|---|---|---|---|
| **`bsdl-parser`** (`0.1.1`, Nov 2020) | Abandoned; depends on `grako` | **HARD CRASH:** `ImportError: cannot import name 'Mapping' from 'collections'` in `grako/grammars.py:8` (removed in Python 3.10) | **REJECT** |
| **`pybis`** (`1.37.5`) | **Name collision!** Actually `openBIS` (Jupyter biotech client), NOT `russdill/pybis` | Wrong library entirely | **DO NOT INSTALL** |
| **`russdill/pybis`** (GitHub-only) | Not on PyPI; requires `pyparsing` + `numpy` | Parses `diff_pecl_term.ibs` & `sample2.ibs`, **CRASHES on real TI `90cr288.ibs`** (`Exception: Index values not monotonic` at line 477 inside `GND Clamp`) | **REJECT** |
| **`ecdtools`** (`0.7.0`, July 2026) | Maintained; single tiny dep (`textparser>=0.18.0`) | **PASSES 3/3 `.ibs` files** (including `[Diff_pin]`, `[Diff_Pin]`, `[Diff Pin]`, RLC extraction, zero orphan diff refs) | **ADOPT for IBIS** |

### 4.2 Parser Validation Results on Real Vendor Files

| Format | File | Parser | Pins / Balls | Key Validation Checks | Latency |
|---|---|---|---:|---|---:|
| BSDL (`.bsd`) | `STM32G431_441_UFBGA64.bsd` | Custom IEEE 1149.1 parser | `64` / `64` balls (`58` ports) | `dups=0`, `unmatched=[]`, CRLF handled, `DESIGN_WARNING` captured | `1.67 ms` |
| BSDL (`.bsm`) | `lae5um25fcsfbga285.bsm` | Custom IEEE 1149.1 parser | `285` / `285` balls (`155` ports) | `dups=0`, `unmatched=[]`, inline `--secfnc` comments stripped | `2.14 ms` |
| IBIS (`.ibs`) | `90cr288.ibs` (DS90CR288MTD) | `ecdtools.ibis` `0.7.0` | `56` pins (`56` w/ RLC) | Keyword `[Diff_pin]`, `5` diff pairs, `orphans=[]` | `3.97 ms` |
| IBIS (`.ibs`) | `diff_pecl_term.ibs` | `ecdtools.ibis` `0.7.0` | `6` pins | Keyword `[Diff_Pin]`, `2` diff pairs, `orphans=[]` | `1.04 ms` |
| IBIS (`.ibs`) | `sample2.ibs` | `ecdtools.ibis` `0.7.0` | `63` pins | Keyword `[Diff Pin]`, `3` diff pairs, `orphans=[]` | `19.97 ms` |
| Pinmux XML | `STM32G031Fx.xml` (TSSOP20) | stdlib `xml.etree.ElementTree` | `20` physical (`31` raw XML rows) | `xmlns="http://dummy.com"` handled; `7` shared-bonded positions merged; `196` signals | `0.59 ms` |
| Pinmux XML | `STM32F405RGTx.xml` (LQFP64) | stdlib `xml.etree.ElementTree` | `64` physical (`64` raw XML rows) | `xmlns="http://dummy.com"` handled; `0` shared; `315` signals | `0.75 ms` |

### 4.3 Concrete Dialect Quirks Caught (Must Handle in M2b)

1. **IBIS `[Diff Pin]` keyword spelling drift:** Real vendor files use `[Diff_pin]` (TI/National `90cr288.ibs`), `[Diff_Pin]` (`diff_pecl_term.ibs`), and `[Diff Pin]` (`sample2.ibs`). `ecdtools.ibis` handles all three; any custom validator must match `\[diff[_ ]pin\]` case-insensitively.
2. **BSDL nested parens inside `port (...)`:** Declarations such as `GND : linkage bit_vector (1 to 83);` break naive `port\((.*?)\);` regexes. Use **balanced-parenthesis scanning**.
3. **BSDL multi-ball `PIN_MAP_STRING` tuples:** Entries such as `"VDD : (A1, H1, A8, H8),"` silently drop balls if you split on `,` before matching `PORT : (\([^)]*\)|[A-Za-z0-9_]+)`. (In our first spike draft, that bug dropped 6 balls on STM32G4 UFBGA64 and 130 balls on Lattice ECP5!)
4. **BSDL inline VHDL comments & `.bsm` extension:** Lattice ECP5 files use `.bsm` and interleave `--secfnc ...` comments *between* concatenated `"..." &` string fragments. Strip comments outside quoted strings before joining literals.
5. **BSDL `DESIGN_WARNING` attribute:** STMicroelectronics BSDL files carry boot/strap warnings (e.g., *"Keep the PG10 pin low..."*) that map cleanly into `PinMap` / `errata_notes`.
6. **STM32 XML namespace & multi-bonded pads:** `STM32_open_pin_data` XML uses `xmlns="http://dummy.com"` (naive `findall("Pin")` returns `[]`), and small packages like `STM32G031F(4-6-8)Px` (TSSOP20) emit **31 `<Pin>` elements for 20 physical pins** (e.g., pins `15` and `20` each bond 4 internal die pads; pins `16`/`17` are remap pairs `PA11 [PA9]` / `PA9 [PA11]`). Grouping by `Position` is mandatory to satisfy [SPEC.md §5.3](../../docs/SPEC.md#53-deterministic-anti-hallucination-guard-spec-put--pinmap-put)'s unique `pin_number` invariant.

### 4.4 Recommended M2b Stack
- **BSDL (`.bsd`, `.bsdl`, `.bsm`):** Ship a compact (`~150 LOC`), zero-dependency, pure-Python IEEE 1149.1 parser inside `epf.silicon_truth.bsdl` (balanced-paren `port`, quote-safe comment stripping, tuple-aware `PIN_MAP_STRING`, `DESIGN_WARNING` extraction).
- **IBIS (`.ibs`):** Depend on **`ecdtools>=0.7.0`** (tiny pure-Python dep `textparser>=0.18.0`). Add a safety fallback notice if a vendor `.ibs` triggers syntax errors in unrelated waveform/clamp sections.
- **Vendor Pinmux XML/CSV:** Use stdlib **`xml.etree.ElementTree`** (with dynamic namespace extraction + `Position`-grouped bonded-pad aggregation for STM32 CubeMX XML) and stdlib **`csv`** (dialect sniffing + header-alias mapping for TI SysConfig / generic pinmux CSV exports).

---

## 5. Loose Ends & Risks for Follow-Up

- **No public TI/Espressif pinmux CSV tested in this spike** (public GitHub repos returned mostly `.h`/`.board` formats; STM32 CubeMX XML was validated thoroughly). Add 1 real TI SysConfig or vendor pinmux CSV fixture during M2b implementation.
- **`PyMuPDF` `2.3` wheel pulled `onnxruntime` transitively** (21.5 MiB download) in this environment; verify exact dependency footprint when pinning `pymupdf` in `pyproject.toml` during M2a (or pin `pymupdf` / check `pymupdf-layout` split).
- **`SPEC.md §3.1` & `§7.3`** still mention `bsdl-parser / pybis` as candidates; update those doc references in a follow-up PR to `ecdtools` + native IEEE 1149.1 BSDL parser (note: `docs/` was off-limits for this spike worker).
