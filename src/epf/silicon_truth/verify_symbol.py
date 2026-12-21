"""Deterministic verify-symbol gate and PinMap alternate diffing (docs/SPEC.md §7.4)."""

from __future__ import annotations

import re
from pathlib import Path

import orjson
from pydantic import ValidationError

from epf.core.models import SourceTier
from epf.silicon_truth.parsers.kicad_sym import KicadSymParseError, parse_kicad_sym_file
from epf.silicon_truth.pinmap_models import (
    DefectSeverity,
    DiffPolarity,
    OpenSymbolV1,
    PinCompatibilityClass,
    PinMap,
    PinMapDiffEntry,
    PinMapDiffReport,
    PinRecord,
    SymbolDefect,
    SymbolDefectCode,
    SymbolPin,
    SymbolVerificationReport,
)

_DIFF_NAME_RE = re.compile(r"^(.+?)(?:[_\-]?([PN])|([+\-]))$", re.IGNORECASE)


class SymbolLoadError(ValueError):
    """Raised when a symbol file cannot be read, parsed, or schema-validated."""


def _split_diff_name_polarity(name: str) -> tuple[str, DiffPolarity]:
    """Extract (normalized_stem, polarity) from signal names like CSI0_D0_P or RxIN0-."""
    cleaned = name.strip().upper()
    m = _DIFF_NAME_RE.match(cleaned)
    if not m:
        return cleaned, DiffPolarity.NA
    stem = m.group(1).rstrip("_-")
    pol_tok = (m.group(2) or m.group(3) or "").upper()
    if pol_tok in ("P", "+"):
        return stem, DiffPolarity.P
    if pol_tok in ("N", "-"):
        return stem, DiffPolarity.N
    return cleaned, DiffPolarity.NA


def load_symbol_file(
    symbol_path: Path,
    *,
    symbol_name: str | None = None,
) -> tuple[OpenSymbolV1, str]:
    """Load an ``epf.symbol.v1`` JSON file or KiCad ``.kicad_sym`` file."""
    if not symbol_path.is_file():
        raise SymbolLoadError(f"Symbol file does not exist: {symbol_path}")

    raw_text = symbol_path.read_text(encoding="utf-8", errors="replace")
    stripped = raw_text.lstrip()
    suffix = symbol_path.suffix.lower()

    if suffix == ".kicad_sym" or stripped.startswith("(kicad_symbol_lib"):
        try:
            symbol = parse_kicad_sym_file(symbol_path, symbol_name=symbol_name)
        except KicadSymParseError as exc:
            raise SymbolLoadError(f"Invalid KiCad .kicad_sym file: {exc}") from exc
        return symbol, "kicad_sym"

    if suffix == ".json" or stripped.startswith("{"):
        try:
            payload = orjson.loads(raw_text)
        except orjson.JSONDecodeError as exc:
            raise SymbolLoadError(f"Invalid JSON in symbol file: {exc}") from exc
        try:
            symbol = OpenSymbolV1.model_validate(payload)
        except ValidationError as exc:
            raise SymbolLoadError(f"Invalid epf.symbol.v1 schema: {exc}") from exc
        return symbol, "epf.symbol.v1"

    raise SymbolLoadError(
        f"Unsupported symbol format for {symbol_path.name!r}; "
        "expected .kicad_sym or epf.symbol.v1 .json"
    )


def _match_symbol_pin(
    sym_pin: SymbolPin,
    *,
    by_pin_num: dict[str, PinRecord],
    by_ball: dict[str, PinRecord],
) -> tuple[PinRecord | None, str | None]:
    """Match a SymbolPin against PinMap ground truth; return (PinRecord, error_reason)."""
    sym_ball = sym_pin.ball_coord.upper() if sym_pin.ball_coord is not None else None
    sym_num = sym_pin.pin_number.strip()

    if sym_ball is not None:
        ball_match = by_ball.get(sym_ball)
        if ball_match is None:
            return None, f"Ball coordinate {sym_pin.ball_coord!r} does not exist in PinMap"
        if sym_num in by_pin_num and by_pin_num[sym_num].pin_number != ball_match.pin_number:
            return (
                None,
                f"Pin {sym_num!r} conflicts with ball coordinate {sym_pin.ball_coord!r} "
                f"(expected ball {by_pin_num[sym_num].ball_coord!r})",
            )
        return ball_match, None

    if sym_num in by_pin_num:
        return by_pin_num[sym_num], None

    if sym_num.upper() in by_ball:
        return by_ball[sym_num.upper()], None

    return None, f"Pin/ball {sym_num!r} does not exist in PinMap"


