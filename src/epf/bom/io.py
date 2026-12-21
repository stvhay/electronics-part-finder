"""Open BOM import and export adapters (KiCad CSV/XML, DigiKey, JLCPCB, CSV, JSON) for M5.

Importers use only Python stdlib (``csv``, ``xml.etree.ElementTree``) and ``orjson`` with zero
additional dependencies. Exporters perform strictly read-only lookups against ``global_db``,
``project_db``, and the offline ``JlcpcbCatalog``, apply spreadsheet formula-injection
neutralization, redact NDA/project-scoped private metadata, and write deterministically with
atomic file replacement.
"""

from __future__ import annotations

import contextlib
import csv
import io
import math
import os
import re
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import orjson
from pydantic import ConfigDict, Field, ValidationError

from epf.bom.models import (
    BomDocument,
    BomExportFormat,
    BomImportFormat,
    BomLine,
    BomSchemaError,
    compute_attrition,
    contains_private_path,
    normalize_i2c_address,
    sanitize_private_text,
)
from epf.core.db import Database
from epf.core.models import CanonicalPart, DistributorOffer, EpfModel, PcbaTier, Scope
from epf.core.units import canonicalize_manufacturer, normalize_mpn
from epf.sourcing.jlcpcb import JlcpcbCatalog, format_lcsc_code

# ---------------------------------------------------------------------------
# Constants & Normalization Tables
# ---------------------------------------------------------------------------

_XML_DTD_OR_ENTITY_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_REFDES_SPLIT_RE = re.compile(r"[,\s;]+")
_HEADER_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_STRICT_NUMBER_RE = re.compile(r"^-?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?\Z")
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\uff1d")
_IO_VOLTAGE_RE = re.compile(r"^\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+))\s*[vV]?\s*$")

_DNP_TRUTHY: frozenset[str] = frozenset(
    {
        "1",
        "true",
        "yes",
        "y",
        "dnp",
        "dni",
        "nm",
        "x",
        "do not populate",
        "do not install",
        "not mounted",
        "exclude",
        "excluded",
    }
)
_DNP_FALSY: frozenset[str] = frozenset(
    {
        "",
        "0",
        "false",
        "no",
        "n",
        "populate",
        "include",
        "included",
        "none",
        "-",
    }
)

# Priority-ordered column/field alias map (normalized lowercase space-separated header -> field).
# Earlier entries in each tuple win when multiple alias columns appear in the same row.
_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "refdes": (
        "refdes",
        "ref des",
        "reference",
        "references",
        "designator",
        "designators",
        "ref",
        "refs",
        "customer reference",
        "part reference",
        "lineid",
        "line id",
    ),
    "mpn": (
        "mpn",
        "manufacturer part number",
        "manufacturer part",
        "mfr part number",
        "mfr part",
        "mfr pn",
        "mfg part number",
        "mfg pn",
        "partnumber",
        "part number",
        "manf",
    ),
    "manufacturer": (
        "manufacturer",
        "mfr",
        "mfg",
        "manufacturer name",
        "vendor",
        "brand",
    ),
    "package_code": (
        "package code",
        "package",
        "footprint",
        "pcb footprint",
        "case package",
        "case",
    ),
    "value": (
        "value",
        "val",
        "comment",
    ),
    "qty": (
        "qty per board",
        "qtyperboard",
        "qty",
        "quantity",
        "count",
    ),
    "description": (
        "description",
        "desc",
    ),
    "dnp": (
        "dnp",
        "exclude from bom",
        "do not populate",
        "do not install",
        "dni",
    ),
    "bus_segment": (
        "bus segment",
        "bussegment",
        "bus",
    ),
    "i2c_address": (
        "i2c address",
        "i2caddress",
        "i2c addresses",
        "i2c addr",
    ),
    "io_voltage_v": (
        "io voltage v",
        "iovoltagev",
        "io voltage",
        "vdd io",
        "logic voltage",
    ),
    "group": (
        "group",
        "subsystem",
    ),
    "category": (
        "category",
        "cat",
    ),
    "scope": ("scope",),
    "notes": (
        "notes",
        "note",
    ),
    "digikey_sku": (
        "digikeysku",
        "digikey sku",
        "digikey part number",
        "digikey",
        "dk part number",
    ),
    "lcsc_code": (
        "lcsc",
        "lcsc part",
        "lcsc code",
        "jlcpcb",
    ),
}

_HEADER_TO_FIELD: dict[str, str] = {
    alias: field for field, aliases in _FIELD_ALIASES.items() for alias in aliases
}
_ALIAS_PRIORITY: dict[str, int] = {
    alias: idx for aliases in _FIELD_ALIASES.values() for idx, alias in enumerate(aliases)
}

_DNP_FIELD_NAMES: frozenset[str] = frozenset(_FIELD_ALIASES["dnp"])

_PCBA_TIER_RANK: dict[PcbaTier, int] = {
    PcbaTier.BASIC: 0,
    PcbaTier.PREFERRED: 1,
    PcbaTier.EXTENDED: 2,
    PcbaTier.NONE: 3,
}

_NDA_REDACTED_LABEL = "[NDA REDACTED]"
_NDA_NOTES_LABEL = "[NDA / project-scoped]"

_DIGIKEY_COLUMNS: tuple[str, ...] = (
    "DigiKey Part Number",
    "Manufacturer Part Number",
    "Manufacturer",
    "Quantity",
    "Customer Reference",
    "Description",
    "Notes",
)
_JLCPCB_COLUMNS: tuple[str, ...] = (
    "Comment",
    "Designator",
    "Footprint",
    "LCSC Part #",
    "PCBA Tier",
    "Quantity",
    "Manufacturer Part Number",
)
_KICAD_COLUMNS: tuple[str, ...] = (
    "Reference",
    "Value",
    "Footprint",
    "Quantity",
    "Manufacturer",
    "MPN",
    "DNP",
    "Description",
)
_GENERIC_CSV_COLUMNS: tuple[str, ...] = (
    "LineID",
    "RefDes",
    "QtyPerBoard",
    "BuildQty",
    "MPN",
    "Manufacturer",
    "Package",
    "Category",
    "DNP",
    "Scope",
    "DigiKeySKU",
    "LCSC",
    "PcbaTier",
    "BusSegment",
    "I2CAddress",
    "IOVoltageV",
)


# ---------------------------------------------------------------------------
# Result Schema & Security Helpers
# ---------------------------------------------------------------------------


class BomExportResult(EpfModel):
    """Structured result returned by all BOM export adapters."""

    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        str_strip_whitespace=False,
    )

    format: BomExportFormat
    output_path: str | None = None
    content: str
    row_count: int = Field(default=0, ge=0)
    skipped_dnp_count: int = Field(default=0, ge=0)
    nda_redacted_count: int = Field(default=0, ge=0)
    pcba_tier_summary: dict[str, int] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


def _csv_safe(value: str) -> str:
    """Neutralize spreadsheet formula-injection payloads while keeping numbers intact.

    Prefixes strings starting with ``=``, ``+``, ``-``, ``@``, ``\\t``, or ``\\r`` with a
    leading single quote ``'`` unless the entire value is strictly numeric (e.g. ``10``,
    ``0.1234``, ``-3.3``).
    """
    if not value:
        return value
    if _STRICT_NUMBER_RE.fullmatch(value):
        return value
    stripped = value.lstrip(" \t\r\n")
    if value[0] in _CSV_FORMULA_PREFIXES or (
        stripped and stripped[0] in ("=", "+", "-", "@", "\uff1d")
    ):
        return f"'{value}"
    return value


