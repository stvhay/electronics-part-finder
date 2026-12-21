"""Deterministic ``bom.lock.json`` builder, atomic JSON IO, and structured diff engine (M5)."""

from __future__ import annotations

import contextlib
import hashlib
import os
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import orjson
from pydantic import ValidationError

from epf.bom.models import (
    BomAuditReport,
    BomDocument,
    BomLineAudit,
    BomLockDiffEntry,
    BomLockDiffReport,
    BomLockfile,
    BomLockLine,
    BomPricingReport,
    BomSchemaError,
    ConstraintsDocument,
    LinePriceTier,
    OfferAllocation,
    RiskFlagCode,
    contains_private_path,
    sanitize_private_text,
)
from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    ConstraintVerdict,
    LifecycleStatus,
    OpennessClass,
    Scope,
    SpecClaim,
    utc_now,
)
from epf.core.units import (
    canonicalize_manufacturer,
    derive_base_electrical_key,
    normalize_conditions,
    normalize_mpn,
)
from epf.silicon_truth.pinmap_store import get_pinmap, list_pinmaps
from epf.silicon_truth.specs import SpecService

_HASH_CHUNK_BYTES = 65536

_VERDICT_SEVERITY_RANK: dict[ConstraintVerdict, int] = {
    ConstraintVerdict.PASS: 0,
    ConstraintVerdict.UNKNOWN_SPEC: 1,
    ConstraintVerdict.UNKNOWN_OPENNESS: 1,
    ConstraintVerdict.FAIL: 2,
}

_OPENNESS_SEVERITY_RANK: dict[OpennessClass, int] = {
    OpennessClass.OPEN_NO_BLOB: 0,
    OpennessClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB: 1,
    OpennessClass.OPEN_DRIVER_VENDOR_BLOB: 2,
    OpennessClass.UNKNOWN: 3,
    OpennessClass.OUT_OF_TREE_VENDOR_SDK: 4,
    OpennessClass.NDA_LOCKED: 5,
    OpennessClass.UNOBTAINABLE: 6,
}

_BREAKING_LIFECYCLE_STATES: frozenset[LifecycleStatus] = frozenset(
    {
        LifecycleStatus.NRND,
        LifecycleStatus.LTB,
        LifecycleStatus.EOL,
        LifecycleStatus.OBSOLETE,
    }
)

_ERROR_RISK_FLAGS: frozenset[str] = frozenset(
    {
        RiskFlagCode.CONSTRAINT_FAIL.value,
        RiskFlagCode.SPEC_CONFLICT.value,
        RiskFlagCode.I2C_ADDRESS_COLLISION.value,
        RiskFlagCode.IO_VOLTAGE_DOMAIN_MISMATCH.value,
        RiskFlagCode.SYMBOL_PIN_MISMATCH.value,
        RiskFlagCode.NO_MAINLINE_DRIVER.value,
        RiskFlagCode.NDA_LOCKED_SILICON.value,
    }
)


def _as_utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _table_exists(db: Database, table_name: str) -> bool:
    row = db.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def _contains_private_path(value: str) -> bool:
    return contains_private_path(value)


def _sanitize_nda_text(value: str | None) -> str | None:
    """Strip any local filesystem / ``.epf/blobs`` paths from NDA-scoped lockfile metadata."""
    return sanitize_private_text(value, replacement=None)


def _sanitize_nda_allocation(alloc: OfferAllocation | None) -> OfferAllocation | None:
    if alloc is None:
        return None
    updates: dict[str, Any] = {}
    for field_name in ("provider", "distributor_sku", "mpn", "manufacturer_norm"):
        raw = getattr(alloc, field_name)
        if isinstance(raw, str) and _contains_private_path(raw):
            updates[field_name] = "redacted"
    return alloc.model_copy(update=updates) if updates else alloc


def compute_file_sha256(path: Path) -> str:
    """Compute lowercase SHA-256 hex digest of a file on disk."""
    if not path.is_file():
        raise BomSchemaError(f"File not found for hashing: {path}")
    hasher = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            while chunk := handle.read(_HASH_CHUNK_BYTES):
                hasher.update(chunk)
    except OSError as exc:
        raise BomSchemaError(f"Failed to hash file {path}: {exc}") from exc
    return hasher.hexdigest()


