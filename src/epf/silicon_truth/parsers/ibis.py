"""IBIS (.ibs) parser backed by ``ecdtools>=0.7.0``.

Extracts ``[Pin]`` tables, signal names, RLC package parasitics, and all three
differential-pair keyword dialects (``[Diff_pin]``, ``[Diff_Pin]``,
``[Diff Pin]``). Never imports PyPI ``pybis`` (openBIS name collision).
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import ecdtools.ibis

from epf.core.models import Scope, SourceTier
from epf.silicon_truth.pinmap_models import DiffPolarity, PinDirection, PinMap, PinRecord

_BALL_COORD_RE = re.compile(r"^[A-Za-z]{1,2}\d{1,3}$")
_DIFF_KW_RE = re.compile(r"\[(diff[_ ]pin)\]", re.IGNORECASE)
_POLARITY_SUFFIX_RE = re.compile(r"(?:[_\-]?(?:P|N)|\+|-)$", re.IGNORECASE)


class IbisParseError(ValueError):
    """Raised when an IBIS file cannot be parsed into a valid PinMap."""


def _decimal_or_float(val: Any) -> float | None:
    if val is None:
        return None
    if isinstance(val, str):
        cleaned = val.strip()
        if not cleaned or cleaned.upper() == "NA":
            return None
        try:
            return float(ecdtools.ibis.convert_numerical(cleaned))
        except Exception:
            try:
                return float(cleaned)
            except ValueError:
                return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _infer_ibis_direction(
    model_name: str,
    signal_name: str,
    model_types: dict[str, str],
) -> PinDirection:
    mn = model_name.strip().upper()
    sn = signal_name.strip().upper()

    if mn in ("POWER", "GND") or sn in ("GND", "VSS", "VDD", "VCC"):
        return PinDirection.POWER_IN
    if mn == "NC" or sn == "NC":
        return PinDirection.NC
    if mn in ("DNC", "DNU") or sn in ("DNC", "DNU"):
        return PinDirection.DNC

    mtype = model_types.get(mn, "").strip().lower()
    if mtype:
        if "open_drain" in mtype or "open_sink" in mtype or "open_source" in mtype:
            return PinDirection.OPEN_DRAIN
        if mtype.startswith("i/o") or "bidir" in mtype or "3-state" in mtype:
            return PinDirection.BIDIR
        if "input" in mtype:
            return PinDirection.IN
        if "output" in mtype:
            return PinDirection.OUT
        if "terminator" in mtype or "series" in mtype:
            return PinDirection.PASSIVE

    # Heuristic fallback from model name when [Model] block was truncated/absent.
    if any(tok in mn for tok in ("OPEN_DRAIN", "_OD")):
        return PinDirection.OPEN_DRAIN
    if any(tok in mn for tok in ("_RIN", "INPUT", "_IN", "RX")):
        return PinDirection.IN
    if any(tok in mn for tok in ("_ROUT", "OUTPUT", "_OUT", "TX")):
        return PinDirection.OUT
    if any(tok in sn for tok in ("VCC", "VDD", "GND", "VSS")):
        return PinDirection.POWER_IN
    return PinDirection.BIDIR


def _derive_diff_group(pin_p: str, sig_p: str, pin_n: str, sig_n: str) -> str:
    stem_p = _POLARITY_SUFFIX_RE.sub("", sig_p.strip())
    stem_n = _POLARITY_SUFFIX_RE.sub("", sig_n.strip())
    if stem_p and stem_p.upper() == stem_n.upper():
        return stem_p
    return f"DIFF_{pin_p}_{pin_n}"


def _prepare_partial_ibis(raw: str, *, trim_models: bool = False) -> str:
    """Repair truncated IBIS snippets so ``ecdtools.ibis.IbsFile`` can parse them."""
    lines = [line.rstrip() for line in raw.splitlines()]
    patched = "\n".join(lines) + "\n"

    if trim_models:
        model_m = re.search(r"(?im)^\[Model(?: Selector)?\]", patched)
        if model_m is not None:
            patched = patched[: model_m.start()]

    if not re.search(r"(?im)^\[IBIS\s+Ver\]", patched):
        patched = "[IBIS Ver] 2.1\n" + patched

    if not re.search(r"(?im)^\[Component\]", patched):
        patched = re.sub(
            r"(?im)^(\[Pin\])",
            r"[Component] UNKNOWN\n\1",
            patched,
            count=1,
        )

    if not re.search(r"(?im)^\[End\]", patched):
        patched = patched.rstrip() + "\n[End]\n"

    return patched


def _load_ibis_with_fallback(raw: str) -> tuple[Any, bool]:
    """Parse via ``ecdtools.ibis.IbsFile`` with graceful partial-snippet repair."""
    try:
        ibs = ecdtools.ibis.IbsFile(raw, transform=True)
        if ibs.components:
            return ibs, False
    except Exception:
        pass

    # Retry 1: normalize trailing spaces and add missing [IBIS Ver]/[Component]/[End].
    last_exc: Exception | None = None
    for trim_models in (False, True):
        patched = _prepare_partial_ibis(raw, trim_models=trim_models)
        try:
            ibs = ecdtools.ibis.IbsFile(patched, transform=True)
            if ibs.components:
                return ibs, True
        except Exception as exc:
            last_exc = exc

    raise IbisParseError(f"Failed to parse IBIS file with ecdtools: {last_exc}") from last_exc


def parse_ibis_text(
    text: str,
    *,
    base_electrical_key: str,
    package_code: str | None = None,
    component_name: str | None = None,
    source_doc_sha256: str | None = None,
    scope: Scope = Scope.GLOBAL,
) -> PinMap:
    """Parse IBIS text via ``ecdtools`` into a validated ``PinMap``."""
    diff_kw_match = _DIFF_KW_RE.search(text)
    diff_keyword_variant = f"[{diff_kw_match.group(1)}]" if diff_kw_match else None

    ibs, partial_snippet = _load_ibis_with_fallback(text)

    # Map IBIS [Model] names to their Model_type strings when available.
    model_types: dict[str, str] = {}
    for model in getattr(ibs, "models", None) or []:
        m_name = getattr(model, "name", None)
        m_type = getattr(model, "model_type", None)
        if m_name and m_type:
            model_types[str(m_name).strip().upper()] = str(m_type).strip()

    components = list(ibs.components or [])
    if not components:
        raise IbisParseError("No [Component] / [Pin] blocks found in IBIS input")

    selected = components[0]
    if component_name is not None:
        matches = [c for c in components if str(c.name).strip().upper() == component_name.upper()]
        if not matches:
            avail = [str(c.name) for c in components]
            raise IbisParseError(
                f"IBIS component {component_name!r} not found; available: {avail}"
            )
        selected = matches[0]

    raw_pins = list(selected.pins or [])
    if not raw_pins:
        raise IbisParseError(f"IBIS component {selected.name!r} contains zero [Pin] entries")

    pin_signal_by_id: dict[str, str] = {}
    for p in raw_pins:
        pid = str(p.name).strip()
        pin_signal_by_id[pid] = str(p.signal_name).strip()

    # Process [Diff_pin] / [Diff_Pin] / [Diff Pin] entries.
    diff_assignments: dict[str, tuple[str, DiffPolarity]] = {}
    orphan_diff_pairs: list[dict[str, Any]] = []
    for dp in getattr(selected, "diff_pins", None) or []:
        p_id = str(dp.name).strip()
        n_id = str(dp.inv_pin).strip()
        if p_id not in pin_signal_by_id or n_id not in pin_signal_by_id:
            orphan_diff_pairs.append(
                {
                    "p_pin": p_id,
                    "n_pin": n_id,
                    "vdiff": _decimal_or_float(getattr(dp, "vdiff", None)),
                }
            )
            continue
        group_name = _derive_diff_group(
            p_id, pin_signal_by_id[p_id], n_id, pin_signal_by_id[n_id]
        )
        # Ensure unique group name if multiple pairs share a stem.
        existing_groups = {g for g, _ in diff_assignments.values()}
        if group_name in existing_groups:
            group_name = f"{group_name}_{p_id}_{n_id}"
        diff_assignments[p_id] = (group_name, DiffPolarity.P)
        diff_assignments[n_id] = (group_name, DiffPolarity.N)

    pin_parasitics: dict[str, dict[str, Any]] = {}
    pins: list[PinRecord] = []
    seen_pins: set[str] = set()

    for p in raw_pins:
        raw_id = str(p.name).strip()
        is_ball = bool(_BALL_COORD_RE.match(raw_id))
        pin_number = raw_id.upper() if is_ball else raw_id
        ball_coord = raw_id.upper() if is_ball else None
        if pin_number in seen_pins:
            raise IbisParseError(f"Duplicate pin {pin_number!r} in IBIS [Pin] table")
        seen_pins.add(pin_number)

        sig_name = str(p.signal_name).strip()
        model_name = str(p.model_name).strip()
        direction = _infer_ibis_direction(model_name, sig_name, model_types)

        diff_group: str | None = None
        diff_pol = DiffPolarity.NA
        if raw_id in diff_assignments:
            diff_group, diff_pol = diff_assignments[raw_id]

        r_val = _decimal_or_float(p.r_pin)
        l_val = _decimal_or_float(p.l_pin)
        c_val = _decimal_or_float(p.c_pin)
        pin_parasitics[pin_number] = {
            "model_name": model_name,
            "r_ohm": r_val,
            "l_h": l_val,
            "c_f": c_val,
        }

        pins.append(
            PinRecord(
                pin_number=pin_number,
                ball_coord=ball_coord,
                pin_name=sig_name,
                direction=direction,
                diff_pair_group=diff_group,
                diff_polarity=diff_pol,
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
                source_doc_sha256=source_doc_sha256,
            )
        )

    comp_label = str(selected.name).strip() if getattr(selected, "name", None) else "UNKNOWN"
    resolved_pkg = package_code or comp_label
    metadata: dict[str, Any] = {
        "parser": "ibis-ecdtools-v1",
        "ecdtools_version": getattr(ecdtools, "__version__", "unknown"),
        "ibis_version": getattr(ibs, "ibis_version", None),
        "file_name": getattr(ibs, "file_name", None),
        "component_name": comp_label,
        "diff_keyword_variant": diff_keyword_variant,
        "partial_snippet": partial_snippet,
        "pin_parasitics": pin_parasitics,
    }
    if orphan_diff_pairs:
        metadata["orphan_diff_pairs"] = orphan_diff_pairs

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


def parse_ibis_file(
    path: Path,
    *,
    base_electrical_key: str,
    package_code: str | None = None,
    component_name: str | None = None,
    scope: Scope = Scope.GLOBAL,
) -> PinMap:
    """Read and parse an IBIS (``.ibs``) file with SHA-256 provenance."""
    raw_bytes = path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    text = raw_bytes.decode("utf-8", errors="replace")
    return parse_ibis_text(
        text,
        base_electrical_key=base_electrical_key,
        package_code=package_code,
        component_name=component_name,
        source_doc_sha256=sha256,
        scope=scope,
    )
