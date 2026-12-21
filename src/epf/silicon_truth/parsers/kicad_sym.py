"""Native S-expression parser for KiCad ``.kicad_sym`` symbol libraries.

Supports multi-unit symbols (e.g., ``NAME_0_1``, ``NAME_1_1``, ``NAME_2_1``),
alternate pin functions (``(alternate ...)``), BGA ball coordinates, electrical
type mapping to ``PinDirection``, and optional ``epf_*`` symbol properties.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import orjson
from pydantic import ValidationError

from epf.silicon_truth.pinmap_models import DiffPolarity, OpenSymbolV1, PinDirection, SymbolPin

_BALL_COORD_RE = re.compile(r"^[A-Za-z]{1,2}\d{1,3}$")
_UNIT_SUFFIX_RE = re.compile(r"_(\d+)_(\d+)$")

_KICAD_ELEC_TYPE_MAP: dict[str, PinDirection | None] = {
    "input": PinDirection.IN,
    "output": PinDirection.OUT,
    "bidirectional": PinDirection.BIDIR,
    "tri_state": PinDirection.BIDIR,
    "passive": PinDirection.PASSIVE,
    "free": PinDirection.NC,
    "no_connect": PinDirection.NC,
    "power_in": PinDirection.POWER_IN,
    "power_out": PinDirection.POWER_OUT,
    "open_collector": PinDirection.OPEN_DRAIN,
    "open_emitter": PinDirection.OPEN_DRAIN,
    "open_drain": PinDirection.OPEN_DRAIN,
    "unspecified": None,
}


class KicadSymParseError(ValueError):
    """Raised when a KiCad ``.kicad_sym`` file is malformed or contains no target symbol."""


SExpr = str | list["SExpr"]


def _tokenize_sexpr(text: str) -> list[str]:
    tokens: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch == ";":
            # Line comment outside quotes
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch in ("(", ")"):
            tokens.append(ch)
            i += 1
            continue
        if ch == '"':
            buf: list[str] = []
            i += 1
            closed = False
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    if nxt == "n":
                        buf.append("\n")
                    elif nxt == "t":
                        buf.append("\t")
                    elif nxt == "r":
                        buf.append("\r")
                    else:
                        buf.append(nxt)
                    i += 2
                    continue
                if c == '"':
                    closed = True
                    i += 1
                    break
                buf.append(c)
                i += 1
            if not closed:
                raise KicadSymParseError("Unterminated quoted string in .kicad_sym")
            tokens.append('"' + "".join(buf))
            continue

        start = i
        while i < n and not text[i].isspace() and text[i] not in ("(", ")", '"'):
            i += 1
        tokens.append(text[start:i])
    return tokens


def parse_sexpr(text: str) -> list[SExpr]:
    """Parse an S-expression document into nested Python lists and strings."""
    tokens = _tokenize_sexpr(text)
    if not tokens:
        raise KicadSymParseError("Empty .kicad_sym input")

    stack: list[list[SExpr]] = [[]]
    for tok in tokens:
        if tok == "(":
            new_list: list[SExpr] = []
            stack[-1].append(new_list)
            stack.append(new_list)
        elif tok == ")":
            if len(stack) == 1:
                raise KicadSymParseError("Unexpected ')' in .kicad_sym")
            stack.pop()
        elif tok.startswith('"'):
            stack[-1].append(tok[1:])
        else:
            stack[-1].append(tok)

    if len(stack) != 1:
        raise KicadSymParseError("Unclosed '(' in .kicad_sym")
    return stack[0]


def _find_children(node: list[SExpr], head: str) -> list[list[SExpr]]:
    return [
        child
        for child in node[1:]
        if isinstance(child, list) and child and isinstance(child[0], str) and child[0] == head
    ]


def _extract_root_symbols(text: str) -> list[list[SExpr]]:
    ast = parse_sexpr(text)
    for item in ast:
        if (
            isinstance(item, list)
            and item
            and isinstance(item[0], str)
            and item[0] == "kicad_symbol_lib"
        ):
            return _find_children(item, "symbol")
    raise KicadSymParseError("Missing top-level (kicad_symbol_lib ...) root form")


def list_kicad_symbols(text: str) -> list[str]:
    """Return top-level symbol names declared in a ``.kicad_sym`` file."""
    syms = _extract_root_symbols(text)
    names: list[str] = []
    for sym in syms:
        if len(sym) >= 2 and isinstance(sym[1], str):
            names.append(sym[1])
    return names


def _parse_diff_polarity(raw: Any, *, pin_number: str) -> DiffPolarity:
    if raw is None:
        return DiffPolarity.NA
    if not isinstance(raw, str):
        raise KicadSymParseError(
            f"Invalid diff_polarity on KiCad pin {pin_number!r}: {raw!r}; "
            "expected 'P', 'N', '+', '-', 'na', or empty"
        )
    cleaned = raw.strip()
    if not cleaned:
        return DiffPolarity.NA
    upper = cleaned.upper()
    if upper in ("P", "+"):
        return DiffPolarity.P
    if upper in ("N", "-"):
        return DiffPolarity.N
    if upper == "NA":
        return DiffPolarity.NA
    raise KicadSymParseError(
        f"Invalid diff_polarity on KiCad pin {pin_number!r}: {raw!r}; "
        "expected 'P', 'N', '+', '-', 'na', or empty"
    )


def _parse_pin_node(
    pin_node: list[SExpr],
    *,
    unit: int,
    pin_meta: dict[str, dict[str, Any]],
) -> SymbolPin:
    if len(pin_node) < 3 or not isinstance(pin_node[1], str):
        raise KicadSymParseError(f"Malformed (pin ...) node: {pin_node!r}")

    elec_type = pin_node[1].strip().lower()
    if elec_type not in _KICAD_ELEC_TYPE_MAP:
        raise KicadSymParseError(f"Unsupported KiCad pin electrical type: {elec_type!r}")
    direction = _KICAD_ELEC_TYPE_MAP[elec_type]

    name_val: str | None = None
    number_val: str | None = None
    alt_names: list[str] = []

    for child in pin_node[2:]:
        if not isinstance(child, list) or not child or not isinstance(child[0], str):
            continue
        tag = child[0]
        if tag == "name" and len(child) >= 2 and isinstance(child[1], str):
            name_val = child[1].strip()
        elif tag == "number" and len(child) >= 2 and isinstance(child[1], str):
            number_val = child[1].strip()
        elif tag == "alternate" and len(child) >= 2 and isinstance(child[1], str):
            alt_label = child[1].strip()
            if alt_label and alt_label not in alt_names:
                alt_names.append(alt_label)

    if not number_val:
        raise KicadSymParseError(f"KiCad (pin ...) missing (number ...): {pin_node!r}")
    if not name_val:
        name_val = "~"

    is_ball = bool(_BALL_COORD_RE.match(number_val))
    pin_number = number_val.upper() if is_ball else number_val
    ball_coord = number_val.upper() if is_ball else None

    extra = pin_meta.get(pin_number) or pin_meta.get(number_val) or {}
    if isinstance(extra.get("ball_coord"), str) and extra["ball_coord"].strip():
        ball_coord = extra["ball_coord"].strip().upper()

    diff_pol = _parse_diff_polarity(extra.get("diff_polarity"), pin_number=pin_number)

    try:
        return SymbolPin(
            pin_number=pin_number,
            ball_coord=ball_coord,
            name=name_val,
            direction=direction,
            power_domain=extra.get("power_domain"),
            diff_pair_group=extra.get("diff_pair_group"),
            diff_polarity=diff_pol,
            strapping_role=extra.get("strapping_role"),
            power_sequence_group=extra.get("power_sequence_group"),
            alt_names=alt_names,
            unit=unit,
        )
    except ValidationError as exc:
        raise KicadSymParseError(
            f"Invalid pin metadata on KiCad pin {pin_number!r}: {exc}"
        ) from exc


def _extract_package_from_footprint(footprint: str | None) -> str | None:
    if not footprint or not footprint.strip():
        return None
    val = footprint.strip()
    if ":" in val:
        val = val.split(":", 1)[1]
    return val or None


def parse_kicad_sym_text(
    text: str,
    *,
    symbol_name: str | None = None,
) -> OpenSymbolV1:
    """Parse a KiCad ``.kicad_sym`` text document into ``OpenSymbolV1``."""
    root_symbols = _extract_root_symbols(text)
    if not root_symbols:
        raise KicadSymParseError("No (symbol ...) definitions found in .kicad_sym")

    target: list[SExpr] | None = None
    if symbol_name is not None:
        for sym in root_symbols:
            if len(sym) >= 2 and isinstance(sym[1], str) and sym[1] == symbol_name:
                target = sym
                break
        if target is None:
            avail = [s[1] for s in root_symbols if len(s) >= 2 and isinstance(s[1], str)]
            raise KicadSymParseError(
                f"Symbol {symbol_name!r} not found in .kicad_sym; available: {avail}"
            )
    else:
        target = root_symbols[0]

    assert target is not None
    if len(target) < 2 or not isinstance(target[1], str):
        raise KicadSymParseError("Top-level (symbol ...) missing symbol name")
    sym_title = target[1].strip()

    properties: dict[str, str] = {}
    for prop in _find_children(target, "property"):
        if len(prop) >= 3 and isinstance(prop[1], str) and isinstance(prop[2], str):
            properties[prop[1].strip()] = prop[2].strip()

    # Optional per-pin extended metadata JSON property (e.g., epf_pin_metadata).
    pin_meta: dict[str, dict[str, Any]] = {}
    raw_pin_meta = properties.get("epf_pin_metadata")
    if raw_pin_meta:
        try:
            loaded = orjson.loads(raw_pin_meta)
            if isinstance(loaded, dict):
                pin_meta = {
                    str(k): v for k, v in loaded.items() if isinstance(v, dict)
                }
        except orjson.JSONDecodeError as exc:
            raise KicadSymParseError(f"Invalid epf_pin_metadata JSON property: {exc}") from exc

    # Optional power sequencing groups property.
    seq_prop = (
        properties.get("epf_power_sequencing_groups")
        or properties.get("PowerSequencing")
        or properties.get("power_sequencing_groups")
        or ""
    )
    power_seq_groups = [
        g.strip() for g in re.split(r"[;|,]+", seq_prop) if g.strip()
    ]

    # Collect pins from direct children and multi-unit sub-symbols.
    # Ignore alternate DeMorgan body styles (style > 1) when style 1 exists for that unit.
    unit_styles: dict[int, list[tuple[int, list[SExpr]]]] = {}
    direct_pins = _find_children(target, "pin")

    for sub in _find_children(target, "symbol"):
        if len(sub) < 2 or not isinstance(sub[1], str):
            continue
        sub_name = sub[1]
        m = _UNIT_SUFFIX_RE.search(sub_name)
        unit_num = int(m.group(1)) if m else 1
        style_num = int(m.group(2)) if m else 1
        unit_styles.setdefault(unit_num, []).append((style_num, sub))

    pins: list[SymbolPin] = []
    for pnode in direct_pins:
        pins.append(_parse_pin_node(pnode, unit=0, pin_meta=pin_meta))

    for unit_num in sorted(unit_styles.keys()):
        entries = unit_styles[unit_num]
        # Prefer style 1 (standard body style) if present; otherwise take lowest style index.
        chosen_style = 1 if any(s == 1 for s, _ in entries) else min(s for s, _ in entries)
        for style_num, sub in entries:
            if style_num != chosen_style:
                continue
            for pnode in _find_children(sub, "pin"):
                pins.append(_parse_pin_node(pnode, unit=unit_num, pin_meta=pin_meta))

    mpn = properties.get("MPN") or properties.get("Value") or sym_title
    package = properties.get("Package") or _extract_package_from_footprint(
        properties.get("Footprint")
    )

    return OpenSymbolV1(
        mpn=mpn,
        package=package,
        pins=pins,
        power_sequencing_groups=power_seq_groups,
        metadata={
            "source_format": "kicad_sym",
            "symbol_name": sym_title,
            "units": sorted(unit_styles.keys()),
            "properties": properties,
        },
    )


def parse_kicad_sym_file(
    path: Path,
    *,
    symbol_name: str | None = None,
) -> OpenSymbolV1:
    """Read and parse a KiCad ``.kicad_sym`` file into ``OpenSymbolV1``."""
    text = path.read_text(encoding="utf-8", errors="replace")
    return parse_kicad_sym_text(text, symbol_name=symbol_name)
