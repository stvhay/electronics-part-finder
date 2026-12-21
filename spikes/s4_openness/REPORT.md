# Spike S4 Report — Upstream Mainline Driver & `linux-firmware/WHENCE` Indexer Sizing

> **Verdict on Re-Plan Trigger #3:** **GO** — Compiled SQLite is **12.26 MB** (extrapolated full Linux `drivers/` + `sound/`: **27.90 MB**, well under the **50 MB** target and **~9× below** the **250 MB** trigger). FTS5 lookup latency is **0.064 ms median / 0.098 ms P95 / 0.139 ms max** (**~200× faster** than the **20 ms** target and **~1,000× faster** than the **100 ms** trigger).  
> **Probe Script:** [indexer_probe.py](indexer_probe.py) (`uv run --python 3.12 --with pyyaml`)  
> **Golden Fixture:** [golden_sample.json](../../tests/fixtures/spikes/openness/golden_sample.json) (**19,861 bytes**, `< 50 KB`)  
> **Scratch Directory:** `/tmp/epf-spike-s4/` (all shallow/sparse clones and SQLite DB built strictly outside git and cleaned up after measurement).

---

## 1. Upstream Repositories, Commit SHAs, Sync Times & Footprint

All git repositories were fetched with `--depth 1 --filter=blob:none --sparse --no-checkout`, followed by `git sparse-checkout set` and `git checkout`. `coreboot` was checked via GitHub REST API (no clone).

| Repo | URL | Pinned Commit SHA | Sparse Subtrees Checked Out | Sync Time (clone / sparse / checkout = total) | Disk Size (`du`) | Files Scanned | Rows Indexed | Index Time |
|---|---|---|---|---:|---:|---:|---:|---:|
| **`torvalds/linux`** | `https://github.com/torvalds/linux.git` | `87b69755cfd30f028f8f8822a7f1ea88036f7d88` | `Documentation/devicetree/bindings/`, `drivers/media/i2c/`, `drivers/gpu/drm/panel/`, `drivers/mfd/`, `drivers/regulator/`, `drivers/input/touchscreen/`, `drivers/net/wireless/`, `sound/soc/codecs/` | 0.816s / 0.014s / 4.292s = **5.122s** | **182.06 MiB** (`190,906,368 B`; `.git` = `41.71 MiB`) | 8,482 | 33,236 | 2.389s |
| **`libcamera`** | `https://git.libcamera.org/libcamera/libcamera.git` | `9b18b4427c28a51ceb895f92847adc5f60cfbdfd` | `src/libcamera/sensor/`, `src/libcamera/pipeline/`, `src/ipa/` | 2.418s / 0.015s / 2.279s = **4.712s** | **9.45 MiB** (`9,912,320 B`; `.git` = `1.65 MiB`) | 33 | 72 | 0.016s |
| **`linux-firmware`** | `https://gitlab.com/kernel-firmware/linux-firmware.git` | `8ac1360fee2a2144c9ece5a629fc868562ac5985` | `--no-cone /WHENCE` only (`545,812 B`, 12,035 lines) | 0.614s / 0.014s / 0.417s = **1.046s** | **1.37 MiB** (`1,437,696 B`) | 1 | 274 | 0.018s |
| **`u-boot`** | `https://github.com/u-boot/u-boot.git` | `901903cd41243df6d3c0a724cfe50d504e87ec3b` | `doc/device-tree-bindings/`, `drivers/video/`, `drivers/power/pmic/`, `drivers/input/` | 0.472s / 0.012s / 0.694s = **1.178s** | **13.55 MiB** (`14,213,120 B`) | 230 | 274 | 0.042s |
| **`zephyr`** | `https://github.com/zephyrproject-rtos/zephyr.git` | `0b2eef3fa26e079cbc33f09088ba6bdafaa8abfd` | `dts/bindings/`, `drivers/sensor/`, `drivers/display/`, `drivers/input/` | 0.733s / 0.013s / 1.678s = **2.424s** | **51.14 MiB** (`53,620,736 B`) | 5,473 | 4,948 | 0.641s |
| **`coreboot`** *(API probe)* | `https://github.com/coreboot/coreboot` | `9723bb546f0a2bf4a94805b3b2feb87d04895cb4` (`2026-12-20T21:32:27Z`) | API listing of `src/`, `src/drivers/`, `src/soc/` | — | — | — | — | — |

