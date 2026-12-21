"""ECAD readiness models, KiCad footprint parser, STEP/EasyEDA validation, and parity gate (M3)."""

from __future__ import annotations

import math
import re
import sqlite3
import statistics
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import orjson
from pydantic import Field, field_validator

from epf.core.blobs import BlobError, BlobStore, validate_sha256
from epf.core.db import (
    Database,
    resolve_global_blobs_dir,
    resolve_global_db_path,
    resolve_project_blobs_dir,
    resolve_project_db_path,
)
from epf.core.models import CanonicalPart, EpfModel, Scope, new_id, utc_now
from epf.core.units import canonicalize_manufacturer, normalize_mpn
from epf.silicon_truth.parsers.kicad_sym import (
    KicadSymParseError,
    SExpr,
    extract_kicad_symbol_properties,
    list_kicad_symbols,
    parse_kicad_sym_text,
    parse_sexpr,
)
from epf.silicon_truth.pinmap_models import OpenSymbolV1, PinMap
from epf.silicon_truth.pinmap_store import (
    get_pinmap,
    list_pinmaps,
    resolve_base_electrical_key,
)

_EASYEDA_ID_RE = re.compile(r"^C[0-9]+$")
_EXPOSED_PAD_NAME_RE = re.compile(
    r"^(?:EP\d*|EPAD\d*|PAD\d*|THERMAL\d*|EXP\d*|EXPOSED(?:_?PAD)?\d*|TPAD\d*|SLUG|HEATSINK)$",
    re.IGNORECASE,
)
_EXPOSED_PAD_PIN_NAME_EXACT: frozenset[str] = frozenset(
    {
        "EP",
        "EPAD",
        "EXPOSED_PAD",
        "THERMAL_PAD",
        "THERMAL",
        "THERMALPAD",
        "DAP",
        "TAB",
        "HEATSINK",
        "SLUG",
        "EP_GND",
        "GND_EP",
        "PGND_EP",
        "EXP_PAD",
        "EXP",
        "TPAD",
    }
)
_EXPOSED_PAD_PIN_NAME_TOKEN_RE = re.compile(
    r"^(?:EP\d*|EPAD\d*|TPAD\d*|EXPOSED\d*|THERMAL\d*|THERMALPAD\d*|DAP\d*|TAB\d*|HEATSINK\d*|SLUG\d*)$",
    re.IGNORECASE,
)
_FOOTPRINT_EP_NAME_RE = re.compile(r"(?:[-_]1?EP(?:[-_]|$)|THERMALPAD)", re.IGNORECASE)
_STEP_HEADER_PREFIX = b"ISO-10303-21;"

# Exposed-pad geometric heuristic thresholds (KiCad .kicad_mod dimensions in mm).
# A center SMD pad is classified as an exposed thermal pad when:
#   1. The footprint has at least 4 unique electrical pads (avoids 2-3 pad passives/SOT-23),
#   2. Pad area >= 3.0x the median electrical pad area AND >= 0.5 mm^2, AND
#   3. Pad center lies within max(25% of pad-array bounding span, 0.5 mm) of the bounding center.
_EP_MIN_ELECTRICAL_PADS = 4
_EP_MIN_AREA_RATIO = 3.0
_EP_MIN_AREA_MM2 = 0.5
_EP_MAX_CENTER_SPAN_FRAC = 0.25
_EP_MIN_CENTER_RADIUS_MM = 0.5


class EcadError(ValueError):
    """Raised on ECAD validation, parsing, or NDA scope isolation errors."""


class MountType(StrEnum):
    """PCB mounting classification derived from KiCad footprint pads."""

    SMD = "smd"
    THT = "tht"
    MIXED = "mixed"
    UNKNOWN = "unknown"


class EcadFindingCode(StrEnum):
    """Deterministic finding codes emitted by the ECAD readiness gate."""

    SYMBOL_PIN_MISMATCH = "SYMBOL_PIN_MISMATCH"
    MISSING_ECAD = "MISSING_ECAD"
    EXPOSED_PAD_TOLERANCE = "EXPOSED_PAD_TOLERANCE"


