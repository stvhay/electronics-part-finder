"""Unified BOM risk auditor and cross-line bus/domain consistency checks (M5)."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from epf.bom.models import (
    BomAuditReport,
    BomDocument,
    BomLine,
    BomLineAudit,
    BomPricingReport,
    BomSchemaError,
    BusConstraint,
    ConstraintsDocument,
    LineConstraintRule,
    RiskDomain,
    RiskFlag,
    RiskFlagCode,
    RiskSeverity,
    normalize_i2c_address,
)
from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    ConstraintVerdict,
    DistributorOffer,
    LifecycleStatus,
    OpennessClass,
    Scope,
    SourceTier,
    SpecClaim,
    ValueType,
    VerificationStatus,
    any_pair_disagrees,
    utc_now,
)
from epf.core.units import (
    canonical_conditions_json,
    canonicalize_manufacturer,
    derive_base_electrical_key,
    normalize_mpn,
)
from epf.openness.gate import check_openness
from epf.openness.models import OpennessRiskFlag, get_policy
from epf.openness.store import OpennessStore
from epf.silicon_truth.ecad import EcadFindingCode, check_ecad_readiness
from epf.silicon_truth.pinmap_models import DefectSeverity, PinMap, SymbolDefectCode
from epf.silicon_truth.pinmap_store import get_pinmap, list_pinmaps
from epf.silicon_truth.verify_symbol import SymbolLoadError, verify_symbol_file
from epf.sourcing.jlcpcb import JlcpcbCatalog
from epf.sourcing.query import _load_active_claims, evaluate_part, parse_constraint

# Compact voltage tokens such as 1V8, 3V3, 0V9, 2V85, VDD3V3 (excluding REV1V2).
_COMPACT_VOLT_RE = re.compile(r"(?<!REV)(?<!rev)(?<![0-9])(\d+)[vV](\d+)(?![0-9A-Za-z])")
# Decimal or integer voltage tokens such as 3.3V, 1.8 V, 5V.
_PLAIN_VOLT_RE = re.compile(r"(?<![0-9A-Za-z])(\d+(?:\.\d+)?)\s*[vV](?![0-9A-Za-z])")

_I2C_CLAIM_KEYS: frozenset[str] = frozenset({"i2c_address", "i2c_addresses", "i2c_addresses_json"})

_IC_CATEGORIES: frozenset[str] = frozenset(
    {
        "mcus_socs_memory",
        "power_ics",
        "sensors_cameras_displays",
        "opamps_comparators",
        "rf_frontend",
    }
)

_STRICT_FAIL_FLAG_CODES: frozenset[RiskFlagCode] = frozenset(
    {
        RiskFlagCode.CONSTRAINT_UNKNOWN,
        RiskFlagCode.UNKNOWN_OPENNESS,
        RiskFlagCode.UNVERIFIED_PINMAP,
        RiskFlagCode.ERRATA_UNACKNOWLEDGED,
    }
)

_PROTOCOL_PIN_HINTS: dict[str, tuple[str, ...]] = {
    "i2c": ("SDA", "SCL", "I2C"),
    "spi": ("MOSI", "MISO", "SCLK", "SCK", "CS", "SPI", "SDI", "SDO"),
    "uart": ("TX", "RX", "UART", "CTS", "RTS"),
    "i2s": ("I2S", "BCLK", "LRCLK", "WS", "MCLK"),
    "mipi": ("MIPI", "CSI", "DSI"),
    "sdio": ("SDIO", "SD_CLK", "SD_CMD", "SD_D"),
}

_IO_DOMAIN_HINTS: tuple[str, ...] = ("VDDIO", "VIO", "IO", "DVDD", "I2C", "SPI", "UART")


def _table_exists(db: Database, table_name: str) -> bool:
    row = db.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _find_part_readonly(
    db: Database,
    mpn: str,
    manufacturer: str | None = None,
) -> CanonicalPart | None:
    if not _table_exists(db, "parts"):
        return None
    mpn_norm = normalize_mpn(mpn)
    if not mpn_norm:
        return None
    explicit_mfr_norm: str | None = None
    if manufacturer and manufacturer.strip():
        mfg_norm = canonicalize_manufacturer(manufacturer)
        explicit_mfr_norm = mfg_norm if mfg_norm != "unknown" else None
        exact = db.find_part_by_mpn(mfg_norm, mpn_norm)
        if exact is not None:
            return exact
    if explicit_mfr_norm is not None:
        # Never silently fall back to a different known manufacturer's claims/offers.
        row = db.connection.execute(
            """
            SELECT * FROM parts
            WHERE (mpn_norm = ? OR UPPER(mpn_display) = UPPER(?))
              AND manufacturer_norm = 'unknown'
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (mpn_norm, mpn.strip()),
        ).fetchone()
    else:
        row = db.connection.execute(
            """
            SELECT * FROM parts
            WHERE mpn_norm = ? OR UPPER(mpn_display) = UPPER(?)
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (mpn_norm, mpn.strip()),
        ).fetchone()
    return db._row_to_part(row) if row is not None else None


def _load_claims_readonly(db: Database, part: CanonicalPart) -> list[SpecClaim]:
    if not _table_exists(db, "spec_claims"):
        return []
    return _load_active_claims(db, part)


def _load_offers_readonly(db: Database, part_id: str) -> list[DistributorOffer]:
    if not _table_exists(db, "distributor_offers"):
        return []
    return db.get_offers_for_part(part_id)


def _resolve_line_artifacts(
    line: BomLine,
    *,
    global_db: Database | None,
    project_db: Database | None,
    jlcpcb_catalog: JlcpcbCatalog | None = None,
) -> tuple[CanonicalPart, list[DistributorOffer], list[SpecClaim], bool]:
    """Resolve part, offers, and active claims strictly isolated by line scope."""
    explicit_mfr_norm: str | None = None
    if line.manufacturer and line.manufacturer.strip():
        cand_mfr = canonicalize_manufacturer(line.manufacturer)
        explicit_mfr_norm = cand_mfr if cand_mfr != "unknown" else None

    proj_part = (
        _find_part_readonly(project_db, line.mpn, line.manufacturer)
        if (project_db is not None and line.scope == Scope.PROJECT)
        else None
    )
    glob_part = (
        _find_part_readonly(global_db, line.mpn, line.manufacturer)
        if (global_db is not None and line.scope != Scope.PROJECT)
        else None
    )

    offers: list[DistributorOffer] = []
    claims: list[SpecClaim] = []
    seen_offers: set[tuple[str, str]] = set()
    seen_claims: set[str] = set()

    if proj_part is not None and project_db is not None and line.scope == Scope.PROJECT:
        for o in _load_offers_readonly(project_db, proj_part.part_id):
            key = (o.provider, o.distributor_sku)
            if key not in seen_offers:
                seen_offers.add(key)
                offers.append(o)
        for c in _load_claims_readonly(project_db, proj_part):
            if c.claim_id not in seen_claims:
                seen_claims.add(c.claim_id)
                claims.append(c)

    if glob_part is not None and global_db is not None and line.scope != Scope.PROJECT:
        for o in _load_offers_readonly(global_db, glob_part.part_id):
            key = (o.provider, o.distributor_sku)
            if key not in seen_offers:
                seen_offers.add(key)
                offers.append(o)
        for c in _load_claims_readonly(global_db, glob_part):
            if c.claim_id not in seen_claims:
                seen_claims.add(c.claim_id)
                claims.append(c)

    primary = proj_part or glob_part
    found_in_store = primary is not None

    # Consult offline JLCPCB catalog read-only for global lines only.
    if (
        line.scope != Scope.PROJECT
        and jlcpcb_catalog is not None
        and jlcpcb_catalog.status().exists
    ):
        jlc_hits = []
        line_mpn_norm = normalize_mpn(line.mpn)
        lcsc_pref = line.preferred_skus.get("lcsc") or line.preferred_skus.get("jlcpcb")
        if lcsc_pref:
            by_sku = jlcpcb_catalog.get_by_lcsc(lcsc_pref)
            if (
                by_sku is not None
                and (
                    explicit_mfr_norm is None
                    or by_sku.part.manufacturer_norm in (explicit_mfr_norm, "unknown")
                )
                and (
                    normalize_mpn(by_sku.part.mpn_norm) == line_mpn_norm
                    or normalize_mpn(by_sku.part.mpn_display) == line_mpn_norm
                )
            ):
                jlc_hits.append(by_sku)
        if not jlc_hits:
            jlc_hits = jlcpcb_catalog.lookup_by_mpn(
                normalize_mpn(line.mpn),
                manufacturer_norm=(
                    canonicalize_manufacturer(line.manufacturer) if line.manufacturer else None
                ),
            )
            if not jlc_hits and line.manufacturer:
                mpn_only = jlcpcb_catalog.lookup_by_mpn(normalize_mpn(line.mpn))
                jlc_hits = (
                    [c for c in mpn_only if c.part.manufacturer_norm == "unknown"]
                    if explicit_mfr_norm is not None
                    else mpn_only
                )
        for cand in jlc_hits:
            if primary is None:
                primary = cand.part
                found_in_store = True
            for o in cand.offers:
                key = (o.provider, o.distributor_sku)
                if key not in seen_offers:
                    seen_offers.add(key)
                    offers.append(o)
            for c in cand.claims:
                if c.claim_id not in seen_claims:
                    seen_claims.add(c.claim_id)
                    claims.append(c)

    if primary is None:
        mfg_disp = (line.manufacturer or "").strip()
        mfg_norm = canonicalize_manufacturer(mfg_disp) if mfg_disp else "unknown"
        mpn_norm = normalize_mpn(line.mpn)
        primary = CanonicalPart(
            manufacturer_norm=mfg_norm,
            manufacturer_display=mfg_disp or "unknown",
            mpn_norm=mpn_norm,
            mpn_display=line.mpn.strip(),
            base_electrical_key=derive_base_electrical_key(mfg_norm, mpn_norm, line.category),
            category=line.category,
            package_code=line.package_code,
            description=line.description,
            scope=line.scope,
        )
    else:
        # Fill missing line-supplied metadata into the in-memory view without mutating any DB.
        updates: dict[str, Any] = {}
        if primary.category is None and line.category is not None:
            updates["category"] = line.category
        if primary.package_code is None and line.package_code is not None:
            updates["package_code"] = line.package_code
        if primary.description is None and line.description is not None:
            updates["description"] = line.description
        if updates:
            primary = primary.model_copy(update=updates)

    return primary, offers, claims, found_in_store


def _lookup_pinmap_readonly(
    base_electrical_key: str,
    package_code: str | None,
    *,
    global_db: Database | None,
    project_db: Database | None,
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

    pkg = (package_code or "").strip()
    if pkg:
        found = get_pinmap(primary, base_electrical_key, pkg, project_db=overlay)
        if found is not None:
            return found

    all_pms = list_pinmaps(primary, base_electrical_key=base_electrical_key, project_db=overlay)
    if len(all_pms) == 1:
        return all_pms[0]
    return None


def _parse_voltages_from_label(label: str) -> list[float]:
    """Extract plausible rail/domain voltages (in Volts) from a bus or power-domain name."""
    results: list[float] = []
    seen: set[int] = set()

    for m in _COMPACT_VOLT_RE.finditer(label):
        val = float(f"{m.group(1)}.{m.group(2)}")
        if 0.1 <= val <= 100.0:
            key = round(val * 1000)
            if key not in seen:
                seen.add(key)
                results.append(val)

    for m in _PLAIN_VOLT_RE.finditer(label):
        val = float(m.group(1))
        if 0.1 <= val <= 100.0:
            key = round(val * 1000)
            if key not in seen:
                seen.add(key)
                results.append(val)

    return results


def _extract_i2c_addresses_from_claims(claims: Sequence[SpecClaim]) -> list[str]:
    """Extract normalized 7-bit I2C addresses from active SpecClaims, skipping malformed values."""
    addrs: set[str] = set()

    def _try_add(raw: Any) -> None:
        if isinstance(raw, dict):
            for key in ("address", "addr", "value"):
                if key in raw:
                    _try_add(raw[key])
            return
        if isinstance(raw, (list, tuple, set)):
            for item in raw:
                _try_add(item)
            return
        if isinstance(raw, str):
            tokens = [tok.strip() for tok in re.split(r"[,;]+", raw) if tok.strip()]
            for tok in tokens:
                try:
                    addrs.add(normalize_i2c_address(tok))
                except (BomSchemaError, ValueError, TypeError):
                    continue
            return
        if isinstance(raw, int) and not isinstance(raw, bool):
            try:
                addrs.add(normalize_i2c_address(raw))
            except (BomSchemaError, ValueError, TypeError):
                return
        if isinstance(raw, float) and math.isfinite(raw) and raw.is_integer():
            try:
                addrs.add(normalize_i2c_address(int(raw)))
            except (BomSchemaError, ValueError, TypeError):
                return

    for claim in claims:
        if not claim.is_active:
            continue
        if claim.attr_key.strip().lower() not in _I2C_CLAIM_KEYS:
            continue
        vj = claim.value_json
        if "values" in vj:
            _try_add(vj["values"])
        elif "value" in vj:
            _try_add(vj["value"])

    return sorted(addrs)


def _resolve_bus_voltage_domain(
    bus_segment: str,
    bus_constraint: BusConstraint | None,
) -> tuple[float | None, float | None, float | None]:
    """Return ``(min_v, max_v, nominal_v)`` for a bus segment."""
    if bus_constraint is not None:
        nom = bus_constraint.nominal_voltage_v
        lo = bus_constraint.min_voltage_v
        hi = bus_constraint.max_voltage_v
        if nom is not None:
            tol = nom * (bus_constraint.voltage_tolerance_pct / 100.0)
            return (
                lo if lo is not None else nom - tol,
                hi if hi is not None else nom + tol,
                nom,
            )
        if lo is not None or hi is not None:
            return (lo, hi, None)

    inferred = _parse_voltages_from_label(bus_segment)
    if inferred:
        nom = inferred[0]
        return (nom * 0.9, nom * 1.1, nom)
    return (None, None, None)


def _extract_claim_voltage_range(
    claims: Sequence[SpecClaim],
    package_code: str | None,
) -> tuple[float | None, float | None, float | None, str | None]:
    """Extract ``(dev_min_v, dev_max_v, logic_high_min_v, source_label)`` from active claims."""
    applicable = [
        c
        for c in claims
        if c.is_active
        and (c.package_code is None or package_code is None or c.package_code == package_code)
    ]

    def _best_claim(keys: Sequence[str]) -> SpecClaim | None:
        hits = [c for c in applicable if c.attr_key.strip().lower() in keys]
        if not hits:
            return None
        hits.sort(key=lambda c: c.trust_sort_key())
        return hits[0]

    def _scalar_float(claim: SpecClaim | None) -> float | None:
        if claim is None or claim.value_type != ValueType.SCALAR:
            return None
        val = claim.value_json.get("value")
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
        return None

    logic_high_min_v = _scalar_float(_best_claim(("logic_high_min_v",)))

    # 1. Explicit io_voltage_v or vdd_io_v claim (scalar or range).
    direct = _best_claim(("io_voltage_v", "vdd_io_v"))
    if direct is not None:
        if direct.value_type == ValueType.RANGE:
            lo_raw = direct.value_json.get("min")
            hi_raw = direct.value_json.get("max")
            lo = float(lo_raw) if isinstance(lo_raw, (int, float)) else None
            hi = float(hi_raw) if isinstance(hi_raw, (int, float)) else None
            if lo is not None or hi is not None:
                return (lo, hi, logic_high_min_v, f"spec_claim:{direct.attr_key}")
        elif direct.value_type == ValueType.SCALAR:
            v = _scalar_float(direct)
            if v is not None:
                return (v, v, logic_high_min_v, f"spec_claim:{direct.attr_key}")

    # 2. Separate v_io_min_v / v_io_max_v scalar claims.
    v_min = _scalar_float(_best_claim(("v_io_min_v",)))
    v_max = _scalar_float(_best_claim(("v_io_max_v",)))
    if v_min is not None or v_max is not None:
        return (v_min, v_max, logic_high_min_v, "spec_claim:v_io_min_v/v_io_max_v")

    if logic_high_min_v is not None:
        return (None, None, logic_high_min_v, "spec_claim:logic_high_min_v")

    return (None, None, None, None)


def _extract_pinmap_io_voltages(
    pinmap: PinMap,
    *,
    bus_segment: str,
    protocol: str | None,
) -> list[tuple[float, str]]:
    """Extract ``(voltage_v, domain_name)`` pairs from relevant pins on a PinMap."""
    proto = (protocol or "").strip().lower()
    if not proto:
        seg_low = bus_segment.lower()
        for candidate_proto in _PROTOCOL_PIN_HINTS:
            if candidate_proto in seg_low:
                proto = candidate_proto
                break

    proto_tokens = _PROTOCOL_PIN_HINTS.get(proto, ())
    proto_matches: list[tuple[float, str]] = []
    io_matches: list[tuple[float, str]] = []
    any_matches: list[tuple[float, str]] = []
    has_unlabeled_io_or_proto = False

    for pin in pinmap.pins:
        pin_upper = pin.pin_name.upper()
        alts_upper = [a.upper() for a in pin.alt_functions]
        is_proto_pin = bool(proto_tokens) and (
            any(tok in pin_upper for tok in proto_tokens)
            or any(any(tok in alt for tok in proto_tokens) for alt in alts_upper)
        )
        is_io_pin = any(tok in pin_upper for tok in _IO_DOMAIN_HINTS)

        if not pin.power_domain:
            if is_proto_pin or is_io_pin:
                has_unlabeled_io_or_proto = True
            continue

        dom_upper = pin.power_domain.upper()
        is_io_dom = any(tok in dom_upper for tok in _IO_DOMAIN_HINTS)

        volts = _parse_voltages_from_label(pin.power_domain)
        if not volts:
            if is_proto_pin or is_io_dom or is_io_pin:
                has_unlabeled_io_or_proto = True
            continue

        for v in volts:
            entry = (v, pin.power_domain)
            if is_proto_pin:
                proto_matches.append(entry)
            if is_io_dom:
                io_matches.append(entry)
            any_matches.append(entry)

    if proto_matches:
        return proto_matches
    if io_matches:
        return io_matches
    if has_unlabeled_io_or_proto:
        return []
    return any_matches


def _format_bus_domain(
    bus_min_v: float | None,
    bus_max_v: float | None,
    bus_nom_v: float | None,
) -> str:
    if bus_nom_v is not None:
        return f"{bus_nom_v:g} V"
    if bus_min_v is not None and bus_max_v is not None:
        return f"[{bus_min_v:g}, {bus_max_v:g}] V"
    if bus_min_v is not None:
        return f">= {bus_min_v:g} V"
    if bus_max_v is not None:
        return f"<= {bus_max_v:g} V"
    return "unknown V"


def _voltage_range_compatible(
    *,
    dev_min_v: float | None,
    dev_max_v: float | None,
    bus_min_v: float | None,
    bus_max_v: float | None,
    bus_nom_v: float | None,
) -> bool:
    eps = 1e-6
    is_scalar = (
        dev_min_v is not None and dev_max_v is not None and abs(dev_min_v - dev_max_v) <= eps
    )
    if is_scalar:
        assert dev_min_v is not None
        if bus_min_v is not None and dev_min_v < bus_min_v - eps:
            return False
        return not (bus_max_v is not None and dev_min_v > bus_max_v + eps)

    # Range device [dev_min_v, dev_max_v]:
    if bus_nom_v is not None:
        if dev_min_v is not None and bus_nom_v < dev_min_v - eps:
            return False
        return not (dev_max_v is not None and bus_nom_v > dev_max_v + eps)

    if dev_min_v is not None and bus_max_v is not None and dev_min_v > bus_max_v + eps:
        return False
    return not (dev_max_v is not None and bus_min_v is not None and dev_max_v < bus_min_v - eps)


def check_bus_consistency(
    bom: BomDocument,
    *,
    constraints: ConstraintsDocument | None = None,
    global_db: Database | None = None,
    project_db: Database | None = None,
) -> list[RiskFlag]:
    """Check cross-line I2C address collisions and I/O voltage-domain mismatches per bus."""
    bus_rules: dict[str, BusConstraint] = {}
    if constraints is not None:
        for bc in constraints.buses:
            bus_rules[bc.bus_segment.strip().upper()] = bc

    grouped: dict[str, list[BomLine]] = {}
    display_names: dict[str, str] = {}
    for line in bom.lines:
        if line.dnp or not line.bus_segment or not line.bus_segment.strip():
            continue
        seg_key = line.bus_segment.strip().upper()
        if seg_key not in display_names:
            rule = bus_rules.get(seg_key)
            display_names[seg_key] = (
                rule.bus_segment if rule is not None else line.bus_segment.strip()
            )
        grouped.setdefault(seg_key, []).append(line)

    findings: list[RiskFlag] = []

    for seg_key in sorted(grouped):
        seg_lines = grouped[seg_key]
        seg_name = display_names[seg_key]
        bus_rule = bus_rules.get(seg_key)
        allowed_shared = set(bus_rule.allow_shared_addresses) if bus_rule is not None else set()
        bus_min_v, bus_max_v, bus_nom_v = _resolve_bus_voltage_domain(seg_name, bus_rule)

        addr_to_lines: dict[str, list[BomLine]] = {}
        effective_addrs_by_line: dict[str, set[str]] = {}

        for line in seg_lines:
            part, _offers, claims, _found = _resolve_line_artifacts(
                line,
                global_db=global_db,
                project_db=project_db,
            )

            # 1. Explicit BomLine strap addresses override datasheet strap-option SpecClaims.
            explicit_addrs = set(line.all_i2c_addresses())
            line_addrs = (
                explicit_addrs
                if explicit_addrs
                else set(_extract_i2c_addresses_from_claims(claims))
            )
            effective_addrs_by_line[line.line_id] = set(line_addrs)
            for addr in sorted(line_addrs):
                addr_to_lines.setdefault(addr, []).append(line)

            # 2. Check I/O voltage domain compatibility if bus domain is known.
            if bus_min_v is None and bus_max_v is None and bus_nom_v is None:
                continue

            mismatch_reason: str | None = None
            mismatch_details: dict[str, Any] = {
                "bus_segment": seg_name,
                "bus_nominal_v": bus_nom_v,
                "bus_min_v": bus_min_v,
                "bus_max_v": bus_max_v,
            }

            if line.io_voltage_v is not None:
                if not _voltage_range_compatible(
                    dev_min_v=line.io_voltage_v,
                    dev_max_v=line.io_voltage_v,
                    bus_min_v=bus_min_v,
                    bus_max_v=bus_max_v,
                    bus_nom_v=bus_nom_v,
                ):
                    mismatch_reason = (
                        f"Line {line.line_id} ({line.mpn}) requires {line.io_voltage_v:g} V I/O "
                        f"on bus {seg_name!r} "
                        f"({_format_bus_domain(bus_min_v, bus_max_v, bus_nom_v)} domain)."
                    )
                    mismatch_details.update(
                        {"source": "bom_line.io_voltage_v", "device_io_v": line.io_voltage_v}
                    )
            else:
                dev_min_v, dev_max_v, vih_min_v, claim_src = _extract_claim_voltage_range(
                    claims, part.package_code
                )
                if dev_min_v is not None or dev_max_v is not None:
                    if not _voltage_range_compatible(
                        dev_min_v=dev_min_v,
                        dev_max_v=dev_max_v,
                        bus_min_v=bus_min_v,
                        bus_max_v=bus_max_v,
                        bus_nom_v=bus_nom_v,
                    ):
                        mismatch_reason = (
                            f"Line {line.line_id} ({line.mpn}) I/O voltage range "
                            f"[{dev_min_v}, {dev_max_v}] V is incompatible with bus "
                            f"{seg_name!r} domain [{bus_min_v}, {bus_max_v}] V."
                        )
                        mismatch_details.update(
                            {
                                "source": claim_src,
                                "device_min_v": dev_min_v,
                                "device_max_v": dev_max_v,
                            }
                        )
                elif vih_min_v is not None:
                    bus_hi_ref = bus_max_v if bus_max_v is not None else bus_nom_v
                    if bus_hi_ref is not None and vih_min_v > bus_hi_ref + 1e-6:
                        mismatch_reason = (
                            f"Line {line.line_id} ({line.mpn}) logic_high_min_v "
                            f"({vih_min_v:g} V) exceeds bus {seg_name!r} max voltage "
                            f"({bus_hi_ref:g} V)."
                        )
                        mismatch_details.update(
                            {
                                "source": claim_src,
                                "logic_high_min_v": vih_min_v,
                            }
                        )
                else:
                    # Fallback: PinRecord.power_domain parsed voltages.
                    pinmap = _lookup_pinmap_readonly(
                        part.base_electrical_key,
                        part.package_code,
                        global_db=None if line.scope == Scope.PROJECT else global_db,
                        project_db=project_db if line.scope == Scope.PROJECT else None,
                    )
                    if pinmap is not None:
                        pin_domains = _extract_pinmap_io_voltages(
                            pinmap,
                            bus_segment=seg_name,
                            protocol=bus_rule.protocol if bus_rule is not None else None,
                        )
                        if pin_domains:
                            compatible_any = any(
                                _voltage_range_compatible(
                                    dev_min_v=v,
                                    dev_max_v=v,
                                    bus_min_v=bus_min_v,
                                    bus_max_v=bus_max_v,
                                    bus_nom_v=bus_nom_v,
                                )
                                for v, _dom in pin_domains
                            )
                            if not compatible_any:
                                dom_labels = sorted({dom for _v, dom in pin_domains})
                                dom_volts = sorted({v for v, _dom in pin_domains})
                                mismatch_reason = (
                                    f"Line {line.line_id} ({line.mpn}) PinMap power_domain "
                                    f"{', '.join(dom_labels)} ({dom_volts} V) is incompatible "
                                    f"with bus {seg_name!r} domain [{bus_min_v}, {bus_max_v}] V."
                                )
                                mismatch_details.update(
                                    {
                                        "source": "pinmap.power_domain",
                                        "power_domains": dom_labels,
                                        "device_voltages_v": dom_volts,
                                    }
                                )

                # Even when v_io range passed, still flag if logic_high_min_v exceeds bus max.
                if mismatch_reason is None and vih_min_v is not None:
                    bus_hi_ref = bus_max_v if bus_max_v is not None else bus_nom_v
                    if bus_hi_ref is not None and vih_min_v > bus_hi_ref + 1e-6:
                        mismatch_reason = (
                            f"Line {line.line_id} ({line.mpn}) logic_high_min_v "
                            f"({vih_min_v:g} V) exceeds bus {seg_name!r} max voltage "
                            f"({bus_hi_ref:g} V)."
                        )
                        mismatch_details.update(
                            {
                                "source": "spec_claim:logic_high_min_v",
                                "logic_high_min_v": vih_min_v,
                            }
                        )

            if mismatch_reason is not None:
                findings.append(
                    RiskFlag(
                        code=RiskFlagCode.IO_VOLTAGE_DOMAIN_MISMATCH,
                        domain=RiskDomain.ELECTRICAL,
                        severity=RiskSeverity.ERROR,
                        message=mismatch_reason,
                        line_id=line.line_id,
                        refdes=list(line.refdes),
                        mpn=line.mpn,
                        bus_segment=seg_name,
                        details=mismatch_details,
                    )
                )

        # Emit I2C address collisions across distinct BOM lines or within a multi-qty line.
        emitted_same_line: set[str] = set()
        for addr, colliding_lines in sorted(addr_to_lines.items()):
            if addr in allowed_shared:
                continue
            if len(colliding_lines) == 1:
                ln0 = colliding_lines[0]
                eff_addrs = effective_addrs_by_line.get(ln0.line_id, set())
                qty_eff = max(len(ln0.refdes), ln0.qty_per_board)
                same_line_collision = qty_eff > max(len(eff_addrs), 1)
            else:
                same_line_collision = False
            if len(colliding_lines) < 2 and not same_line_collision:
                continue
            if same_line_collision:
                ln0 = colliding_lines[0]
                if ln0.line_id in emitted_same_line:
                    continue
                emitted_same_line.add(ln0.line_id)
            all_refdes = sorted({r for ln in colliding_lines for r in ln.refdes})
            line_ids = [ln.line_id for ln in colliding_lines]
            mpns = [ln.mpn for ln in colliding_lines]
            if same_line_collision:
                ln0 = colliding_lines[0]
                msg = (
                    f"I2C address collision at {addr} on bus {seg_name!r} "
                    f"within line {ln0.line_id} ({ln0.mpn}, qty={ln0.qty_per_board})."
                )
                flag_line_id: str | None = ln0.line_id
                flag_mpn: str | None = ln0.mpn
            else:
                msg = (
                    f"I2C address collision at {addr} on bus {seg_name!r} "
                    f"between lines {', '.join(line_ids)} ({', '.join(mpns)})."
                )
                flag_line_id = None
                flag_mpn = None
            findings.append(
                RiskFlag(
                    code=RiskFlagCode.I2C_ADDRESS_COLLISION,
                    domain=RiskDomain.ELECTRICAL,
                    severity=RiskSeverity.ERROR,
                    message=msg,
                    line_id=flag_line_id,
                    refdes=all_refdes,
                    mpn=flag_mpn,
                    bus_segment=seg_name,
                    details={
                        "address": addr,
                        "line_ids": line_ids,
                        "mpns": mpns,
                        "same_line": same_line_collision,
                    },
                )
            )

    return findings


def matching_constraint_rules(
    line: BomLine,
    constraints: ConstraintsDocument | None,
    *,
    part_category: str | None = None,
) -> list[LineConstraintRule]:
    """Return rules in ``constraints`` matching ``line`` (AND across specified selectors)."""
    if constraints is None:
        return []
    line_refdes_upper = {r.upper() for r in line.refdes}
    line_group_low = (line.group or "").strip().lower()
    line_cat_low = (line.category or part_category or "").strip().lower()

    matched: list[LineConstraintRule] = []
    for rule in constraints.rules:
        if rule.refdes:
            rule_refs = {r.upper() for r in rule.refdes}
            if not (line_refdes_upper & rule_refs):
                continue
        if rule.group is not None and line_group_low != rule.group.strip().lower():
            continue
        if rule.category is not None and line_cat_low != rule.category.strip().lower():
            continue
        matched.append(rule)
    return matched


def _matching_rules(
    line: BomLine,
    part: CanonicalPart,
    constraints: ConstraintsDocument | None,
) -> list[LineConstraintRule]:
    return matching_constraint_rules(line, constraints, part_category=part.category)


def _has_approved_alternate_second_source(
    line: BomLine,
    primary_in_stock_providers: set[str],
    *,
    global_db: Database | None,
    project_db: Database | None,
    jlcpcb_catalog: JlcpcbCatalog | None,
) -> bool:
    primary_mpn_norm = normalize_mpn(line.mpn)
    for alt in line.approved_alternates:
        alt_mpn_norm = normalize_mpn(alt.mpn)
        if not alt_mpn_norm or alt_mpn_norm == primary_mpn_norm:
            continue
        alt_line = BomLine(
            refdes=line.refdes,
            mpn=alt.mpn,
            manufacturer=alt.manufacturer,
            package_code=alt.package_code or line.package_code,
            category=line.category,
            scope=line.scope,
        )
        _alt_part, alt_offers, _alt_claims, _found = _resolve_line_artifacts(
            alt_line,
            global_db=global_db,
            project_db=project_db,
            jlcpcb_catalog=jlcpcb_catalog,
        )
        alt_in_stock = {o.provider.lower() for o in alt_offers if o.stock_qty > 0}
        # Either a different distributor or a stocked distinct alternate MPN covers a 2nd source.
        if alt_in_stock and (
            (alt_in_stock - primary_in_stock_providers) or alt_mpn_norm != primary_mpn_norm
        ):
            return True
    return False


def _evaluate_cached_openness(
    part: CanonicalPart,
    policy_name: str,
) -> tuple[ConstraintVerdict, OpennessClass, list[OpennessRiskFlag], list[str]]:
    policy_obj = get_policy(policy_name)
    oclass = part.openness_class_summary
    if oclass == OpennessClass.UNKNOWN:
        return (
            ConstraintVerdict.UNKNOWN_OPENNESS,
            oclass,
            [OpennessRiskFlag.UNKNOWN_OPENNESS],
            [],
        )
    if oclass == OpennessClass.NDA_LOCKED:
        return (
            ConstraintVerdict.FAIL,
            oclass,
            [OpennessRiskFlag.NDA_LOCKED_SILICON],
            [],
        )
    if oclass in (OpennessClass.OUT_OF_TREE_VENDOR_SDK, OpennessClass.UNOBTAINABLE):
        return (
            ConstraintVerdict.FAIL,
            oclass,
            [OpennessRiskFlag.NO_MAINLINE_DRIVER],
            [],
        )
    if oclass in policy_obj.allowed_classes:
        warns: list[str] = []
        if oclass in policy_obj.warn_classes:
            warns.append(
                f"Openness class '{oclass.value}' allowed with warning under "
                f"policy '{policy_obj.name}'."
            )
        return (ConstraintVerdict.PASS, oclass, [], warns)
    return (
        ConstraintVerdict.FAIL,
        oclass,
        [OpennessRiskFlag.NO_MAINLINE_DRIVER],
        [f"Openness class '{oclass.value}' is disallowed by policy '{policy_obj.name}'."],
    )


def _evaluate_line_openness(
    line: BomLine,
    part: CanonicalPart,
    *,
    policy_name: str | None,
    openness_store: OpennessStore | None,
) -> tuple[ConstraintVerdict | None, OpennessClass, list[OpennessRiskFlag], list[str]]:
    if policy_name is None and openness_store is None:
        if part.openness_class_summary == OpennessClass.NDA_LOCKED:
            return (
                ConstraintVerdict.FAIL,
                OpennessClass.NDA_LOCKED,
                [OpennessRiskFlag.NDA_LOCKED_SILICON],
                [],
            )
        return (None, part.openness_class_summary, [], [])

    eff_policy = policy_name or "open-phone-strict"
    if openness_store is not None:
        candidates_ids = [part.mpn_norm.strip()]
        for alt_id in (part.mpn_display.strip(), line.mpn.strip()):
            if alt_id and alt_id.lower() not in {c.lower() for c in candidates_ids}:
                candidates_ids.append(alt_id)

        result = None
        for ident in candidates_ids:
            res = check_openness(
                ident,
                store=openness_store,
                category=part.category or line.category,
                description=part.description or line.description,
                policy=eff_policy,
            )
            result = res
            if res.verdict != ConstraintVerdict.UNKNOWN_OPENNESS:
                break

        assert result is not None
        if (
            result.verdict == ConstraintVerdict.UNKNOWN_OPENNESS
            and part.openness_class_summary != OpennessClass.UNKNOWN
        ):
            return _evaluate_cached_openness(part, eff_policy)
        return (
            result.verdict,
            result.openness_class,
            list(result.risk_flags),
            list(result.warnings),
        )

    return _evaluate_cached_openness(part, eff_policy)


def _pricing_flags_for_line(
    pricing: BomPricingReport | None,
    line_id: str,
) -> tuple[list[int], list[int]]:
    if pricing is None:
        return ([], [])
    cliff_qtys: list[int] = []
    moq_qtys: list[int] = []
    for tier in pricing.tiers:
        for lp in tier.lines:
            if lp.line_id != line_id:
                continue
            if lp.has_stock_cliff:
                cliff_qtys.append(tier.build_qty)
            if lp.has_moq_penalty:
                moq_qtys.append(tier.build_qty)
    return (cliff_qtys, moq_qtys)


def audit_bom(
    bom: BomDocument,
    *,
    constraints: ConstraintsDocument | None = None,
    global_db: Database | None = None,
    project_db: Database | None = None,
    jlcpcb_catalog: JlcpcbCatalog | None = None,
    pricing: BomPricingReport | None = None,
    openness_db_path: Path | None = None,
    openness_policy: str | None = None,
    strict: bool = False,
    now: datetime | None = None,
) -> BomAuditReport:
    """Audit every non-DNP BOM line across all 19 RiskFlagCodes strictly read-only."""
    ref_now = now if now is not None else utc_now()
    now_utc = ref_now.astimezone(UTC) if ref_now.tzinfo is not None else ref_now.replace(tzinfo=UTC)

    default_openness_policy = (
        openness_policy
        if openness_policy is not None
        else (constraints.openness_policy if constraints is not None else None)
    )
    global_min_trust = constraints.min_trust if constraints is not None else None
    global_max_lead_time = constraints.max_lead_time_weeks if constraints is not None else 16.0
    global_require_ecad = constraints.require_ecad if constraints is not None else False

    # 1. Cross-line bus & voltage-domain checks.
    bus_findings = check_bus_consistency(
        bom,
        constraints=constraints,
        global_db=global_db,
        project_db=project_db,
    )

    bus_flags_by_line: dict[str, list[RiskFlag]] = {}
    for bf in bus_findings:
        if bf.line_id is not None:
            bus_flags_by_line.setdefault(bf.line_id, []).append(bf)
        else:
            line_ids = bf.details.get("line_ids")
            if isinstance(line_ids, list) and line_ids:
                for lid in line_ids:
                    bus_flags_by_line.setdefault(str(lid), []).append(bf)
            else:
                bf_refs = set(bf.refdes)
                for ln in bom.lines:
                    if not ln.dnp and (set(ln.refdes) & bf_refs):
                        bus_flags_by_line.setdefault(ln.line_id, []).append(bf)

    # 2. Open read-only OpennessStore once if DB file exists (never create on disk).
    openness_store: OpennessStore | None = None
    if openness_db_path is not None and openness_db_path.is_file():
        openness_store = OpennessStore(openness_db_path, read_only=True)

    line_audits: list[BomLineAudit] = []
    non_bus_flags: list[RiskFlag] = []
    warnings: list[str] = []

    try:
        for line in bom.lines:
            if line.dnp:
                line_audits.append(
                    BomLineAudit(
                        line_id=line.line_id,
                        refdes=list(line.refdes),
                        mpn=line.mpn,
                        scope=line.scope,
                        dnp=True,
                        verdict=ConstraintVerdict.PASS,
                    )
                )
                continue

            part, offers, claims, found_in_store = _resolve_line_artifacts(
                line,
                global_db=global_db,
                project_db=project_db,
                jlcpcb_catalog=jlcpcb_catalog,
            )
            matched_rules = _matching_rules(line, part, constraints)

            # Effective policy parameters for this line.
            where_exprs: list[str] = []
            seen_where: set[str] = set()
            for rule in matched_rules:
                for expr in rule.where:
                    if expr not in seen_where:
                        seen_where.add(expr)
                        where_exprs.append(expr)

            trust_candidates: list[SourceTier] = []
            if global_min_trust is not None:
                trust_candidates.append(global_min_trust)
            for rule in matched_rules:
                if rule.min_trust is not None:
                    trust_candidates.append(rule.min_trust)
            effective_min_trust: SourceTier | None = (
                min(trust_candidates, key=lambda t: t.rank) if trust_candidates else None
            )

            rule_openness = next(
                (r.openness_policy for r in matched_rules if r.openness_policy is not None),
                None,
            )
            effective_openness_policy = rule_openness or default_openness_policy
            effective_require_ecad = global_require_ecad or any(
                r.require_ecad for r in matched_rules
            )
            lead_candidates = [global_max_lead_time] + [
                r.max_lead_time_weeks for r in matched_rules if r.max_lead_time_weeks is not None
            ]
            effective_max_lead_time = min(lead_candidates)

            line_flags: list[RiskFlag] = []
            missing_attrs: list[str] = []
            enrich_hints: list[str] = []

            # ----------------------------------------------------------------
            # Domain 1: Supply & Lifecycle (6 flags)
            # ----------------------------------------------------------------
            if part.lifecycle_status in (
                LifecycleStatus.NRND,
                LifecycleStatus.LTB,
                LifecycleStatus.EOL,
                LifecycleStatus.OBSOLETE,
            ):
                lc_sev = (
                    RiskSeverity.ERROR
                    if part.lifecycle_status in (LifecycleStatus.EOL, LifecycleStatus.OBSOLETE)
                    else RiskSeverity.WARNING
                )
                line_flags.append(
                    RiskFlag(
                        code=RiskFlagCode.LIFECYCLE_NRND_EOL,
                        domain=RiskDomain.SUPPLY,
                        severity=lc_sev,
                        message=(
                            f"Line {line.line_id} ({line.mpn}) has lifecycle status "
                            f"{part.lifecycle_status.value!r}."
                        ),
                        line_id=line.line_id,
                        refdes=list(line.refdes),
                        mpn=line.mpn,
                        details={"lifecycle_status": part.lifecycle_status.value},
                    )
                )

            in_stock_providers = {o.provider.lower() for o in offers if o.stock_qty > 0}
            all_providers = sorted({o.provider.lower() for o in offers})
            if len(in_stock_providers) < 2 and not _has_approved_alternate_second_source(
                line,
                in_stock_providers,
                global_db=global_db,
                project_db=project_db,
                jlcpcb_catalog=jlcpcb_catalog,
            ):
                line_flags.append(
                    RiskFlag(
                        code=RiskFlagCode.SINGLE_SOURCE,
                        domain=RiskDomain.SUPPLY,
                        severity=RiskSeverity.WARNING,
                        message=(
                            f"Line {line.line_id} ({line.mpn}) has {len(in_stock_providers)} "
                            "in-stock provider(s) and no stocked approved alternate."
                        ),
                        line_id=line.line_id,
                        refdes=list(line.refdes),
                        mpn=line.mpn,
                        details={"in_stock_providers": sorted(in_stock_providers)},
                    )
                )

            cliff_qtys, moq_qtys = _pricing_flags_for_line(pricing, line.line_id)
            if cliff_qtys:
                line_flags.append(
                    RiskFlag(
                        code=RiskFlagCode.STOCK_CLIFF,
                        domain=RiskDomain.SUPPLY,
                        severity=RiskSeverity.WARNING,
                        message=(
                            f"Line {line.line_id} ({line.mpn}) hits a stock cliff at "
                            f"build qty tier(s): {cliff_qtys}."
                        ),
                        line_id=line.line_id,
                        refdes=list(line.refdes),
                        mpn=line.mpn,
                        details={"build_quantities": cliff_qtys},
                    )
                )
            if moq_qtys:
                line_flags.append(
                    RiskFlag(
                        code=RiskFlagCode.MOQ_PENALTY,
                        domain=RiskDomain.SUPPLY,
                        severity=RiskSeverity.WARNING,
                        message=(
                            f"Line {line.line_id} ({line.mpn}) incurs MOQ excess penalty at "
                            f"build qty tier(s): {moq_qtys}."
                        ),
                        line_id=line.line_id,
                        refdes=list(line.refdes),
                        mpn=line.mpn,
                        details={"build_quantities": moq_qtys},
                    )
                )

            long_lead_offers = [
                o
                for o in offers
                if o.lead_time_weeks is not None and o.lead_time_weeks > effective_max_lead_time
            ]
            if long_lead_offers:
                worst_lt = max(
                    o.lead_time_weeks for o in long_lead_offers if o.lead_time_weeks is not None
                )
                line_flags.append(
                    RiskFlag(
                        code=RiskFlagCode.LONG_LEAD_TIME,
                        domain=RiskDomain.SUPPLY,
                        severity=RiskSeverity.WARNING,
                        message=(
                            f"Line {line.line_id} ({line.mpn}) has lead time {worst_lt:g} weeks "
                            f"(exceeds max {effective_max_lead_time:g} weeks)."
                        ),
                        line_id=line.line_id,
                        refdes=list(line.refdes),
                        mpn=line.mpn,
                        details={
                            "lead_time_weeks": worst_lt,
                            "max_lead_time_weeks": effective_max_lead_time,
                        },
                    )
                )

            stale_offers = [o for o in offers if o.check_stale(now_utc)]
            if stale_offers:
                line_flags.append(
                    RiskFlag(
                        code=RiskFlagCode.STALE_COMMERCIAL_DATA,
                        domain=RiskDomain.SUPPLY,
                        severity=RiskSeverity.WARNING,
                        message=(
                            f"Line {line.line_id} ({line.mpn}) has {len(stale_offers)} stale "
                            "commercial offer(s)."
                        ),
                        line_id=line.line_id,
                        refdes=list(line.refdes),
                        mpn=line.mpn,
                        details={
                            "stale_skus": [
                                f"{o.provider}:{o.distributor_sku}" for o in stale_offers
                            ]
                        },
                    )
                )

            # ----------------------------------------------------------------
            # Domain 2: Electrical & Constraints (4 line flags + 2 bus flags)
            # ----------------------------------------------------------------
            parsed_constraints = [parse_constraint(expr) for expr in where_exprs]
            if parsed_constraints:
                ev = evaluate_part(
                    part,
                    claims,
                    parsed_constraints,
                    offers=offers,
                    min_trust=effective_min_trust,
                )
                missing_attrs.extend(ev.missing_attrs)
                enrich_hints.extend(ev.enrich_hints)
                for cr in ev.constraint_results:
                    if cr.verdict == ConstraintVerdict.FAIL:
                        line_flags.append(
                            RiskFlag(
                                code=RiskFlagCode.CONSTRAINT_FAIL,
                                domain=RiskDomain.ELECTRICAL,
                                severity=RiskSeverity.ERROR,
                                message=(
                                    f"Line {line.line_id} ({line.mpn}) failed constraint "
                                    f"{cr.expression!r} (actual={cr.actual_value!r})."
                                ),
                                line_id=line.line_id,
                                refdes=list(line.refdes),
                                mpn=line.mpn,
                                details={
                                    "expression": cr.expression,
                                    "attr_key": cr.attr_key,
                                    "actual_value": cr.actual_value,
                                },
                            )
                        )
                    elif cr.verdict == ConstraintVerdict.UNKNOWN_SPEC and not cr.has_conflict:
                        line_flags.append(
                            RiskFlag(
                                code=RiskFlagCode.CONSTRAINT_UNKNOWN,
                                domain=RiskDomain.ELECTRICAL,
                                severity=RiskSeverity.WARNING,
                                message=(
                                    f"Line {line.line_id} ({line.mpn}) has unknown spec for "
                                    f"constraint {cr.expression!r}: {cr.reason or 'missing claim'}"
                                ),
                                line_id=line.line_id,
                                refdes=list(line.refdes),
                                mpn=line.mpn,
                                details={
                                    "expression": cr.expression,
                                    "attr_key": cr.attr_key,
                                    "reason": cr.reason,
                                },
                            )
                        )

            # Group active claims for SPEC_CONFLICT and UNVERIFIED_SPEC checks.
            applicable_claims = [
                c
                for c in claims
                if c.is_active
                and (
                    c.package_code is None
                    or part.package_code is None
                    or c.package_code == part.package_code
                )
            ]
            claim_groups: dict[tuple[str, str], list[SpecClaim]] = {}
            for claim in applicable_claims:
                gkey = (claim.attr_key, canonical_conditions_json(claim.conditions_json))
                claim_groups.setdefault(gkey, []).append(claim)

            unverified_attrs: list[str] = []
            for (attr_key, _cond_json), grp in sorted(claim_groups.items()):
                grp_sorted = sorted(grp, key=lambda c: c.trust_sort_key())
                if any(c.has_conflict for c in grp_sorted) or any_pair_disagrees(grp_sorted):
                    line_flags.append(
                        RiskFlag(
                            code=RiskFlagCode.SPEC_CONFLICT,
                            domain=RiskDomain.ELECTRICAL,
                            severity=RiskSeverity.ERROR,
                            message=(
                                f"Line {line.line_id} ({line.mpn}) has unresolved spec conflict "
                                f"on attribute {attr_key!r}."
                            ),
                            line_id=line.line_id,
                            refdes=list(line.refdes),
                            mpn=line.mpn,
                            details={
                                "attr_key": attr_key,
                                "claims": [
                                    {
                                        "claim_id": c.claim_id,
                                        "source_tier": c.source_tier.value,
                                        "value": c.value_json,
                                    }
                                    for c in grp_sorted
                                ],
                            },
                        )
                    )

                best_claim = grp_sorted[0]
                if effective_min_trust is not None:
                    if not best_claim.source_tier.meets_min_trust(effective_min_trust):
                        unverified_attrs.append(attr_key)
                elif best_claim.source_tier in (
                    SourceTier.DATASHEET_LLM_UNVERIFIED,
                    SourceTier.ANALYTICAL_ESTIMATE,
                ):
                    unverified_attrs.append(attr_key)

            if unverified_attrs:
                dedup_unverified = sorted(set(unverified_attrs))
                line_flags.append(
                    RiskFlag(
                        code=RiskFlagCode.UNVERIFIED_SPEC,
                        domain=RiskDomain.ELECTRICAL,
                        severity=RiskSeverity.WARNING,
                        message=(
                            f"Line {line.line_id} ({line.mpn}) has unverified spec claim(s): "
                            f"{', '.join(dedup_unverified)}."
                        ),
                        line_id=line.line_id,
                        refdes=list(line.refdes),
                        mpn=line.mpn,
                        details={
                            "attrs": dedup_unverified,
                            "min_trust": (
                                effective_min_trust.value if effective_min_trust else None
                            ),
                        },
                    )
                )

            # ----------------------------------------------------------------
            # Domain 3: Silicon Truth & ECAD (4 flags)
            # ----------------------------------------------------------------
            line_gdb = None if line.scope == Scope.PROJECT else global_db
            line_pdb = project_db if line.scope == Scope.PROJECT else None
            pinmap = _lookup_pinmap_readonly(
                part.base_electrical_key,
                part.package_code,
                global_db=line_gdb,
                project_db=line_pdb,
            )
            pinmap_min_trust = (
                effective_min_trust
                if (
                    effective_min_trust is not None
                    and effective_min_trust.rank <= SourceTier.DATASHEET_VERIFIED.rank
                )
                else SourceTier.DATASHEET_VERIFIED
            )

            eff_category = (line.category or part.category or "").strip().lower()
            if pinmap is not None:
                tier_fails = not pinmap.primary_source_tier.meets_min_trust(
                    pinmap_min_trust
                ) or any(not p.source_tier.meets_min_trust(pinmap_min_trust) for p in pinmap.pins)
                status_fails = (
                    pinmap.verification_status == VerificationStatus.UNVERIFIED
                    and pinmap.primary_source_tier != SourceTier.MANUFACTURER_STRUCTURED
                )
                if tier_fails or status_fails:
                    line_flags.append(
                        RiskFlag(
                            code=RiskFlagCode.UNVERIFIED_PINMAP,
                            domain=RiskDomain.SILICON_TRUTH,
                            severity=RiskSeverity.WARNING,
                            message=(
                                f"Line {line.line_id} ({line.mpn}) PinMap "
                                f"({pinmap.package_code}) is unverified "
                                f"(tier={pinmap.primary_source_tier.value}, "
                                f"status={pinmap.verification_status.value})."
                            ),
                            line_id=line.line_id,
                            refdes=list(line.refdes),
                            mpn=line.mpn,
                            details={
                                "pinmap_id": pinmap.pinmap_id,
                                "primary_source_tier": pinmap.primary_source_tier.value,
                                "verification_status": pinmap.verification_status.value,
                            },
                        )
                    )

                # ERRATA_UNACKNOWLEDGED across all pins in PinMap.
                ack_norm = {e.strip().lower() for e in line.acknowledged_errata if e.strip()}
                unacked_errata: list[dict[str, str]] = []
                for pin in pinmap.pins:
                    for note in pin.errata_notes:
                        note_keys = {
                            note.strip().lower(),
                            f"{pin.pin_number}:{note}".strip().lower(),
                            pin.pin_number.strip().lower(),
                            pin.pin_name.strip().lower(),
                        }
                        if not (note_keys & ack_norm):
                            unacked_errata.append(
                                {
                                    "pin_number": pin.pin_number,
                                    "pin_name": pin.pin_name,
                                    "note": note,
                                }
                            )
                if unacked_errata:
                    line_flags.append(
                        RiskFlag(
                            code=RiskFlagCode.ERRATA_UNACKNOWLEDGED,
                            domain=RiskDomain.SILICON_TRUTH,
                            severity=RiskSeverity.WARNING,
                            message=(
                                f"Line {line.line_id} ({line.mpn}) has {len(unacked_errata)} "
                                "unacknowledged pin errata note(s)."
                            ),
                            line_id=line.line_id,
                            refdes=list(line.refdes),
                            mpn=line.mpn,
                            details={"errata": unacked_errata},
                        )
                    )
            elif (effective_require_ecad and eff_category in _IC_CATEGORIES) or (
                line.symbol_path is not None
            ):
                line_flags.append(
                    RiskFlag(
                        code=RiskFlagCode.UNVERIFIED_PINMAP,
                        domain=RiskDomain.SILICON_TRUTH,
                        severity=RiskSeverity.WARNING,
                        message=(
                            f"Line {line.line_id} ({line.mpn}) has no PinMap ground truth "
                            "recorded for symbol/IC verification."
                        ),
                        line_id=line.line_id,
                        refdes=list(line.refdes),
                        mpn=line.mpn,
                        details={"missing_pinmap": True},
                    )
                )

            # SYMBOL_PIN_MISMATCH via verify_symbol_file when line.symbol_path is given & exists.
            sym_file_exists = False
            if line.symbol_path is not None:
                sym_path = Path(line.symbol_path)
                if sym_path.is_file():
                    sym_file_exists = True
                    if pinmap is not None:
                        try:
                            sym_report = verify_symbol_file(
                                pinmap,
                                sym_path,
                                min_trust=pinmap_min_trust,
                                acknowledged_errata=set(line.acknowledged_errata),
                            )
                        except SymbolLoadError as exc:
                            line_flags.append(
                                RiskFlag(
                                    code=RiskFlagCode.SYMBOL_PIN_MISMATCH,
                                    domain=RiskDomain.SILICON_TRUTH,
                                    severity=RiskSeverity.ERROR,
                                    message=(
                                        f"Line {line.line_id} ({line.mpn}) symbol file "
                                        f"{line.symbol_path!r} could not be parsed: {exc}"
                                    ),
                                    line_id=line.line_id,
                                    refdes=list(line.refdes),
                                    mpn=line.mpn,
                                    details={"symbol_path": line.symbol_path},
                                )
                            )
                        else:
                            mismatch_defects = [
                                d
                                for d in sym_report.defects
                                if d.severity == DefectSeverity.ERROR
                                and d.code != SymbolDefectCode.UNVERIFIED_PINMAP_GROUND_TRUTH
                            ]
                            if mismatch_defects:
                                line_flags.append(
                                    RiskFlag(
                                        code=RiskFlagCode.SYMBOL_PIN_MISMATCH,
                                        domain=RiskDomain.SILICON_TRUTH,
                                        severity=RiskSeverity.ERROR,
                                        message=(
                                            f"Line {line.line_id} ({line.mpn}) symbol "
                                            f"{line.symbol_path!r} failed verify-symbol with "
                                            f"{len(mismatch_defects)} defect(s): "
                                            f"{mismatch_defects[0].message}"
                                        ),
                                        line_id=line.line_id,
                                        refdes=list(line.refdes),
                                        mpn=line.mpn,
                                        details={
                                            "symbol_path": line.symbol_path,
                                            "defect_codes": sorted(
                                                {d.code.value for d in mismatch_defects}
                                            ),
                                            "defect_count": len(mismatch_defects),
                                        },
                                    )
                                )

            # ECAD readiness check (read-only).
            ecad_pkg = (line.package_code or part.package_code or "").strip()
            line_mpn_norm = normalize_mpn(line.mpn)
            if normalize_mpn(part.mpn_norm) == line_mpn_norm and (
                found_in_store or (line.manufacturer and line.manufacturer.strip())
            ):
                ecad_lookup_id = part.base_electrical_key
            elif line.manufacturer and line.manufacturer.strip():
                ecad_lookup_id = derive_base_electrical_key(
                    canonicalize_manufacturer(line.manufacturer),
                    line_mpn_norm,
                    line.category,
                )
            else:
                ecad_lookup_id = line.mpn
            ecad_report = check_ecad_readiness(
                ecad_lookup_id,
                package_code=ecad_pkg or None,
                global_db=line_gdb,
                project_db=line_pdb,
                scope=line.scope,
            )
            if ecad_report.ecad_ref is None and ecad_pkg:
                fallback_ecad = check_ecad_readiness(
                    ecad_lookup_id,
                    package_code="",
                    global_db=line_gdb,
                    project_db=line_pdb,
                    scope=line.scope,
                )
                if fallback_ecad.ecad_ref is not None:
                    ecad_report = fallback_ecad

            ecad_mismatches = [
                f for f in ecad_report.findings if f.code == EcadFindingCode.SYMBOL_PIN_MISMATCH
            ]
            for ef in ecad_mismatches:
                line_flags.append(
                    RiskFlag(
                        code=RiskFlagCode.SYMBOL_PIN_MISMATCH,
                        domain=RiskDomain.SILICON_TRUTH,
                        severity=RiskSeverity.ERROR,
                        message=f"Line {line.line_id} ({line.mpn}): {ef.message}",
                        line_id=line.line_id,
                        refdes=list(line.refdes),
                        mpn=line.mpn,
                        details=dict(ef.details),
                    )
                )

            missing_ecad_items = [
                str(f.details.get("missing", "ecad"))
                for f in ecad_report.findings
                if f.code == EcadFindingCode.MISSING_ECAD
            ]
            if sym_file_exists:
                missing_ecad_items = [m for m in missing_ecad_items if m != "symbol"]
            if (
                line.symbol_path is not None
                and not sym_file_exists
                and "symbol" not in missing_ecad_items
            ):
                missing_ecad_items.append("symbol")
            if missing_ecad_items:
                ecad_sev = RiskSeverity.ERROR if effective_require_ecad else RiskSeverity.WARNING
                line_flags.append(
                    RiskFlag(
                        code=RiskFlagCode.MISSING_ECAD,
                        domain=RiskDomain.SILICON_TRUTH,
                        severity=ecad_sev,
                        message=(
                            f"Line {line.line_id} ({line.mpn}) is missing ECAD asset(s): "
                            f"{', '.join(missing_ecad_items)}."
                        ),
                        line_id=line.line_id,
                        refdes=list(line.refdes),
                        mpn=line.mpn,
                        details={"missing": missing_ecad_items},
                    )
                )

            # ----------------------------------------------------------------
            # Domain 4: Openness (3 flags)
            # ----------------------------------------------------------------
            open_verdict, open_class, open_flags, open_warns = _evaluate_line_openness(
                line,
                part,
                policy_name=effective_openness_policy,
                openness_store=openness_store,
            )
            warnings.extend(open_warns)
            if open_verdict is not None:
                if (
                    open_class == OpennessClass.NDA_LOCKED
                    or OpennessRiskFlag.NDA_LOCKED_SILICON in open_flags
                ):
                    line_flags.append(
                        RiskFlag(
                            code=RiskFlagCode.NDA_LOCKED_SILICON,
                            domain=RiskDomain.OPENNESS,
                            severity=RiskSeverity.ERROR,
                            message=(
                                f"Line {line.line_id} ({line.mpn}) is classified as "
                                "NDA-locked silicon."
                            ),
                            line_id=line.line_id,
                            refdes=list(line.refdes),
                            mpn=line.mpn,
                            details={
                                "openness_class": open_class.value,
                                "policy": effective_openness_policy,
                            },
                        )
                    )
                elif (
                    open_verdict == ConstraintVerdict.FAIL
                    or OpennessRiskFlag.NO_MAINLINE_DRIVER in open_flags
                ):
                    line_flags.append(
                        RiskFlag(
                            code=RiskFlagCode.NO_MAINLINE_DRIVER,
                            domain=RiskDomain.OPENNESS,
                            severity=RiskSeverity.ERROR,
                            message=(
                                f"Line {line.line_id} ({line.mpn}) failed openness policy "
                                f"{effective_openness_policy!r} (class={open_class.value})."
                            ),
                            line_id=line.line_id,
                            refdes=list(line.refdes),
                            mpn=line.mpn,
                            details={
                                "openness_class": open_class.value,
                                "policy": effective_openness_policy,
                            },
                        )
                    )
                elif (
                    open_verdict == ConstraintVerdict.UNKNOWN_OPENNESS
                    or OpennessRiskFlag.UNKNOWN_OPENNESS in open_flags
                ):
                    line_flags.append(
                        RiskFlag(
                            code=RiskFlagCode.UNKNOWN_OPENNESS,
                            domain=RiskDomain.OPENNESS,
                            severity=RiskSeverity.WARNING,
                            message=(
                                f"Line {line.line_id} ({line.mpn}) has unknown silicon openness "
                                f"under policy {effective_openness_policy!r}."
                            ),
                            line_id=line.line_id,
                            refdes=list(line.refdes),
                            mpn=line.mpn,
                            details={
                                "openness_class": open_class.value,
                                "policy": effective_openness_policy,
                            },
                        )
                    )
                    hint = (
                        f"Openness unverified; run `epf openness check {line.mpn} "
                        f"--policy {effective_openness_policy or 'open-phone-strict'}`"
                    )
                    if hint not in enrich_hints:
                        enrich_hints.append(hint)

            non_bus_flags.extend(line_flags)

            # Attach matching cross-line bus findings to this line's audit view.
            line_bus_flags = bus_flags_by_line.get(line.line_id, [])
            combined_line_flags = [*line_flags, *line_bus_flags]

            # Compute overall line verdict.
            if any(f.severity == RiskSeverity.ERROR for f in combined_line_flags):
                line_verdict = ConstraintVerdict.FAIL
            elif any(f.code == RiskFlagCode.CONSTRAINT_UNKNOWN for f in combined_line_flags) or (
                strict
                and any(
                    f.code in (RiskFlagCode.UNVERIFIED_PINMAP, RiskFlagCode.ERRATA_UNACKNOWLEDGED)
                    for f in combined_line_flags
                )
            ):
                line_verdict = ConstraintVerdict.UNKNOWN_SPEC
            elif any(f.code == RiskFlagCode.UNKNOWN_OPENNESS for f in combined_line_flags):
                line_verdict = ConstraintVerdict.UNKNOWN_OPENNESS
            else:
                line_verdict = ConstraintVerdict.PASS

            line_audits.append(
                BomLineAudit(
                    line_id=line.line_id,
                    refdes=list(line.refdes),
                    mpn=line.mpn,
                    scope=part.scope,
                    dnp=False,
                    verdict=line_verdict,
                    openness_class=open_class,
                    lifecycle_status=part.lifecycle_status,
                    source_providers=all_providers,
                    risk_flags=combined_line_flags,
                    missing_attrs=list(dict.fromkeys(missing_attrs)),
                    enrich_hints=list(dict.fromkeys(enrich_hints)),
                )
            )
    finally:
        if openness_store is not None:
            openness_store.close()

    all_flags = [*non_bus_flags, *bus_findings]

    raw_counts: dict[str, int] = {}
    for flag in all_flags:
        key = flag.code.value
        raw_counts[key] = raw_counts.get(key, 0) + 1
    flag_counts = dict(sorted(raw_counts.items()))

    has_error = any(f.severity == RiskSeverity.ERROR for f in all_flags)
    if strict:
        has_strict_fail = any(f.code in _STRICT_FAIL_FLAG_CODES for f in all_flags)
        ok = not (has_error or has_strict_fail)
    else:
        ok = not has_error

    passed_count = sum(1 for la in line_audits if la.verdict == ConstraintVerdict.PASS)
    unknown_count = sum(
        1
        for la in line_audits
        if la.verdict in (ConstraintVerdict.UNKNOWN_SPEC, ConstraintVerdict.UNKNOWN_OPENNESS)
    )
    failed_count = sum(1 for la in line_audits if la.verdict == ConstraintVerdict.FAIL)

    return BomAuditReport(
        project_name=bom.project_name,
        strict=strict,
        openness_policy=default_openness_policy,
        ok=ok,
        line_count=len(line_audits),
        passed_count=passed_count,
        unknown_count=unknown_count,
        failed_count=failed_count,
        flag_counts=flag_counts,
        lines=line_audits,
        bus_findings=bus_findings,
        all_flags=all_flags,
        warnings=list(dict.fromkeys(warnings)),
    )


__all__ = [
    "audit_bom",
    "check_bus_consistency",
    "matching_constraint_rules",
]