def verify_symbol(
    pinmap: PinMap,
    symbol: OpenSymbolV1,
    *,
    min_trust: SourceTier = SourceTier.DATASHEET_VERIFIED,
    strict: bool = False,
    acknowledged_errata: set[str] | None = None,
    symbol_format: str | None = None,
) -> SymbolVerificationReport:
    """Deterministically verify an EDA symbol against PinMap + PowerSequencing ground truth."""
    defects: list[SymbolDefect] = []
    ack_norm = {item.strip().lower() for item in (acknowledged_errata or set()) if item.strip()}
    resolved_format = symbol_format or str(symbol.metadata.get("source_format", "epf.symbol.v1"))

    # 1. Ground-truth trust gate (header + every individual pin).
    if not pinmap.primary_source_tier.meets_min_trust(min_trust):
        defects.append(
            SymbolDefect(
                code=SymbolDefectCode.UNVERIFIED_PINMAP_GROUND_TRUTH,
                severity=DefectSeverity.ERROR,
                message=(
                    f"PinMap primary_source_tier {pinmap.primary_source_tier.value!r} "
                    f"does not meet required --min-trust {min_trust.value!r}"
                ),
                expected=min_trust.value,
                actual=pinmap.primary_source_tier.value,
            )
        )

    untrusted_pins = [p for p in pinmap.pins if not p.source_tier.meets_min_trust(min_trust)]
    if untrusted_pins:
        offending = ", ".join(
            f"{p.pin_number}({p.source_tier.value})" for p in untrusted_pins[:10]
        )
        if len(untrusted_pins) > 10:
            offending += f", ... (+{len(untrusted_pins) - 10} more)"
        weakest_pin_tier = max((p.source_tier for p in untrusted_pins), key=lambda t: t.rank)
        defects.append(
            SymbolDefect(
                code=SymbolDefectCode.UNVERIFIED_PINMAP_GROUND_TRUTH,
                severity=DefectSeverity.ERROR,
                message=(
                    f"{len(untrusted_pins)} PinMap pin(s) do not meet required "
                    f"--min-trust {min_trust.value!r}: {offending}"
                ),
                pin_number=untrusted_pins[0].pin_number if len(untrusted_pins) == 1 else None,
                ball_coord=untrusted_pins[0].ball_coord if len(untrusted_pins) == 1 else None,
                expected=min_trust.value,
                actual=weakest_pin_tier.value,
            )
        )

    # 2. Pin count parity.
    expected_count = pinmap.pin_count
    actual_count = len(symbol.pins)
    if actual_count != expected_count:
        defects.append(
            SymbolDefect(
                code=SymbolDefectCode.PIN_COUNT_MISMATCH,
                severity=DefectSeverity.ERROR,
                message=(
                    f"Symbol declares {actual_count} pins, but PinMap for "
                    f"{pinmap.package_code} requires {expected_count}"
                ),
                expected=str(expected_count),
                actual=str(actual_count),
            )
        )

    by_pin_num: dict[str, PinRecord] = {p.pin_number: p for p in pinmap.pins}
    by_ball: dict[str, PinRecord] = {
        p.ball_coord.upper(): p for p in pinmap.pins if p.ball_coord is not None
    }

    # Pre-index differential pair mates (P <-> N).
    diff_groups: dict[str, dict[DiffPolarity, PinRecord]] = {}
    for pm_pin in pinmap.pins:
        if pm_pin.diff_pair_group is not None:
            diff_groups.setdefault(pm_pin.diff_pair_group, {})[pm_pin.diff_polarity] = pm_pin

    matched_pairs: dict[str, tuple[PinRecord, SymbolPin]] = {}

    # 3. Physical pin/ball matching & unknown pin detection.
    for sym_pin in symbol.pins:
        matched_pm, err_reason = _match_symbol_pin(
            sym_pin,
            by_pin_num=by_pin_num,
            by_ball=by_ball,
        )
        if matched_pm is None:
            defects.append(
                SymbolDefect(
                    code=SymbolDefectCode.UNKNOWN_PIN_OR_BALL,
                    severity=DefectSeverity.ERROR,
                    message=err_reason or f"Unknown pin/ball {sym_pin.pin_number!r}",
                    pin_number=sym_pin.pin_number,
                    ball_coord=sym_pin.ball_coord,
                    actual=sym_pin.ball_coord or sym_pin.pin_number,
                )
            )
            continue

        if matched_pm.pin_number in matched_pairs:
            defects.append(
                SymbolDefect(
                    code=SymbolDefectCode.UNKNOWN_PIN_OR_BALL,
                    severity=DefectSeverity.ERROR,
                    message=(
                        f"Duplicate symbol pin mapped to physical pin "
                        f"{matched_pm.pin_number!r} "
                        f"({matched_pm.ball_coord or matched_pm.pin_number})"
                    ),
                    pin_number=sym_pin.pin_number,
                    ball_coord=sym_pin.ball_coord or matched_pm.ball_coord,
                    expected=matched_pm.pin_name,
                    actual=sym_pin.name,
                )
            )
            continue

        matched_pairs[matched_pm.pin_number] = (matched_pm, sym_pin)

    # 4. Missing pins / balls.
    for pm_pin in pinmap.pins:
        if pm_pin.pin_number not in matched_pairs:
            defects.append(
                SymbolDefect(
                    code=SymbolDefectCode.MISSING_PIN_OR_BALL,
                    severity=DefectSeverity.ERROR,
                    message=(
                        f"PinMap pin {pm_pin.pin_number!r} "
                        f"(ball={pm_pin.ball_coord or 'n/a'}, name={pm_pin.pin_name!r}) "
                        "is missing from symbol"
                    ),
                    pin_number=pm_pin.pin_number,
                    ball_coord=pm_pin.ball_coord,
                    expected=pm_pin.pin_name,
                )
            )

    # 5. Per-pin semantic checks on matched pairs.
    for pm_pin, sym_pin in matched_pairs.values():
        pin_id = pm_pin.pin_number
        ball = pm_pin.ball_coord

        # 5a. Differential pair polarity swap check.
        diff_swapped = False
        if pm_pin.diff_pair_group is not None:
            group_map = diff_groups.get(pm_pin.diff_pair_group, {})
            mate_pol = DiffPolarity.N if pm_pin.diff_polarity == DiffPolarity.P else DiffPolarity.P
            mate_pin = group_map.get(mate_pol)

            if (
                sym_pin.diff_polarity != DiffPolarity.NA
                and sym_pin.diff_polarity != pm_pin.diff_polarity
            ):
                diff_swapped = True
                defects.append(
                    SymbolDefect(
                        code=SymbolDefectCode.DIFF_PAIR_POLARITY_SWAP,
                        severity=DefectSeverity.ERROR,
                        message=(
                            f"Differential pair {pm_pin.diff_pair_group!r} polarity swapped "
                            f"on pin {pin_id} ({ball or pin_id}): expected "
                            f"{pm_pin.diff_polarity.value}, got {sym_pin.diff_polarity.value}"
                        ),
                        pin_number=pin_id,
                        ball_coord=ball,
                        expected=f"{pm_pin.diff_pair_group}:{pm_pin.diff_polarity.value}",
                        actual=(
                            f"{sym_pin.diff_pair_group or pm_pin.diff_pair_group}:"
                            f"{sym_pin.diff_polarity.value}"
                        ),
                    )
                )
            elif (
                mate_pin is not None
                and sym_pin.name.strip().upper() == mate_pin.pin_name.strip().upper()
            ):
                diff_swapped = True
                defects.append(
                    SymbolDefect(
                        code=SymbolDefectCode.DIFF_PAIR_POLARITY_SWAP,
                        severity=DefectSeverity.ERROR,
                        message=(
                            f"Differential pair {pm_pin.diff_pair_group!r} swapped on pin "
                            f"{pin_id} ({ball or pin_id}): expected {pm_pin.pin_name!r} "
                            f"({pm_pin.diff_polarity.value}), got mate signal {sym_pin.name!r} "
                            f"({mate_pol.value})"
                        ),
                        pin_number=pin_id,
                        ball_coord=ball,
                        expected=f"{pm_pin.pin_name} ({pm_pin.diff_polarity.value})",
                        actual=f"{sym_pin.name} ({mate_pol.value})",
                    )
                )
            else:
                pm_stem, pm_name_pol = _split_diff_name_polarity(pm_pin.pin_name)
                sym_stem, sym_name_pol = _split_diff_name_polarity(sym_pin.name)
                if (
                    pm_name_pol != DiffPolarity.NA
                    and sym_name_pol != DiffPolarity.NA
                    and pm_stem == sym_stem
                    and sym_name_pol != pm_pin.diff_polarity
                ):
                    diff_swapped = True
                    defects.append(
                        SymbolDefect(
                            code=SymbolDefectCode.DIFF_PAIR_POLARITY_SWAP,
                            severity=DefectSeverity.ERROR,
                            message=(
                                f"Differential signal polarity suffix swapped on pin "
                                f"{pin_id} ({ball or pin_id}): expected {pm_pin.pin_name!r}, "
                                f"got {sym_pin.name!r}"
                            ),
                            pin_number=pin_id,
                            ball_coord=ball,
                            expected=pm_pin.pin_name,
                            actual=sym_pin.name,
                        )
                    )

        # 5b. Pin name parity (skip redundant error if already flagged as diff-pair mate swap).
        if not diff_swapped and sym_pin.name.strip().upper() != pm_pin.pin_name.strip().upper():
            defects.append(
                SymbolDefect(
                    code=SymbolDefectCode.PIN_NAME_MISMATCH,
                    severity=DefectSeverity.ERROR,
                    message=(
                        f"Pin {pin_id} ({ball or pin_id}) name mismatch: "
                        f"expected {pm_pin.pin_name!r}, got {sym_pin.name!r}"
                    ),
                    pin_number=pin_id,
                    ball_coord=ball,
                    expected=pm_pin.pin_name,
                    actual=sym_pin.name,
                )
            )

        # 5c. Power domain parity.
        if (
            pm_pin.power_domain is not None
            and sym_pin.power_domain is not None
            and sym_pin.power_domain.strip().upper() != pm_pin.power_domain.strip().upper()
        ):
            defects.append(
                SymbolDefect(
                    code=SymbolDefectCode.POWER_DOMAIN_MISMATCH,
                    severity=DefectSeverity.ERROR,
                    message=(
                        f"Pin {pin_id} ({pm_pin.pin_name}) power domain mismatch: "
                        f"expected {pm_pin.power_domain!r}, got {sym_pin.power_domain!r}"
                    ),
                    pin_number=pin_id,
                    ball_coord=ball,
                    expected=pm_pin.power_domain,
                    actual=sym_pin.power_domain,
                )
            )

        # 5d. Electrical direction parity.
        if sym_pin.direction is not None and sym_pin.direction != pm_pin.direction:
            defects.append(
                SymbolDefect(
                    code=SymbolDefectCode.DIRECTION_CONFLICT,
                    severity=DefectSeverity.ERROR,
                    message=(
                        f"Pin {pin_id} ({pm_pin.pin_name}) direction conflict: "
                        f"expected {pm_pin.direction.value!r}, got {sym_pin.direction.value!r}"
                    ),
                    pin_number=pin_id,
                    ball_coord=ball,
                    expected=pm_pin.direction.value,
                    actual=sym_pin.direction.value,
                )
            )

        # 5e. Strapping annotation check (warning, fails under --strict).
        if pm_pin.strapping_role is not None and sym_pin.strapping_role is None:
            defects.append(
                SymbolDefect(
                    code=SymbolDefectCode.MISSING_STRAPPING_ANNOTATION,
                    severity=DefectSeverity.WARNING,
                    message=(
                        f"Pin {pin_id} ({pm_pin.pin_name}) has strapping role "
                        f"{pm_pin.strapping_role!r} not annotated on symbol"
                    ),
                    pin_number=pin_id,
                    ball_coord=ball,
                    expected=pm_pin.strapping_role,
                )
            )

        # 5f. Active silicon errata check (warning unless acknowledged).
        for note in pm_pin.errata_notes:
            note_keys = {
                note.strip().lower(),
                f"{pin_id}:{note}".strip().lower(),
                pin_id.strip().lower(),
                pm_pin.pin_name.strip().lower(),
            }
            if not (note_keys & ack_norm):
                defects.append(
                    SymbolDefect(
                        code=SymbolDefectCode.ACTIVE_ERRATA_ON_PIN,
                        severity=DefectSeverity.WARNING,
                        message=(
                            f"Active silicon errata on pin {pin_id} ({pm_pin.pin_name}): {note}"
                        ),
                        pin_number=pin_id,
                        ball_coord=ball,
                        expected="acknowledged",
                        actual=note,
                    )
                )

    # 6. Power-sequencing group coverage check.
    declared_global = {g.strip().upper() for g in symbol.power_sequencing_groups if g.strip()}
    declared_pin_groups = {
        sp.power_sequence_group.strip().upper()
        for sp in symbol.pins
        if sp.power_sequence_group is not None
    }
    declared_all = declared_global | declared_pin_groups

    pin_required_groups: dict[str, list[PinRecord]] = {}
    for pm_pin in pinmap.pins:
        if pm_pin.power_sequence_group is not None:
            key = pm_pin.power_sequence_group.strip()
            pin_required_groups.setdefault(key, []).append(pm_pin)

    if pin_required_groups:
        for req_group, group_pins in pin_required_groups.items():
            req_norm = req_group.upper()
            # Check explicit per-pin mismatch if symbol annotated a conflicting group.
            for pm_pin in group_pins:
                pair = matched_pairs.get(pm_pin.pin_number)
                if pair is not None:
                    sym_grp = pair[1].power_sequence_group
                    if sym_grp is not None and sym_grp.strip().upper() != req_norm:
                        defects.append(
                            SymbolDefect(
                                code=SymbolDefectCode.MISSING_POWER_SEQUENCE_GROUP,
                                severity=DefectSeverity.ERROR,
                                message=(
                                    f"Pin {pm_pin.pin_number} ({pm_pin.pin_name}) declares "
                                    f"power_sequence_group {sym_grp!r}, expected {req_group!r}"
                                ),
                                pin_number=pm_pin.pin_number,
                                ball_coord=pm_pin.ball_coord,
                                expected=req_group,
                                actual=sym_grp,
                            )
                        )

            if req_norm not in declared_all:
                first_pin = group_pins[0]
                affected = ", ".join(p.pin_number for p in group_pins[:5])
                defects.append(
                    SymbolDefect(
                        code=SymbolDefectCode.MISSING_POWER_SEQUENCE_GROUP,
                        severity=DefectSeverity.ERROR,
                        message=(
                            f"Required power-sequencing group {req_group!r} (pins: {affected}) "
                            "is missing from symbol power_sequencing_groups / pin annotations"
                        ),
                        pin_number=first_pin.pin_number,
                        ball_coord=first_pin.ball_coord,
                        expected=req_group,
                    )
                )
    elif pinmap.power_sequencing:
        # Sequencing rules exist at rail level without per-pin power_sequence_group tags.
        seen_rails: set[str] = set()
        for rule in pinmap.power_sequencing:
            rail_norm = rule.rail_name.strip().upper()
            if rail_norm in seen_rails:
                continue
            seen_rails.add(rail_norm)
            if rail_norm not in declared_all:
                defects.append(
                    SymbolDefect(
                        code=SymbolDefectCode.MISSING_POWER_SEQUENCE_GROUP,
                        severity=DefectSeverity.ERROR,
                        message=(
                            f"Required power-sequencing rail {rule.rail_name!r} "
                            f"(phase={rule.direction_phase.value}, order={rule.order_index}) "
                            "is missing from symbol power_sequencing_groups"
                        ),
                        expected=rule.rail_name,
                    )
                )

    error_count = sum(1 for d in defects if d.severity == DefectSeverity.ERROR)
    warning_count = sum(1 for d in defects if d.severity == DefectSeverity.WARNING)
    ok = (error_count == 0) and (not strict or warning_count == 0)

    return SymbolVerificationReport(
        ok=ok,
        strict=strict,
        mpn=symbol.mpn,
        base_electrical_key=pinmap.base_electrical_key,
        package_code=pinmap.package_code,
        pinmap_id=pinmap.pinmap_id,
        pinmap_content_hash=pinmap.content_hash,
        pinmap_source_tier=pinmap.primary_source_tier,
        min_trust=min_trust,
        symbol_format=resolved_format,
        expected_pin_count=expected_count,
        actual_pin_count=actual_count,
        error_count=error_count,
        warning_count=warning_count,
        defects=defects,
    )


