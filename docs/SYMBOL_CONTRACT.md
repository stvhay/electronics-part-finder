# Symbol Verification Contract (`epf.symbol.v1` & KiCad `.kicad_sym`)

`epf verify-symbol` (and MCP tool `symbol_verify`) deterministically validates EDA schematic symbols against package-scoped `PinMap` and `PowerSequencing` ground truth. It catches hallucinated BGA ballouts, swapped differential pair polarities, mismatched power domains, missing strapping notes, missing power-sequencing groups, and unacknowledged active errata.

## 1. Open JSON Symbol Contract (`epf.symbol.v1`)

Designed for programmatic EDA / code-CAD generators (such as `sculta-variants`, atopile, tscircuit, or custom Python scripts).

### Top-Level Object (`OpenSymbolV1`)

| Field | Type | Required | Description |
|---|---|---|---|
| `schema` | `"epf.symbol.v1"` | No (default `"epf.symbol.v1"`) | Contract version identifier. |
| `mpn` | `string` | Yes | Part MPN or identifier (non-empty). |
| `package` | `string \| null` | No | Canonical package code (e.g. `"BGA-196"`, `"QFN-16"`). |
| `pins` | `SymbolPin[]` | No (default `[]`) | List of physical pins or BGA balls declared on the symbol. |
| `power_sequencing_groups` | `string[]` | No (default `[]`) | Declared sequencing group/rail identifiers covering the symbol. |
| `metadata` | `object` | No (default `{}`) | Free-form metadata (e.g. generator name or revision). |

### Pin Object (`SymbolPin`)

| Field | Type | Required | Description |
|---|---|---|---|
| `pin_number` | `string` | Yes | Physical pin number (non-empty, e.g. `"1"` or `"A1"`). |
| `ball_coord` | `string \| null` | No | BGA/WLCSP/LGA grid coordinate (matched case-insensitively). |
| `name` | `string` | Yes | Signal name (non-empty, matched case-insensitively). |
| `direction` | `PinDirection \| null` | No | `in`, `out`, `bidir`, `power_in`, `power_out`, `open_drain`, `passive`, `nc`, `dnc`. |
| `power_domain` | `string \| null` | No | Governing supply domain (e.g. `"VDDIO_1V8"`). |
| `diff_pair_group` | `string \| null` | No | Logical differential pair identifier (e.g. `"MIPI_CSI0_D0"`). |
| `diff_polarity` | `DiffPolarity` | No (default `"na"`) | `"P"` (also accepts `"+"`), `"N"` (also accepts `"-"`), or `"na"`. |
| `strapping_role` | `string \| null` | No | Boot/config strap annotation when required by the `PinMap`. |
| `power_sequence_group` | `string \| null` | No | Per-pin sequencing group annotation. |
| `alt_names` | `string[]` | No (default `[]`) | Alternate/multiplexed names. |
| `unit` | `int \| null` | No | Multi-unit symbol unit number (`>= 0`). |

### Minimal Valid Example

```json
{
  "schema": "epf.symbol.v1",
  "mpn": "EXAMPLE-SOC-BGA196",
  "package": "BGA-196",
  "power_sequencing_groups": ["SEQ_CORE_0V85", "SEQ_IO_1V8"],
  "pins": [
    {
      "pin_number": "1",
      "ball_coord": "A1",
      "name": "CSI0_D0_P",
      "direction": "in",
      "power_domain": "VDDIO_1V8",
      "diff_pair_group": "MIPI_CSI0_D0",
      "diff_polarity": "P",
      "power_sequence_group": "SEQ_IO_1V8"
    },
    {
      "pin_number": "2",
      "ball_coord": "A2",
      "name": "CSI0_D0_N",
      "direction": "in",
      "power_domain": "VDDIO_1V8",
      "diff_pair_group": "MIPI_CSI0_D0",
      "diff_polarity": "N",
      "power_sequence_group": "SEQ_IO_1V8"
    }
  ]
}
```

## 2. KiCad `.kicad_sym` Input Support

`epf verify-symbol` also parses native KiCad S-expression `.kicad_sym` libraries directly:
- Multi-symbol libraries can be disambiguated with `--symbol-name <name>` (CLI) or `symbol_name` (MCP `symbol_verify`).
- **Known limitation (`v0.1.0`):** KiCad `(extends "PARENT_SYMBOL")` derived symbol inheritance expansion is not yet implemented and is tracked for **M7a**. Flatten derived symbols or supply `epf.symbol.v1` JSON until then.