- **Total sequential sync wall time (all 5 repos):** **14.48s** (can run in parallel in ~5–6s).
- **Total raw disk footprint (`/tmp/epf-spike-s4/` incl. DB):** **277,216 KiB (~270.7 MiB)**; checkouts alone ~257.6 MiB.
- **Total index + SQLite build/FTS5/VACUUM time:** **3.33s** (`0.39s` SQLite write + FTS5 rebuild + `VACUUM`).

### Checked-Out `torvalds/linux` Subtree Sizes (Logical Bytes)

| Subtree | Total Bytes | Files | `.c` Files |
|---|---:|---:|---:|
| `Documentation/devicetree/bindings/` | 18.10 MB | 6,468 | 0 (5,889 `.yaml`) |
| `drivers/media/i2c/` | 6.92 MB | 249 | 198 |
| `drivers/gpu/drm/panel/` | 2.47 MB | 147 | 142 |
| `drivers/mfd/` | 3.83 MB | 276 | 256 |
| `drivers/regulator/` | 3.68 MB | 238 | 222 |
| `drivers/input/touchscreen/` | 1.60 MB | 119 | 111 |
| `drivers/net/wireless/` | 59.38 MB | 2,407 | 1,200 |
| `sound/soc/codecs/` | 19.86 MB | 747 | 464 |
| **Sparse driver subtotal** | **97.74 MB** | **4,183** | **2,593** |

*(Full tree counts via `git ls-tree -r --name-only HEAD` with zero blob downloads: `drivers/` = **38,191 files / 22,659 `.c`**, `sound/` = **3,029 files / 1,918 `.c`**, `drivers/power/supply/` = **143 files / 134 `.c`**, `drivers/soc/qcom/` = **48 files / 38 `.c`**.)*

---

## 2. Verified Directory Layouts for **M4**

- **`libcamera`**:
  - `src/libcamera/sensor/camera_sensor_properties.cpp` (18,099 bytes, 666 lines, `sensorProps` map — **45** sensors indexed)
  - `src/ipa/` subdirs (8 modules): `ipu3`, `libipa`, `mali-c55`, `rkisp1`, `rpi`, `rppx1`, `softisp`, `vimc` (plus **9** sensor-specific tuning YAMLs like `src/ipa/rkisp1/data/imx219.yaml` and `ov5640.yaml`)
  - `src/libcamera/pipeline/` (**10** pipeline subdirs: `imx8-isi`, `ipu3`, `mali-c55`, `rcar-gen4`, `rkisp1`, `rpi`, etc.)
- **`u-boot`**:
  - Has **both** legacy `doc/device-tree-bindings/` (**277 files**) and mirrored upstream Linux bindings at **`dts/upstream/Bindings/`** (**6,362 files** — M4 should skip re-indexing it or tag it separately to avoid duplicating Linux DT bindings!).
  - Full `drivers/` has **3,760 files**; uses `struct udevice_id` (`.compatible = "..."`) and occasionally `pci_device_id`.
- **`zephyr`**:
  - `dts/bindings/` has **4,729 files** (**4,386** YAML files parsed cleanly with **4,388** compatible entries extracted); `drivers/` has **7,855 files**.
  - C drivers bind via `#define DT_DRV_COMPAT <vendor>_<part>` (underscores instead of commas/hyphens — **560** extracted from `drivers/{sensor,display,input}`).
- **`coreboot`** (via GitHub API):
  - No Devicetree YAML bindings; silicon lives under:
    - `src/drivers/`: `acpi`, `amd`, `ampere`, `ams`, `analogix`, `asmedia`, `aspeed`, `broadcom`, `camera`, `crb`, `efi`, `elog`, `emulation`, `generic`, `genesyslogic`, `gfx`, `hwid_dmi`, `i2c`, `intel`, `ipmi`, `lenovo`, `maxim`, `mipi`, `mrc_cache`, `net`, `nxp`, `ocp`, `option`, `parade`, `pc80`, `pcie`, `realtek`, `ricoh`, `secunet`, `self_test`, `siemens`, `sil`, `smbus`, `smmstore`, `sof`, `soundwire`, `spi`, `ti`, `tpm`, `uart`, `usb`, `vpd`, `wifi`, `wwan`
    - `src/soc/`: `amd`, `ampere`, `cavium`, `example`, `ibm`, `intel`, `mediatek`, `nvidia`, `qualcomm`, `rockchip`, `samsung`, `sifive`, `ti`, `ucb`, `xilinx`
  - **M4 recommendation:** Index `coreboot` via `Kconfig` / directory + `struct device_operations` / `.name` / `chip.h` paths rather than DT `compatible` strings.

