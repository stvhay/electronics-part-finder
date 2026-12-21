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


def extract_kicad_symbol_properties(text: str) -> dict[str, dict[str, str]]:
    """Extract effective top-level ``(property ...)`` maps for all symbols in a single pass.

    Walks ``(extends ...)`` inheritance best-effort without failing when a non-selected
    symbol has a missing, cyclic, or malformed parent declaration, and never parses
    ``epf_pin_metadata`` JSON or ``(pin ...)`` nodes.
    """
    root_symbols = _extract_root_symbols(text)
    ordered_names: list[str] = []
    raw_props_by_name: dict[str, dict[str, str]] = {}
    parent_by_name: dict[str, str | None] = {}
    stripped_to_name: dict[str, str] = {}

    for sym in root_symbols:
        if len(sym) < 2 or not isinstance(sym[1], str):
            continue
        raw_name = sym[1]
        if raw_name in raw_props_by_name:
            continue
        ordered_names.append(raw_name)
        norm_name = raw_name.strip()
        if norm_name and norm_name not in stripped_to_name:
            stripped_to_name[norm_name] = raw_name

        node_props: dict[str, str] = {}
        for prop in _find_children(sym, "property"):
            if len(prop) >= 3 and isinstance(prop[1], str) and isinstance(prop[2], str):
                node_props[prop[1].strip()] = prop[2].strip()
        raw_props_by_name[raw_name] = node_props

        extends_nodes = _find_children(sym, "extends")
        if (
            len(extends_nodes) == 1
            and len(extends_nodes[0]) == 2
            and isinstance(extends_nodes[0][1], str)
            and extends_nodes[0][1].strip()
        ):
            parent_by_name[raw_name] = extends_nodes[0][1].strip()
        else:
            parent_by_name[raw_name] = None

    effective: dict[str, dict[str, str]] = {}
    for sym_name in ordered_names:
        chain_names: list[str] = []
        visited: set[str] = set()
        cur_key: str | None = sym_name
        while cur_key is not None and cur_key not in visited and cur_key in raw_props_by_name:
            visited.add(cur_key)
            chain_names.append(cur_key)
            parent_ref = parent_by_name.get(cur_key)
            if parent_ref is None:
                break
            cur_key = (
                parent_ref if parent_ref in raw_props_by_name else stripped_to_name.get(parent_ref)
            )
        merged: dict[str, str] = {}
        for ancestor in reversed(chain_names):
            merged.update(raw_props_by_name[ancestor])
        effective[sym_name] = merged

    return effective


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


def _extract_extends_parent(sym_node: list[SExpr], *, sym_name: str) -> str | None:
    extends_nodes = _find_children(sym_node, "extends")
    if not extends_nodes:
        return None
    if len(extends_nodes) > 1:
        raise KicadSymParseError(f"Symbol {sym_name!r} has multiple (extends ...) declarations")
    ext = extends_nodes[0]
    if len(ext) != 2 or not isinstance(ext[1], str) or not ext[1].strip():
        raise KicadSymParseError(f"Malformed (extends ...) in symbol {sym_name!r}: {ext!r}")
    return ext[1].strip()


def _resolve_extends_chain(
    target: list[SExpr],
    root_symbols: list[list[SExpr]],
) -> list[list[SExpr]]:
    """Return inheritance chain ordered from root ancestor to ``target``."""
    symbols_by_name: dict[str, list[SExpr]] = {}
    avail: list[str] = []
    for sym in root_symbols:
        if len(sym) >= 2 and isinstance(sym[1], str):
            name = sym[1].strip()
            if name not in symbols_by_name:
                symbols_by_name[name] = sym
                avail.append(name)

    chain_reversed: list[list[SExpr]] = []
    visited: list[str] = []
    visited_set: set[str] = set()
    current: list[SExpr] = target

    while True:
        if len(current) < 2 or not isinstance(current[1], str) or not current[1].strip():
            raise KicadSymParseError("Top-level (symbol ...) missing symbol name")
        cur_name = current[1].strip()
        chain_reversed.append(current)
        visited.append(cur_name)
        visited_set.add(cur_name)

        parent_name = _extract_extends_parent(current, sym_name=cur_name)
        if parent_name is None:
            break
        if parent_name in visited_set:
            cycle_path = " -> ".join([*visited, parent_name])
            raise KicadSymParseError(
                f"Circular KiCad (extends ...) inheritance detected: {cycle_path}"
            )
        parent_node = symbols_by_name.get(parent_name)
        if parent_node is None:
            raise KicadSymParseError(
                f"Symbol {cur_name!r} extends missing parent symbol {parent_name!r}; "
                f"available: {avail}"
            )
        current = parent_node

    chain_reversed.reverse()
    return chain_reversed