## 3. Deterministic Defect Codes (11 Codes)

All defect codes are emitted in `SymbolVerificationReport.defects[]` with `code`, `severity`, `message`, and optional `pin_number`, `ball_coord`, `expected`, and `actual`:

| Code | Severity | Trigger |
|---|---|---|
| `PIN_COUNT_MISMATCH` | `error` | Symbol pin count differs from `PinMap.pin_count`. |
| `UNKNOWN_PIN_OR_BALL` | `error` | Symbol declares a pin/ball absent from the `PinMap`, a conflicting pin/ball pair, or a duplicate mapping to the same physical pin. |
| `MISSING_PIN_OR_BALL` | `error` | A physical pin/ball in the `PinMap` is missing from the symbol. |
| `PIN_NAME_MISMATCH` | `error` | Pin signal name does not match (case-insensitive) and was not already flagged as a diff-pair swap. |
| `DIFF_PAIR_POLARITY_SWAP` | `error` | Explicit `diff_polarity` mismatch, mate signal name swap, or swapped `_P`/`_N` (`+`/`-`) signal suffix. |
| `POWER_DOMAIN_MISMATCH` | `error` | Both `PinMap` and symbol declare `power_domain`, and values differ (case-insensitive). |
| `DIRECTION_CONFLICT` | `error` | Symbol declares `direction` differing from `PinMap.direction`. |
| `UNVERIFIED_PINMAP_GROUND_TRUTH` | `error` | `PinMap.primary_source_tier` or any individual `PinRecord.source_tier` does not meet `--min-trust`. |
| `MISSING_POWER_SEQUENCE_GROUP` | `error` | Required per-pin `power_sequence_group` or rail-level `power_sequencing` rail name is missing or mismatched on the symbol. |
| `MISSING_STRAPPING_ANNOTATION` | `warning` | `PinMap` pin carries `strapping_role`, but symbol pin omits it (fails under `--strict`). |
| `ACTIVE_ERRATA_ON_PIN` | `warning` | `PinMap` pin carries `errata_notes` not acknowledged via `--ack-errata` / `ack_errata` (fails under `--strict`). |

## 4. Running the Gate

### CLI

```bash
epf verify-symbol <mpn> \
  --package <pkg> \
  --symbol <path-to-.kicad_sym-or-.json> \
  [--min-trust datasheet_verified] \
  [--strict] \
  [--ack-errata <note-or-pin>] \
  [--symbol-name <name>] \
  [--scope global|project] \
  [--project-root <dir>] \
  --json
```

- Exits **`0`** when `error_count == 0` (and `warning_count == 0` if `--strict` is set).
- Exits **`3`** (`GATE_FAIL`) when any error is present, or any warning is present under `--strict`.
- Exits **`2`** (`USAGE_ERROR`) when the symbol file cannot be read/parsed or fails schema validation.

### MCP (`symbol_verify`)

Available in the `full` and `silicon` profiles. Accepts either `symbol_path` (a file path) **or** `symbol_data` (an inline `epf.symbol.v1` JSON object), plus the same `min_trust`, `strict`, `ack_errata`, `symbol_name`, `scope`, and `project_root` parameters.

### Trust Floor (`--min-trust`)

Default `--min-trust` is `datasheet_verified` (ranks `0`–`2` pass: `manufacturer_structured`, `upstream_repo_verified`, `datasheet_verified`). Lower tiers (`distributor_api`, `datasheet_llm_unverified`, `analytical_estimate`) fail with `UNVERIFIED_PINMAP_GROUND_TRUTH` unless `--min-trust` is explicitly relaxed.

### Errata Acknowledgment (`--ack-errata`)

An errata entry on pin `pin_number` matches case-insensitively against any of:
- exact note text (`<note>`)
- `<pin_number>:<note>`
- `<pin_number>`
- `<pin_name>`

## 5. Alternate Compatibility Classes (`epf pinmap diff`)

Comparing two stored `PinMap` records via `epf pinmap diff <mpn_a> <mpn_b>` produces a `PinMapDiffReport` classifying compatibility into three values:

- `drop_in_pin_compatible`
- `footprint_compatible_repin`
- `re_layout`
