"""Vendor pinmux parsers: STM32 CubeMX XML (stdlib ET) and vendor pinmux CSV (stdlib csv)."""

from __future__ import annotations

import csv
import hashlib
import io
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from epf.core.models import Scope, SourceTier
from epf.silicon_truth.pinmap_models import DiffPolarity, PinDirection, PinMap, PinRecord

_BALL_COORD_RE = re.compile(r"^[A-Za-z]{1,2}\d{1,3}$")
_MUX_COL_RE = re.compile(r"^(?:mux|alt|af)[_\-\s]?\d+$", re.IGNORECASE)

_DIRECTION_MAP: dict[str, PinDirection] = {
    "in": PinDirection.IN,
    "i": PinDirection.IN,
    "input": PinDirection.IN,
    "reset": PinDirection.IN,
    "boot": PinDirection.IN,
    "monoio": PinDirection.IN,
    "out": PinDirection.OUT,
    "o": PinDirection.OUT,
    "output": PinDirection.OUT,
    "bidir": PinDirection.BIDIR,
    "bidirectional": PinDirection.BIDIR,
    "i/o": PinDirection.BIDIR,
    "io": PinDirection.BIDIR,
    "i/o/z": PinDirection.BIDIR,
    "tri_state": PinDirection.BIDIR,
    "power": PinDirection.POWER_IN,
    "pwr": PinDirection.POWER_IN,
    "power_in": PinDirection.POWER_IN,
    "pwr_in": PinDirection.POWER_IN,
    "supply": PinDirection.POWER_IN,
    "gnd": PinDirection.POWER_IN,
    "ground": PinDirection.POWER_IN,
    "power_out": PinDirection.POWER_OUT,
    "pwr_out": PinDirection.POWER_OUT,
    "open_drain": PinDirection.OPEN_DRAIN,
    "open drain": PinDirection.OPEN_DRAIN,
    "od": PinDirection.OPEN_DRAIN,
    "open_collector": PinDirection.OPEN_DRAIN,
    "passive": PinDirection.PASSIVE,
    "analog": PinDirection.PASSIVE,
    "nc": PinDirection.NC,
    "no_connect": PinDirection.NC,
    "no connect": PinDirection.NC,
    "dnc": PinDirection.DNC,
    "dnu": PinDirection.DNC,
}

_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "pin_number": (
        "pin_number",
        "pin_no",
        "pin_num",
        "pin #",
        "pin#",
        "pin",
        "number",
        "position",
        "pad",
    ),
    "ball_coord": (
        "ball_coord",
        "ball_number",
        "ball_id",
        "ball #",
        "ball",
        "bga_ball",
        "grid",
    ),
    "pin_name": (
        "pin_name",
        "ball_name",
        "signal_name",
        "pad_name",
        "default_function",
        "name",
        "signal",
        "function",
    ),
    "direction": (
        "direction",
        "dir",
        "io_type",
        "pin_type",
        "electrical_type",
        "type",
        "i/o",
    ),
    "power_domain": (
        "power_domain",
        "io_supply",
        "supply_domain",
        "voltage_domain",
        "power_rail",
        "vdd_domain",
        "domain",
        "rail",
    ),
    "alt_functions": (
        "alt_functions",
        "mux_modes",
        "mux_options",
        "alternate_functions",
        "peripheral_functions",
        "alt",
        "functions",
    ),
    "diff_pair_group": (
        "diff_pair_group",
        "diff_pair",
        "differential_pair",
    ),
    "diff_polarity": (
        "diff_polarity",
        "polarity",
    ),
    "strapping_role": (
        "strapping_role",
        "strapping",
        "boot_strap",
        "strap",
    ),
    "power_sequence_group": (
        "power_sequence_group",
        "power_seq_group",
        "power_seq",
        "seq_group",
    ),
    "abs_max_min_v": ("abs_max_min_v", "abs_min_v"),
    "abs_max_max_v": ("abs_max_max_v", "abs_max_v"),
    "errata_notes": ("errata_notes", "errata", "notes"),
}


class PinmuxParseError(ValueError):
    """Raised when a vendor pinmux XML or CSV file cannot be parsed cleanly."""


def _map_direction(raw: str | None) -> PinDirection:
    if raw is None or not raw.strip():
        return PinDirection.BIDIR
    key = re.sub(r"\s+", " ", raw.strip().lower())
    return _DIRECTION_MAP.get(key, PinDirection.BIDIR)


def _dedup_append(target: list[str], items: list[str]) -> None:
    seen = set(target)
    for item in items:
        clean = item.strip()
        if clean and clean not in seen:
            seen.add(clean)
            target.append(clean)