def compute_active_claims_sha256(claims: Sequence[SpecClaim]) -> str | None:
    """Compute deterministic SHA-256 over active claims' canonical engineering content.

    Includes ``attr_key``, normalized ``conditions_json``, ``value_json``, ``source_tier``,
    and ``verification_status`` (plus ``package_code`` and ``value_type``), while strictly
    excluding volatile timestamps, UUIDs, and private local file paths.
    """
    active = [c for c in claims if c.is_active]
    if not active:
        return None

    encoded_records: list[bytes] = []
    for claim in active:
        record = {
            "attr_key": claim.attr_key,
            "conditions_json": normalize_conditions(claim.conditions_json),
            "package_code": claim.package_code or "",
            "source_tier": claim.source_tier.value,
            "value_json": claim.value_json,
            "value_type": claim.value_type.value,
            "verification_status": claim.verification_status.value,
        }
        encoded_records.append(orjson.dumps(record, option=orjson.OPT_SORT_KEYS))

    encoded_records.sort()
    payload = b"[" + b",".join(encoded_records) + b"]"
    return hashlib.sha256(payload).hexdigest()


def _find_part_readonly(
    db: Database | None,
    mpn: str,
    manufacturer: str | None = None,
) -> CanonicalPart | None:
    if db is None or not _table_exists(db, "parts"):
        return None
    mpn_norm = normalize_mpn(mpn)
    if not mpn_norm:
        return None
    explicit_mfr_norm: str | None = None
    if manufacturer is not None and manufacturer.strip():
        mfr_norm = canonicalize_manufacturer(manufacturer)
        explicit_mfr_norm = mfr_norm if mfr_norm != "unknown" else None
        exact = db.find_part_by_mpn(mfr_norm, mpn_norm)
        if exact is not None:
            return exact
    if explicit_mfr_norm is not None:
        # Never silently fall back to a different known manufacturer.
        row = db.connection.execute(
            """
            SELECT part_id FROM parts
            WHERE mpn_norm = ? AND manufacturer_norm = 'unknown'
            ORDER BY updated_at DESC LIMIT 1
            """,
            (mpn_norm,),
        ).fetchone()
    else:
        row = db.connection.execute(
            "SELECT part_id FROM parts WHERE mpn_norm = ? ORDER BY updated_at DESC LIMIT 1",
            (mpn_norm,),
        ).fetchone()
    return db.get_part(str(row["part_id"])) if row is not None else None


def _resolve_part_overlay(
    mpn: str,
    manufacturer: str | None,
    *,
    scope: Scope,
    global_db: Database | None,
    project_db: Database | None,
) -> CanonicalPart | None:
    if scope == Scope.PROJECT:
        return _find_part_readonly(project_db, mpn, manufacturer)
    return _find_part_readonly(global_db, mpn, manufacturer)


def _lookup_active_claims_readonly(
    base_electrical_key: str,
    mpn_norm: str,
    package_code: str | None,
    *,
    is_custom_nda: bool,
    global_db: Database | None,
    project_db: Database | None,
) -> list[SpecClaim]:
    valid_global = (
        global_db
        if (not is_custom_nda and global_db is not None and _table_exists(global_db, "spec_claims"))
        else None
    )
    valid_project = (
        project_db
        if (is_custom_nda and project_db is not None and _table_exists(project_db, "spec_claims"))
        else None
    )
    if valid_global is None and valid_project is None:
        return []

    groups = SpecService.get_specs(
        base_electrical_key,
        global_db=valid_global,
        project_db=valid_project,
    )
    if not groups and mpn_norm != base_electrical_key:
        groups = SpecService.get_specs(
            mpn_norm,
            global_db=valid_global,
            project_db=valid_project,
        )

    pkg_upper = (package_code or "").strip().upper()
    active_claims: list[SpecClaim] = []
    for group in groups:
        group_pkg = (group.package_code or "").strip().upper()
        if pkg_upper and group_pkg and group_pkg != pkg_upper:
            continue
        active_claims.extend(group.active_claims)
    return active_claims