---

## 3. Compiled `upstream.sqlite` Sizing & Full-Kernel Extrapolation

### Schema
- `driver_entries(id, repo, commit_sha, file_path, line_range, compatible_string, subsystem, driver_symbol, bus_or_match_type)` + indexes on `compatible_string`, `(repo, bus_or_match_type)`, `driver_symbol` + `driver_entries_fts` (`fts5`, `tokenize='unicode61'`, content table).
- `whence_firmware(id, commit_sha, driver_name, driver_desc, firmware_files, firmware_count, license_summary, spdx_ids, redistributable_class, line_range)` + indexes on `driver_name`, `redistributable_class` + `whence_fts`.
- `repo_meta(...)` tracking pinned commit SHAs, file counts, sync times, and index times.

### Measured Size Breakdown (`12.26 MB` / `12,853,248 B` after `VACUUM`)

| SQLite Object | Size |
|---|---:|
| `driver_entries` (38,530 rows) | 6.49 MB |
| `driver_entries_fts_data` + `docsize` + `idx` | 2.47 MB |
| `idx_driver_repo_type` | 1.38 MB |
| `idx_driver_compat` | 0.97 MB |
| `idx_driver_symbol` | 0.43 MB |
| `whence_firmware` (274 rows) + `whence_fts_*` + indexes | 0.49 MB |

**Rows by `bus_or_match_type`:** `dt_binding_yaml` (27,395), `zephyr_dt_binding` (4,388), `of_device_id` (1,858), `pci_device_id` (1,448), `usb_device_id` (1,241), `i2c_device_id` (826), `zephyr_dt_drv_compat` (560), `uboot_udevice_id` (272), `acpi_device_id` (227), `spi_device_id` (155), `platform_device_id` (86), `libcamera_sensor` (45), `libcamera_pipeline` (10), `libcamera_ipa_tuning` (9), `libcamera_ipa` (8), `uboot_pci_device_id` (2).

### Extrapolation to Full `torvalds/linux` `drivers/` + `sound/`

| Metric | Measured (Sparse) | Extrapolated (Full `drivers/` + `sound/`) | Target / Trigger #3 |
|---|---:|---:|---|
| Linux `.c` files scanned | 2,593 | 24,577 (`9.48×`) | — |
| Linux C match-table rows | 5,841 | ~55,362 | — |
| Total `driver_entries` rows (all repos) | 38,530 | ~88,051 | — |
| Average bytes/row (incl. indexes + FTS5) | 331.2 B | 331.2 B | — |
| **SQLite file size** | **12.26 MB** | **27.90 MB** | Target `< 50 MB` / Trigger `> 250 MB` |
| Linux parse/index wall time | 2.39s | ~17.85s | — |

> **Note:** Even doubling the extrapolation to **~56 MB** (if denser USB/PCI/platform match tables outside phone subtrees inflate row counts) leaves **> 4.4× headroom** below the 250 MB trigger. However, for disk/bandwidth hygiene, sparse checkout of phone-relevant subtrees (adding `drivers/power/supply/`, `drivers/clk/`, `drivers/soc/qcom/`, `drivers/gpu/drm/msm/`, `drivers/bluetooth/`, `drivers/pinctrl/`) stays tiny and completes in seconds.

---

## 4. Lookup Latency Benchmark (50 runs/chip × 9 chips, warm cache)