def verify_symbol_file(
    pinmap: PinMap,
    symbol_path: Path,
    *,
    min_trust: SourceTier = SourceTier.DATASHEET_VERIFIED,
    strict: bool = False,
    acknowledged_errata: set[str] | None = None,
    symbol_name: str | None = None,
) -> SymbolVerificationReport:
    """Load an ``epf.symbol.v1`` JSON or KiCad ``.kicad_sym`` file and verify against PinMap."""
    symbol, fmt = load_symbol_file(symbol_path, symbol_name=symbol_name)
    return verify_symbol(
        pinmap,
        symbol,
        min_trust=min_trust,
        strict=strict,
        acknowledged_errata=acknowledged_errata,
        symbol_format=fmt,
    )


def diff_pinmaps(pinmap_a: PinMap, pinmap_b: PinMap) -> PinMapDiffReport:
    """Compare two PinMaps pin-for-pin and classify drop-in / repin / re-layout compatibility."""
    same_package = pinmap_a.package_code.strip().upper() == pinmap_b.package_code.strip().upper()
    same_pin_count = (
        pinmap_a.pin_count == pinmap_b.pin_count and len(pinmap_a.pins) == len(pinmap_b.pins)
    )

    pins_a = {p.pin_number: p for p in pinmap_a.pins}
    pins_b = {p.pin_number: p for p in pinmap_b.pins}
    all_keys = sorted(set(pins_a.keys()) | set(pins_b.keys()))

    differences: list[PinMapDiffEntry] = []
    structural_break = not same_package or not same_pin_count
    matched_pins = 0

    for pin_num in all_keys:
        pa = pins_a.get(pin_num)
        pb = pins_b.get(pin_num)
        if pa is not None and pb is None:
            structural_break = True
            differences.append(
                PinMapDiffEntry(
                    pin_number=pin_num,
                    kind="removed",
                    ball_coord_a=pa.ball_coord,
                    pin_name_a=pa.pin_name,
                    details=f"Pin {pin_num} ({pa.pin_name}) present in A but absent in B",
                )
            )
            continue
        if pa is None and pb is not None:
            structural_break = True
            differences.append(
                PinMapDiffEntry(
                    pin_number=pin_num,
                    kind="added",
                    ball_coord_b=pb.ball_coord,
                    pin_name_b=pb.pin_name,
                    details=f"Pin {pin_num} ({pb.pin_name}) absent in A but added in B",
                )
            )
            continue

        assert pa is not None and pb is not None
        pin_has_diff = False

        ball_a = pa.ball_coord.upper() if pa.ball_coord else None
        ball_b = pb.ball_coord.upper() if pb.ball_coord else None
        if ball_a != ball_b:
            structural_break = True
            pin_has_diff = True
            differences.append(
                PinMapDiffEntry(
                    pin_number=pin_num,
                    kind="ball_moved",
                    ball_coord_a=pa.ball_coord,
                    ball_coord_b=pb.ball_coord,
                    pin_name_a=pa.pin_name,
                    pin_name_b=pb.pin_name,
                    details=f"Pin {pin_num} ball changed: {pa.ball_coord!r} -> {pb.ball_coord!r}",
                )
            )

        if pa.pin_name.strip().upper() != pb.pin_name.strip().upper():
            pin_has_diff = True
            differences.append(
                PinMapDiffEntry(
                    pin_number=pin_num,
                    kind="renamed",
                    ball_coord_a=pa.ball_coord,
                    ball_coord_b=pb.ball_coord,
                    pin_name_a=pa.pin_name,
                    pin_name_b=pb.pin_name,
                    details=f"Pin {pin_num} renamed: {pa.pin_name!r} -> {pb.pin_name!r}",
                )
            )

        if pa.direction != pb.direction:
            pin_has_diff = True
            differences.append(
                PinMapDiffEntry(
                    pin_number=pin_num,
                    kind="direction_changed",
                    ball_coord_a=pa.ball_coord,
                    ball_coord_b=pb.ball_coord,
                    pin_name_a=pa.pin_name,
                    pin_name_b=pb.pin_name,
                    details=(
                        f"Pin {pin_num} direction changed: "
                        f"{pa.direction.value!r} -> {pb.direction.value!r}"
                    ),
                )
            )

        dom_a = pa.power_domain.strip().upper() if pa.power_domain else None
        dom_b = pb.power_domain.strip().upper() if pb.power_domain else None
        if dom_a != dom_b:
            pin_has_diff = True
            differences.append(
                PinMapDiffEntry(
                    pin_number=pin_num,
                    kind="power_domain_changed",
                    ball_coord_a=pa.ball_coord,
                    ball_coord_b=pb.ball_coord,
                    pin_name_a=pa.pin_name,
                    pin_name_b=pb.pin_name,
                    details=(
                        f"Pin {pin_num} power_domain changed: "
                        f"{pa.power_domain!r} -> {pb.power_domain!r}"
                    ),
                )
            )

        diff_a = (pa.diff_pair_group, pa.diff_polarity)
        diff_b = (pb.diff_pair_group, pb.diff_polarity)
        if diff_a != diff_b:
            pin_has_diff = True
            differences.append(
                PinMapDiffEntry(
                    pin_number=pin_num,
                    kind="diff_pair_changed",
                    ball_coord_a=pa.ball_coord,
                    ball_coord_b=pb.ball_coord,
                    pin_name_a=pa.pin_name,
                    pin_name_b=pb.pin_name,
                    details=(
                        f"Pin {pin_num} differential assignment changed: "
                        f"{pa.diff_pair_group}:{pa.diff_polarity.value} -> "
                        f"{pb.diff_pair_group}:{pb.diff_polarity.value}"
                    ),
                )
            )

        if not pin_has_diff:
            matched_pins += 1

    if structural_break:
        compat = PinCompatibilityClass.RE_LAYOUT
        summary = (
            f"re_layout: package/pinout geometry incompatible "
            f"({pinmap_a.package_code}/{pinmap_a.pin_count} vs "
            f"{pinmap_b.package_code}/{pinmap_b.pin_count}, {len(differences)} diffs)"
        )
    elif not differences:
        compat = PinCompatibilityClass.DROP_IN_PIN_COMPATIBLE
        summary = (
            f"drop_in_pin_compatible: all {matched_pins} pins match across "
            f"{pinmap_a.package_code}"
        )
    else:
        compat = PinCompatibilityClass.FOOTPRINT_COMPATIBLE_REPIN
        summary = (
            f"footprint_compatible_repin: same {pinmap_a.package_code} footprint "
            f"({pinmap_a.pin_count} pins), {len(differences)} signal/electrical changes"
        )

    return PinMapDiffReport(
        base_electrical_key_a=pinmap_a.base_electrical_key,
        package_code_a=pinmap_a.package_code,
        base_electrical_key_b=pinmap_b.base_electrical_key,
        package_code_b=pinmap_b.package_code,
        compatibility=compat,
        same_package=same_package,
        same_pin_count=same_pin_count,
        matched_pins=matched_pins,
        differences=differences,
        summary=summary,
    )