def _lookup_pinmap_hash_readonly(
    base_electrical_key: str,
    package_code: str | None,
    *,
    is_custom_nda: bool,
    global_db: Database | None,
    project_db: Database | None,
) -> str | None:
    valid_global = (
        global_db
        if (not is_custom_nda and global_db is not None and _table_exists(global_db, "pinmaps"))
        else None
    )
    valid_project = (
        project_db
        if (is_custom_nda and project_db is not None and _table_exists(project_db, "pinmaps"))
        else None
    )

    primary = valid_global if valid_global is not None else valid_project
    if primary is None:
        return None
    overlay = valid_project if valid_global is not None else None
    lookup_scope = Scope.PROJECT if is_custom_nda else None

    pkg_clean = (package_code or "").strip()
    if pkg_clean:
        pm = get_pinmap(
            primary,
            base_electrical_key,
            pkg_clean,
            scope=lookup_scope,
            project_db=overlay,
        )
        return pm.content_hash if pm is not None else None

    all_pms = list_pinmaps(
        primary,
        base_electrical_key=base_electrical_key,
        scope=lookup_scope,
        project_db=overlay,
    )
    if len(all_pms) == 1:
        return all_pms[0].content_hash
    return None


def build_bom_lockfile(
    bom: BomDocument,
    *,
    pricing: BomPricingReport,
    audit: BomAuditReport | None = None,
    constraints: ConstraintsDocument | None = None,
    bom_path: Path | None = None,
    constraints_path: Path | None = None,
    global_db: Database | None = None,
    project_db: Database | None = None,
    locked_at: datetime | None = None,
) -> BomLockfile:
    """Build a deterministic, NDA-hygienic ``BomLockfile`` snapshot strictly read-only."""
    if len({ln.line_id for ln in bom.lines}) != len(bom.lines):
        raise BomSchemaError("Duplicate line_id / reference designator(s) in BOM.")
    if bom_path is not None:
        bom_sha256 = compute_file_sha256(bom_path)
    else:
        bom_bytes = orjson.dumps(bom.model_dump(mode="json"), option=orjson.OPT_SORT_KEYS)
        bom_sha256 = hashlib.sha256(bom_bytes).hexdigest()

    constraints_sha256: str | None = None
    if constraints_path is not None:
        constraints_sha256 = compute_file_sha256(constraints_path)
    elif constraints is not None:
        c_bytes = orjson.dumps(constraints.model_dump(mode="json"), option=orjson.OPT_SORT_KEYS)
        constraints_sha256 = hashlib.sha256(c_bytes).hexdigest()

    sorted_tiers = sorted(pricing.tiers, key=lambda t: t.build_qty)
    build_quantities = [t.build_qty for t in sorted_tiers]
    tier_totals_amortized: dict[str, Decimal] = {
        str(t.build_qty): t.amortized_per_board for t in sorted_tiers
    }
    tier_totals_outlay: dict[str, Decimal] = {
        str(t.build_qty): t.total_cash_outlay for t in sorted_tiers
    }

    # Index pricing line tiers by (line_id, tier_key).
    line_pricing_by_id: dict[str, dict[str, LinePriceTier]] = {}
    for tier in sorted_tiers:
        t_key = str(tier.build_qty)
        for lt in tier.lines:
            line_pricing_by_id.setdefault(lt.line_id, {})[t_key] = lt

    audit_by_id: dict[str, BomLineAudit] = {}
    bus_flags_by_refdes: dict[str, set[str]] = {}
    if audit is not None:
        for line_audit in audit.lines:
            audit_by_id[line_audit.line_id] = line_audit
        for bflag in audit.bus_findings:
            for ref in bflag.refdes:
                bus_flags_by_refdes.setdefault(ref, set()).add(bflag.code.value)

    lock_lines: list[BomLockLine] = []
    for line in sorted(bom.lines, key=lambda ln: ln.line_id):
        part = _resolve_part_overlay(
            line.mpn,
            line.manufacturer,
            scope=line.scope,
            global_db=global_db,
            project_db=project_db,
        )
        per_tier = line_pricing_by_id.get(line.line_id, {})
        has_project_alloc = any(
            lt_item.allocation is not None and lt_item.allocation.source_scope == Scope.PROJECT
            for lt_item in per_tier.values()
        )
        effective_scope = (
            Scope.PROJECT
            if (
                line.scope == Scope.PROJECT
                or has_project_alloc
                or (part is not None and part.scope == Scope.PROJECT)
            )
            else Scope.GLOBAL
        )
        is_custom_nda = bool(
            effective_scope == Scope.PROJECT
            or has_project_alloc
            or (part is not None and part.is_custom_nda)
        )
        mfr_norm = (
            part.manufacturer_norm
            if part is not None
            else (
                canonicalize_manufacturer(line.manufacturer)
                if line.manufacturer and line.manufacturer.strip()
                else "unknown"
            )
        )
        mpn_norm = normalize_mpn(line.mpn)
        base_key = (
            part.base_electrical_key
            if part is not None
            else derive_base_electrical_key(mfr_norm, mpn_norm, line.category)
        )
        pkg_code = line.package_code or (part.package_code if part is not None else None)

        active_claims = _lookup_active_claims_readonly(
            base_key,
            mpn_norm,
            pkg_code,
            is_custom_nda=is_custom_nda,
            global_db=global_db,
            project_db=project_db,
        )
        active_claims_sha256 = compute_active_claims_sha256(active_claims)

        pinmap_content_hash = _lookup_pinmap_hash_readonly(
            base_key,
            pkg_code,
            is_custom_nda=is_custom_nda,
            global_db=global_db,
            project_db=project_db,
        )

        raw_ecad = part.ecad_readiness_summary if part is not None else None
        ecad_readiness = _sanitize_nda_text(raw_ecad)

        tier_allocations: dict[str, OfferAllocation | None] = {}
        tier_amortized: dict[str, Decimal] = {}
        tier_outlay: dict[str, Decimal] = {}
        unpriced_tiers: list[str] = []
        for t in sorted_tiers:
            t_key = str(t.build_qty)
            lt_opt = per_tier.get(t_key)
            if lt_opt is None:
                tier_allocations[t_key] = None
                tier_amortized[t_key] = Decimal("0")
                tier_outlay[t_key] = Decimal("0")
            else:
                alloc = _sanitize_nda_allocation(lt_opt.allocation)
                tier_allocations[t_key] = alloc
                if lt_opt.unpriced:
                    unpriced_tiers.append(t_key)
                    tier_amortized[t_key] = Decimal("0")
                    tier_outlay[t_key] = Decimal("0")
                else:
                    tier_amortized[t_key] = lt_opt.amortized_per_board
                    tier_outlay[t_key] = lt_opt.total_outlay

        line_audit_opt = audit_by_id.get(line.line_id)
        if line_audit_opt is not None:
            verdict = line_audit_opt.verdict
            openness_class = line_audit_opt.openness_class
            lifecycle_status = line_audit_opt.lifecycle_status
            flag_codes: set[str] = {rf.code.value for rf in line_audit_opt.risk_flags}
            for ref in line.refdes:
                flag_codes.update(bus_flags_by_refdes.get(ref, ()))
            risk_flags = sorted(flag_codes)
        else:
            verdict = ConstraintVerdict.PASS if line.dnp else ConstraintVerdict.UNKNOWN_SPEC
            openness_class = (
                part.openness_class_summary if part is not None else OpennessClass.UNKNOWN
            )
            lifecycle_status = (
                part.lifecycle_status if part is not None else LifecycleStatus.UNKNOWN
            )
            derived_flags: set[str] = set()
            for lt_item in per_tier.values():
                if lt_item.has_stock_cliff:
                    derived_flags.add(RiskFlagCode.STOCK_CLIFF.value)
                if lt_item.has_moq_penalty:
                    derived_flags.add(RiskFlagCode.MOQ_PENALTY.value)
                if lt_item.allocation is not None and lt_item.allocation.is_stale:
                    derived_flags.add(RiskFlagCode.STALE_COMMERCIAL_DATA.value)
            if openness_class == OpennessClass.NDA_LOCKED:
                derived_flags.add(RiskFlagCode.NDA_LOCKED_SILICON.value)
            if lifecycle_status in _BREAKING_LIFECYCLE_STATES:
                derived_flags.add(RiskFlagCode.LIFECYCLE_NRND_EOL.value)
            risk_flags = sorted(derived_flags)

        risk_flags = [f for f in risk_flags if not _contains_private_path(f)]

        lock_lines.append(
            BomLockLine(
                line_id=line.line_id,
                refdes=list(line.refdes),
                mpn=line.mpn,
                manufacturer_norm=mfr_norm,
                qty_per_board=line.qty_per_board,
                dnp=line.dnp,
                scope=effective_scope,
                is_custom_nda=is_custom_nda,
                verdict=verdict,
                lifecycle_status=lifecycle_status,
                openness_class=openness_class,
                active_claims_sha256=active_claims_sha256,
                pinmap_content_hash=pinmap_content_hash,
                ecad_readiness=ecad_readiness,
                risk_flags=risk_flags,
                tier_allocations=tier_allocations,
                tier_amortized_per_board=tier_amortized,
                tier_cash_outlay=tier_outlay,
                unpriced_tiers=unpriced_tiers,
            )
        )

    ts = _as_utc(locked_at) if locked_at is not None else utc_now()
    return BomLockfile(
        project_name=bom.project_name,
        revision=bom.revision,
        locked_at=ts,
        bom_sha256=bom_sha256,
        constraints_sha256=constraints_sha256,
        pcba_profile=pricing.pcba_profile,
        currency=pricing.currency,
        build_quantities=build_quantities,
        tier_totals_amortized=tier_totals_amortized,
        tier_totals_outlay=tier_totals_outlay,
        lines=lock_lines,
    )