def _blank_to_none(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return value


def _dumps(obj: Any) -> str:
    return orjson.dumps(obj, option=orjson.OPT_SORT_KEYS).decode("utf-8")


def validate_easyeda_id(raw: str) -> str:
    """Validate and uppercase-normalize an EasyEDA / LCSC component ID (``^C\\d+$``)."""
    cleaned = raw.strip().upper()
    if not _EASYEDA_ID_RE.match(cleaned):
        raise EcadError(
            f"Invalid EasyEDA/LCSC ID {raw!r}; expected format 'C<digits>' (e.g. 'C123456')."
        )
    return cleaned


def validate_step_bytes(data: bytes, *, source_name: str = "<bytes>") -> None:
    """Validate that raw bytes begin with an ISO-10303-21 STEP header (allowing BOM/whitespace)."""
    if not data:
        raise EcadError(f"Empty STEP file {source_name!r}; expected 'ISO-10303-21;' header.")
    trimmed = data
    if trimmed.startswith(b"\xef\xbb\xbf"):
        trimmed = trimmed[3:]
    trimmed = trimmed.lstrip(b" \t\r\n")
    if not trimmed.startswith(_STEP_HEADER_PREFIX):
        raise EcadError(
            f"Invalid STEP file {source_name!r}: header must start with 'ISO-10303-21;'."
        )


def validate_step_file(path: Path) -> bytes:
    """Read and validate a STEP 3D model file, returning its raw bytes."""
    if not path.is_file():
        raise EcadError(f"STEP file does not exist: {path}")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise EcadError(f"Unable to read STEP file {path}: {exc}") from exc
    validate_step_bytes(data, source_name=str(path))
    return data


class EcadRef(EpfModel):
    """Canonical ECAD metadata record persisted in Migration v3 ``ecad_refs``."""

    ecad_ref_id: str = Field(default_factory=new_id)
    scope: Scope = Scope.GLOBAL
    base_electrical_key: str = Field(min_length=1)
    package_code: str = ""
    kicad_symbol_ref: str | None = None
    kicad_symbol_path: str | None = None
    kicad_footprint_ref: str | None = None
    kicad_footprint_path: str | None = None
    kicad_pad_count: int | None = Field(default=None, ge=0)
    kicad_pin_count: int | None = Field(default=None, ge=0)
    footprint_mount_type: MountType | None = None
    footprint_pitch_m: float | None = Field(default=None, gt=0.0, allow_inf_nan=False)
    has_exposed_pad: bool = False
    kicad_3d_model_ref: str | None = None
    step_blob_sha256: str | None = None
    step_source_url: str | None = None
    easyeda_id: str | None = None
    metadata_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @field_validator(
        "kicad_symbol_ref",
        "kicad_symbol_path",
        "kicad_footprint_ref",
        "kicad_footprint_path",
        "kicad_3d_model_ref",
        "step_blob_sha256",
        "step_source_url",
        "easyeda_id",
        mode="before",
    )
    @classmethod
    def _normalize_optional_strings(cls, value: Any) -> Any:
        return _blank_to_none(value)

    @field_validator("easyeda_id", mode="after")
    @classmethod
    def _validate_easyeda(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_easyeda_id(value)

    @field_validator("step_blob_sha256", mode="after")
    @classmethod
    def _validate_step_sha(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return validate_sha256(value)
        except BlobError as exc:
            raise ValueError(str(exc)) from exc


class FootprintInfo(EpfModel):
    """Structured mechanical/pad metadata extracted from a KiCad ``.kicad_mod`` footprint."""

    name: str = Field(min_length=1)
    pad_count: int = Field(ge=0)
    unique_pad_numbers: list[str] = Field(default_factory=list)
    exposed_pad_numbers: list[str] = Field(default_factory=list)
    total_pad_count: int = Field(default=0, ge=0)
    mechanical_pad_count: int = Field(default=0, ge=0)
    mount_type: MountType = MountType.UNKNOWN
    pitch_m: float | None = Field(default=None, gt=0.0, allow_inf_nan=False)
    has_exposed_pad: bool = False
    model_refs: list[str] = Field(default_factory=list)


class EcadCheckFinding(EpfModel):
    """Single deterministic finding produced by ``check_ecad_readiness``."""

    code: EcadFindingCode
    severity: Literal["error", "warning", "info"]
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class EcadReadinessReport(EpfModel):
    """Readiness evaluation report for a component's ECAD assets and PinMap parity."""

    mpn: str
    base_electrical_key: str
    package_code: str
    scope: Scope
    ready: bool
    has_symbol: bool
    has_footprint: bool
    has_step: bool
    has_easyeda: bool
    pinmap_pin_count: int | None = None
    symbol_pin_count: int | None = None
    footprint_pad_count: int | None = None
    summary: str
    warnings: list[str] = Field(default_factory=list)
    findings: list[EcadCheckFinding] = Field(default_factory=list)
    ecad_ref: EcadRef | None = None


class KicadLibraryMatch(EpfModel):
    """Single symbol or footprint discovered by offline KiCad library scanning."""

    kind: Literal["symbol", "footprint"]
    lib_name: str
    item_name: str
    ref: str
    path: str


class KicadLibraryScanResult(EpfModel):
    """Result of scanning local KiCad symbol/footprint library directories offline."""

    scanned_dirs: list[str] = Field(default_factory=list)
    symbols: list[KicadLibraryMatch] = Field(default_factory=list)
    footprints: list[KicadLibraryMatch] = Field(default_factory=list)


class EcadLinkResult(EpfModel):
    """Result returned by ``link_ecad`` after persisting ECAD refs and optional STEP blobs."""

    ecad_ref: EcadRef
    readiness: EcadReadinessReport
    updated_parts_count: int = Field(default=0, ge=0)
    step_blob_sha256: str | None = None
    step_blob_existed: bool = False
    db_path: str
    blobs_dir: str | None = None


def _find_children(node: list[SExpr], head: str) -> list[list[SExpr]]:
    return [
        child
        for child in node[1:]
        if isinstance(child, list) and child and isinstance(child[0], str) and child[0] == head
    ]


def _parse_finite_float(raw: SExpr, label: str) -> float:
    if not isinstance(raw, str):
        raise EcadError(f"Expected numeric token for {label}, got {raw!r}")
    try:
        val = float(raw)
    except ValueError as exc:
        raise EcadError(f"Invalid numeric value for {label}: {raw!r}") from exc
    if not math.isfinite(val):
        raise EcadError(f"Non-finite numeric value for {label}: {raw!r}")
    return val


def _mm_to_meters(mm_value: float) -> float:
    """Convert millimeters to meters with exact decimal scaling to avoid binary drift."""
    dec = Decimal(f"{mm_value:.9f}") * Decimal("1e-3")
    return float(dec)


def _compute_min_pitch_m(points_mm: Sequence[tuple[float, float]]) -> float | None:
    """Compute nearest-neighbor positive center-to-center pitch in meters from mm coordinates."""
    if len(points_mm) < 2:
        return None
    sorted_pts = sorted(points_mm, key=lambda pt: (pt[0], pt[1]))
    min_dist_mm: float | None = None
    n = len(sorted_pts)
    for i in range(n):
        x1, y1 = sorted_pts[i]
        for j in range(i + 1, n):
            x2, y2 = sorted_pts[j]
            dx = x2 - x1
            if min_dist_mm is not None and dx >= min_dist_mm:
                break
            dist = math.hypot(dx, y2 - y1)
            if dist <= 1e-6:
                continue
            if min_dist_mm is None or dist < min_dist_mm:
                min_dist_mm = dist
    if min_dist_mm is None:
        return None
    return _mm_to_meters(min_dist_mm)


def parse_kicad_mod_text(text: str) -> FootprintInfo:
    """Parse a KiCad ``.kicad_mod`` S-expression document into ``FootprintInfo``."""
    try:
        ast = parse_sexpr(text)
    except KicadSymParseError as exc:
        raise EcadError(f"Invalid KiCad .kicad_mod S-expression: {exc}") from exc

    root: list[SExpr] | None = None
    for item in ast:
        if (
            isinstance(item, list)
            and item
            and isinstance(item[0], str)
            and item[0] in ("footprint", "module")
        ):
            root = item
            break
    if root is None:
        raise EcadError("Missing top-level (footprint ...) or (module ...) root form")
    if len(root) < 2 or not isinstance(root[1], str) or not root[1].strip():
        raise EcadError("Footprint root form is missing footprint name")

    fp_name = root[1].strip()
    pad_nodes = _find_children(root, "pad")

    unique_pads: list[str] = []
    seen_pads: set[str] = set()
    total_pad_count = 0
    mechanical_pad_count = 0

    # Records per electrical pad entry: (pad_num, pad_type, coords_mm, area_mm2, has_heatsink_prop)
    elec_entries: list[tuple[str, str, tuple[float, float] | None, float | None, bool]] = []

    for pad in pad_nodes:
        if len(pad) < 3 or not isinstance(pad[1], str) or not isinstance(pad[2], str):
            raise EcadError(f"Malformed (pad ...) entry in footprint {fp_name!r}: {pad!r}")
        total_pad_count += 1
        pad_num = pad[1].strip()
        pad_type = pad[2].strip().lower()

        is_mechanical = (pad_num == "") or (pad_type == "np_thru_hole")
        if is_mechanical:
            mechanical_pad_count += 1
            continue

        if pad_num not in seen_pads:
            seen_pads.add(pad_num)
            unique_pads.append(pad_num)

        coords_mm: tuple[float, float] | None = None
        area_mm2: float | None = None
        has_heatsink_prop = False

        for child in pad[3:]:
            if not isinstance(child, list) or not child or not isinstance(child[0], str):
                continue
            tag = child[0]
            if tag == "at" and len(child) >= 3:
                x = _parse_finite_float(child[1], f"pad {pad_num!r} x")
                y = _parse_finite_float(child[2], f"pad {pad_num!r} y")
                coords_mm = (x, y)
            elif tag == "size" and len(child) >= 3:
                w = _parse_finite_float(child[1], f"pad {pad_num!r} width")
                h = _parse_finite_float(child[2], f"pad {pad_num!r} height")
                if w < 0.0 or h < 0.0:
                    raise EcadError(f"Negative pad size on pad {pad_num!r} in {fp_name!r}")
                area_mm2 = w * h
            elif (
                tag == "property"
                and len(child) >= 2
                and isinstance(child[1], str)
                and child[1].strip().lower() == "pad_prop_heatsink"
            ):
                has_heatsink_prop = True

        elec_entries.append((pad_num, pad_type, coords_mm, area_mm2, has_heatsink_prop))

    # Exposed thermal pad detection:
    # 1. Explicit pad name/number (EP, PAD, THERMAL, ...) or KiCad pad_prop_heatsink property.
    exposed_pad_numbers: set[str] = set()
    for pad_num, _pad_type, _coords, _area, has_heatsink in elec_entries:
        if has_heatsink or _EXPOSED_PAD_NAME_RE.match(pad_num):
            exposed_pad_numbers.add(pad_num)

    # 2. Geometric large center SMD pad heuristic (handles KiCad QFN-N-1EP numbered as N+1).
    # Deduplicate per unique pad_number using largest area entry per pad number.
    best_per_pad: dict[str, tuple[str, tuple[float, float] | None, float | None]] = {}
    for pad_num, pad_type, coords, area, _heatsink in elec_entries:
        prev = best_per_pad.get(pad_num)
        if prev is None or ((area or 0.0) > (prev[2] or 0.0)):
            best_per_pad[pad_num] = (pad_type, coords, area)

    if len(best_per_pad) >= _EP_MIN_ELECTRICAL_PADS:
        all_coords = [c for _, c, _ in best_per_pad.values() if c is not None]
        all_areas = [a for _, _, a in best_per_pad.values() if a is not None and a > 0.0]
        if all_coords and all_areas:
            xs = [c[0] for c in all_coords]
            ys = [c[1] for c in all_coords]
            bcx = (min(xs) + max(xs)) / 2.0
            bcy = (min(ys) + max(ys)) / 2.0
            span = max(max(xs) - min(xs), max(ys) - min(ys))
            center_radius = max(_EP_MAX_CENTER_SPAN_FRAC * span, _EP_MIN_CENTER_RADIUS_MM)
            median_area = statistics.median(all_areas)
            name_suggests_ep = bool(_FOOTPRINT_EP_NAME_RE.search(fp_name))

            for pad_num, (pad_type, coords, area) in best_per_pad.items():
                if pad_type not in ("smd", "connect") or coords is None or area is None:
                    continue
                dist_to_center = math.hypot(coords[0] - bcx, coords[1] - bcy)
                if dist_to_center > center_radius:
                    continue
                if (area >= _EP_MIN_AREA_RATIO * median_area and area >= _EP_MIN_AREA_MM2) or (
                    name_suggests_ep and area >= 1.5 * median_area and area >= 0.25
                ):
                    exposed_pad_numbers.add(pad_num)

    has_exposed_pad = bool(exposed_pad_numbers)

    # Classify mount type; thru_hole thermal vias sharing an SMD EP pad number keep SMD.
    smd_ep_nums = {
        pad_num
        for pad_num, ptype, _, _, _ in elec_entries
        if pad_num in exposed_pad_numbers and ptype in ("smd", "connect")
    }
    has_smd = any(ptype in ("smd", "connect") for _, ptype, _, _, _ in elec_entries)
    has_tht = any(
        ptype == "thru_hole" and pad_num not in smd_ep_nums
        for pad_num, ptype, _, _, _ in elec_entries
    )
    if has_smd and has_tht:
        mount_type = MountType.MIXED
    elif has_smd:
        mount_type = MountType.SMD
    elif has_tht:
        mount_type = MountType.THT
    else:
        mount_type = MountType.UNKNOWN

    # Compute nearest-neighbor signal pad pitch (excluding exposed thermal pads).
    signal_coords: list[tuple[float, float]] = [
        coords
        for pad_num, (_ptype, coords, _area) in best_per_pad.items()
        if coords is not None and pad_num not in exposed_pad_numbers
    ]
    pitch_m = _compute_min_pitch_m(signal_coords)

    # Extract 3D model references from (model "<path>" ...).
    model_refs: list[str] = []
    seen_models: set[str] = set()
    for mnode in _find_children(root, "model"):
        if len(mnode) >= 2 and isinstance(mnode[1], str):
            ref = mnode[1].strip()
            if ref and ref not in seen_models:
                seen_models.add(ref)
                model_refs.append(ref)

    ordered_exposed_pads = [pad_num for pad_num in unique_pads if pad_num in exposed_pad_numbers]

    return FootprintInfo(
        name=fp_name,
        pad_count=len(unique_pads),
        unique_pad_numbers=unique_pads,
        exposed_pad_numbers=ordered_exposed_pads,
        total_pad_count=total_pad_count,
        mechanical_pad_count=mechanical_pad_count,
        mount_type=mount_type,
        pitch_m=pitch_m,
        has_exposed_pad=has_exposed_pad,
        model_refs=model_refs,
    )


def parse_kicad_mod_file(path: Path) -> FootprintInfo:
    """Read and parse a KiCad ``.kicad_mod`` file into ``FootprintInfo``."""
    if not path.is_file():
        raise EcadError(f"KiCad footprint file does not exist: {path}")
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise EcadError(f"Unable to read KiCad footprint file {path}: {exc}") from exc
    return parse_kicad_mod_text(text)


def scan_kicad_library_dirs(
    dirs: Sequence[Path],
    *,
    symbol_query: str | None = None,
    footprint_query: str | None = None,
) -> KicadLibraryScanResult:
    """Scan local directories offline for KiCad ``.kicad_sym`` and ``.pretty/*.kicad_mod`` files."""
    sym_filter = symbol_query.strip().lower() if symbol_query and symbol_query.strip() else None
    fp_filter = (
        footprint_query.strip().lower() if footprint_query and footprint_query.strip() else None
    )

    scanned: list[str] = []
    symbols: list[KicadLibraryMatch] = []
    footprints: list[KicadLibraryMatch] = []
    seen_sym_keys: set[tuple[str, str]] = set()
    seen_fp_keys: set[tuple[str, str]] = set()

    for raw_dir in dirs:
        root = Path(raw_dir)
        if not root.is_dir():
            continue
        scanned.append(str(root))

        for sym_file in sorted(root.rglob("*.kicad_sym")):
            if not sym_file.is_file():
                continue
            lib_name = sym_file.stem
            try:
                text = sym_file.read_text(encoding="utf-8", errors="replace")
                sym_names = list_kicad_symbols(text)
            except (OSError, KicadSymParseError):
                continue
            for sym_name in sym_names:
                ref = f"{lib_name}:{sym_name}"
                if sym_filter is not None and (
                    sym_filter not in sym_name.lower() and sym_filter not in ref.lower()
                ):
                    continue
                dedup_key = (ref, str(sym_file))
                if dedup_key in seen_sym_keys:
                    continue
                seen_sym_keys.add(dedup_key)
                symbols.append(
                    KicadLibraryMatch(
                        kind="symbol",
                        lib_name=lib_name,
                        item_name=sym_name,
                        ref=ref,
                        path=str(sym_file),
                    )
                )

        for pretty_dir in sorted(root.rglob("*.pretty")):
            if not pretty_dir.is_dir():
                continue
            lib_name = pretty_dir.name[: -len(".pretty")]
            for mod_file in sorted(pretty_dir.glob("*.kicad_mod")):
                if not mod_file.is_file():
                    continue
                fp_name = mod_file.stem
                ref = f"{lib_name}:{fp_name}"
                if fp_filter is not None and (
                    fp_filter not in fp_name.lower() and fp_filter not in ref.lower()
                ):
                    continue
                dedup_key = (ref, str(mod_file))
                if dedup_key in seen_fp_keys:
                    continue
                seen_fp_keys.add(dedup_key)
                footprints.append(
                    KicadLibraryMatch(
                        kind="footprint",
                        lib_name=lib_name,
                        item_name=fp_name,
                        ref=ref,
                        path=str(mod_file),
                    )
                )

    symbols.sort(key=lambda m: (m.ref.lower(), m.path))
    footprints.sort(key=lambda m: (m.ref.lower(), m.path))
    return KicadLibraryScanResult(
        scanned_dirs=scanned,
        symbols=symbols,
        footprints=footprints,
    )


def parse_kicad_lib_arg(raw: str) -> tuple[str | None, Path | None, str | None]:
    """Parse ``--kicad-lib`` argument into ``(symbol_ref, symbol_path, symbol_name)``.

    Supports:
    - ``lib:SymbolName``
    - ``path/to/lib.kicad_sym:SymbolName``
    - ``path/to/lib.kicad_sym`` (direct file path)
    """
    cleaned = raw.strip()
    if not cleaned:
        raise EcadError("--kicad-lib value must not be empty.")

    direct_path = Path(cleaned)
    if direct_path.is_file():
        return None, direct_path, None

    if ":" in cleaned:
        left, right = cleaned.rsplit(":", 1)
        left_clean = left.strip()
        right_clean = right.strip()
        left_path = Path(left_clean)
        if left_clean.lower().endswith(".kicad_sym") or left_path.is_file():
            sym_name = right_clean or None
            sym_ref = f"{left_path.stem}:{sym_name}" if sym_name else None
            return sym_ref, left_path, sym_name
        return cleaned, None, right_clean or None

    if cleaned.lower().endswith(".kicad_sym"):
        return None, direct_path, None

    return cleaned, None, None


@contextmanager
def _tx(db: Database) -> Iterator[sqlite3.Connection]:
    conn = db.connection
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def _table_exists(db: Database, table_name: str) -> bool:
    row = db.connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _row_to_ecad_ref(row: sqlite3.Row) -> EcadRef:
    mount_raw = row["footprint_mount_type"]
    mount_type = MountType(str(mount_raw)) if mount_raw is not None else None
    meta_raw = row["metadata_json"]
    metadata = dict(orjson.loads(meta_raw)) if meta_raw else {}
    return EcadRef(
        ecad_ref_id=str(row["ecad_ref_id"]),
        scope=Scope(str(row["scope"])),
        base_electrical_key=str(row["base_electrical_key"]),
        package_code=str(row["package_code"]),
        kicad_symbol_ref=row["kicad_symbol_ref"],
        kicad_symbol_path=row["kicad_symbol_path"],
        kicad_footprint_ref=row["kicad_footprint_ref"],
        kicad_footprint_path=row["kicad_footprint_path"],
        kicad_pad_count=row["kicad_pad_count"],
        kicad_pin_count=row["kicad_pin_count"],
        footprint_mount_type=mount_type,
        footprint_pitch_m=row["footprint_pitch_m"],
        has_exposed_pad=bool(row["has_exposed_pad"]),
        kicad_3d_model_ref=row["kicad_3d_model_ref"],
        step_blob_sha256=row["step_blob_sha256"],
        step_source_url=row["step_source_url"],
        easyeda_id=row["easyeda_id"],
        metadata_json=metadata,
        created_at=datetime.fromisoformat(str(row["created_at"])),
        updated_at=datetime.fromisoformat(str(row["updated_at"])),
    )


def upsert_ecad_ref(db: Database, ref: EcadRef) -> EcadRef:
    """Insert or update an ``EcadRef`` keyed by ``(scope, base_electrical_key, package_code)``."""
    now = utc_now()
    updated = ref.model_copy(update={"updated_at": now})
    with _tx(db) as conn:
        row = conn.execute(
            """
            INSERT INTO ecad_refs (
                ecad_ref_id, scope, base_electrical_key, package_code,
                kicad_symbol_ref, kicad_symbol_path,
                kicad_footprint_ref, kicad_footprint_path,
                kicad_pad_count, kicad_pin_count,
                footprint_mount_type, footprint_pitch_m, has_exposed_pad,
                kicad_3d_model_ref, step_blob_sha256, step_source_url,
                easyeda_id, metadata_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope, base_electrical_key, package_code) DO UPDATE SET
                kicad_symbol_ref = excluded.kicad_symbol_ref,
                kicad_symbol_path = excluded.kicad_symbol_path,
                kicad_footprint_ref = excluded.kicad_footprint_ref,
                kicad_footprint_path = excluded.kicad_footprint_path,
                kicad_pad_count = excluded.kicad_pad_count,
                kicad_pin_count = excluded.kicad_pin_count,
                footprint_mount_type = excluded.footprint_mount_type,
                footprint_pitch_m = excluded.footprint_pitch_m,
                has_exposed_pad = excluded.has_exposed_pad,
                kicad_3d_model_ref = excluded.kicad_3d_model_ref,
                step_blob_sha256 = excluded.step_blob_sha256,
                step_source_url = excluded.step_source_url,
                easyeda_id = excluded.easyeda_id,
                metadata_json = excluded.metadata_json,
                updated_at = excluded.updated_at
            RETURNING ecad_ref_id, created_at
            """,
            (
                updated.ecad_ref_id,
                updated.scope.value,
                updated.base_electrical_key,
                updated.package_code,
                updated.kicad_symbol_ref,
                updated.kicad_symbol_path,
                updated.kicad_footprint_ref,
                updated.kicad_footprint_path,
                updated.kicad_pad_count,
                updated.kicad_pin_count,
                updated.footprint_mount_type.value
                if updated.footprint_mount_type is not None
                else None,
                updated.footprint_pitch_m,
                int(updated.has_exposed_pad),
                updated.kicad_3d_model_ref,
                updated.step_blob_sha256,
                updated.step_source_url,
                updated.easyeda_id,
                _dumps(updated.metadata_json),
                updated.created_at.isoformat(),
                updated.updated_at.isoformat(),
            ),
        ).fetchone()
    assert row is not None
    return updated.model_copy(
        update={
            "ecad_ref_id": str(row["ecad_ref_id"]),
            "created_at": datetime.fromisoformat(str(row["created_at"])),
        }
    )


def _fetch_ecad_ref_single_db(
    db: Database,
    base_electrical_key: str,
    package_code: str,
    *,
    scope: Scope | None = None,
) -> EcadRef | None:
    if not _table_exists(db, "ecad_refs"):
        return None
    conn = db.connection
    pkg = package_code.strip()
    if scope is not None:
        row = conn.execute(
            """
            SELECT * FROM ecad_refs
            WHERE scope = ? AND base_electrical_key = ? AND UPPER(package_code) = UPPER(?)
            LIMIT 1
            """,
            (scope.value, base_electrical_key, pkg),
        ).fetchone()
        return _row_to_ecad_ref(row) if row is not None else None

    row = conn.execute(
        """
        SELECT * FROM ecad_refs
        WHERE base_electrical_key = ? AND UPPER(package_code) = UPPER(?)
        ORDER BY CASE scope WHEN 'project' THEN 0 ELSE 1 END
        LIMIT 1
        """,
        (base_electrical_key, pkg),
    ).fetchone()
    return _row_to_ecad_ref(row) if row is not None else None


def get_ecad_ref(
    db: Database,
    base_electrical_key: str,
    package_code: str = "",
    *,
    scope: Scope | None = None,
    project_db: Database | None = None,
) -> EcadRef | None:
    """Retrieve an ``EcadRef`` by ``(base_electrical_key, package_code)`` with project overlay."""
    if scope == Scope.PROJECT:
        target = project_db if project_db is not None else db
        return _fetch_ecad_ref_single_db(
            target, base_electrical_key, package_code, scope=Scope.PROJECT
        )
    if scope == Scope.GLOBAL:
        return _fetch_ecad_ref_single_db(db, base_electrical_key, package_code, scope=Scope.GLOBAL)

    if project_db is not None:
        found = _fetch_ecad_ref_single_db(project_db, base_electrical_key, package_code)
        if found is not None:
            return found
    return _fetch_ecad_ref_single_db(db, base_electrical_key, package_code)


def list_ecad_refs(
    db: Database,
    *,
    base_electrical_key: str | None = None,
    scope: Scope | None = None,
    project_db: Database | None = None,
) -> list[EcadRef]:
    """List ``EcadRef`` rows, overlaying ``project_db`` over ``db`` without mutating ``db``."""

    def _query(target: Database, filter_scope: Scope | None) -> list[EcadRef]:
        if not _table_exists(target, "ecad_refs"):
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if base_electrical_key is not None:
            clauses.append("base_electrical_key = ?")
            params.append(base_electrical_key)
        if filter_scope is not None:
            clauses.append("scope = ?")
            params.append(filter_scope.value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = target.connection.execute(
            f"SELECT * FROM ecad_refs {where} ORDER BY base_electrical_key, package_code",
            params,
        ).fetchall()
        return [_row_to_ecad_ref(r) for r in rows]

    if scope == Scope.PROJECT:
        return _query(project_db if project_db is not None else db, Scope.PROJECT)
    if scope == Scope.GLOBAL:
        return _query(db, Scope.GLOBAL)

    merged: dict[tuple[str, str], EcadRef] = {}
    for ref in _query(db, None):
        merged[(ref.base_electrical_key, ref.package_code.upper())] = ref
    if project_db is not None:
        for ref in _query(project_db, None):
            merged[(ref.base_electrical_key, ref.package_code.upper())] = ref
    return sorted(merged.values(), key=lambda r: (r.base_electrical_key, r.package_code))


def _find_part_in_db(db: Database, mpn_or_key: str) -> CanonicalPart | None:
    if not _table_exists(db, "parts"):
        return None
    raw = mpn_or_key.strip()
    if not raw:
        return None

    by_id = db.get_part(raw)
    if by_id is not None:
        return by_id

    row = db.connection.execute(
        "SELECT part_id FROM parts WHERE base_electrical_key = ? LIMIT 1",
        (raw,),
    ).fetchone()
    if row is not None:
        return db.get_part(str(row["part_id"]))

    if ":" in raw:
        mfg_raw, mpn_raw = raw.split(":", 1)
        mfg_norm = canonicalize_manufacturer(mfg_raw)
        mpn_norm = normalize_mpn(mpn_raw)
        exact = db.find_part_by_mpn(mfg_norm, mpn_norm)
        if exact is not None:
            return exact
        row = db.connection.execute(
            "SELECT part_id FROM parts WHERE base_electrical_key = ? LIMIT 1",
            (f"{mfg_norm}:{mpn_norm}",),
        ).fetchone()
        if row is not None:
            return db.get_part(str(row["part_id"]))
        if mfg_norm != "unknown":
            # Never fall through to a different known manufacturer's ECAD/pinmap.
            row = db.connection.execute(
                """
                SELECT part_id FROM parts
                WHERE (UPPER(mpn_norm) = UPPER(?) OR UPPER(mpn_display) = UPPER(?))
                  AND manufacturer_norm = 'unknown'
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (mpn_norm, mpn_raw.strip()),
            ).fetchone()
            return db.get_part(str(row["part_id"])) if row is not None else None

    mpn_norm = normalize_mpn(raw)
    row = db.connection.execute(
        """
        SELECT part_id FROM parts
        WHERE UPPER(mpn_norm) = UPPER(?) OR UPPER(mpn_display) = UPPER(?)
        ORDER BY updated_at DESC
        LIMIT 1
        """,
        (mpn_norm, raw),
    ).fetchone()
    if row is not None:
        return db.get_part(str(row["part_id"]))
    return None


def _resolve_key_and_part(
    mpn_or_key: str,
    *,
    global_db: Database | None,
    project_db: Database | None,
    scope: Scope | None = None,
) -> tuple[str, CanonicalPart | None, bool]:
    """Return ``(base_electrical_key, matched_part, in_project_db)`` read-only."""
    candidate = mpn_or_key.strip()
    if not candidate:
        raise EcadError("MPN or base_electrical_key must not be empty.")

    proj_part = _find_part_in_db(project_db, candidate) if project_db is not None else None
    glob_part = _find_part_in_db(global_db, candidate) if global_db is not None else None

    if scope == Scope.PROJECT:
        if proj_part is not None:
            return proj_part.base_electrical_key, proj_part, True
        if project_db is not None:
            key = _resolve_key_from_tables(project_db, candidate)
            return key, None, _has_any_project_record(project_db, key)
        return candidate, None, False

    if scope == Scope.GLOBAL:
        if glob_part is not None:
            return glob_part.base_electrical_key, glob_part, proj_part is not None
        if global_db is not None:
            key = _resolve_key_from_tables(global_db, candidate)
            return key, None, proj_part is not None
        return candidate, None, proj_part is not None

    if proj_part is not None:
        return proj_part.base_electrical_key, proj_part, True
    if glob_part is not None:
        return glob_part.base_electrical_key, glob_part, False

    primary = global_db if global_db is not None else project_db
    overlay = project_db if global_db is not None else None
    if primary is not None:
        key = _resolve_key_from_tables(primary, candidate, project_db=overlay)
        in_proj = project_db is not None and _has_any_project_record(project_db, key)
        return key, None, in_proj
    return candidate, None, False


def _has_any_project_record(project_db: Database, base_electrical_key: str) -> bool:
    if _table_exists(project_db, "parts"):
        row = project_db.connection.execute(
            "SELECT 1 FROM parts WHERE base_electrical_key = ? LIMIT 1",
            (base_electrical_key,),
        ).fetchone()
        if row is not None:
            return True
    if _table_exists(project_db, "ecad_refs"):
        row = project_db.connection.execute(
            "SELECT 1 FROM ecad_refs WHERE base_electrical_key = ? LIMIT 1",
            (base_electrical_key,),
        ).fetchone()
        if row is not None:
            return True
    if _table_exists(project_db, "pinmaps"):
        row = project_db.connection.execute(
            "SELECT 1 FROM pinmaps WHERE base_electrical_key = ? LIMIT 1",
            (base_electrical_key,),
        ).fetchone()
        if row is not None:
            return True
    return False


def _resolve_key_from_tables(
    primary: Database,
    candidate: str,
    *,
    project_db: Database | None = None,
) -> str:
    dbs = [d for d in (project_db, primary) if d is not None]
    for target in dbs:
        if _table_exists(target, "ecad_refs"):
            row = target.connection.execute(
                "SELECT base_electrical_key FROM ecad_refs WHERE base_electrical_key = ? LIMIT 1",
                (candidate,),
            ).fetchone()
            if row is not None:
                return str(row["base_electrical_key"])

    # Delegate to pinmap_store.resolve_base_electrical_key only when tables exist.
    pinmap_primary = (
        primary if _table_exists(primary, "pinmaps") and _table_exists(primary, "parts") else None
    )
    pinmap_overlay = (
        project_db
        if project_db is not None
        and _table_exists(project_db, "pinmaps")
        and _table_exists(project_db, "parts")
        else None
    )
    if pinmap_primary is not None:
        resolved = resolve_base_electrical_key(pinmap_primary, candidate, project_db=pinmap_overlay)
        if resolved != candidate:
            return resolved
    elif pinmap_overlay is not None:
        resolved = resolve_base_electrical_key(pinmap_overlay, candidate)
        if resolved != candidate:
            return resolved
    return candidate


def _lookup_pinmap_readonly(
    base_electrical_key: str,
    package_code: str,
    *,
    global_db: Database | None,
    project_db: Database | None,
    scope: Scope | None = None,
) -> PinMap | None:
    valid_global = (
        global_db if global_db is not None and _table_exists(global_db, "pinmaps") else None
    )
    valid_proj = (
        project_db if project_db is not None and _table_exists(project_db, "pinmaps") else None
    )
    primary = valid_global if valid_global is not None else valid_proj
    if primary is None:
        return None
    overlay = valid_proj if valid_global is not None else None

    if package_code:
        return get_pinmap(
            primary,
            base_electrical_key,
            package_code,
            scope=scope,
            project_db=overlay,
        )
    all_pms = list_pinmaps(
        primary,
        base_electrical_key=base_electrical_key,
        scope=scope,
        project_db=overlay,
    )
    if len(all_pms) == 1:
        return all_pms[0]
    return None


def summarize_ecad_readiness(report: EcadReadinessReport) -> str:
    """Return a concise deterministic ECAD readiness summary string."""
    mismatch_labels: list[str] = []
    for finding in report.findings:
        if finding.code != EcadFindingCode.SYMBOL_PIN_MISMATCH:
            continue
        check_kind = str(finding.details.get("check", ""))
        if check_kind == "symbol_vs_pinmap":
            label = "symbol_pin_count"
        elif check_kind == "footprint_vs_pinmap":
            label = "footprint_pad_count"
        elif check_kind == "symbol_vs_footprint":
            label = "symbol_footprint_count"
        else:
            label = "pin_count"
        if label not in mismatch_labels:
            mismatch_labels.append(label)

    if mismatch_labels:
        return f"mismatch:{','.join(mismatch_labels)}"

    missing: list[str] = []
    if not report.has_symbol:
        missing.append("symbol")
    if not report.has_footprint:
        missing.append("footprint")
    if not report.has_step:
        missing.append("step")
    if missing:
        return f"missing:{','.join(missing)}"

    return "ready"


def ecad_gate_passed(report: EcadReadinessReport, *, strict: bool = False) -> bool:
    """Return True iff the ECAD readiness gate passes (False maps to ExitCode.GATE_FAIL)."""
    has_errors = any(f.severity == "error" for f in report.findings)
    if has_errors:
        return False
    if strict:
        has_missing = any(f.code == EcadFindingCode.MISSING_ECAD for f in report.findings)
        if has_missing:
            return False
    return True


def _is_exposed_pad_pin_number(pin_number: str) -> bool:
    num = pin_number.strip()
    return num == "0" or bool(_EXPOSED_PAD_NAME_RE.match(num))


def _is_exposed_pad_pin_name(pin_name: str) -> bool:
    norm = re.sub(r"[^A-Z0-9]+", "_", pin_name.strip().upper()).strip("_")
    if not norm:
        return False
    if norm in _EXPOSED_PAD_PIN_NAME_EXACT:
        return True
    tokens = [tok for tok in norm.split("_") if tok]
    if any(_EXPOSED_PAD_PIN_NAME_TOKEN_RE.match(tok) for tok in tokens):
        return True
    return "EXP" in tokens and "PAD" in tokens


def _pinmap_has_exposed_pad_pin(pinmap: PinMap) -> bool:
    """Return True iff ``pinmap`` already includes an exposed/thermal pad pin."""
    return any(
        _is_exposed_pad_pin_number(pin.pin_number) or _is_exposed_pad_pin_name(pin.pin_name)
        for pin in pinmap.pins
    )


def _is_exposed_pad_tolerance_eligible(
    *,
    has_exposed_pad: bool,
    smaller_count: int,
    larger_count: int,
    smaller_already_has_ep: bool = False,
    smaller_nums: set[str] | None = None,
    larger_nums: set[str] | None = None,
    allowed_extra_nums: set[str] | None = None,
) -> bool:
    """Return True iff a +1 count delta is legitimately explained by an omitted exposed pad."""
    if not has_exposed_pad or larger_count != smaller_count + 1:
        return False
    if smaller_already_has_ep:
        return False
    if smaller_nums is not None and larger_nums is not None:
        if smaller_nums - larger_nums:
            return False
        extra = larger_nums - smaller_nums
        if len(extra) != 1:
            return False
        extra_num = next(iter(extra))
        if allowed_extra_nums is not None and extra_num not in allowed_extra_nums:
            return False
    return True


def _try_parse_local_symbol_for_ref(ecad_ref: EcadRef | None) -> OpenSymbolV1 | None:
    if ecad_ref is None or not ecad_ref.kicad_symbol_path:
        return None
    sym_path_obj = Path(ecad_ref.kicad_symbol_path)
    if not sym_path_obj.is_file():
        return None
    try:
        sym_text = sym_path_obj.read_text(encoding="utf-8", errors="replace")
        sym_target_name: str | None = None
        if ecad_ref.kicad_symbol_ref and ":" in ecad_ref.kicad_symbol_ref:
            sym_target_name = ecad_ref.kicad_symbol_ref.rsplit(":", 1)[1].strip() or None
        if sym_target_name is None:
            avail = list_kicad_symbols(sym_text)
            if len(avail) != 1:
                return None
        return parse_kicad_sym_text(sym_text, symbol_name=sym_target_name)
    except (OSError, KicadSymParseError):
        return None


def _try_parse_local_footprint_for_ref(ecad_ref: EcadRef | None) -> FootprintInfo | None:
    if ecad_ref is None or not ecad_ref.kicad_footprint_path:
        return None
    fp_path_obj = Path(ecad_ref.kicad_footprint_path)
    if not fp_path_obj.is_file():
        return None
    try:
        return parse_kicad_mod_file(fp_path_obj)
    except (OSError, EcadError):
        return None


def check_ecad_readiness(
    mpn_or_key: str,
    *,
    package_code: str | None = None,
    global_db: Database | None = None,
    project_db: Database | None = None,
    scope: Scope | None = None,
    strict: bool = False,
) -> EcadReadinessReport:
    """Evaluate ECAD readiness and PinMap parity strictly read-only."""
    _ = strict  # Callers evaluate strict failure via ecad_gate_passed(report, strict=strict).
    key, part, in_project = _resolve_key_and_part(
        mpn_or_key,
        global_db=global_db,
        project_db=project_db,
        scope=scope,
    )

    primary_ecad_db = global_db if global_db is not None else project_db
    overlay_ecad_db = project_db if global_db is not None else None

    effective_package = (package_code or "").strip()
    if not effective_package and part is not None and part.package_code:
        effective_package = part.package_code.strip()

    ecad_ref: EcadRef | None = None
    if primary_ecad_db is not None:
        ecad_ref = get_ecad_ref(
            primary_ecad_db,
            key,
            effective_package,
            scope=scope,
            project_db=overlay_ecad_db,
        )
        if ecad_ref is None and not effective_package:
            candidates = list_ecad_refs(
                primary_ecad_db,
                base_electrical_key=key,
                scope=scope,
                project_db=overlay_ecad_db,
            )
            if len(candidates) == 1:
                ecad_ref = candidates[0]
                effective_package = ecad_ref.package_code

    pinmap = _lookup_pinmap_readonly(
        key,
        effective_package,
        global_db=global_db,
        project_db=project_db,
        scope=scope,
    )
    if not effective_package and pinmap is not None:
        effective_package = pinmap.package_code

    if ecad_ref is not None:
        report_scope = ecad_ref.scope
    elif scope is not None:
        report_scope = scope
    elif part is not None:
        report_scope = part.scope
    elif in_project:
        report_scope = Scope.PROJECT
    elif pinmap is not None:
        report_scope = pinmap.scope
    else:
        report_scope = Scope.GLOBAL

    has_symbol = bool(
        ecad_ref is not None and (ecad_ref.kicad_symbol_ref or ecad_ref.kicad_symbol_path)
    )
    has_footprint = bool(
        ecad_ref is not None and (ecad_ref.kicad_footprint_ref or ecad_ref.kicad_footprint_path)
    )
    has_step = bool(
        ecad_ref is not None and (ecad_ref.step_blob_sha256 or ecad_ref.step_source_url)
    )
    has_easyeda = bool(ecad_ref is not None and ecad_ref.easyeda_id)

    pinmap_pin_count = pinmap.pin_count if pinmap is not None else None
    symbol_pin_count = ecad_ref.kicad_pin_count if ecad_ref is not None else None
    footprint_pad_count = ecad_ref.kicad_pad_count if ecad_ref is not None else None
    has_exposed_pad = bool(ecad_ref.has_exposed_pad) if ecad_ref is not None else False

    findings: list[EcadCheckFinding] = []

    if not has_symbol:
        findings.append(
            EcadCheckFinding(
                code=EcadFindingCode.MISSING_ECAD,
                severity="warning",
                message=f"Missing KiCad symbol for {key}.",
                details={"missing": "symbol"},
            )
        )
    if not has_footprint:
        findings.append(
            EcadCheckFinding(
                code=EcadFindingCode.MISSING_ECAD,
                severity="warning",
                message=f"Missing KiCad footprint for {key}.",
                details={"missing": "footprint"},
            )
        )
    if not has_step:
        findings.append(
            EcadCheckFinding(
                code=EcadFindingCode.MISSING_ECAD,
                severity="warning",
                message=f"Missing 3D STEP model for {key}.",
                details={"missing": "step"},
            )
        )

    # Parse local symbol/footprint assets best-effort for exact pin/pad-set EP eligibility checks.
    parsed_symbol = _try_parse_local_symbol_for_ref(ecad_ref)
    parsed_footprint = _try_parse_local_footprint_for_ref(ecad_ref)

    pinmap_nums: set[str] | None = (
        {p.pin_number.strip().upper() for p in pinmap.pins} if pinmap is not None else None
    )
    symbol_nums: set[str] | None = (
        {p.pin_number.strip().upper() for p in parsed_symbol.pins}
        if parsed_symbol is not None
        else None
    )
    symbol_ep_nums: set[str] = (
        {
            p.pin_number.strip().upper()
            for p in parsed_symbol.pins
            if _is_exposed_pad_pin_number(p.pin_number) or _is_exposed_pad_pin_name(p.name)
        }
        if parsed_symbol is not None
        else set()
    )
    footprint_nums: set[str] | None = (
        {n.strip().upper() for n in parsed_footprint.unique_pad_numbers}
        if parsed_footprint is not None
        else None
    )
    footprint_ep_nums: set[str] = (
        {n.strip().upper() for n in parsed_footprint.exposed_pad_numbers}
        if parsed_footprint is not None
        else set()
    )

    sym_numeric_eps: set[str] = {n for n in symbol_ep_nums if n.isdigit()}
    fp_numeric_eps: set[str] = {n for n in footprint_ep_nums if n.isdigit()}
    ep_numeric_contradiction = bool(
        parsed_symbol is not None
        and parsed_footprint is not None
        and sym_numeric_eps
        and fp_numeric_eps
        and not (sym_numeric_eps & fp_numeric_eps)
    )

    pinmap_has_ep = bool(
        pinmap is not None
        and (
            _pinmap_has_exposed_pad_pin(pinmap)
            or bool(pinmap_nums and footprint_ep_nums and (pinmap_nums & footprint_ep_nums))
        )
    )
    symbol_has_ep = bool(
        parsed_symbol is not None
        and (
            bool(symbol_ep_nums)
            or bool(symbol_nums and footprint_ep_nums and (symbol_nums & footprint_ep_nums))
        )
    )

    # Pin-count parity checks:
    # 1. Symbol pins vs PinMap.pin_count (with +1 exposed thermal pad tolerance)
    if symbol_pin_count is not None and pinmap_pin_count is not None:
        if footprint_ep_nums:
            if fp_numeric_eps:
                sym_vs_pm_allowed_extra: set[str] | None = footprint_ep_nums | {
                    n for n in symbol_ep_nums if not n.isdigit()
                }
            else:
                sym_vs_pm_allowed_extra = footprint_ep_nums | symbol_ep_nums
        else:
            sym_vs_pm_allowed_extra = None

        if symbol_pin_count == pinmap_pin_count:
            pass
        elif (not ep_numeric_contradiction) and _is_exposed_pad_tolerance_eligible(
            has_exposed_pad=has_exposed_pad,
            smaller_count=pinmap_pin_count,
            larger_count=symbol_pin_count,
            smaller_already_has_ep=pinmap_has_ep,
            smaller_nums=pinmap_nums,
            larger_nums=symbol_nums,
            allowed_extra_nums=sym_vs_pm_allowed_extra,
        ):
            findings.append(
                EcadCheckFinding(
                    code=EcadFindingCode.EXPOSED_PAD_TOLERANCE,
                    severity="warning",
                    message=(
                        f"Symbol pin count ({symbol_pin_count}) exceeds PinMap pin count "
                        f"({pinmap_pin_count}) by 1 due to unlisted exposed thermal pad; "
                        "allowed with warning."
                    ),
                    details={
                        "check": "symbol_vs_pinmap",
                        "symbol_pin_count": symbol_pin_count,
                        "pinmap_pin_count": pinmap_pin_count,
                        "has_exposed_pad": True,
                    },
                )
            )
        else:
            findings.append(
                EcadCheckFinding(
                    code=EcadFindingCode.SYMBOL_PIN_MISMATCH,
                    severity="error",
                    message=(
                        f"Symbol pin count ({symbol_pin_count}) does not match "
                        f"PinMap pin count ({pinmap_pin_count})."
                    ),
                    details={
                        "check": "symbol_vs_pinmap",
                        "symbol_pin_count": symbol_pin_count,
                        "pinmap_pin_count": pinmap_pin_count,
                        "has_exposed_pad": has_exposed_pad,
                        "pinmap_has_exposed_pad": pinmap_has_ep,
                    },
                )
            )

    # 2. Footprint pads vs PinMap.pin_count (with +1 exposed thermal pad tolerance)
    ep_warned_against_pinmap = False
    if footprint_pad_count is not None and pinmap_pin_count is not None:
        fp_allowed_extra = footprint_ep_nums if footprint_ep_nums else None
        if footprint_pad_count == pinmap_pin_count:
            pass
        elif _is_exposed_pad_tolerance_eligible(
            has_exposed_pad=has_exposed_pad,
            smaller_count=pinmap_pin_count,
            larger_count=footprint_pad_count,
            smaller_already_has_ep=pinmap_has_ep,
            smaller_nums=pinmap_nums,
            larger_nums=footprint_nums,
            allowed_extra_nums=fp_allowed_extra,
        ):
            ep_warned_against_pinmap = True
            findings.append(
                EcadCheckFinding(
                    code=EcadFindingCode.EXPOSED_PAD_TOLERANCE,
                    severity="warning",
                    message=(
                        f"Footprint pad count ({footprint_pad_count}) exceeds PinMap pin count "
                        f"({pinmap_pin_count}) by 1 due to unlisted exposed thermal pad; "
                        "allowed with warning."
                    ),
                    details={
                        "check": "footprint_vs_pinmap",
                        "footprint_pad_count": footprint_pad_count,
                        "pinmap_pin_count": pinmap_pin_count,
                        "has_exposed_pad": True,
                    },
                )
            )
        else:
            findings.append(
                EcadCheckFinding(
                    code=EcadFindingCode.SYMBOL_PIN_MISMATCH,
                    severity="error",
                    message=(
                        f"Footprint pad count ({footprint_pad_count}) does not match "
                        f"PinMap pin count ({pinmap_pin_count})."
                    ),
                    details={
                        "check": "footprint_vs_pinmap",
                        "footprint_pad_count": footprint_pad_count,
                        "pinmap_pin_count": pinmap_pin_count,
                        "has_exposed_pad": has_exposed_pad,
                        "pinmap_has_exposed_pad": pinmap_has_ep,
                    },
                )
            )

    # 3. Symbol pins vs Footprint pads (with +1 exposed thermal pad tolerance)
    if symbol_pin_count is not None and footprint_pad_count is not None:
        fp_allowed_extra = footprint_ep_nums if footprint_ep_nums else None
        if ep_numeric_contradiction:
            findings.append(
                EcadCheckFinding(
                    code=EcadFindingCode.SYMBOL_PIN_MISMATCH,
                    severity="error",
                    message=(
                        f"Symbol exposed pad pin number(s) ({', '.join(sorted(sym_numeric_eps))}) "
                        f"contradict footprint exposed pad number(s) "
                        f"({', '.join(sorted(fp_numeric_eps))})."
                    ),
                    details={
                        "check": "symbol_vs_footprint",
                        "symbol_pin_count": symbol_pin_count,
                        "footprint_pad_count": footprint_pad_count,
                        "symbol_ep_pins": sorted(sym_numeric_eps),
                        "footprint_ep_pads": sorted(fp_numeric_eps),
                        "has_exposed_pad": has_exposed_pad,
                        "symbol_has_exposed_pad": symbol_has_ep,
                    },
                )
            )
        elif symbol_pin_count == footprint_pad_count:
            pass
        elif _is_exposed_pad_tolerance_eligible(
            has_exposed_pad=has_exposed_pad,
            smaller_count=symbol_pin_count,
            larger_count=footprint_pad_count,
            smaller_already_has_ep=symbol_has_ep,
            smaller_nums=symbol_nums,
            larger_nums=footprint_nums,
            allowed_extra_nums=fp_allowed_extra,
        ):
            if not (ep_warned_against_pinmap and pinmap_pin_count == symbol_pin_count):
                findings.append(
                    EcadCheckFinding(
                        code=EcadFindingCode.EXPOSED_PAD_TOLERANCE,
                        severity="warning",
                        message=(
                            f"Footprint pad count ({footprint_pad_count}) exceeds symbol pin "
                            f"count ({symbol_pin_count}) by 1 due to exposed thermal pad; "
                            "allowed with warning."
                        ),
                        details={
                            "check": "symbol_vs_footprint",
                            "symbol_pin_count": symbol_pin_count,
                            "footprint_pad_count": footprint_pad_count,
                            "has_exposed_pad": True,
                        },
                    )
                )
        else:
            findings.append(
                EcadCheckFinding(
                    code=EcadFindingCode.SYMBOL_PIN_MISMATCH,
                    severity="error",
                    message=(
                        f"Symbol pin count ({symbol_pin_count}) does not match "
                        f"footprint pad count ({footprint_pad_count})."
                    ),
                    details={
                        "check": "symbol_vs_footprint",
                        "symbol_pin_count": symbol_pin_count,
                        "footprint_pad_count": footprint_pad_count,
                        "has_exposed_pad": has_exposed_pad,
                        "symbol_has_exposed_pad": symbol_has_ep,
                    },
                )
            )

    has_errors = any(f.severity == "error" for f in findings)
    ready = (not has_errors) and has_symbol and has_footprint and has_step
    warnings = [f.message for f in findings if f.severity == "warning"]

    report = EcadReadinessReport(
        mpn=mpn_or_key.strip(),
        base_electrical_key=key,
        package_code=effective_package,
        scope=report_scope,
        ready=ready,
        has_symbol=has_symbol,
        has_footprint=has_footprint,
        has_step=has_step,
        has_easyeda=has_easyeda,
        pinmap_pin_count=pinmap_pin_count,
        symbol_pin_count=symbol_pin_count,
        footprint_pad_count=footprint_pad_count,
        summary="",
        warnings=warnings,
        findings=findings,
        ecad_ref=ecad_ref,
    )
    return report.model_copy(update={"summary": summarize_ecad_readiness(report)})


def _update_parts_ecad_summary(
    db: Database,
    base_electrical_key: str,
    package_code: str,
    summary: str,
) -> int:
    if not _table_exists(db, "parts"):
        return 0
    now = utc_now().isoformat()
    pkg = package_code.strip()
    with _tx(db) as conn:
        if pkg:
            cur = conn.execute(
                """
                UPDATE parts
                SET ecad_readiness_summary = ?, updated_at = ?
                WHERE base_electrical_key = ?
                  AND (package_code IS NULL OR package_code = '' OR UPPER(package_code) = UPPER(?))
                """,
                (summary, now, base_electrical_key, pkg),
            )
        else:
            cur = conn.execute(
                """
                UPDATE parts
                SET ecad_readiness_summary = ?, updated_at = ?
                WHERE base_electrical_key = ?
                """,
                (summary, now, base_electrical_key),
            )
    return int(cur.rowcount)


def _resolve_multi_symbol_selection(
    sym_text: str,
    avail_symbols: Sequence[str],
    *,
    mpn_or_key: str,
    sym_path: Path,
) -> str:
    """Resolve a unique symbol name from a multi-symbol ``.kicad_sym`` or raise ``EcadError``."""
    raw_target = mpn_or_key.strip()
    mpn_part = raw_target.split(":", 1)[1].strip() if ":" in raw_target else raw_target
    candidates_raw = {c for c in (mpn_part, raw_target) if c}
    candidates_lower = {c.lower() for c in candidates_raw}
    norm_mpn = normalize_mpn(mpn_part) if mpn_part else ""

    # 1. Exact symbol name match
    exact = [s for s in avail_symbols if s in candidates_raw]
    if len(exact) == 1:
        return exact[0]

    # 2. Case-insensitive symbol name match
    if not exact:
        ci = [s for s in avail_symbols if s.lower() in candidates_lower]
        if len(ci) == 1:
            return ci[0]
        if len(ci) > 1:
            raise EcadError(
                f"Ambiguous symbol match for {mpn_or_key!r} in multi-symbol KiCad library "
                f"{sym_path}; specify ':SymbolName' or --symbol-name. "
                f"Available symbols: {', '.join(avail_symbols)}"
            )

        # 3. Normalized MPN match against symbol names
        if norm_mpn:
            norm_hits = [s for s in avail_symbols if normalize_mpn(s) == norm_mpn]
            if len(norm_hits) == 1:
                return norm_hits[0]
            if len(norm_hits) > 1:
                raise EcadError(
                    f"Ambiguous symbol match for {mpn_or_key!r} in multi-symbol KiCad library "
                    f"{sym_path}; specify ':SymbolName' or --symbol-name. "
                    f"Available symbols: {', '.join(avail_symbols)}"
                )

        # 4. Single-pass property-only match against effective MPN and Value properties
        # (never swallows broken competing candidates before uniqueness is established).
        try:
            props_by_symbol = extract_kicad_symbol_properties(sym_text)
        except KicadSymParseError as exc:
            raise EcadError(f"Failed to parse KiCad symbol {sym_path}: {exc}") from exc

        def _prop_matches(val: str | None) -> bool:
            if not val or not val.strip():
                return False
            cleaned = val.strip()
            if cleaned.lower() in candidates_lower:
                return True
            return bool(norm_mpn and normalize_mpn(cleaned) == norm_mpn)

        prop_hits = [
            sym_name
            for sym_name in avail_symbols
            if _prop_matches(props_by_symbol.get(sym_name, {}).get("MPN"))
            or _prop_matches(props_by_symbol.get(sym_name, {}).get("Value"))
        ]
        if len(prop_hits) == 1:
            return prop_hits[0]
        if len(prop_hits) > 1:
            raise EcadError(
                f"Ambiguous symbol match for {mpn_or_key!r} in multi-symbol KiCad library "
                f"{sym_path}; specify ':SymbolName' or --symbol-name. "
                f"Available symbols: {', '.join(avail_symbols)}"
            )

    raise EcadError(
        f"Multi-symbol KiCad library {sym_path} contains {len(avail_symbols)} symbols and no "
        f"unique match was found for {mpn_or_key!r}; specify '{sym_path}:SymbolName' or "
        f"--symbol-name. Available symbols: {', '.join(avail_symbols)}"
    )


def link_ecad(
    mpn_or_key: str,
    *,
    package_code: str | None = None,
    kicad_lib: str | None = None,
    symbol_path: Path | None = None,
    symbol_name: str | None = None,
    footprint: str | Path | None = None,
    step_path: Path | None = None,
    step_source_url: str | None = None,
    easyeda_id: str | None = None,
    scope: Scope | None = None,
    global_db: Database | None = None,
    global_blobs: BlobStore | None = None,
    project_db: Database | None = None,
    project_blobs: BlobStore | None = None,
    project_root: Path | None = None,
    global_db_path: Path | None = None,
    global_blobs_dir: Path | None = None,
) -> EcadLinkResult:
    """Validate and link ECAD symbol/footprint/STEP/EasyEDA artifacts with strict NDA isolation."""
    if not mpn_or_key.strip():
        raise EcadError("MPN or base_electrical_key must not be empty.")

    if (
        kicad_lib is None
        and symbol_path is None
        and footprint is None
        and step_path is None
        and (step_source_url is None or not step_source_url.strip())
        and easyeda_id is None
    ):
        raise EcadError(
            "Specify at least one ECAD artifact to link "
            "(--kicad-lib, --symbol, --footprint, --step, --step-url, or --easyeda)."
        )

    # 1. Validate & parse all supplied inputs BEFORE touching any DB or BlobStore.
    norm_easyeda: str | None = None
    if easyeda_id is not None:
        norm_easyeda = validate_easyeda_id(easyeda_id)

    step_bytes: bytes | None = None
    if step_path is not None:
        step_bytes = validate_step_file(step_path)

    norm_step_url: str | None = None
    if step_source_url is not None:
        cleaned_url = step_source_url.strip()
        if cleaned_url:
            norm_step_url = cleaned_url

    parsed_sym_ref: str | None = None
    parsed_sym_path: Path | None = None
    parsed_sym_name: str | None = (
        symbol_name.strip() if symbol_name and symbol_name.strip() else None
    )

    if kicad_lib is not None:
        lib_ref, lib_path, lib_sym_name = parse_kicad_lib_arg(kicad_lib)
        parsed_sym_ref = lib_ref
        if lib_path is not None:
            parsed_sym_path = lib_path
        if parsed_sym_name is None and lib_sym_name is not None:
            parsed_sym_name = lib_sym_name

    if symbol_path is not None:
        sym_raw = str(symbol_path)
        if not symbol_path.is_file() and ":" in sym_raw:
            left, right = sym_raw.rsplit(":", 1)
            left_path = Path(left.strip())
            if left.strip().lower().endswith(".kicad_sym") or left_path.is_file():
                parsed_sym_path = left_path
                if parsed_sym_name is None and right.strip():
                    parsed_sym_name = right.strip()
            else:
                parsed_sym_path = symbol_path
        else:
            parsed_sym_path = symbol_path

    parsed_pin_count: int | None = None
    extra_meta: dict[str, Any] = {}
    if parsed_sym_path is not None:
        if not parsed_sym_path.is_file():
            raise EcadError(f"KiCad symbol file does not exist: {parsed_sym_path}")
        try:
            sym_text = parsed_sym_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise EcadError(f"Unable to read KiCad symbol file {parsed_sym_path}: {exc}") from exc

        selected_sym_name = parsed_sym_name
        if selected_sym_name is None:
            try:
                avail_symbols = list_kicad_symbols(sym_text)
            except KicadSymParseError as exc:
                raise EcadError(f"Failed to parse KiCad symbol {parsed_sym_path}: {exc}") from exc
            if len(avail_symbols) > 1:
                selected_sym_name = _resolve_multi_symbol_selection(
                    sym_text,
                    avail_symbols,
                    mpn_or_key=mpn_or_key,
                    sym_path=parsed_sym_path,
                )

        try:
            open_sym = parse_kicad_sym_text(sym_text, symbol_name=selected_sym_name)
        except KicadSymParseError as exc:
            raise EcadError(f"Failed to parse KiCad symbol {parsed_sym_path}: {exc}") from exc
        parsed_pin_count = len({p.pin_number for p in open_sym.pins})
        sym_title = str(open_sym.metadata.get("symbol_name") or open_sym.mpn)
        if parsed_sym_ref is None:
            parsed_sym_ref = f"{parsed_sym_path.stem}:{sym_title}"
        props = open_sym.metadata.get("properties")
        if isinstance(props, dict) and props.get("Footprint"):
            extra_meta["symbol_footprint_property"] = str(props["Footprint"])

    parsed_fp_ref: str | None = None
    parsed_fp_path: Path | None = None
    parsed_fp_info: FootprintInfo | None = None
    if footprint is not None:
        fp_str = str(footprint).strip()
        if not fp_str:
            raise EcadError("Footprint argument must not be empty.")
        fp_candidate = Path(fp_str)
        if fp_candidate.is_file() or fp_str.lower().endswith(".kicad_mod"):
            parsed_fp_path = fp_candidate
            parsed_fp_info = parse_kicad_mod_file(fp_candidate)
            parent_name = fp_candidate.parent.name
            if parent_name.endswith(".pretty"):
                lib_prefix = parent_name[: -len(".pretty")]
                parsed_fp_ref = f"{lib_prefix}:{parsed_fp_info.name}"
            else:
                parsed_fp_ref = parsed_fp_info.name
        else:
            parsed_fp_ref = fp_str

    # 2. Read-only NDA & identity resolution before opening any DB for writing.
    eff_global_db_path = (
        global_db.path
        if global_db is not None
        else (global_db_path if global_db_path is not None else resolve_global_db_path())
    )
    eff_global_blobs_dir = (
        global_blobs.root
        if global_blobs is not None
        else (global_blobs_dir if global_blobs_dir is not None else resolve_global_blobs_dir())
    )
    eff_project_db_path = (
        project_db.path if project_db is not None else resolve_project_db_path(project_root)
    )
    eff_project_blobs_dir = (
        project_blobs.root if project_blobs is not None else resolve_project_blobs_dir(project_root)
    )

    ro_project_db: Database | None = None
    ro_global_db: Database | None = None
    try:
        peek_project = project_db
        if peek_project is None and eff_project_db_path.is_file():
            ro_project_db = Database(eff_project_db_path, read_only=True)
            peek_project = ro_project_db

        peek_global = global_db
        if peek_global is None and eff_global_db_path.is_file():
            ro_global_db = Database(eff_global_db_path, read_only=True)
            peek_global = ro_global_db

        proj_part = _find_part_in_db(peek_project, mpn_or_key) if peek_project is not None else None
        glob_part = _find_part_in_db(peek_global, mpn_or_key) if peek_global is not None else None
        key, matched_part, in_project = _resolve_key_and_part(
            mpn_or_key,
            global_db=peek_global,
            project_db=peek_project,
            scope=None,
        )

        is_project_nda = (
            proj_part is not None
            or in_project
            or (
                glob_part is not None
                and (glob_part.is_custom_nda or glob_part.scope == Scope.PROJECT)
            )
        )

        if scope == Scope.GLOBAL and is_project_nda:
            raise EcadError(
                f"Refusing to write ECAD reference for project-scoped/NDA part {key!r} "
                "into the global KB; use --scope project or promote the part first."
            )

        effective_scope = (
            scope if scope is not None else (Scope.PROJECT if is_project_nda else Scope.GLOBAL)
        )

        effective_package = (package_code or "").strip()
        if not effective_package and matched_part is not None and matched_part.package_code:
            effective_package = matched_part.package_code.strip()
    finally:
        if ro_project_db is not None:
            ro_project_db.close()
        if ro_global_db is not None:
            ro_global_db.close()

    # 3. Open ONLY the target scope's DB and BlobStore (strict NDA isolation).
    owned_db: Database | None = None
    ro_overlay_global: Database | None = None
    try:
        if effective_scope == Scope.PROJECT:
            if project_db is not None:
                target_db = project_db
            else:
                owned_db = Database(eff_project_db_path)
                owned_db.migrate()
                target_db = owned_db
            target_blobs = (
                project_blobs if project_blobs is not None else BlobStore(eff_project_blobs_dir)
            )
            target_db_path = target_db.path
            target_blobs_dir = target_blobs.root
        else:
            if global_db is not None:
                target_db = global_db
            else:
                owned_db = Database(eff_global_db_path)
                owned_db.migrate()
                target_db = owned_db
            target_blobs = (
                global_blobs if global_blobs is not None else BlobStore(eff_global_blobs_dir)
            )
            target_db_path = target_db.path
            target_blobs_dir = target_blobs.root

        # Store STEP bytes in target scope BlobStore only when provided.
        step_sha256: str | None = None
        step_existed = False
        if step_bytes is not None:
            blob_rec = target_blobs.put_bytes(step_bytes)
            step_sha256 = blob_rec.sha256
            step_existed = blob_rec.existed
            target_db.register_blob(
                sha256=blob_rec.sha256,
                size_bytes=blob_rec.size_bytes,
                rel_path=blob_rec.rel_path,
                media_type="model/step",
                source_url=norm_step_url,
                scope=effective_scope,
            )

        existing = get_ecad_ref(
            target_db,
            key,
            effective_package,
            scope=effective_scope,
        )

        merged_meta = dict(existing.metadata_json) if existing is not None else {}
        merged_meta.update(extra_meta)
        if parsed_fp_info is not None:
            merged_meta["footprint_total_pad_count"] = parsed_fp_info.total_pad_count
            merged_meta["footprint_mechanical_pad_count"] = parsed_fp_info.mechanical_pad_count
            if parsed_fp_info.model_refs:
                merged_meta["kicad_3d_model_refs"] = parsed_fp_info.model_refs

        new_ref = EcadRef(
            ecad_ref_id=existing.ecad_ref_id if existing is not None else new_id(),
            scope=effective_scope,
            base_electrical_key=key,
            package_code=effective_package,
            kicad_symbol_ref=(
                parsed_sym_ref
                if parsed_sym_ref is not None
                else (existing.kicad_symbol_ref if existing is not None else None)
            ),
            kicad_symbol_path=(
                str(parsed_sym_path)
                if parsed_sym_path is not None
                else (existing.kicad_symbol_path if existing is not None else None)
            ),
            kicad_footprint_ref=(
                parsed_fp_ref
                if parsed_fp_ref is not None
                else (existing.kicad_footprint_ref if existing is not None else None)
            ),
            kicad_footprint_path=(
                str(parsed_fp_path)
                if parsed_fp_path is not None
                else (existing.kicad_footprint_path if existing is not None else None)
            ),
            kicad_pad_count=(
                parsed_fp_info.pad_count
                if parsed_fp_info is not None
                else (existing.kicad_pad_count if existing is not None else None)
            ),
            kicad_pin_count=(
                parsed_pin_count
                if parsed_pin_count is not None
                else (existing.kicad_pin_count if existing is not None else None)
            ),
            footprint_mount_type=(
                parsed_fp_info.mount_type
                if parsed_fp_info is not None
                else (existing.footprint_mount_type if existing is not None else None)
            ),
            footprint_pitch_m=(
                parsed_fp_info.pitch_m
                if parsed_fp_info is not None
                else (existing.footprint_pitch_m if existing is not None else None)
            ),
            has_exposed_pad=(
                parsed_fp_info.has_exposed_pad
                if parsed_fp_info is not None
                else (existing.has_exposed_pad if existing is not None else False)
            ),
            kicad_3d_model_ref=(
                parsed_fp_info.model_refs[0]
                if (parsed_fp_info is not None and parsed_fp_info.model_refs)
                else (existing.kicad_3d_model_ref if existing is not None else None)
            ),
            step_blob_sha256=(
                step_sha256
                if step_sha256 is not None
                else (existing.step_blob_sha256 if existing is not None else None)
            ),
            step_source_url=(
                norm_step_url
                if norm_step_url is not None
                else (existing.step_source_url if existing is not None else None)
            ),
            easyeda_id=(
                norm_easyeda
                if norm_easyeda is not None
                else (existing.easyeda_id if existing is not None else None)
            ),
            metadata_json=merged_meta,
            created_at=existing.created_at if existing is not None else utc_now(),
        )

        persisted = upsert_ecad_ref(target_db, new_ref)

        # Evaluate readiness using target DB (plus read-only global DB if project scope).
        check_global: Database | None
        check_project: Database | None
        if effective_scope == Scope.PROJECT:
            check_project = target_db
            if global_db is not None:
                check_global = global_db
            elif eff_global_db_path.is_file():
                ro_overlay_global = Database(eff_global_db_path, read_only=True)
                check_global = ro_overlay_global
            else:
                check_global = None
        else:
            check_global = target_db
            check_project = None

        readiness = check_ecad_readiness(
            key,
            package_code=effective_package,
            global_db=check_global,
            project_db=check_project,
            scope=effective_scope if check_global is None else None,
        )
        updated_parts = _update_parts_ecad_summary(
            target_db,
            key,
            effective_package,
            readiness.summary,
        )

        return EcadLinkResult(
            ecad_ref=persisted,
            readiness=readiness,
            updated_parts_count=updated_parts,
            step_blob_sha256=step_sha256,
            step_blob_existed=step_existed,
            db_path=str(target_db_path),
            blobs_dir=str(target_blobs_dir) if step_bytes is not None else None,
        )
    finally:
        if ro_overlay_global is not None:
            ro_overlay_global.close()
        if owned_db is not None:
            owned_db.close()