| Query Mode | Overall Median | Overall P95 | Overall Max | Target / Trigger #3 |
|---|---:|---:|---:|---|
| **FTS5 `MATCH '"<chip>"*'`** (drivers + `WHENCE`) | **0.064 ms** | **0.098 ms** | **0.139 ms** | Target `< 20 ms` / Trigger `> 100 ms` |
| Unindexed `LIKE '%<chip>%'` (drivers only) | 10.600 ms | 12.490 ms | 13.242 ms | Would degrade to ~25–30 ms at full scale; use FTS5! |

---

## 5. Per-Chip Match & Preliminary Openness Classification

| Chip | Role | Hits (FTS5 / `WHENCE`) | FTS5 Med / P95 (ms) | Key Citations (`repo`, `commit_sha`, `path:lines`, `compatible_string`) | Preliminary Class & Caveats |
|---|---|---:|---:|---|---|
| **`imx219`** | Camera sensor | 5 / 0 | 0.057 / 0.066 | Linux `87b69755`: `Documentation/devicetree/bindings/media/i2c/sony,imx219.yaml:24`, `drivers/media/i2c/imx219.c:1344` (`sony,imx219`, `CONFIG_VIDEO_IMX219`); libcamera `9b18b442`: `src/libcamera/sensor/camera_sensor_properties.cpp:197` (`imx219`), `src/ipa/rkisp1/data/imx219.yaml:1`; Zephyr `0b2eef3f`: `dts/bindings/video/sony,imx219.yaml:3` | **`open_no_blob`** — Full mainline Linux + `libcamera` sensor DB + `rkisp1` tuning YAML + Zephyr binding. |
| **`ov5640`** | Camera sensor | 6 / 0 | 0.072 / 0.111 | Linux `87b69755`: `.../media/i2c/ovti,ov5640.yaml:17`, `drivers/media/i2c/ov5640.c:4003` (`i2c_device_id: ov5640`), `:4009` (`ovti,ov5640`, `CONFIG_VIDEO_OV5640`); libcamera `9b18b442`: `camera_sensor_properties.cpp:483`, `src/ipa/rkisp1/data/ov5640.yaml:1`; Zephyr `0b2eef3f`: `dts/bindings/video/ovti,ov5640.yaml:6` | **`open_no_blob`** — Full mainline Linux + `libcamera` + Zephyr support. |
| **`gt911`** | Touch IC | 6 / 0 | 0.058 / 0.066 | Linux `87b69755`: `.../input/touchscreen/goodix.yaml:22` (`goodix,gt911`), `drivers/input/touchscreen/goodix.c:1549` (`goodix,gt911`); Zephyr `0b2eef3f`: `dts/bindings/input/goodix,gt911.yaml:6`, `drivers/input/input_gt911.c:8` (`goodix_gt911`) | **`open_no_blob`** *(caveat: `goodix.c` also supports optional touch-config `.cfg` blob loaded per-board; driver itself needs no NDA blob).* |
| **`rk809`** | PMIC / Codec | 3 / 0 | 0.058 / 0.072 | Linux `87b69755`: `.../mfd/rockchip,rk817.yaml:21`, `drivers/mfd/rk8xx-i2c.c:261` (`rockchip,rk809`, `CONFIG_MFD_RK8XX_I2C`); U-Boot `901903cd`: `drivers/power/pmic/rk8xx.c:364` (`rockchip,rk809`) | **`open_no_blob`** — Naming drift: DT binding is inside `rockchip,rk817.yaml`, driver inside `rk8xx-i2c.c`. |
| **`bq25895`** | Battery charger | 1 / 0 | 0.056 / 0.084 | Linux `87b69755`: `.../power/supply/bq25890.yaml:24` (`ti,bq25895`) | **`open_no_blob`** *(expected — driver is `drivers/power/supply/bq25890_charger.c`, which was outside the 7 sparse subtrees; DT binding confirmed! M4 MUST include `drivers/power/supply/`).* |
| **`wm8960`** | Audio codec | 11 / 0 | 0.071 / 0.080 | Linux `87b69755`: `.../sound/wlf,wm8960.yaml:36`, `sound/soc/codecs/wm8960.c:1566` (`i2c_device_id: wm8960`), `:1573` (`wlf,wm8960`), `:1581-1582` (ACPI `1AEC8960`, `10138960`); Zephyr `0b2eef3f`: `dts/bindings/audio/wolfson,wm8960.yaml:8` (`wolfson,wm8960`) | **`open_no_blob`** — Vendor prefix drift: `wlf,` (Linux) vs `wolfson,` (Zephyr) vs ACPI VIDs `1AEC`/`1013` (Wolfson/Cirrus). |
| **`wcn3990`** | Wi-Fi / BT combo | 10 / 1 | 0.072 / 0.089 | Linux `87b69755`: `.../net/wireless/qcom,ath10k.yaml:20` (`qcom,wcn3990-wifi`), `.../net/bluetooth/qcom,wcn3990-bt.yaml:16`, `.../regulator/qcom,wcn3990-pmu.yaml:22`, `drivers/net/wireless/ath/ath10k/snoc.c:1723`; `WHENCE` `8ac1360f`: `ath10k` (`56` files, L4087-4170, `LicenseRef-LICENSE.QualcommAtheros-ath10k`, `LicenseRef-LICENSE.qcom`) | **`open_driver_redistributable_blob`** — Mainline `ath10k` SNoC + BT/PMU bindings + redistributable firmware in `WHENCE`. Note FTS5 `file_path` noise also returned siblings `wcn3991`/`wcn3998`/`wcn3950`/`wcn3988`. |
| **`qcm6490`** | Mobile SoC | 5 / 5 | 0.077 / 0.101 | Linux `87b69755`: `.../arm/qcom.yaml:451` (`qcom,qcm6490`), `.../clock/qcom,sc7280-lpasscorecc.yaml:23` (`qcom,qcm6490-lpassaudiocc`), `.../soc/qcom/qcom,pmic-glink.yaml:28`, `.../sound/qcom,sm8250.yaml:46`; `WHENCE` `8ac1360f`: `ath11k`, `adreno`, `qcom_q6v5_pas` (L7507-7772, `ipa_fws.mbn`), `Qualcomm ASoC tplg Firmware` (BSD-3-Clause), `qcom-geni-se` | **`open_driver_redistributable_blob`** *(with major caveat: SoC drivers often match `sc7280` instead of `qcm6490`, and `qcom_q6v5_pas` lists `qcm6490/ipa_fws.mbn` while signed `adsp.mbn`/`modem.mbn` live under board-specific `qcs6490/` paths — requires SoC family aliasing & board-level firmware audit).* |
| **`s6e3fa7`** | AMOLED panel | 2 / 0 | 0.057 / 0.088 | Linux `87b69755`: `.../display/panel/panel-simple-dsi.yaml:63`, `drivers/gpu/drm/panel/panel-samsung-s6e3fa7.c:228` (`samsung,s6e3fa7-ams559nk06`, `CONFIG_DRM_PANEL_SAMSUNG_S6E3FA7`) | **`open_no_blob`** — Panel-module suffix drift: `samsung,s6e3fa7-ams559nk06` (commercial controller IC + specific AMS559NK06 glass). |