def write_bom_lockfile(lockfile: BomLockfile, path: Path) -> None:
    """Atomically write ``lockfile`` as deterministic sorted-key indented JSON."""
    canonical_lines = sorted(lockfile.lines, key=lambda ln: ln.line_id)
    normalized = (
        lockfile.model_copy(update={"lines": canonical_lines})
        if canonical_lines != lockfile.lines
        else lockfile
    )
    payload = (
        orjson.dumps(
            normalized.model_dump(mode="json"),
            option=orjson.OPT_SORT_KEYS | orjson.OPT_INDENT_2,
        )
        + b"\n"
    )

    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, path)
    except OSError as exc:
        if tmp_path is not None and tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        raise BomSchemaError(f"Failed to write BOM lockfile {path}: {exc}") from exc


def load_bom_lockfile(path: Path) -> BomLockfile:
    """Load and validate a ``bom.lock.json`` snapshot, raising ``BomSchemaError`` on error."""
    if not path.is_file():
        raise BomSchemaError(f"BOM lockfile not found: {path}")
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise BomSchemaError(f"Failed to read BOM lockfile {path}: {exc}") from exc
    try:
        parsed = orjson.loads(raw_bytes)
    except orjson.JSONDecodeError as exc:
        raise BomSchemaError(f"Corrupt JSON in BOM lockfile {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise BomSchemaError(f"Expected JSON object at root of BOM lockfile {path}")
    try:
        return BomLockfile.model_validate(parsed)
    except ValidationError as exc:
        raise BomSchemaError(f"Invalid BOM lockfile schema in {path}: {exc}") from exc


def _tier_sort_key(tier_key: str) -> tuple[int, int, str]:
    if tier_key.isdigit():
        return (0, int(tier_key), tier_key)
    return (1, 0, tier_key)


def diff_bom_lockfiles(old: BomLockfile, new: BomLockfile) -> BomLockDiffReport:
    """Compute a deterministic structured diff between two ``BomLockfile`` snapshots."""
    old_by_id = {line.line_id: line for line in old.lines}
    new_by_id = {line.line_id: line for line in new.lines}

    entries: list[BomLockDiffEntry] = []

    if old.constraints_sha256 != new.constraints_sha256:
        entries.append(
            BomLockDiffEntry(
                line_id="__bom__",
                kind="metadata_changed",
                field="constraints_sha256",
                old_value=old.constraints_sha256,
                new_value=new.constraints_sha256,
                breaking=False,
                summary="BOM constraints hash changed.",
            )
        )
    if old.currency.upper() != new.currency.upper():
        entries.append(
            BomLockDiffEntry(
                line_id="__bom__",
                kind="metadata_changed",
                field="currency",
                old_value=old.currency.upper(),
                new_value=new.currency.upper(),
                breaking=True,
                summary=f"BOM currency changed: {old.currency.upper()} -> {new.currency.upper()}.",
            )
        )
    if old.pcba_profile != new.pcba_profile:
        entries.append(
            BomLockDiffEntry(
                line_id="__bom__",
                kind="metadata_changed",
                field="pcba_profile",
                old_value=old.pcba_profile.value,
                new_value=new.pcba_profile.value,
                breaking=False,
                summary=(
                    f"PCBA profile changed: {old.pcba_profile.value} -> {new.pcba_profile.value}."
                ),
            )
        )

    for line_id in sorted(set(old_by_id) | set(new_by_id)):
        old_line = old_by_id.get(line_id)
        new_line = new_by_id.get(line_id)

        if old_line is None and new_line is not None:
            entries.append(
                BomLockDiffEntry(
                    line_id=line_id,
                    kind="added",
                    old_value=None,
                    new_value=new_line.mpn,
                    breaking=False,
                    summary=f"Added line {line_id} ({new_line.mpn}, qty={new_line.qty_per_board}).",
                )
            )
            continue

        if old_line is not None and new_line is None:
            entries.append(
                BomLockDiffEntry(
                    line_id=line_id,
                    kind="removed",
                    old_value=old_line.mpn,
                    new_value=None,
                    breaking=True,
                    summary=f"Removed line {line_id} ({old_line.mpn}).",
                )
            )
            continue

        assert old_line is not None and new_line is not None

        if old_line.mpn != new_line.mpn:
            entries.append(
                BomLockDiffEntry(
                    line_id=line_id,
                    kind="mpn_changed",
                    field="mpn",
                    old_value=old_line.mpn,
                    new_value=new_line.mpn,
                    breaking=True,
                    summary=f"MPN changed on {line_id}: {old_line.mpn} -> {new_line.mpn}.",
                )
            )

        if old_line.qty_per_board != new_line.qty_per_board:
            entries.append(
                BomLockDiffEntry(
                    line_id=line_id,
                    kind="qty_changed",
                    field="qty_per_board",
                    old_value=old_line.qty_per_board,
                    new_value=new_line.qty_per_board,
                    breaking=False,
                    summary=(
                        f"Quantity changed on {line_id}: "
                        f"{old_line.qty_per_board} -> {new_line.qty_per_board}."
                    ),
                )
            )

        if old_line.dnp != new_line.dnp:
            entries.append(
                BomLockDiffEntry(
                    line_id=line_id,
                    kind="qty_changed",
                    field="dnp",
                    old_value=old_line.dnp,
                    new_value=new_line.dnp,
                    breaking=False,
                    summary=f"DNP flag changed on {line_id}: {old_line.dnp} -> {new_line.dnp}.",
                )
            )

        tier_keys = sorted(
            set(old_line.tier_amortized_per_board)
            | set(new_line.tier_amortized_per_board)
            | set(old_line.tier_cash_outlay)
            | set(new_line.tier_cash_outlay)
            | set(old_line.tier_allocations)
            | set(new_line.tier_allocations),
            key=_tier_sort_key,
        )
        for t_key in tier_keys:
            old_amort = old_line.tier_amortized_per_board.get(t_key)
            new_amort = new_line.tier_amortized_per_board.get(t_key)
            old_outlay = old_line.tier_cash_outlay.get(t_key)
            new_outlay = new_line.tier_cash_outlay.get(t_key)
            old_alloc = old_line.tier_allocations.get(t_key)
            new_alloc = new_line.tier_allocations.get(t_key)
            old_alloc_sig = (
                (old_alloc.currency.upper(), old_alloc.unit_price, old_alloc.total_outlay)
                if old_alloc is not None
                else None
            )
            new_alloc_sig = (
                (new_alloc.currency.upper(), new_alloc.unit_price, new_alloc.total_outlay)
                if new_alloc is not None
                else None
            )
            if old_amort != new_amort or old_outlay != new_outlay or old_alloc_sig != new_alloc_sig:
                old_val: dict[str, Any] = {
                    "amortized_per_board": (str(old_amort) if old_amort is not None else None),
                    "cash_outlay": str(old_outlay) if old_outlay is not None else None,
                }
                new_val: dict[str, Any] = {
                    "amortized_per_board": (str(new_amort) if new_amort is not None else None),
                    "cash_outlay": str(new_outlay) if new_outlay is not None else None,
                }
                if old_alloc_sig != new_alloc_sig:
                    old_val["allocation"] = (
                        {
                            "currency": old_alloc_sig[0],
                            "unit_price": str(old_alloc_sig[1]),
                            "total_outlay": str(old_alloc_sig[2]),
                        }
                        if old_alloc_sig is not None
                        else None
                    )
                    new_val["allocation"] = (
                        {
                            "currency": new_alloc_sig[0],
                            "unit_price": str(new_alloc_sig[1]),
                            "total_outlay": str(new_alloc_sig[2]),
                        }
                        if new_alloc_sig is not None
                        else None
                    )
                    summary = (
                        f"Allocation price changed on {line_id} @ qty={t_key}: "
                        f"{old_alloc_sig} -> {new_alloc_sig} "
                        f"(totals: amortized {old_amort} -> {new_amort}, "
                        f"outlay {old_outlay} -> {new_outlay})."
                    )
                else:
                    summary = (
                        f"Price changed on {line_id} @ qty={t_key}: "
                        f"amortized {old_amort} -> {new_amort}, "
                        f"outlay {old_outlay} -> {new_outlay}."
                    )
                entries.append(
                    BomLockDiffEntry(
                        line_id=line_id,
                        kind="price_changed",
                        field=f"tier:{t_key}",
                        old_value=old_val,
                        new_value=new_val,
                        breaking=False,
                        summary=summary,
                    )
                )
            elif old_alloc is not None or new_alloc is not None:
                old_id_sig = (
                    (
                        old_alloc.provider.lower(),
                        old_alloc.distributor_sku,
                        old_alloc.mpn,
                        old_alloc.packaging_type.value,
                        old_alloc.used_alternate,
                    )
                    if old_alloc is not None
                    else None
                )
                new_id_sig = (
                    (
                        new_alloc.provider.lower(),
                        new_alloc.distributor_sku,
                        new_alloc.mpn,
                        new_alloc.packaging_type.value,
                        new_alloc.used_alternate,
                    )
                    if new_alloc is not None
                    else None
                )
                if old_id_sig != new_id_sig:
                    entries.append(
                        BomLockDiffEntry(
                            line_id=line_id,
                            kind="allocation_changed",
                            field=f"tier:{t_key}",
                            old_value=(
                                {
                                    "provider": old_id_sig[0],
                                    "distributor_sku": old_id_sig[1],
                                    "mpn": old_id_sig[2],
                                    "packaging_type": old_id_sig[3],
                                    "used_alternate": old_id_sig[4],
                                }
                                if old_id_sig is not None
                                else None
                            ),
                            new_value=(
                                {
                                    "provider": new_id_sig[0],
                                    "distributor_sku": new_id_sig[1],
                                    "mpn": new_id_sig[2],
                                    "packaging_type": new_id_sig[3],
                                    "used_alternate": new_id_sig[4],
                                }
                                if new_id_sig is not None
                                else None
                            ),
                            breaking=False,
                            summary=(
                                f"Allocation changed on {line_id} @ qty={t_key}: "
                                f"{old_id_sig} -> {new_id_sig}."
                            ),
                        )
                    )

        if old_line.verdict != new_line.verdict:
            verdict_downgrade = (
                _VERDICT_SEVERITY_RANK[new_line.verdict] > _VERDICT_SEVERITY_RANK[old_line.verdict]
            )
            entries.append(
                BomLockDiffEntry(
                    line_id=line_id,
                    kind="verdict_changed",
                    field="verdict",
                    old_value=old_line.verdict.value,
                    new_value=new_line.verdict.value,
                    breaking=verdict_downgrade,
                    summary=(
                        f"Verdict changed on {line_id}: "
                        f"{old_line.verdict.value} -> {new_line.verdict.value}."
                    ),
                )
            )

        old_flags = sorted(set(old_line.risk_flags))
        new_flags = sorted(set(new_line.risk_flags))
        if old_flags != new_flags:
            added_flags = sorted(set(new_flags) - set(old_flags))
            removed_flags = sorted(set(old_flags) - set(new_flags))
            has_new_error_flag = any(f in _ERROR_RISK_FLAGS for f in added_flags)
            entries.append(
                BomLockDiffEntry(
                    line_id=line_id,
                    kind="risk_flags_changed",
                    field="risk_flags",
                    old_value=old_flags,
                    new_value=new_flags,
                    breaking=has_new_error_flag,
                    summary=(f"Risk flags changed on {line_id}: +{added_flags} -{removed_flags}."),
                )
            )

        if old_line.active_claims_sha256 != new_line.active_claims_sha256:
            entries.append(
                BomLockDiffEntry(
                    line_id=line_id,
                    kind="claim_hash_changed",
                    field="active_claims_sha256",
                    old_value=old_line.active_claims_sha256,
                    new_value=new_line.active_claims_sha256,
                    breaking=False,
                    summary=f"Active spec claims hash changed on {line_id}.",
                )
            )

        if old_line.pinmap_content_hash != new_line.pinmap_content_hash:
            entries.append(
                BomLockDiffEntry(
                    line_id=line_id,
                    kind="pinmap_hash_changed",
                    field="pinmap_content_hash",
                    old_value=old_line.pinmap_content_hash,
                    new_value=new_line.pinmap_content_hash,
                    breaking=True,
                    summary=f"PinMap content hash changed on {line_id}.",
                )
            )

        if old_line.openness_class != new_line.openness_class:
            openness_downgrade = (
                _OPENNESS_SEVERITY_RANK[new_line.openness_class]
                > _OPENNESS_SEVERITY_RANK[old_line.openness_class]
            )
            entries.append(
                BomLockDiffEntry(
                    line_id=line_id,
                    kind="openness_changed",
                    field="openness_class",
                    old_value=old_line.openness_class.value,
                    new_value=new_line.openness_class.value,
                    breaking=openness_downgrade,
                    summary=(
                        f"Openness changed on {line_id}: "
                        f"{old_line.openness_class.value} -> {new_line.openness_class.value}."
                    ),
                )
            )

        if old_line.lifecycle_status != new_line.lifecycle_status:
            lifecycle_breaking = new_line.lifecycle_status in _BREAKING_LIFECYCLE_STATES
            entries.append(
                BomLockDiffEntry(
                    line_id=line_id,
                    kind="lifecycle_changed",
                    field="lifecycle_status",
                    old_value=old_line.lifecycle_status.value,
                    new_value=new_line.lifecycle_status.value,
                    breaking=lifecycle_breaking,
                    summary=(
                        f"Lifecycle changed on {line_id}: "
                        f"{old_line.lifecycle_status.value} -> {new_line.lifecycle_status.value}."
                    ),
                )
            )

    all_total_tiers = sorted(
        set(old.tier_totals_amortized)
        | set(new.tier_totals_amortized)
        | set(old.tier_totals_outlay)
        | set(new.tier_totals_outlay),
        key=_tier_sort_key,
    )
    total_deltas_amortized: dict[str, Decimal] = {}
    total_deltas_outlay: dict[str, Decimal] = {}
    for t_key in all_total_tiers:
        total_deltas_amortized[t_key] = new.tier_totals_amortized.get(
            t_key, Decimal("0")
        ) - old.tier_totals_amortized.get(t_key, Decimal("0"))
        total_deltas_outlay[t_key] = new.tier_totals_outlay.get(
            t_key, Decimal("0")
        ) - old.tier_totals_outlay.get(t_key, Decimal("0"))

    has_changes = (
        bool(entries)
        or any(delta != Decimal("0") for delta in total_deltas_amortized.values())
        or any(delta != Decimal("0") for delta in total_deltas_outlay.values())
    )
    has_breaking_changes = any(entry.breaking for entry in entries)

    return BomLockDiffReport(
        old_locked_at=old.locked_at,
        new_locked_at=new.locked_at,
        has_changes=has_changes,
        has_breaking_changes=has_breaking_changes,
        total_deltas_amortized=total_deltas_amortized,
        total_deltas_outlay=total_deltas_outlay,
        entries=entries,
    )


__all__ = [
    "build_bom_lockfile",
    "compute_active_claims_sha256",
    "compute_file_sha256",
    "diff_bom_lockfiles",
    "load_bom_lockfile",
    "write_bom_lockfile",
]
