"""Pure-Python IEEE 1149.1 BSDL (.bsd / .bsdl / .bsm) parser.

Deliberately avoids PyPI ``bsdl-parser`` (crashes on Python 3.12 due to removed
``collections.Mapping`` in ``grako``). Handles balanced-paren VHDL port blocks,
multi-ball tuple entries in ``PIN_MAP_STRING``, inline ``--`` comments (such as
Lattice ``--secfnc`` annotations), ``DESIGN_WARNING`` attributes, and partial
truncated fixture slices.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from epf.core.models import Scope, SourceTier
from epf.silicon_truth.pinmap_models import PinDirection, PinMap, PinRecord

_BALL_COORD_RE = re.compile(r"^[A-Za-z]{1,2}\d{1,3}$")
_POWER_NAME_RE = re.compile(
    r"^(VDD|VCC|VSS|GND|AVDD|AVSS|DVDD|DVSS|VBAT|VREF|VSSA|VDDA|VIO|VCCIO|VCCAUX|VBUS|PVDD|PGND)",
    re.IGNORECASE,
)
_NC_NAME_RE = re.compile(r"^(NC|N_C|NO_CONNECT)(\d|_|$)", re.IGNORECASE)
_DNC_NAME_RE = re.compile(r"^(DNC|DNU)(\d|_|$)", re.IGNORECASE)
_PIN_ENTRY_RE = re.compile(r"([A-Za-z0-9_]+)\s*:\s*(\([^)]*\)|[A-Za-z0-9_]+)")
_SECFNC_LINE_RE = re.compile(r'"([^"]*)"[^-\n]*--\s*secfnc\s+(.+)$', re.IGNORECASE)


class BsdlParseError(ValueError):
    """Raised when a BSDL file cannot be parsed into any valid pins."""


def strip_vhdl_comments(text: str) -> str:
    """Remove VHDL ``--`` line comments outside double-quoted strings."""
    out_lines: list[str] = []
    for line in text.splitlines():
        in_str = False
        cut = len(line)
        i = 0
        while i < len(line):
            ch = line[i]
            if ch == '"':
                in_str = not in_str
            elif not in_str and ch == "-" and i + 1 < len(line) and line[i + 1] == "-":
                cut = i
                break
            i += 1
        out_lines.append(line[:cut])
    return "\n".join(out_lines)


def _extract_secfnc_annotations(raw: str) -> dict[str, list[str]]:
    """Extract Lattice-style ``--secfnc <func>`` secondary function comments per ball."""
    annots: dict[str, list[str]] = {}
    for line in raw.splitlines():
        m = _SECFNC_LINE_RE.search(line)
        if not m:
            continue
        quoted_part, sec_raw = m.group(1), m.group(2).strip()
        funcs = [tok.strip() for tok in re.split(r"[\s,;]+", sec_raw) if tok.strip()]
        if not funcs:
            continue
        for em in _PIN_ENTRY_RE.finditer(quoted_part):
            ball_part = em.group(2).strip()
            if ball_part.startswith("(") and ball_part.endswith(")"):
                balls = [b.strip().upper() for b in ball_part[1:-1].split(",") if b.strip()]
            else:
                balls = [ball_part.upper()]
            for ball in balls:
                slot = annots.setdefault(ball, [])
                for fn in funcs:
                    if fn not in slot:
                        slot.append(fn)
    return annots


def _map_bsdl_direction(port_name: str, vhdl_dir: str | None) -> PinDirection:
    if vhdl_dir is not None:
        norm = vhdl_dir.strip().lower()
        if norm == "in":
            return PinDirection.IN
        if norm in ("out", "buffer"):
            return PinDirection.OUT
        if norm == "inout":
            return PinDirection.BIDIR
        if norm == "linkage":
            if _NC_NAME_RE.match(port_name):
                return PinDirection.NC
            if _DNC_NAME_RE.match(port_name):
                return PinDirection.DNC
            if _POWER_NAME_RE.match(port_name):
                return PinDirection.POWER_IN
            return PinDirection.PASSIVE

    # Fallback when port declaration was omitted in a partial snippet.
    if _NC_NAME_RE.match(port_name):
        return PinDirection.NC
    if _DNC_NAME_RE.match(port_name):
        return PinDirection.DNC
    if _POWER_NAME_RE.match(port_name):
        return PinDirection.POWER_IN
    return PinDirection.BIDIR


def _parse_ports(clean: str) -> tuple[dict[str, dict[str, str]], bool]:
    """Parse VHDL ``port (...)`` declarations using balanced-parenthesis scanning."""
    ports: dict[str, dict[str, str]] = {}
    partial = False
    port_hdr = re.search(r"\bport\s*\(", clean, re.IGNORECASE)
    if not port_hdr:
        return ports, False

    depth = 1
    pos = port_hdr.end()
    limit = len(clean)
    # In truncated snippets, `port (` may not be closed before `constant` / `attribute` / `end`.
    stop_match = re.search(
        r"\b(?:constant\s+\w+\s*:\s*PIN_MAP_STRING|attribute\s+\w+|end\s+\w+)\b",
        clean[pos:],
        re.IGNORECASE,
    )
    stop_pos = pos + stop_match.start() if stop_match else limit

    while pos < limit and depth > 0:
        if depth == 1 and pos >= stop_pos:
            partial = True
            break
        ch = clean[pos]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        pos += 1

    if depth > 0:
        partial = True
        port_inner = clean[port_hdr.end() : pos]
    else:
        port_inner = clean[port_hdr.end() : pos - 1]

    for decl in port_inner.split(";"):
        decl = decl.strip()
        if not decl:
            continue
        m = re.match(r"(.+?)\s*:\s*(\w+)\s+(.+)", decl, re.DOTALL)
        if not m:
            continue
        names_part, direction, port_type = m.group(1), m.group(2).lower(), m.group(3).strip()
        for name in names_part.split(","):
            clean_name = name.strip()
            if clean_name:
                ports[clean_name] = {
                    "direction": direction,
                    "type": re.sub(r"\s+", " ", port_type),
                }

    return ports, partial


def _parse_pin_map_strings(clean: str) -> tuple[dict[str, list[tuple[str, str]]], bool]:
    """Parse ``constant <pkg> : PIN_MAP_STRING := ...`` blocks (handles partial snippets)."""
    pin_maps: dict[str, list[tuple[str, str]]] = {}
    partial = False

    hdr_re = re.compile(
        r"\bconstant\s+(\w+)\s*:\s*PIN_MAP_STRING\s*:=",
        re.IGNORECASE,
    )
    term_re = re.compile(
        r";|\battribute\s+\w+\s+of\b|\bconstant\s+\w+\s*:|\bend\s+\w+\s*;",
        re.IGNORECASE,
    )

    for hm in hdr_re.finditer(clean):
        map_name = hm.group(1)
        body_start = hm.end()
        tm = term_re.search(clean, body_start)
        if tm is None:
            expr = clean[body_start:]
            partial = True
        else:
            expr = clean[body_start : tm.start()]
            if tm.group(0) != ";":
                partial = True

        joined = "".join(re.findall(r'"([^"]*)"', expr))
        pairs: list[tuple[str, str]] = []
        for em in _PIN_ENTRY_RE.finditer(joined):
            port_name = em.group(1).strip()
            ball_part = em.group(2).strip()
            if ball_part.startswith("(") and ball_part.endswith(")"):
                balls = [b.strip() for b in ball_part[1:-1].split(",") if b.strip()]
            else:
                balls = [ball_part]
            for ball in balls:
                pairs.append((port_name, ball))
        if pairs:
            pin_maps[map_name] = pairs

    return pin_maps, partial


def parse_bsdl_text(
    text: str,
    *,
    base_electrical_key: str,
    package_code: str | None = None,
    source_doc_sha256: str | None = None,
    scope: Scope = Scope.GLOBAL,
    pin_map_name: str | None = None,
) -> PinMap:
    """Parse IEEE 1149.1 BSDL text into a validated ``PinMap``."""
    clean = strip_vhdl_comments(text)
    secfnc_map = _extract_secfnc_annotations(text)

    entity_m = re.search(r"\bentity\s+(\w+)\s+is\b", clean, re.IGNORECASE)
    entity = entity_m.group(1) if entity_m else None

    pkg_m = re.search(
        r'generic\s*\(\s*PHYSICAL_PIN_MAP\s*:\s*string\s*:=\s*"([^"]+)"',
        clean,
        re.IGNORECASE,
    )
    default_pkg = pkg_m.group(1) if pkg_m else None

    ports, partial_ports = _parse_ports(clean)
    ports_ci = {k.upper(): v for k, v in ports.items()}

    pin_maps, partial_pinmap = _parse_pin_map_strings(clean)
    if not pin_maps:
        raise BsdlParseError("No PIN_MAP_STRING entries found in BSDL input")

    selected_map_name: str
    if pin_map_name is not None:
        if pin_map_name not in pin_maps:
            raise BsdlParseError(
                f"Requested pin_map_name {pin_map_name!r} not found; "
                f"available: {sorted(pin_maps.keys())}"
            )
        selected_map_name = pin_map_name
    elif default_pkg is not None and default_pkg in pin_maps:
        selected_map_name = default_pkg
    else:
        selected_map_name = next(iter(pin_maps.keys()))

    active_pairs = pin_maps[selected_map_name]

    # Extract DESIGN_WARNING attribute(s), if present.
    design_warnings: list[str] = []
    for wm in re.finditer(
        r"\battribute\s+DESIGN_WARNING\s+of\s+\w+\s*:\s*entity\s+is\s+(.*?);",
        clean,
        re.IGNORECASE | re.DOTALL,
    ):
        warning_text = "".join(re.findall(r'"([^"]*)"', wm.group(1))).strip()
        if warning_text:
            design_warnings.append(warning_text)

    pins: list[PinRecord] = []
    seen_pin_numbers: set[str] = set()
    unmatched_ports: list[str] = []

    for port_name, raw_pin_id in active_pairs:
        pin_id = raw_pin_id.strip()
        is_ball = bool(_BALL_COORD_RE.match(pin_id))
        pin_number = pin_id.upper() if is_ball else pin_id
        ball_coord = pin_id.upper() if is_ball else None

        if pin_number in seen_pin_numbers:
            raise BsdlParseError(f"Duplicate physical pin/ball in BSDL PIN_MAP_STRING: {pin_id!r}")
        seen_pin_numbers.add(pin_number)

        port_info = ports.get(port_name) or ports_ci.get(port_name.upper())
        if ports and port_info is None:
            unmatched_ports.append(port_name)

        vhdl_dir = port_info["direction"] if port_info is not None else None
        direction = _map_bsdl_direction(port_name, vhdl_dir)
        alt_funcs = list(secfnc_map.get(pin_number.upper(), []))

        pins.append(
            PinRecord(
                pin_number=pin_number,
                ball_coord=ball_coord,
                pin_name=port_name,
                alt_functions=alt_funcs,
                direction=direction,
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
                source_doc_sha256=source_doc_sha256,
            )
        )

    resolved_pkg = package_code or default_pkg or selected_map_name
    metadata: dict[str, Any] = {
        "parser": "bsdl-native-v1",
        "entity": entity,
        "pin_map_name": selected_map_name,
        "available_pin_maps": sorted(pin_maps.keys()),
        "port_count": len(ports),
        "partial_snippet": partial_ports or partial_pinmap or not bool(ports),
    }
    if design_warnings:
        metadata["design_warning"] = "\n".join(design_warnings)
        metadata["design_warnings"] = design_warnings
    if unmatched_ports:
        metadata["unmatched_ports"] = unmatched_ports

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


def parse_bsdl_file(
    path: Path,
    *,
    base_electrical_key: str,
    package_code: str | None = None,
    scope: Scope = Scope.GLOBAL,
    pin_map_name: str | None = None,
) -> PinMap:
    """Read and parse a BSDL (``.bsd``/``.bsdl``/``.bsm``) file with SHA-256 provenance."""
    raw_bytes = path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    text = raw_bytes.decode("utf-8", errors="replace")
    return parse_bsdl_text(
        text,
        base_electrical_key=base_electrical_key,
        package_code=package_code,
        source_doc_sha256=sha256,
        scope=scope,
        pin_map_name=pin_map_name,
    )