---

## 6. Key Parsing Gotchas & Design Guidance for **M4**

1. **YAML DT binding schema divergence (`linux` vs `zephyr`):**
   - Linux uses JSON-Schema dicts under `properties.compatible` (`const`, `enum`, `items`, `contains`, `oneOf`/`anyOf`/`allOf`). `PyYAML` `CSafeLoader` parsed all **5,653** Linux YAML files with **0 errors**.
   - Zephyr uses a flat string (`compatible: "adi,ade7978"`). Treating `compatible` as dict-only drops 99.9% of Zephyr bindings (4 vs 4,388 rows!).
   - Match `line_range` **after** the `compatible:` key — otherwise you accidentally cite the `$id:` URL or top-of-file comment!
2. **C match-table & naming-drift quirks:**
   - Whitespace & trailing commas vary (e.g., `sound/soc/codecs/wm8960.c:1573`: `{ .compatible = "wlf,wm8960", },`). Brace-depth scanning (ignoring strings/comments) beats naive single-line regexes.
   - `struct of_device_id` is absent for legacy I²C/SPI/USB/PCI/ACPI entries (`i2c_device_id`, `acpi_device_id`, etc. account for ~4,000 rows in the sparse checkout alone).
   - **Kconfig extraction:** Simple `obj-$(CONFIG_FOO) += bar.o` catches single-file drivers (`imx219`, `ov5640`, `rk8xx-i2c`, `panel-samsung-s6e3fa7`), but misses composite modules (`goodix-objs`, `snd-soc-wm8960-objs`, `ath10k_snoc-y`). M4 should resolve `*-objs`/`*-y` links in `Makefile`.
   - **Vendor prefix & family drift:** `wlf,` (Linux) vs `wolfson,` (Zephyr); `rockchip,rk809` inside `rk817.yaml` / `rk8xx-i2c.c`; `ti,bq25895` inside `bq25890.yaml`; `samsung,s6e3fa7-ams559nk06` (controller + glass suffix); `qcm6490` sharing `sc7280` kernel compatibles.
   - **Zephyr `DT_DRV_COMPAT`:** Uses underscores (`goodix_gt911`) in `.c` vs commas (`goodix,gt911`) in `.yaml`. Normalize in M4 with a secondary canonical column or query-time rewrite.