def _split_multi(raw: str | None) -> list[str]:
    if not raw or not raw.strip():
        return []
    # Split on semicolons, pipes, or commas (preserving '/' inside names like I/O).
    parts = re.split(r"[;|,]+", raw)
    return [p.strip() for p in parts if p.strip()]


def _parse_optional_float(raw: str | None) -> float | None:
    if raw is None or not raw.strip():
        return None
    cleaned = raw.strip().rstrip("Vv")
    try:
        return float(cleaned)
    except ValueError as exc:
        raise PinmuxParseError(f"Invalid float value in pinmux CSV: {raw!r}") from exc


def parse_pinmux_xml_text(
    text: str,
    *,
    base_electrical_key: str,
    package_code: str | None = None,
    source_doc_sha256: str | None = None,
    scope: Scope = Scope.GLOBAL,
) -> PinMap:
    """Parse STM32 CubeMX pinmux XML (handling ``xmlns`` and multi-bonded shared pads)."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise PinmuxParseError(f"Invalid XML in pinmux input: {exc}") from exc

    ns = ""
    if root.tag.startswith("{"):
        ns = root.tag.split("}", 1)[0] + "}"

    pin_elems = root.findall(f"{ns}Pin")
    if not pin_elems:
        raise PinmuxParseError("No <Pin> elements found in STM32 CubeMX XML")

    # Group by physical Position to merge multi-bonded / remapped pads cleanly.
    grouped: dict[str, dict[str, Any]] = {}
    position_order: list[str] = []

    for elem in pin_elems:
        pos = (elem.attrib.get("Position") or "").strip()
        name = (elem.attrib.get("Name") or "").strip()
        ptype = (elem.attrib.get("Type") or "").strip()
        if not pos or not name:
            continue

        if pos not in grouped:
            position_order.append(pos)
            grouped[pos] = {
                "names": [],
                "types": [],
                "signals": [],
            }
        slot = grouped[pos]
        if name not in slot["names"]:
            slot["names"].append(name)
        if ptype and ptype not in slot["types"]:
            slot["types"].append(ptype)

        sigs = [
            (s.attrib.get("Name") or "").strip()
            for s in elem.findall(f"{ns}Signal")
            if (s.attrib.get("Name") or "").strip()
        ]
        _dedup_append(slot["signals"], sigs)

    if not grouped:
        raise PinmuxParseError("No valid <Pin Position=... Name=...> entries found in XML")

    pins: list[PinRecord] = []
    bonded_pads: dict[str, list[str]] = {}

    for pos in position_order:
        slot = grouped[pos]
        names: list[str] = slot["names"]
        signals: list[str] = slot["signals"]
        types: list[str] = slot["types"]

        is_ball = bool(_BALL_COORD_RE.match(pos))
        pin_number = pos.upper() if is_ball else pos
        ball_coord = pos.upper() if is_ball else None
        pin_name = "/".join(names)

        if len(names) > 1:
            bonded_pads[pin_number] = list(names)

        # Prefer I/O / BIDIR if any bonded pad is I/O, else map the first declared type.
        direction = (
            PinDirection.BIDIR
            if any(t.upper() in ("I/O", "IO") for t in types)
            else _map_direction(types[0] if types else None)
        )

        pins.append(
            PinRecord(
                pin_number=pin_number,
                ball_coord=ball_coord,
                pin_name=pin_name,
                alt_functions=signals,
                direction=direction,
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
                source_doc_sha256=source_doc_sha256,
            )
        )

    voltage_elem = root.find(f"{ns}Voltage")
    voltage_range: dict[str, float] | None = None
    if voltage_elem is not None:
        vmin = _parse_optional_float(voltage_elem.attrib.get("Min"))
        vmax = _parse_optional_float(voltage_elem.attrib.get("Max"))
        if vmin is not None and vmax is not None:
            voltage_range = {"min_v": vmin, "max_v": vmax}

    resolved_pkg = package_code or (root.attrib.get("Package") or "").strip() or "UNKNOWN"
    metadata: dict[str, Any] = {
        "parser": "pinmux-stm32-xml-v1",
        "xml_namespace": ns.strip("{}") or None,
        "ref_name": root.attrib.get("RefName"),
        "family": root.attrib.get("Family"),
        "line": root.attrib.get("Line"),
        "raw_pin_elements": len(pin_elems),
        "shared_bonded_positions": len(bonded_pads),
    }
    if bonded_pads:
        metadata["bonded_pads"] = bonded_pads
    if voltage_range is not None:
        metadata["voltage_range_v"] = voltage_range

    return PinMap(
        scope=scope,
        base_electrical_key=base_electrical_key,
        package_code=resolved_pkg,
        pin_count=len(pins),
        primary_source_tier=SourceTier.MANUFACTURER_STRUCTURED,
        source_doc_sha256=source_doc_sha256,
        pins=pins,
        metadata=metadata,
    )


def parse_pinmux_xml_file(
    path: Path,
    *,
    base_electrical_key: str,
    package_code: str | None = None,
    scope: Scope = Scope.GLOBAL,
) -> PinMap:
    """Read and parse an STM32 CubeMX XML file with SHA-256 provenance."""
    raw_bytes = path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    text = raw_bytes.decode("utf-8", errors="replace")
    return parse_pinmux_xml_text(
        text,
        base_electrical_key=base_electrical_key,
        package_code=package_code,
        source_doc_sha256=sha256,
        scope=scope,
    )


def _resolve_csv_headers(
    fieldnames: list[str],
) -> tuple[dict[str, str], list[str]]:
    """Map canonical PinRecord field names to actual CSV column headers."""
    normalized_map = {
        re.sub(r"[\s\-]+", "_", col.strip().lower()): col
        for col in fieldnames
        if col and col.strip()
    }
    raw_lower_map = {col.strip().lower(): col for col in fieldnames if col and col.strip()}

    col_map: dict[str, str] = {}
    for canonical, aliases in _HEADER_ALIASES.items():
        for alias in aliases:
            alias_norm = re.sub(r"[\s\-]+", "_", alias.lower())
            if alias.lower() in raw_lower_map:
                col_map[canonical] = raw_lower_map[alias.lower()]
                break
            if alias_norm in normalized_map:
                col_map[canonical] = normalized_map[alias_norm]
                break

    mux_cols = [col for col in fieldnames if col and _MUX_COL_RE.match(col.strip())]
    return col_map, mux_cols


def prepare_pinmux_csv(text: str) -> tuple[list[str], list[str], str]:
    """Strip leading blank/comment lines and detect delimiter (',', ';', or '\\t')."""
    comment_lines: list[str] = []
    data_lines: list[str] = []
    header_seen = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if not header_seen and stripped.startswith("#"):
            comment_lines.append(stripped.lstrip("#").strip())
            continue
        header_seen = True
        data_lines.append(line)

    if len(data_lines) < 2:
        raise PinmuxParseError("Pinmux CSV must contain a header row and at least one pin row")

    sample = "\n".join(data_lines[:10])
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = ","

    return (comment_lines, data_lines, delimiter)


def parse_pinmux_csv_text(
    text: str,
    *,
    base_electrical_key: str,
    package_code: str,
    source_doc_sha256: str | None = None,
    scope: Scope = Scope.GLOBAL,
) -> PinMap:
    """Parse vendor pinmux CSV (TI SysConfig / Espressif / generic CSV) into a ``PinMap``."""
    comment_lines, data_lines, delimiter = prepare_pinmux_csv(text)

    reader = csv.DictReader(io.StringIO("\n".join(data_lines)), delimiter=delimiter)
    if not reader.fieldnames:
        raise PinmuxParseError("Unable to detect column headers in pinmux CSV")

    col_map, mux_cols = _resolve_csv_headers(list(reader.fieldnames))
    if "pin_number" not in col_map and "ball_coord" not in col_map:
        raise PinmuxParseError(
            f"Pinmux CSV missing pin/ball identifier column; headers={reader.fieldnames}"
        )
    if "pin_name" not in col_map:
        raise PinmuxParseError(
            f"Pinmux CSV missing pin name/signal column; headers={reader.fieldnames}"
        )

    rows_by_pin: dict[str, dict[str, Any]] = {}
    pin_order: list[str] = []

    def _cell(row: dict[str | None, str | None], field: str) -> str | None:
        col = col_map.get(field)
        if col is None:
            return None
        val = row.get(col)
        if val is None:
            return None
        stripped = val.strip()
        return stripped if stripped else None

    for row in reader:
        raw_pin = _cell(row, "pin_number")
        raw_ball = _cell(row, "ball_coord")
        if raw_pin is None and raw_ball is None:
            continue

        if raw_pin is None:
            assert raw_ball is not None
            raw_pin = raw_ball

        is_ball_pin = bool(_BALL_COORD_RE.match(raw_pin))
        pin_number = raw_pin.upper() if is_ball_pin else raw_pin
        ball_coord: str | None = None
        if raw_ball is not None:
            ball_coord = raw_ball.upper()
        elif is_ball_pin:
            ball_coord = pin_number

        pin_name = _cell(row, "pin_name")
        if pin_name is None:
            continue

        alt_funcs = _split_multi(_cell(row, "alt_functions"))
        for mc in mux_cols:
            mval = (row.get(mc) or "").strip()
            if mval and mval not in ("-", "NA", "N/A"):
                alt_funcs.append(mval)

        errata = _split_multi(_cell(row, "errata_notes"))
        direction = _map_direction(_cell(row, "direction"))
        power_domain = _cell(row, "power_domain")
        diff_group = _cell(row, "diff_pair_group")
        diff_pol_raw = _cell(row, "diff_polarity")
        strapping = _cell(row, "strapping_role")
        seq_group = _cell(row, "power_sequence_group")
        abs_min = _parse_optional_float(_cell(row, "abs_max_min_v"))
        abs_max = _parse_optional_float(_cell(row, "abs_max_max_v"))

        if pin_number not in rows_by_pin:
            pin_order.append(pin_number)
            rows_by_pin[pin_number] = {
                "pin_number": pin_number,
                "ball_coord": ball_coord,
                "pin_name": pin_name,
                "alt_functions": [],
                "direction": direction,
                "power_domain": power_domain,
                "diff_pair_group": diff_group,
                "diff_polarity": diff_pol_raw or DiffPolarity.NA,
                "strapping_role": strapping,
                "power_sequence_group": seq_group,
                "abs_max_min_v": abs_min,
                "abs_max_max_v": abs_max,
                "errata_notes": [],
            }
            _dedup_append(rows_by_pin[pin_number]["alt_functions"], alt_funcs)
            _dedup_append(rows_by_pin[pin_number]["errata_notes"], errata)
        else:
            existing = rows_by_pin[pin_number]
            if pin_name != existing["pin_name"]:
                _dedup_append(existing["alt_functions"], [pin_name])
            _dedup_append(existing["alt_functions"], alt_funcs)
            _dedup_append(existing["errata_notes"], errata)
            if existing["power_domain"] is None and power_domain is not None:
                existing["power_domain"] = power_domain
            if existing["strapping_role"] is None and strapping is not None:
                existing["strapping_role"] = strapping
            if existing["power_sequence_group"] is None and seq_group is not None:
                existing["power_sequence_group"] = seq_group

    if not pin_order:
        raise PinmuxParseError("Pinmux CSV contained zero valid pin rows")

    pins = [
        PinRecord(
            pin_number=rows_by_pin[p]["pin_number"],
            ball_coord=rows_by_pin[p]["ball_coord"],
            pin_name=rows_by_pin[p]["pin_name"],
            alt_functions=rows_by_pin[p]["alt_functions"],
            power_domain=rows_by_pin[p]["power_domain"],
            abs_max_min_v=rows_by_pin[p]["abs_max_min_v"],
            abs_max_max_v=rows_by_pin[p]["abs_max_max_v"],
            direction=rows_by_pin[p]["direction"],
            diff_pair_group=rows_by_pin[p]["diff_pair_group"],
            diff_polarity=rows_by_pin[p]["diff_polarity"],
            strapping_role=rows_by_pin[p]["strapping_role"],
            power_sequence_group=rows_by_pin[p]["power_sequence_group"],
            errata_notes=rows_by_pin[p]["errata_notes"],
            source_tier=SourceTier.MANUFACTURER_STRUCTURED,
            source_doc_sha256=source_doc_sha256,
        )
        for p in pin_order
    ]

    metadata: dict[str, Any] = {
        "parser": "pinmux-csv-v1",
        "delimiter": delimiter,
        "detected_columns": col_map,
    }
    if comment_lines:
        metadata["header_comments"] = comment_lines

    return PinMap(
        scope=scope,
        base_electrical_key=base_electrical_key,
        package_code=package_code,
        pin_count=len(pins),
        primary_source_tier=SourceTier.MANUFACTURER_STRUCTURED,
        source_doc_sha256=source_doc_sha256,
        pins=pins,
        metadata=metadata,
    )


def parse_pinmux_csv_file(
    path: Path,
    *,
    base_electrical_key: str,
    package_code: str,
    scope: Scope = Scope.GLOBAL,
) -> PinMap:
    """Read and parse a vendor pinmux CSV file with SHA-256 provenance."""
    raw_bytes = path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    text = raw_bytes.decode("utf-8", errors="replace")
    return parse_pinmux_csv_text(
        text,
        base_electrical_key=base_electrical_key,
        package_code=package_code,
        source_doc_sha256=sha256,
        scope=scope,
    )