def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text via a sibling temporary file and ``os.replace``."""
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        target_mode = (path.stat().st_mode & 0o777) if path.exists() else 0o644
        os.chmod(tmp_path, target_mode)
        os.replace(tmp_path, path)
    except OSError as exc:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        raise BomSchemaError(f"Failed to write BOM export file {path}: {exc}") from exc


def _read_text_utf8(path: Path, label: str) -> str:
    """Read a UTF-8 / UTF-8-SIG text file, raising ``BomSchemaError`` on missing/invalid files."""
    if not path.is_file():
        raise BomSchemaError(f"{label} file not found: {path}")
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise BomSchemaError(f"Failed to read {label} file {path}: {exc}") from exc
    try:
        return raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise BomSchemaError(f"Invalid UTF-8 encoding in {label} file {path}: {exc}") from exc


def _resolve_project_name(path: Path, project_name: str | None) -> str:
    if project_name is not None and project_name.strip():
        return project_name.strip()
    stem = path.stem.strip()
    return stem or "unnamed-project"


def _norm_header(header: str) -> str:
    return _HEADER_CLEAN_RE.sub(" ", header.strip().lower()).strip()


def _collapse_ws(text: str | None) -> str | None:
    if text is None:
        return None
    cleaned = " ".join(text.strip().split())
    return cleaned or None


def _parse_refdes_tokens(raw: str | Sequence[Any], context: str) -> list[str]:
    if isinstance(raw, str):
        tokens = [tok.strip() for tok in _REFDES_SPLIT_RE.split(raw) if tok.strip()]
    else:
        tokens = [
            part.strip()
            for item in raw
            for part in _REFDES_SPLIT_RE.split(str(item))
            if part.strip()
        ]
    if not tokens:
        raise BomSchemaError(f"Missing required reference designator(s) in {context}")
    seen: set[str] = set()
    dups: set[str] = set()
    for tok in tokens:
        key = tok.upper()
        if key in seen:
            dups.add(tok)
        else:
            seen.add(key)
    if dups:
        raise BomSchemaError(
            f"Duplicate reference designator(s) in {context}: {', '.join(sorted(dups))}"
        )
    return sorted(tokens)


def _parse_dnp(raw: Any, context: str) -> bool:
    if raw is None:
        return False
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        if raw in (0, 1):
            return bool(raw)
        raise BomSchemaError(f"Invalid DNP flag {raw!r} in {context}")
    text = " ".join(str(raw).strip().lower().split())
    if text in _DNP_FALSY:
        return False
    if text in _DNP_TRUTHY:
        return True
    raise BomSchemaError(f"Unrecognized DNP value {raw!r} in {context}")


def _parse_qty(raw: Any, default_qty: int, context: str) -> int:
    if raw is None:
        return default_qty
    if isinstance(raw, bool):
        raise BomSchemaError(f"Invalid quantity {raw!r} in {context}")
    if isinstance(raw, int):
        if raw < 1:
            raise BomSchemaError(f"Quantity must be >= 1 in {context}, got {raw}")
        return raw
    text = str(raw).strip()
    if not text:
        return default_qty
    try:
        qty = int(text)
    except ValueError as exc:
        raise BomSchemaError(f"Invalid integer quantity {raw!r} in {context}") from exc
    if qty < 1:
        raise BomSchemaError(f"Quantity must be >= 1 in {context}, got {qty}")
    return qty


def _parse_io_voltage(raw: Any, context: str) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise BomSchemaError(f"Invalid io_voltage_v {raw!r} in {context}")
    if isinstance(raw, (int, float)):
        val = float(raw)
    else:
        text = str(raw).strip()
        if not text:
            return None
        match = _IO_VOLTAGE_RE.match(text)
        if not match:
            raise BomSchemaError(f"Invalid io_voltage_v {raw!r} in {context}")
        val = float(match.group(1))
    if not math.isfinite(val) or val <= 0.0:
        raise BomSchemaError(f"io_voltage_v must be finite and > 0 in {context}, got {raw!r}")
    return val


def _parse_scope(raw: Any, context: str) -> Scope:
    if raw is None:
        return Scope.GLOBAL
    if isinstance(raw, Scope):
        return raw
    text = str(raw).strip().lower()
    if not text:
        return Scope.GLOBAL
    try:
        return Scope(text)
    except ValueError as exc:
        raise BomSchemaError(f"Invalid scope {raw!r} in {context}") from exc


def _parse_i2c_addresses(raw: Any, context: str) -> tuple[str | None, list[str]]:
    if raw is None:
        return (None, [])
    items: list[Any]
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return (None, [])
        items = [tok.strip() for tok in re.split(r"[,;]+", text) if tok.strip()]
    elif isinstance(raw, (int, float)) and not isinstance(raw, bool):
        items = [raw]
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        raise BomSchemaError(f"Invalid I2C address field {raw!r} in {context}")
    normalized = sorted({normalize_i2c_address(item) for item in items})
    if not normalized:
        return (None, [])
    if len(normalized) == 1:
        return (normalized[0], [])
    return (normalized[0], normalized)


def _resolve_mpn_or_value(mpn: str | None, value: str | None, context: str) -> str:
    """Return trimmed MPN, falling back to whitespace-normalized Value when MPN is blank.

    Raises ``BomSchemaError`` when both MPN and Value are blank.
    """
    cleaned_mpn = _collapse_ws(mpn)
    if cleaned_mpn:
        return cleaned_mpn
    cleaned_val = _collapse_ws(value)
    if cleaned_val:
        return cleaned_val
    raise BomSchemaError(f"Both MPN and Value are empty in {context}")


def _detect_csv_delimiter(text: str) -> str:
    """Detect comma vs. semicolon delimiter using the first non-empty header line."""
    header_line = ""
    for line in text.splitlines():
        if line.strip():
            header_line = line
            break
    if not header_line:
        raise BomSchemaError("CSV file is empty")
    semi_cols = next(csv.reader([header_line], delimiter=";"))
    comma_cols = next(csv.reader([header_line], delimiter=","))
    if len(semi_cols) > len(comma_cols) and len(semi_cols) >= 2:
        return ";"
    if len(comma_cols) >= 2:
        return ","
    if len(semi_cols) >= 2:
        return ";"
    return ","


# ---------------------------------------------------------------------------
# Row Accumulation & Merging
# ---------------------------------------------------------------------------


@dataclass
class _MergedRow:
    refdes: set[str]
    qty_per_board: int
    mpn: str
    manufacturer: str | None = None
    package_code: str | None = None
    category: str | None = None
    description: str | None = None
    value: str | None = None
    group: str | None = None
    dnp: bool = False
    scope: Scope = Scope.GLOBAL
    preferred_skus: dict[str, str] | None = None
    bus_segment: str | None = None
    i2c_addresses: set[str] | None = None
    io_voltage_v: float | None = None
    notes: str | None = None

    def to_bom_line(self) -> BomLine:
        sorted_i2c = sorted(self.i2c_addresses) if self.i2c_addresses else []
        i2c_single = sorted_i2c[0] if sorted_i2c else None
        i2c_multi = sorted_i2c if len(sorted_i2c) > 1 else []
        return BomLine(
            refdes=sorted(self.refdes),
            qty_per_board=self.qty_per_board,
            mpn=self.mpn,
            manufacturer=self.manufacturer,
            package_code=self.package_code,
            category=self.category,
            description=self.description,
            value=self.value,
            group=self.group,
            dnp=self.dnp,
            scope=self.scope,
            preferred_skus=dict(sorted((self.preferred_skus or {}).items())),
            bus_segment=self.bus_segment,
            i2c_address=i2c_single,
            i2c_addresses=i2c_multi,
            io_voltage_v=self.io_voltage_v,
            notes=self.notes,
        )


def _merge_row_into_bucket(
    buckets: dict[tuple[Any, ...], _MergedRow],
    key: tuple[Any, ...],
    *,
    refdes: list[str],
    qty_per_board: int,
    mpn: str,
    manufacturer: str | None = None,
    package_code: str | None = None,
    category: str | None = None,
    description: str | None = None,
    value: str | None = None,
    group: str | None = None,
    dnp: bool = False,
    scope: Scope = Scope.GLOBAL,
    preferred_skus: dict[str, str] | None = None,
    bus_segment: str | None = None,
    i2c_addresses: Sequence[str] = (),
    io_voltage_v: float | None = None,
    notes: str | None = None,
) -> None:
    existing = buckets.get(key)
    if existing is None:
        buckets[key] = _MergedRow(
            refdes=set(refdes),
            qty_per_board=qty_per_board,
            mpn=mpn,
            manufacturer=manufacturer,
            package_code=package_code,
            category=category,
            description=description,
            value=value,
            group=group,
            dnp=dnp,
            scope=scope,
            preferred_skus=dict(preferred_skus) if preferred_skus else {},
            bus_segment=bus_segment,
            i2c_addresses=set(i2c_addresses),
            io_voltage_v=io_voltage_v,
            notes=notes,
        )
        return

    overlap = {r.upper() for r in existing.refdes} & {r.upper() for r in refdes}
    if overlap:
        dup_tokens = sorted(r for r in refdes if r.upper() in overlap)
        raise BomSchemaError(
            f"Duplicate reference designator(s) in BOM import: {', '.join(dup_tokens)}"
        )
    existing.refdes.update(refdes)
    existing.qty_per_board += qty_per_board
    if existing.manufacturer is None and manufacturer is not None:
        existing.manufacturer = manufacturer
    if existing.category is None and category is not None:
        existing.category = category
    if existing.description is None and description is not None:
        existing.description = description
    if existing.group is None and group is not None:
        existing.group = group
    if existing.bus_segment is None and bus_segment is not None:
        existing.bus_segment = bus_segment
    if existing.io_voltage_v is None and io_voltage_v is not None:
        existing.io_voltage_v = io_voltage_v
    if existing.notes is None and notes is not None:
        existing.notes = notes
    if preferred_skus:
        if existing.preferred_skus is None:
            existing.preferred_skus = {}
        for provider, sku in preferred_skus.items():
            existing.preferred_skus.setdefault(provider, sku)
    if i2c_addresses:
        if existing.i2c_addresses is None:
            existing.i2c_addresses = set()
        existing.i2c_addresses.update(i2c_addresses)


def _finalize_merged_lines(buckets: dict[tuple[Any, ...], _MergedRow]) -> list[BomLine]:
    lines = [bucket.to_bom_line() for bucket in buckets.values()]
    lines.sort(key=lambda line: (line.line_id, normalize_mpn(line.mpn), line.dnp))
    return lines


# ---------------------------------------------------------------------------
# CSV Parsing Core (KiCad CSV & Generic Canonical CSV)
# ---------------------------------------------------------------------------


def _map_csv_headers(raw_headers: Sequence[str]) -> dict[str, list[int]]:
    """Map canonical field names to priority-ordered column indices."""
    grouped: dict[str, list[tuple[int, int]]] = {}
    for idx, raw_name in enumerate(raw_headers):
        norm = _norm_header(raw_name)
        field = _HEADER_TO_FIELD.get(norm)
        if field is None:
            continue
        priority = _ALIAS_PRIORITY.get(norm, 999)
        grouped.setdefault(field, []).append((priority, idx))
    return {
        field: [col_idx for _, col_idx in sorted(entries)] for field, entries in grouped.items()
    }


def _first_cell(row: Sequence[str], indices: Sequence[int] | None) -> str | None:
    if not indices:
        return None
    for idx in indices:
        if idx < len(row):
            cleaned = row[idx].strip()
            if cleaned:
                return cleaned
    return None


def _import_csv_common(
    path: Path,
    *,
    project_name: str | None,
    generic_mode: bool,
    label: str,
) -> BomDocument:
    text = _read_text_utf8(path, label)
    if not text.strip():
        raise BomSchemaError(f"Empty {label} file: {path}")

    delimiter = _detect_csv_delimiter(text)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)

    raw_headers: list[str] | None = None
    header_line_num = 0
    for line_num, row in enumerate(reader, start=1):
        if any(cell.strip() for cell in row):
            raw_headers = row
            header_line_num = line_num
            break
    if raw_headers is None:
        raise BomSchemaError(f"Missing header row in {label} file: {path}")

    col_map = _map_csv_headers(raw_headers)
    if "refdes" not in col_map:
        raise BomSchemaError(
            f"Missing required reference designator column in {label} file {path} "
            f"(headers: {raw_headers!r})"
        )
    if "mpn" not in col_map and "value" not in col_map:
        raise BomSchemaError(
            f"Missing required MPN or Value column in {label} file {path} "
            f"(headers: {raw_headers!r})"
        )

    buckets: dict[tuple[Any, ...], _MergedRow] = {}
    for row_offset, row in enumerate(reader, start=header_line_num + 1):
        if not any(cell.strip() for cell in row):
            continue
        ctx = f"{path}:{row_offset}"

        refdes_raw = _first_cell(row, col_map.get("refdes"))
        if refdes_raw is None:
            raise BomSchemaError(f"Missing reference designator at {ctx}")
        refdes = _parse_refdes_tokens(refdes_raw, ctx)

        value = _collapse_ws(_first_cell(row, col_map.get("value")))
        mpn_raw = _first_cell(row, col_map.get("mpn"))
        mpn = _resolve_mpn_or_value(mpn_raw, value, ctx)

        manufacturer = _collapse_ws(_first_cell(row, col_map.get("manufacturer")))
        package_code = _collapse_ws(_first_cell(row, col_map.get("package_code")))
        description = _collapse_ws(_first_cell(row, col_map.get("description")))
        qty_per_board = _parse_qty(_first_cell(row, col_map.get("qty")), len(refdes), ctx)

        dnp = False
        for dnp_col in col_map.get("dnp", []):
            if dnp_col < len(row) and row[dnp_col].strip() and _parse_dnp(row[dnp_col], ctx):
                dnp = True

        preferred_skus: dict[str, str] = {}
        dk_sku = _collapse_ws(_first_cell(row, col_map.get("digikey_sku")))
        if dk_sku:
            preferred_skus["digikey"] = dk_sku
        lcsc_raw = _collapse_ws(_first_cell(row, col_map.get("lcsc_code")))
        if lcsc_raw:
            try:
                preferred_skus["lcsc"] = format_lcsc_code(lcsc_raw)
            except ValueError:
                preferred_skus["lcsc"] = lcsc_raw

        bus_segment: str | None = None
        i2c_single: str | None = None
        i2c_multi: list[str] = []
        io_voltage_v: float | None = None
        group: str | None = None
        category: str | None = None
        scope = Scope.GLOBAL
        notes: str | None = None

        if generic_mode:
            bus_segment = _collapse_ws(_first_cell(row, col_map.get("bus_segment")))
            i2c_single, i2c_multi = _parse_i2c_addresses(
                _first_cell(row, col_map.get("i2c_address")), ctx
            )
            io_voltage_v = _parse_io_voltage(_first_cell(row, col_map.get("io_voltage_v")), ctx)
            group = _collapse_ws(_first_cell(row, col_map.get("group")))
            category = _collapse_ws(_first_cell(row, col_map.get("category")))
            scope = _parse_scope(_first_cell(row, col_map.get("scope")), ctx)
            notes = _collapse_ws(_first_cell(row, col_map.get("notes")))

        all_i2c = sorted({*i2c_multi, *([i2c_single] if i2c_single else [])})
        mfr_key = canonicalize_manufacturer(manufacturer) if manufacturer else ""
        base_key: tuple[Any, ...] = (
            normalize_mpn(mpn),
            mfr_key,
            value or "",
            package_code or "",
            dnp,
        )
        if generic_mode:
            merge_key = (
                *base_key,
                bus_segment or "",
                tuple(all_i2c),
                io_voltage_v,
                group or "",
                category or "",
                scope.value,
            )
        else:
            merge_key = base_key

        _merge_row_into_bucket(
            buckets,
            merge_key,
            refdes=refdes,
            qty_per_board=qty_per_board,
            mpn=mpn,
            manufacturer=manufacturer,
            package_code=package_code,
            category=category,
            description=description,
            value=value,
            group=group,
            dnp=dnp,
            scope=scope,
            preferred_skus=preferred_skus,
            bus_segment=bus_segment,
            i2c_addresses=all_i2c,
            io_voltage_v=io_voltage_v,
            notes=notes,
        )

    try:
        return BomDocument(
            project_name=_resolve_project_name(path, project_name),
            lines=_finalize_merged_lines(buckets),
        )
    except ValidationError as exc:
        raise BomSchemaError(f"Invalid BOM schema in {path}: {exc}") from exc


def import_bom_kicad_csv(path: Path, *, project_name: str | None = None) -> BomDocument:
    """Import a comma- or semicolon-delimited KiCad BOM CSV into a ``BomDocument``.

    Rows with a blank MPN fall back to the whitespace-normalized ``Value`` column; rows where
    both ``MPN`` and ``Value`` are empty raise ``BomSchemaError``. Duplicate rows sharing
    ``(mpn_norm, value, package_code, dnp)`` are merged by unioning sorted unique ``refdes``
    and summing ``qty_per_board``.
    """
    return _import_csv_common(
        path,
        project_name=project_name,
        generic_mode=False,
        label="KiCad BOM CSV",
    )


def import_bom_csv(path: Path, *, project_name: str | None = None) -> BomDocument:
    """Import a generic canonical BOM CSV into a ``BomDocument``.

    Supports all KiCad header aliases plus optional ``bus_segment``, ``i2c_address``,
    ``io_voltage_v``, ``group``, ``category``, ``scope``, and ``notes`` columns. Blank MPNs
    fall back to ``Value``; empty MPN + empty Value raises ``BomSchemaError``.
    """
    return _import_csv_common(
        path,
        project_name=project_name,
        generic_mode=True,
        label="BOM CSV",
    )


# ---------------------------------------------------------------------------
# KiCad XML Importer
# ---------------------------------------------------------------------------


def _record_xml_field(
    extracted: dict[str, tuple[int, str]],
    raw_name: str,
    raw_val: str | None,
) -> None:
    norm = _norm_header(raw_name)
    canonical = _HEADER_TO_FIELD.get(norm)
    if canonical is None:
        return
    cleaned = _collapse_ws(raw_val)
    if not cleaned:
        return
    prio = _ALIAS_PRIORITY.get(norm, 999)
    prev = extracted.get(canonical)
    if prev is None or prio < prev[0]:
        extracted[canonical] = (prio, cleaned)


def import_bom_kicad_xml(path: Path, *, project_name: str | None = None) -> BomDocument:
    """Import a KiCad netlist/BOM XML file into a ``BomDocument``.

    Rejects XML ``<!DOCTYPE`` and ``<!ENTITY`` declarations before parsing to prevent XXE and
    entity-expansion attacks. Rows with a blank MPN fall back to whitespace-normalized
    ``<value>``; components with both empty raise ``BomSchemaError``. Duplicate components
    sharing ``(mpn_norm, value, package_code, dnp)`` are grouped into one ``BomLine``.
    """
    text = _read_text_utf8(path, "KiCad BOM XML")
    if not text.strip():
        raise BomSchemaError(f"Empty KiCad BOM XML file: {path}")
    if _XML_DTD_OR_ENTITY_RE.search(text):
        raise BomSchemaError(
            f"XML DTD/ENTITY declarations are rejected for security reasons in {path}"
        )

    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise BomSchemaError(f"Malformed KiCad XML in {path}: {exc}") from exc

    components_el = root if root.tag == "components" else root.find("components")
    if components_el is None:
        raise BomSchemaError(f"Missing <components> element in KiCad XML: {path}")

    buckets: dict[tuple[Any, ...], _MergedRow] = {}
    for idx, comp in enumerate(components_el.findall("comp"), start=1):
        ctx = f"{path}:comp[{idx}]"
        ref_raw = (comp.attrib.get("ref") or "").strip()
        if not ref_raw:
            raise BomSchemaError(f"Missing required ref attribute on <comp> at {ctx}")
        refdes = _parse_refdes_tokens(ref_raw, ctx)

        value = _collapse_ws(comp.findtext("value"))
        footprint = _collapse_ws(comp.findtext("footprint"))
        libsource_el = comp.find("libsource")
        libsource_desc = (
            _collapse_ws(libsource_el.attrib.get("description"))
            if libsource_el is not None
            else None
        )

        # Collect <property name="..." value="..."> and <fields><field name="...">...</field>.
        # Track priority per canonical field so explicit MPN beats generic aliases.
        extracted: dict[str, tuple[int, str]] = {}
        dnp = False

        for prop in comp.findall("property"):
            prop_name = (prop.attrib.get("name") or "").strip()
            if not prop_name:
                continue
            norm_prop = _norm_header(prop_name)
            has_val_attr = "value" in prop.attrib
            prop_val = prop.attrib.get("value") if has_val_attr else prop.text
            if norm_prop in _DNP_FIELD_NAMES:
                # KiCad 7/8/9 emits <property name="dnp"/> or <property name="dnp" value=""/>
                # to mark a component DNP; only explicit falsy values disable it.
                if prop_val is None or not prop_val.strip() or _parse_dnp(prop_val, ctx):
                    dnp = True
                continue
            _record_xml_field(extracted, prop_name, prop_val)

        fields_el = comp.find("fields")
        if fields_el is not None:
            for field_el in fields_el.findall("field"):
                field_name = (field_el.attrib.get("name") or "").strip()
                if not field_name:
                    continue
                norm_field = _norm_header(field_name)
                field_val = field_el.text
                if norm_field in _DNP_FIELD_NAMES:
                    if field_val is not None and field_val.strip() and _parse_dnp(field_val, ctx):
                        dnp = True
                    continue
                _record_xml_field(extracted, field_name, field_val)

        if value is None and "value" in extracted:
            value = extracted["value"][1]
        mpn_raw = extracted["mpn"][1] if "mpn" in extracted else None
        mpn = _resolve_mpn_or_value(mpn_raw, value, ctx)

        package_code = footprint or (
            extracted["package_code"][1] if "package_code" in extracted else None
        )
        manufacturer = extracted["manufacturer"][1] if "manufacturer" in extracted else None
        description = extracted["description"][1] if "description" in extracted else libsource_desc
        category = extracted["category"][1] if "category" in extracted else None
        group = extracted["group"][1] if "group" in extracted else None
        bus_segment = extracted["bus_segment"][1] if "bus_segment" in extracted else None
        notes = extracted["notes"][1] if "notes" in extracted else None

        i2c_single, i2c_multi = _parse_i2c_addresses(
            extracted["i2c_address"][1] if "i2c_address" in extracted else None, ctx
        )
        all_i2c = sorted({*i2c_multi, *([i2c_single] if i2c_single else [])})
        io_voltage_v = _parse_io_voltage(
            extracted["io_voltage_v"][1] if "io_voltage_v" in extracted else None, ctx
        )
        preferred_skus: dict[str, str] = {}
        if "digikey_sku" in extracted:
            preferred_skus["digikey"] = extracted["digikey_sku"][1]
        if "lcsc_code" in extracted:
            raw_lcsc = extracted["lcsc_code"][1]
            try:
                preferred_skus["lcsc"] = format_lcsc_code(raw_lcsc)
            except ValueError:
                preferred_skus["lcsc"] = raw_lcsc

        mfr_key = canonicalize_manufacturer(manufacturer) if manufacturer else ""
        merge_key = (normalize_mpn(mpn), mfr_key, value or "", package_code or "", dnp)
        _merge_row_into_bucket(
            buckets,
            merge_key,
            refdes=refdes,
            qty_per_board=len(refdes),
            mpn=mpn,
            manufacturer=manufacturer,
            package_code=package_code,
            category=category,
            description=description,
            value=value,
            group=group,
            dnp=dnp,
            preferred_skus=preferred_skus,
            bus_segment=bus_segment,
            i2c_addresses=all_i2c,
            io_voltage_v=io_voltage_v,
            notes=notes,
        )

    try:
        return BomDocument(
            project_name=_resolve_project_name(path, project_name),
            lines=_finalize_merged_lines(buckets),
        )
    except ValidationError as exc:
        raise BomSchemaError(f"Invalid BOM schema in {path}: {exc}") from exc


# ---------------------------------------------------------------------------
# JSON Importer
# ---------------------------------------------------------------------------


_BOM_DOCUMENT_KEYS: frozenset[str] = frozenset(BomDocument.model_fields.keys())
_BOM_LINE_KEYS: frozenset[str] = frozenset(BomLine.model_fields.keys())


def _normalize_json_line(item: Any, ctx: str) -> BomLine:
    if not isinstance(item, Mapping):
        raise BomSchemaError(f"Expected JSON object for BOM line at {ctx}")

    # Fast path for canonical BomLine objects without alias/export-only keys.
    if set(item.keys()).issubset(_BOM_LINE_KEYS) and "refdes" in item:
        raw_mpn = item.get("mpn")
        raw_val = item.get("value")
        resolved_mpn = _resolve_mpn_or_value(
            str(raw_mpn) if raw_mpn is not None else None,
            str(raw_val) if raw_val is not None else None,
            ctx,
        )
        normalized_item = dict(item)
        normalized_item["mpn"] = resolved_mpn
        try:
            return BomLine.model_validate(normalized_item)
        except (ValidationError, BomSchemaError, ValueError) as exc:
            raise BomSchemaError(f"Invalid BOM line at {ctx}: {exc}") from exc

    # Simplified / alias-tolerant / exported-JSON line object.
    lowered: dict[str, Any] = {str(k).strip().lower(): v for k, v in item.items()}

    def _pick(*keys: str) -> Any:
        for key in keys:
            if key in lowered and lowered[key] is not None:
                return lowered[key]
        return None

    refdes_raw = _pick("refdes", "reference", "references", "designator", "designators", "ref")
    if refdes_raw is None:
        raise BomSchemaError(f"Missing required refdes field at {ctx}")
    if isinstance(refdes_raw, (str, list, tuple, set)):
        refdes = _parse_refdes_tokens(
            list(refdes_raw) if isinstance(refdes_raw, set) else refdes_raw, ctx
        )
    else:
        raise BomSchemaError(f"Invalid refdes type at {ctx}: {type(refdes_raw).__name__}")

    value_raw = _pick("value", "comment")
    value = _collapse_ws(str(value_raw)) if value_raw is not None else None
    mpn_raw = _pick("mpn", "manufacturer_part_number", "part_number", "partnumber")
    mpn = _resolve_mpn_or_value(str(mpn_raw) if mpn_raw is not None else None, value, ctx)

    qty_per_board = _parse_qty(_pick("qty_per_board", "qty", "quantity"), len(refdes), ctx)
    dnp = _parse_dnp(_pick("dnp", "exclude_from_bom", "do_not_populate"), ctx)
    scope = _parse_scope(_pick("scope"), ctx)
    io_voltage_v = _parse_io_voltage(_pick("io_voltage_v", "io_voltage"), ctx)

    i2c_single, i2c_multi_a = _parse_i2c_addresses(_pick("i2c_address"), ctx)
    i2c_b_single, i2c_multi_b = _parse_i2c_addresses(_pick("i2c_addresses"), ctx)
    all_i2c = sorted(
        {
            *i2c_multi_a,
            *i2c_multi_b,
            *([i2c_single] if i2c_single else []),
            *([i2c_b_single] if i2c_b_single else []),
        }
    )

    preferred_skus: dict[str, str] = {}
    raw_skus = _pick("preferred_skus")
    if isinstance(raw_skus, Mapping):
        for k, v in raw_skus.items():
            if v is not None and str(v).strip():
                preferred_skus[str(k).strip().lower()] = str(v).strip()
    dk_sku = _pick("digikey_sku", "digikey_part_number")
    if dk_sku is not None and str(dk_sku).strip():
        preferred_skus.setdefault("digikey", str(dk_sku).strip())
    lcsc_raw = _pick("lcsc_code", "lcsc", "lcsc_part_number")
    if lcsc_raw is not None and str(lcsc_raw).strip():
        try:
            preferred_skus.setdefault("lcsc", format_lcsc_code(str(lcsc_raw)))
        except ValueError:
            preferred_skus.setdefault("lcsc", str(lcsc_raw).strip())

    def _opt_str(*keys: str) -> str | None:
        val = _pick(*keys)
        return _collapse_ws(str(val)) if val is not None else None

    line_payload: dict[str, Any] = {
        "refdes": refdes,
        "qty_per_board": qty_per_board,
        "mpn": mpn,
        "manufacturer": _opt_str("manufacturer", "mfr", "mfg"),
        "package_code": _opt_str("package_code", "package", "footprint"),
        "category": _opt_str("category"),
        "description": _opt_str("description", "desc"),
        "value": value,
        "group": _opt_str("group", "subsystem"),
        "dnp": dnp,
        "scope": scope,
        "preferred_skus": preferred_skus,
        "bus_segment": _opt_str("bus_segment", "bus"),
        "i2c_address": all_i2c[0] if all_i2c else None,
        "i2c_addresses": all_i2c if len(all_i2c) > 1 else [],
        "io_voltage_v": io_voltage_v,
        "notes": _opt_str("notes", "note"),
    }
    if "approved_alternates" in lowered and lowered["approved_alternates"] is not None:
        line_payload["approved_alternates"] = lowered["approved_alternates"]
    if "acknowledged_errata" in lowered and lowered["acknowledged_errata"] is not None:
        line_payload["acknowledged_errata"] = lowered["acknowledged_errata"]

    try:
        return BomLine.model_validate(line_payload)
    except (ValidationError, BomSchemaError, ValueError) as exc:
        raise BomSchemaError(f"Invalid BOM line at {ctx}: {exc}") from exc


def import_bom_json(path: Path, *, project_name: str | None = None) -> BomDocument:
    """Import a canonical ``BomDocument`` JSON, exported BOM JSON, or simplified JSON array."""
    text = _read_text_utf8(path, "BOM JSON")
    if not text.strip():
        raise BomSchemaError(f"Empty BOM JSON file: {path}")
    try:
        parsed = orjson.loads(text)
    except orjson.JSONDecodeError as exc:
        raise BomSchemaError(f"Invalid JSON in BOM file {path}: {exc}") from exc

    if isinstance(parsed, list):
        lines = [_normalize_json_line(item, f"{path}:lines[{i}]") for i, item in enumerate(parsed)]
        try:
            return BomDocument(
                project_name=_resolve_project_name(path, project_name),
                lines=lines,
            )
        except ValidationError as exc:
            raise BomSchemaError(f"Invalid BOM JSON schema in {path}: {exc}") from exc

    if not isinstance(parsed, dict):
        raise BomSchemaError(f"Expected JSON object or array at root of {path}")

    if "schema_version" in parsed and parsed["schema_version"] != "epf.bom.v1":
        raise BomSchemaError(
            f"Unsupported BOM JSON schema_version {parsed['schema_version']!r} in {path}"
        )

    # Strict canonical BomDocument when all keys belong to BomDocument and schema_version matches.
    if (
        parsed.get("schema_version") == "epf.bom.v1"
        and set(parsed.keys()).issubset(_BOM_DOCUMENT_KEYS)
        and isinstance(parsed.get("lines"), list)
    ):
        raw_lines = parsed["lines"]
        validated_lines = [
            _normalize_json_line(item, f"{path}:lines[{i}]") for i, item in enumerate(raw_lines)
        ]
        doc_payload = dict(parsed)
        doc_payload["lines"] = [line.model_dump(mode="python") for line in validated_lines]
        if project_name is not None and project_name.strip():
            doc_payload["project_name"] = project_name.strip()
        try:
            return BomDocument.model_validate(doc_payload)
        except ValidationError as exc:
            raise BomSchemaError(f"Invalid BomDocument schema in {path}: {exc}") from exc

    # Simplified {"lines": [...]} or exported JSON payload.
    if "lines" not in parsed or not isinstance(parsed["lines"], list):
        raise BomSchemaError(f"JSON BOM object in {path} must contain a 'lines' array")

    lines = [
        _normalize_json_line(item, f"{path}:lines[{i}]") for i, item in enumerate(parsed["lines"])
    ]
    resolved_name = (
        project_name.strip()
        if project_name is not None and project_name.strip()
        else _collapse_ws(str(parsed["project_name"]))
        if parsed.get("project_name") is not None
        else _resolve_project_name(path, None)
    )
    doc_kwargs: dict[str, Any] = {
        "project_name": resolved_name or "unnamed-project",
        "lines": lines,
    }
    if isinstance(parsed.get("revision"), str) and parsed["revision"].strip():
        doc_kwargs["revision"] = parsed["revision"].strip()
    if isinstance(parsed.get("currency"), str) and parsed["currency"].strip():
        doc_kwargs["currency"] = parsed["currency"].strip()
    if "default_build_quantities" in parsed:
        doc_kwargs["default_build_quantities"] = parsed["default_build_quantities"]
    if "attrition_rules" in parsed:
        doc_kwargs["attrition_rules"] = parsed["attrition_rules"]
    if "pcba_fees" in parsed:
        doc_kwargs["pcba_fees"] = parsed["pcba_fees"]

    try:
        return BomDocument.model_validate(doc_kwargs)
    except ValidationError as exc:
        raise BomSchemaError(f"Invalid BOM JSON schema in {path}: {exc}") from exc


def import_bom(
    path: Path,
    fmt: BomImportFormat | str,
    *,
    project_name: str | None = None,
) -> BomDocument:
    """Import a BOM file from ``kicad`` (CSV or XML), ``csv``, or ``json`` format."""
    norm_fmt = fmt.value if isinstance(fmt, BomImportFormat) else str(fmt).strip().lower()

    if norm_fmt in ("kicad_csv", "kicad-csv"):
        return import_bom_kicad_csv(path, project_name=project_name)
    if norm_fmt in ("kicad_xml", "kicad-xml"):
        return import_bom_kicad_xml(path, project_name=project_name)

    try:
        parsed_fmt = BomImportFormat(norm_fmt)
    except ValueError as exc:
        raise BomSchemaError(f"Unsupported BOM import format: {fmt!r}") from exc

    if parsed_fmt == BomImportFormat.CSV:
        return import_bom_csv(path, project_name=project_name)
    if parsed_fmt == BomImportFormat.JSON:
        return import_bom_json(path, project_name=project_name)

    # BomImportFormat.KICAD: detect XML vs CSV by suffix, falling back to content sniffing.
    suffix = path.suffix.lower()
    if suffix == ".xml":
        return import_bom_kicad_xml(path, project_name=project_name)
    if suffix == ".csv":
        return import_bom_kicad_csv(path, project_name=project_name)

    preview = _read_text_utf8(path, "KiCad BOM").lstrip()
    if preview.startswith("<"):
        return import_bom_kicad_xml(path, project_name=project_name)
    return import_bom_kicad_csv(path, project_name=project_name)


# ---------------------------------------------------------------------------
# Read-Only Lookup & NDA Isolation Helpers for Exporters
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _ResolvedLine:
    line: BomLine
    is_nda: bool
    mpn: str
    value: str | None
    group: str | None
    bus_segment: str | None
    manufacturer: str
    package_code: str
    category: str
    description: str
    digikey_sku: str
    lcsc_code: str
    pcba_tier: PcbaTier


def _validate_build_qty(build_qty: int) -> int:
    if isinstance(build_qty, bool) or not isinstance(build_qty, int) or build_qty < 1:
        raise BomSchemaError(f"build_qty must be an integer >= 1, got {build_qty!r}")
    return build_qty


def _sorted_bom_lines(bom: BomDocument) -> list[BomLine]:
    return sorted(
        bom.lines,
        key=lambda line: (line.line_id, normalize_mpn(line.mpn), line.dnp),
    )


def _lookup_part_readonly(
    db: Database | None,
    mpn: str,
    manufacturer: str | None,
) -> tuple[CanonicalPart | None, list[DistributorOffer]]:
    """Strictly read-only ``SELECT`` lookup for a part and its offers in ``db``."""
    if db is None:
        return (None, [])
    mpn_norm = normalize_mpn(mpn)
    if not mpn_norm:
        return (None, [])

    part: CanonicalPart | None = None
    explicit_mfr_norm: str | None = None
    if manufacturer and manufacturer.strip():
        cand_mfr = canonicalize_manufacturer(manufacturer)
        explicit_mfr_norm = cand_mfr if cand_mfr != "unknown" else None
        part = db.find_part_by_mpn(cand_mfr, mpn_norm)

    if part is None:
        if explicit_mfr_norm is not None:
            # Never silently fall back to a different known manufacturer's SKU.
            row = db.connection.execute(
                """
                SELECT part_id FROM parts
                WHERE mpn_norm = ? AND manufacturer_norm = 'unknown'
                ORDER BY part_id ASC
                LIMIT 1
                """,
                (mpn_norm,),
            ).fetchone()
        else:
            row = db.connection.execute(
                """
                SELECT part_id FROM parts
                WHERE mpn_norm = ?
                ORDER BY manufacturer_norm ASC, part_id ASC
                LIMIT 1
                """,
                (mpn_norm,),
            ).fetchone()
        if row is not None:
            part = db.get_part(str(row["part_id"]))

    if part is None:
        return (None, [])
    offers = db.get_offers_for_part(part.part_id)
    return (part, offers)


def _sku_conflicts_with_manufacturer(
    db: Database | None,
    jlcpcb_catalog: JlcpcbCatalog | None,
    *,
    provider_names: tuple[str, ...],
    sku: str,
    explicit_mfr_norm: str | None,
) -> bool:
    if explicit_mfr_norm is None:
        return False
    if db is not None:
        tbl = db.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'distributor_offers'"
        ).fetchone()
        if tbl is not None:
            placeholders = ", ".join("?" for _ in provider_names)
            row = db.connection.execute(
                f"""
                SELECT part_id FROM distributor_offers
                WHERE LOWER(provider) IN ({placeholders}) AND UPPER(distributor_sku) = UPPER(?)
                LIMIT 1
                """,
                (*(p.lower() for p in provider_names), sku),
            ).fetchone()
            if row is not None:
                part = db.get_part(str(row["part_id"]))
                if part is not None and part.manufacturer_norm not in (
                    explicit_mfr_norm,
                    "unknown",
                ):
                    return True
    if jlcpcb_catalog is not None and jlcpcb_catalog.exists and "lcsc" in provider_names:
        cand = jlcpcb_catalog.get_by_lcsc(sku)
        if cand is not None and cand.part.manufacturer_norm not in (
            explicit_mfr_norm,
            "unknown",
        ):
            return True
    return False


def _select_digikey_sku(
    line: BomLine,
    offers: Sequence[DistributorOffer],
    *,
    db: Database | None = None,
) -> str:
    explicit_mfr_norm: str | None = None
    if line.manufacturer and line.manufacturer.strip():
        cand_mfr = canonicalize_manufacturer(line.manufacturer)
        explicit_mfr_norm = cand_mfr if cand_mfr != "unknown" else None

    for key, sku in line.preferred_skus.items():
        if key.strip().lower() in ("digikey", "dk") and sku.strip():
            cleaned = sku.strip()
            if contains_private_path(cleaned):
                continue
            if _sku_conflicts_with_manufacturer(
                db,
                None,
                provider_names=("digikey",),
                sku=cleaned,
                explicit_mfr_norm=explicit_mfr_norm,
            ):
                continue
            return cleaned
    dk_offers = [
        o
        for o in offers
        if o.provider.strip().lower() == "digikey" and not contains_private_path(o.distributor_sku)
    ]
    if not dk_offers:
        return ""
    dk_offers.sort(
        key=lambda o: (
            0 if o.stock_qty > 0 else 1,
            o.moq,
            -o.stock_qty,
            o.distributor_sku,
        )
    )
    return dk_offers[0].distributor_sku


def _select_lcsc_and_tier(
    line: BomLine,
    offers: Sequence[DistributorOffer],
    jlcpcb_catalog: JlcpcbCatalog | None,
    *,
    db: Database | None = None,
) -> tuple[str, PcbaTier]:
    explicit_mfr_norm: str | None = None
    if line.manufacturer and line.manufacturer.strip():
        cand_mfr = canonicalize_manufacturer(line.manufacturer)
        explicit_mfr_norm = cand_mfr if cand_mfr != "unknown" else None

    preferred_lcsc = ""
    for key, sku in line.preferred_skus.items():
        if key.strip().lower() in ("lcsc", "jlcpcb") and sku.strip():
            raw_sku = sku.strip()
            if contains_private_path(raw_sku):
                continue
            try:
                cand_lcsc = format_lcsc_code(raw_sku)
            except ValueError:
                cand_lcsc = raw_sku.upper()
            if _sku_conflicts_with_manufacturer(
                db,
                jlcpcb_catalog,
                provider_names=("lcsc", "jlcpcb"),
                sku=cand_lcsc,
                explicit_mfr_norm=explicit_mfr_norm,
            ):
                continue
            preferred_lcsc = cand_lcsc
            break

    lcsc_offers = [
        o
        for o in offers
        if o.provider.strip().lower() in ("lcsc", "jlcpcb")
        and not contains_private_path(o.distributor_sku)
    ]
    if preferred_lcsc:
        for offer in lcsc_offers:
            if offer.distributor_sku.strip().upper() == preferred_lcsc:
                return (preferred_lcsc, offer.pcba_tier)
        if jlcpcb_catalog is not None and jlcpcb_catalog.exists:
            cand = jlcpcb_catalog.get_by_lcsc(preferred_lcsc)
            if (
                cand is not None
                and cand.offers
                and (
                    explicit_mfr_norm is None
                    or cand.part.manufacturer_norm in (explicit_mfr_norm, "unknown")
                )
            ):
                return (preferred_lcsc, cand.offers[0].pcba_tier)
        return (preferred_lcsc, PcbaTier.NONE)

    if lcsc_offers:
        lcsc_offers.sort(
            key=lambda o: (
                _PCBA_TIER_RANK.get(o.pcba_tier, 99),
                0 if o.stock_qty > 0 else 1,
                -o.stock_qty,
                o.distributor_sku,
            )
        )
        chosen = lcsc_offers[0]
        return (chosen.distributor_sku.strip().upper(), chosen.pcba_tier)

    if jlcpcb_catalog is not None and jlcpcb_catalog.exists:
        candidates = (
            jlcpcb_catalog.lookup_by_mpn(line.mpn, line.manufacturer) if line.manufacturer else []
        )
        if not candidates:
            mpn_only = jlcpcb_catalog.lookup_by_mpn(line.mpn)
            candidates = (
                [c for c in mpn_only if c.part.manufacturer_norm == "unknown"]
                if explicit_mfr_norm is not None
                else mpn_only
            )
        if candidates:
            candidates_with_offer = [c for c in candidates if c.offers]
            if candidates_with_offer:
                candidates_with_offer.sort(
                    key=lambda c: (
                        _PCBA_TIER_RANK.get(c.offers[0].pcba_tier, 99),
                        0 if c.offers[0].stock_qty > 0 else 1,
                        -c.offers[0].stock_qty,
                        c.offers[0].distributor_sku,
                    )
                )
                best_offer = candidates_with_offer[0].offers[0]
                return (best_offer.distributor_sku.strip().upper(), best_offer.pcba_tier)

    return ("", PcbaTier.NONE)


def _resolve_line(
    line: BomLine,
    *,
    global_db: Database | None,
    project_db: Database | None,
    jlcpcb_catalog: JlcpcbCatalog | None,
) -> _ResolvedLine:
    part: CanonicalPart | None = None
    offers: list[DistributorOffer] = []

    if line.scope == Scope.PROJECT:
        part, offers = _lookup_part_readonly(project_db, line.mpn, line.manufacturer)
    else:
        part, offers = _lookup_part_readonly(global_db, line.mpn, line.manufacturer)

    is_nda = line.scope == Scope.PROJECT or (
        part is not None and (part.is_custom_nda or part.scope == Scope.PROJECT)
    )

    safe_mpn = sanitize_private_text(line.mpn, replacement="redacted") or "redacted"
    safe_value = sanitize_private_text(line.value, replacement=None)
    safe_group = sanitize_private_text(line.group, replacement=None)
    safe_bus_segment = sanitize_private_text(line.bus_segment, replacement=None)

    manufacturer = line.manufacturer or (
        part.manufacturer_display if part is not None and part.manufacturer_display else ""
    )
    manufacturer = sanitize_private_text(manufacturer, replacement="") or ""
    package_code = line.package_code or (part.package_code if part is not None else None) or ""
    package_code = sanitize_private_text(package_code, replacement="") or ""
    category = line.category or (part.category if part is not None else None) or ""
    category = sanitize_private_text(category, replacement="") or ""
    if is_nda:
        description = _NDA_REDACTED_LABEL
    else:
        raw_desc = line.description or (part.description if part is not None else None) or ""
        description = sanitize_private_text(raw_desc, replacement="") or ""

    scope_db = project_db if line.scope == Scope.PROJECT else global_db
    digikey_sku = _select_digikey_sku(line, offers, db=scope_db)
    if contains_private_path(digikey_sku):
        digikey_sku = ""
    lcsc_code, pcba_tier = _select_lcsc_and_tier(
        line,
        offers,
        None if is_nda else jlcpcb_catalog,
        db=scope_db,
    )
    if contains_private_path(lcsc_code):
        lcsc_code = ""
        pcba_tier = PcbaTier.NONE

    return _ResolvedLine(
        line=line,
        is_nda=is_nda,
        mpn=safe_mpn,
        value=safe_value,
        group=safe_group,
        bus_segment=safe_bus_segment,
        manufacturer=manufacturer,
        package_code=package_code,
        category=category,
        description=description,
        digikey_sku=digikey_sku,
        lcsc_code=lcsc_code,
        pcba_tier=pcba_tier,
    )


def _tally_pcba_tier(
    summary: dict[str, int],
    lcsc_code: str,
    pcba_tier: PcbaTier,
) -> str:
    """Update ``summary`` in-place and return display tier label for CSV/JSON."""
    if not lcsc_code:
        summary["missing"] += 1
        return "missing"
    if pcba_tier == PcbaTier.BASIC:
        summary["basic"] += 1
        return PcbaTier.BASIC.value
    if pcba_tier == PcbaTier.PREFERRED:
        summary["preferred"] += 1
        return PcbaTier.PREFERRED.value
    if pcba_tier == PcbaTier.EXTENDED:
        summary["extended"] += 1
        return PcbaTier.EXTENDED.value
    summary["missing"] += 1
    return PcbaTier.NONE.value


def _render_csv(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow([_csv_safe(cell) for cell in row])
    return buf.getvalue()


def _compute_order_qty(
    bom: BomDocument,
    line: BomLine,
    package_code: str,
    *,
    build_qty: int,
    include_attrition: bool,
) -> tuple[int, int]:
    """Return ``(order_qty, attrition_qty)`` for a non-DNP line."""
    base_qty = build_qty * line.qty_per_board
    if not include_attrition:
        return (base_qty, 0)
    attrition = compute_attrition(package_code or None, base_qty, bom.attrition_rules)
    return (base_qty + attrition, attrition)


# ---------------------------------------------------------------------------
# Exporters
# ---------------------------------------------------------------------------


def export_bom_digikey_csv(
    bom: BomDocument,
    *,
    build_qty: int = 1,
    include_attrition: bool = True,
    global_db: Database | None = None,
    project_db: Database | None = None,
    output_path: Path | None = None,
) -> BomExportResult:
    """Export a DigiKey myLists / BOM CSV (skips DNP lines, applies attrition, redacts NDA)."""
    qty = _validate_build_qty(build_qty)
    rows: list[list[str]] = []
    warnings: list[str] = []
    skipped_dnp = 0
    nda_redacted = 0

    for line in _sorted_bom_lines(bom):
        if line.dnp:
            skipped_dnp += 1
            continue
        resolved = _resolve_line(
            line,
            global_db=global_db,
            project_db=project_db,
            jlcpcb_catalog=None,
        )
        order_qty, _ = _compute_order_qty(
            bom,
            line,
            resolved.package_code,
            build_qty=qty,
            include_attrition=include_attrition,
        )
        if resolved.is_nda:
            nda_redacted += 1
            notes = _NDA_NOTES_LABEL
            warnings.append(
                f"Line {line.line_id} ({resolved.mpn}): NDA/project-scoped metadata redacted."
            )
        else:
            notes = sanitize_private_text(line.notes, replacement="") or ""

        if not resolved.digikey_sku:
            warnings.append(f"Line {line.line_id} ({resolved.mpn}): no DigiKey SKU resolved.")

        rows.append(
            [
                resolved.digikey_sku,
                resolved.mpn,
                resolved.manufacturer,
                str(order_qty),
                line.line_id,
                resolved.description,
                notes,
            ]
        )

    content = _render_csv(_DIGIKEY_COLUMNS, rows)
    if output_path is not None:
        _atomic_write_text(output_path, content)

    return BomExportResult(
        format=BomExportFormat.DIGIKEY,
        output_path=str(output_path) if output_path is not None else None,
        content=content,
        row_count=len(rows),
        skipped_dnp_count=skipped_dnp,
        nda_redacted_count=nda_redacted,
        pcba_tier_summary={},
        warnings=warnings,
    )


def export_bom_jlcpcb_csv(
    bom: BomDocument,
    *,
    build_qty: int = 1,
    include_attrition: bool = True,
    global_db: Database | None = None,
    project_db: Database | None = None,
    jlcpcb_catalog: JlcpcbCatalog | None = None,
    output_path: Path | None = None,
) -> BomExportResult:
    """Export a JLCPCB PCBA BOM CSV with LCSC codes and Basic/Preferred/Extended summary."""
    qty = _validate_build_qty(build_qty)
    rows: list[list[str]] = []
    warnings: list[str] = []
    skipped_dnp = 0
    nda_redacted = 0
    tier_summary: dict[str, int] = {
        "basic": 0,
        "preferred": 0,
        "extended": 0,
        "missing": 0,
    }

    for line in _sorted_bom_lines(bom):
        if line.dnp:
            skipped_dnp += 1
            continue
        resolved = _resolve_line(
            line,
            global_db=global_db,
            project_db=project_db,
            jlcpcb_catalog=jlcpcb_catalog,
        )
        order_qty, _ = _compute_order_qty(
            bom,
            line,
            resolved.package_code,
            build_qty=qty,
            include_attrition=include_attrition,
        )
        tier_label = _tally_pcba_tier(tier_summary, resolved.lcsc_code, resolved.pcba_tier)
        if not resolved.lcsc_code:
            warnings.append(f"Line {line.line_id} ({resolved.mpn}): missing LCSC part number.")
        if resolved.is_nda:
            nda_redacted += 1
            warnings.append(
                f"Line {line.line_id} ({resolved.mpn}): NDA/project-scoped metadata redacted."
            )

        comment = resolved.value or resolved.mpn
        rows.append(
            [
                comment,
                line.line_id,
                resolved.package_code,
                resolved.lcsc_code,
                tier_label,
                str(order_qty),
                resolved.mpn,
            ]
        )

    content = _render_csv(_JLCPCB_COLUMNS, rows)
    if output_path is not None:
        _atomic_write_text(output_path, content)

    return BomExportResult(
        format=BomExportFormat.JLCPCB,
        output_path=str(output_path) if output_path is not None else None,
        content=content,
        row_count=len(rows),
        skipped_dnp_count=skipped_dnp,
        nda_redacted_count=nda_redacted,
        pcba_tier_summary=tier_summary,
        warnings=warnings,
    )


def export_bom_kicad_csv(
    bom: BomDocument,
    *,
    global_db: Database | None = None,
    project_db: Database | None = None,
    output_path: Path | None = None,
) -> BomExportResult:
    """Export a KiCad BOM CSV (includes DNP lines explicitly marked ``DNP``)."""
    rows: list[list[str]] = []
    warnings: list[str] = []
    nda_redacted = 0

    for line in _sorted_bom_lines(bom):
        resolved = _resolve_line(
            line,
            global_db=global_db,
            project_db=project_db,
            jlcpcb_catalog=None,
        )
        if resolved.is_nda:
            nda_redacted += 1
            warnings.append(
                f"Line {line.line_id} ({resolved.mpn}): NDA/project-scoped metadata redacted."
            )
        rows.append(
            [
                line.line_id,
                resolved.value or resolved.mpn,
                resolved.package_code,
                str(line.qty_per_board),
                resolved.manufacturer,
                resolved.mpn,
                "DNP" if line.dnp else "",
                resolved.description,
            ]
        )

    content = _render_csv(_KICAD_COLUMNS, rows)
    if output_path is not None:
        _atomic_write_text(output_path, content)

    return BomExportResult(
        format=BomExportFormat.KICAD,
        output_path=str(output_path) if output_path is not None else None,
        content=content,
        row_count=len(rows),
        skipped_dnp_count=0,
        nda_redacted_count=nda_redacted,
        pcba_tier_summary={},
        warnings=warnings,
    )


def export_bom_csv(
    bom: BomDocument,
    *,
    build_qty: int = 1,
    include_attrition: bool = False,
    global_db: Database | None = None,
    project_db: Database | None = None,
    jlcpcb_catalog: JlcpcbCatalog | None = None,
    output_path: Path | None = None,
) -> BomExportResult:
    """Export a deterministic canonical generic BOM CSV suitable for downstream tooling."""
    qty = _validate_build_qty(build_qty)
    rows: list[list[str]] = []
    warnings: list[str] = []
    nda_redacted = 0
    tier_summary: dict[str, int] = {
        "basic": 0,
        "preferred": 0,
        "extended": 0,
        "missing": 0,
    }

    for line in _sorted_bom_lines(bom):
        resolved = _resolve_line(
            line,
            global_db=global_db,
            project_db=project_db,
            jlcpcb_catalog=jlcpcb_catalog,
        )
        if line.dnp:
            row_build_qty = 0
            tier_label = resolved.pcba_tier.value if resolved.lcsc_code else "missing"
        else:
            row_build_qty, _ = _compute_order_qty(
                bom,
                line,
                resolved.package_code,
                build_qty=qty,
                include_attrition=include_attrition,
            )
            tier_label = _tally_pcba_tier(tier_summary, resolved.lcsc_code, resolved.pcba_tier)

        if resolved.is_nda:
            nda_redacted += 1
            warnings.append(
                f"Line {line.line_id} ({resolved.mpn}): NDA/project-scoped metadata redacted."
            )

        rows.append(
            [
                line.line_id,
                line.line_id,
                str(line.qty_per_board),
                str(row_build_qty),
                resolved.mpn,
                resolved.manufacturer,
                resolved.package_code,
                resolved.category,
                "true" if line.dnp else "false",
                line.scope.value,
                resolved.digikey_sku,
                resolved.lcsc_code,
                tier_label,
                resolved.bus_segment or "",
                ",".join(line.all_i2c_addresses()),
                "" if line.io_voltage_v is None else f"{line.io_voltage_v:g}",
            ]
        )

    content = _render_csv(_GENERIC_CSV_COLUMNS, rows)
    if output_path is not None:
        _atomic_write_text(output_path, content)

    return BomExportResult(
        format=BomExportFormat.CSV,
        output_path=str(output_path) if output_path is not None else None,
        content=content,
        row_count=len(rows),
        skipped_dnp_count=0,
        nda_redacted_count=nda_redacted,
        pcba_tier_summary=tier_summary,
        warnings=warnings,
    )


def export_bom_json(
    bom: BomDocument,
    *,
    build_qty: int = 1,
    include_attrition: bool = False,
    global_db: Database | None = None,
    project_db: Database | None = None,
    jlcpcb_catalog: JlcpcbCatalog | None = None,
    output_path: Path | None = None,
) -> BomExportResult:
    """Export a deterministic sorted-key JSON BOM with NDA paths/blob refs strictly stripped."""
    qty = _validate_build_qty(build_qty)
    resolved_lines: list[dict[str, Any]] = []
    warnings: list[str] = []
    nda_redacted = 0
    tier_summary: dict[str, int] = {
        "basic": 0,
        "preferred": 0,
        "extended": 0,
        "missing": 0,
    }

    for line in _sorted_bom_lines(bom):
        resolved = _resolve_line(
            line,
            global_db=global_db,
            project_db=project_db,
            jlcpcb_catalog=jlcpcb_catalog,
        )
        if line.dnp:
            order_qty = 0
            attrition_qty = 0
            tier_label = resolved.pcba_tier.value if resolved.lcsc_code else "missing"
        else:
            order_qty, attrition_qty = _compute_order_qty(
                bom,
                line,
                resolved.package_code,
                build_qty=qty,
                include_attrition=include_attrition,
            )
            tier_label = _tally_pcba_tier(tier_summary, resolved.lcsc_code, resolved.pcba_tier)

        if resolved.is_nda:
            nda_redacted += 1
            warnings.append(
                f"Line {line.line_id} ({resolved.mpn}): NDA/project-scoped metadata redacted."
            )

        # Strictly omit local filesystem paths (symbol_path) and NDA blob/datasheet references.
        resolved_lines.append(
            {
                "attrition_qty": attrition_qty,
                "build_qty": order_qty,
                "bus_segment": resolved.bus_segment,
                "category": resolved.category or None,
                "description": resolved.description or None,
                "digikey_sku": resolved.digikey_sku or None,
                "dnp": line.dnp,
                "group": resolved.group,
                "i2c_address": line.i2c_address,
                "i2c_addresses": line.all_i2c_addresses(),
                "io_voltage_v": line.io_voltage_v,
                "lcsc_code": resolved.lcsc_code or None,
                "line_id": line.line_id,
                "manufacturer": resolved.manufacturer or None,
                "mpn": resolved.mpn,
                "nda_redacted": resolved.is_nda,
                "notes": None if resolved.is_nda else sanitize_private_text(line.notes),
                "package_code": resolved.package_code or None,
                "pcba_tier": tier_label,
                "qty_per_board": line.qty_per_board,
                "refdes": list(line.refdes),
                "scope": line.scope.value,
                "value": resolved.value,
            }
        )

    payload: dict[str, Any] = {
        "build_qty": qty,
        "currency": bom.currency,
        "lines": resolved_lines,
        "pcba_tier_summary": tier_summary,
        "project_name": bom.project_name,
        "revision": bom.revision,
        "schema_version": bom.schema_version,
    }
    content = (
        orjson.dumps(payload, option=orjson.OPT_INDENT_2 | orjson.OPT_SORT_KEYS).decode("utf-8")
        + "\n"
    )
    if output_path is not None:
        _atomic_write_text(output_path, content)

    return BomExportResult(
        format=BomExportFormat.JSON,
        output_path=str(output_path) if output_path is not None else None,
        content=content,
        row_count=len(resolved_lines),
        skipped_dnp_count=0,
        nda_redacted_count=nda_redacted,
        pcba_tier_summary=tier_summary,
        warnings=warnings,
    )


def export_bom(
    bom: BomDocument,
    fmt: BomExportFormat | str,
    *,
    build_qty: int = 1,
    include_attrition: bool = True,
    global_db: Database | None = None,
    project_db: Database | None = None,
    jlcpcb_catalog: JlcpcbCatalog | None = None,
    output_path: Path | None = None,
) -> BomExportResult:
    """Export a ``BomDocument`` to ``digikey``, ``jlcpcb``, ``kicad``, ``csv``, or ``json``."""
    if isinstance(fmt, BomExportFormat):
        parsed_fmt = fmt
    else:
        try:
            parsed_fmt = BomExportFormat(str(fmt).strip().lower())
        except ValueError as exc:
            raise BomSchemaError(f"Unsupported BOM export format: {fmt!r}") from exc

    if parsed_fmt == BomExportFormat.DIGIKEY:
        return export_bom_digikey_csv(
            bom,
            build_qty=build_qty,
            include_attrition=include_attrition,
            global_db=global_db,
            project_db=project_db,
            output_path=output_path,
        )
    if parsed_fmt == BomExportFormat.JLCPCB:
        return export_bom_jlcpcb_csv(
            bom,
            build_qty=build_qty,
            include_attrition=include_attrition,
            global_db=global_db,
            project_db=project_db,
            jlcpcb_catalog=jlcpcb_catalog,
            output_path=output_path,
        )
    if parsed_fmt == BomExportFormat.KICAD:
        return export_bom_kicad_csv(
            bom,
            global_db=global_db,
            project_db=project_db,
            output_path=output_path,
        )
    if parsed_fmt == BomExportFormat.CSV:
        return export_bom_csv(
            bom,
            build_qty=build_qty,
            include_attrition=include_attrition,
            global_db=global_db,
            project_db=project_db,
            jlcpcb_catalog=jlcpcb_catalog,
            output_path=output_path,
        )
    return export_bom_json(
        bom,
        build_qty=build_qty,
        include_attrition=include_attrition,
        global_db=global_db,
        project_db=project_db,
        jlcpcb_catalog=jlcpcb_catalog,
        output_path=output_path,
    )


__all__ = [
    "BomExportResult",
    "export_bom",
    "export_bom_csv",
    "export_bom_digikey_csv",
    "export_bom_jlcpcb_csv",
    "export_bom_json",
    "export_bom_kicad_csv",
    "import_bom",
    "import_bom_csv",
    "import_bom_json",
    "import_bom_kicad_csv",
    "import_bom_kicad_xml",
]