3. **`linux-firmware/WHENCE` free-form stanza quirks:**
   - Both British **`Licence:`** (`252`) and American **`License:`** (`53`) appear!
   - `Driver:` lines are not always `"short - desc"` (**10** stanzas have no hyphen, e.g., `Driver: Qualcomm ASoC tplg Firmware`).
   - **1** stanza contains multiple `Driver:` lines; `SPDX-License-Identifier:` lines can repeat inside a single multi-chip stanza (deduplicate preserving order!).
   - **`RawFile:`** (`6`) and **`Link:`** (`2,886`) exist alongside **`File:`** (`4,773`).
   - `10` stanzas contain free-form `"Allegedly GPLv2+, but no source visible"` — M4 should map these to a distinct status rather than naive `"redistributable"`!
   - Giant multi-chip stanzas (`qcom_q6v5_pas`, `adreno`, `ath10k`, `ath11k`) use `# qcom/<soc>` comment headers to group `File:` lines — M4 should associate each `File:` with its preceding `#` comment/path prefix to prevent over-attributing firmware blobs between related SoCs.
4. **FTS5 precision vs. recall:**
   - Default `unicode61` tokenization (splitting on `,`, `-`, `_`, `.`, `/`) gave `100%` hit parity with `LIKE '%chip%'` at **~165×** faster speed.
   - However, indexing `file_path` in FTS5 caused sibling chips inside shared files (`qcom,wcn3990-bt.yaml`) to match queries for `wcn3990` (producing `qcom,wcn3991-bt`, `qcom,wcn3950-pmu`, etc.). M4 should rank `compatible_string` matches above `file_path`-only matches (using FTS5 column weights via `bm25()`).
5. **Expand default Linux sparse subtrees in M4:**
   - Add **`drivers/power/supply/`** (143 files — catches `bq25890_charger.c` / `bq25895`!), **`drivers/soc/qcom/`** (48 files), **`drivers/clk/`**, **`drivers/pinctrl/`**, **`drivers/bluetooth/`**, **`drivers/usb/typec/`**, and **`drivers/gpu/drm/msm/`** (or just index all of `drivers/` + `sound/` since extrapolated DB size is only ~28 MB).

---

## 7. Explicit Re-Plan Trigger #3 Verdict

| Criterion ([ROADMAP.md §6.3](../../docs/ROADMAP.md#63-re-plan-triggers)) | Threshold | Measured | Extrapolated (Full Linux) | Status |
|---|---|---|---|---|
| SQLite index size | `> 250 MB` triggers re-plan (target `< 50 MB`) | **12.26 MB** | **27.90 MB** | **PASS (9× headroom)** |
| Query latency | `> 100 ms` triggers re-plan (target `< 20 ms`) | **0.064 ms med / 0.098 ms P95** | `< 1 ms` expected with FTS5 | **PASS (~1,000× headroom)** |

**Decision: GO** — Proceed to **M4 (Silicon Openness & Driver-Availability Gate)** with no re-plan needed. No pre-compiled release index artifact is required for M4; local shallow/sparse sync + SQLite FTS5 compilation runs in `< 15s` sync + `< 4s` compile (or ~20s for full Linux `drivers/` + `sound/`).