def _collect_symbol_level_pins(
    sym_node: list[SExpr],
    *,
    pin_meta: dict[str, dict[str, Any]],
) -> tuple[list[SymbolPin], set[int]]:
    """Extract direct and multi-unit pins for a single symbol definition node."""
    unit_styles: dict[int, list[tuple[int, list[SExpr]]]] = {}
    direct_pins = _find_children(sym_node, "pin")

    for sub in _find_children(sym_node, "symbol"):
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

    return pins, set(unit_styles.keys())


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
    chain = _resolve_extends_chain(target, root_symbols)
    assert len(target) >= 2 and isinstance(target[1], str)
    sym_title = target[1].strip()

    # Merge properties and optional epf_pin_metadata from root ancestor down to target child.
    properties: dict[str, str] = {}
    pin_meta: dict[str, dict[str, Any]] = {}
    for node in chain:
        node_props: dict[str, str] = {}
        for prop in _find_children(node, "property"):
            if len(prop) >= 3 and isinstance(prop[1], str) and isinstance(prop[2], str):
                node_props[prop[1].strip()] = prop[2].strip()
        properties.update(node_props)

        raw_pin_meta = node_props.get("epf_pin_metadata")
        if raw_pin_meta:
            try:
                loaded = orjson.loads(raw_pin_meta)
                if isinstance(loaded, dict):
                    for k, v in loaded.items():
                        if isinstance(v, dict):
                            pin_key = str(k)
                            merged_entry = dict(pin_meta.get(pin_key, {}))
                            merged_entry.update(v)
                            pin_meta[pin_key] = merged_entry
            except orjson.JSONDecodeError as exc:
                raise KicadSymParseError(f"Invalid epf_pin_metadata JSON property: {exc}") from exc

    # Optional power sequencing groups property (inherited with child override).
    seq_prop = (
        properties.get("epf_power_sequencing_groups")
        or properties.get("PowerSequencing")
        or properties.get("power_sequencing_groups")
        or ""
    )
    power_seq_groups = [g.strip() for g in re.split(r"[;|,]+", seq_prop) if g.strip()]

    # Collect and merge pins/units from root ancestor down to target child.
    # Snapshot inherited pins before each child level so same-level child duplicates
    # (same-unit or cross-unit) are preserved intact for verify_symbol to catch.
    pins: list[SymbolPin] = []
    all_units: set[int] = set()
    for idx, node in enumerate(chain):
        level_pins, level_units = _collect_symbol_level_pins(node, pin_meta=pin_meta)
        all_units.update(level_units)
        if idx == 0:
            pins = level_pins
            continue
        if not level_pins:
            continue
        inherited_pins = list(pins)
        level_by_num: dict[str, list[SymbolPin]] = {}
        for child_pin in level_pins:
            level_by_num.setdefault(child_pin.pin_number, []).append(child_pin)

        merged_pins: list[SymbolPin] = []
        emitted_override_nums: set[str] = set()
        for existing in inherited_pins:
            override_group = level_by_num.get(existing.pin_number)
            if override_group is None:
                merged_pins.append(existing)
            elif existing.pin_number not in emitted_override_nums:
                merged_pins.extend(override_group)
                emitted_override_nums.add(existing.pin_number)

        for child_pin in level_pins:
            if child_pin.pin_number not in emitted_override_nums:
                merged_pins.append(child_pin)

        pins = merged_pins

    mpn = properties.get("MPN") or properties.get("Value") or sym_title
    package = properties.get("Package") or _extract_package_from_footprint(
        properties.get("Footprint")
    )

    metadata: dict[str, Any] = {
        "source_format": "kicad_sym",
        "symbol_name": sym_title,
        "units": sorted(all_units),
        "properties": properties,
    }
    if len(chain) > 1:
        metadata["extends_chain"] = [
            str(node[1]).strip()
            for node in chain[:-1]
            if len(node) >= 2 and isinstance(node[1], str)
        ]

    return OpenSymbolV1(
        mpn=mpn,
        package=package,
        pins=pins,
        power_sequencing_groups=power_seq_groups,
        metadata=metadata,
    )


def parse_kicad_sym_file(
    path: Path,
    *,
    symbol_name: str | None = None,
) -> OpenSymbolV1:
    """Read and parse a KiCad ``.kicad_sym`` file into ``OpenSymbolV1``."""
    text = path.read_text(encoding="utf-8", errors="replace")
    return parse_kicad_sym_text(text, symbol_name=symbol_name)
