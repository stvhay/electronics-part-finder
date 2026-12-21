"""Layer-C behavioral curves, vendor CSV importers, sim models, and MLCC DC-bias fallback."""

from __future__ import annotations

import bisect
import csv
import hashlib
import io
import math
import re
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

import orjson
from pydantic import Field, field_validator, model_validator

from epf.core.blobs import BlobStore, validate_sha256
from epf.core.db import Database
from epf.core.models import (
    EpfModel,
    Scope,
    SourceTier,
    new_id,
    utc_now,
)
from epf.core.units import (
    ParsedQuantity,
    UnitParseError,
    canonical_conditions_json,
    canonicalize_manufacturer,
    derive_base_electrical_key,
    normalize_conditions,
    normalize_mpn,
    normalize_unit_text,
    parse_quantity,
)


class CurveError(ValueError):
    """Raised on behavioral curve validation, CSV import, model link, or NDA isolation errors."""


class CurveType(StrEnum):
    """Canonical Layer-C behavioral / derating curve types."""

    DC_BIAS_CAP_VS_V = "dc_bias_cap_vs_v"
    INDUCTOR_L_VS_I = "inductor_l_vs_i"
    EFFICIENCY_VS_IOUT = "efficiency_vs_iout"
    PSRR_VS_FREQ = "psrr_vs_freq"
    CUSTOM = "custom"


class InterpolationMode(StrEnum):
    """Deterministic interpolation mode for evaluating a behavioral curve."""

    LINEAR = "linear"
    LOG_X = "log_x"


class SimulationModelType(StrEnum):
    """Supported Layer-C simulation model artifact types."""

    SPICE = "spice"
    IBIS = "ibis"
    S2P = "s2p"
    S4P = "s4p"
    TOUCHSTONE = "touchstone"
    OTHER = "other"


class CurveCsvFormat(StrEnum):
    """Supported vendor and generic CSV import formats."""

    AUTO = "auto"
    MURATA = "murata"
    TDK = "tdk"
    KEMET = "kemet"
    GENERIC = "generic"


# Default axes, canonical SI units, expected dimensions, and interpolation mode per curve type.
CURVE_TYPE_DEFAULTS: dict[CurveType, tuple[str, str, str, str, str, str, InterpolationMode]] = {
    # curve_type: (x_key, x_unit, x_dim, y_key, y_unit, y_dim, interp_mode)
    CurveType.DC_BIAS_CAP_VS_V: (
        "vdc_v",
        "V",
        "voltage",
        "capacitance_eff_f",
        "F",
        "capacitance",
        InterpolationMode.LINEAR,
    ),
    CurveType.INDUCTOR_L_VS_I: (
        "i_dc_a",
        "A",
        "current",
        "inductance_h",
        "H",
        "inductance",
        InterpolationMode.LINEAR,
    ),
    CurveType.EFFICIENCY_VS_IOUT: (
        "i_out_a",
        "A",
        "current",
        "efficiency_pct",
        "pct",
        "ratio",
        InterpolationMode.LINEAR,
    ),
    CurveType.PSRR_VS_FREQ: (
        "freq_hz",
        "Hz",
        "frequency",
        "psrr_db",
        "dB",
        "ratio_db",
        InterpolationMode.LOG_X,
    ),
    CurveType.CUSTOM: (
        "x",
        "",
        "",
        "y",
        "",
        "",
        InterpolationMode.LINEAR,
    ),
}

_MODEL_MEDIA_TYPES: dict[SimulationModelType, str] = {
    SimulationModelType.SPICE: "text/plain",
    SimulationModelType.IBIS: "text/plain",
    SimulationModelType.S2P: "text/plain",
    SimulationModelType.S4P: "text/plain",
    SimulationModelType.TOUCHSTONE: "text/plain",
    SimulationModelType.OTHER: "application/octet-stream",
}


def _dumps(obj: Any) -> str:
    return orjson.dumps(obj, option=orjson.OPT_SORT_KEYS).decode("utf-8")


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


def _has_table(db: Database, table_name: str) -> bool:
    row = db.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def normalize_package_code(package_code: str | None) -> str:
    """Return normalized uppercase package code, or ``''`` when unknown/neutral."""
    if package_code is None:
        return ""
    return package_code.strip().upper()


def package_matches_candidate(
    item_package_code: str | None,
    candidate_package_code: str | None,
) -> bool:
    """Return True iff a curve/claim's package scope applies to a candidate.

    Package-neutral items (empty/None ``item_package_code``) apply to any candidate.
    Package-specific items require ``candidate_package_code`` to be known (non-empty)
    and equal after normalization.
    """
    item_pkg = normalize_package_code(item_package_code)
    if not item_pkg:
        return True
    cand_pkg = normalize_package_code(candidate_package_code)
    return bool(cand_pkg) and item_pkg == cand_pkg


def validate_canonical_curve_axes(
    curve_type: CurveType,
    x_key: str,
    x_unit: str,
    y_key: str,
    y_unit: str,
) -> None:
    """Enforce canonical ``(x_key, x_unit, y_key, y_unit)`` for built-in ``CurveType`` values."""
    if curve_type == CurveType.CUSTOM:
        return
    exp_x_key, exp_x_unit, _x_dim, exp_y_key, exp_y_unit, _y_dim, _mode = CURVE_TYPE_DEFAULTS[
        curve_type
    ]
    if x_key != exp_x_key:
        raise ValueError(
            f"Curve type {curve_type.value!r} requires canonical x_key={exp_x_key!r}, "
            f"got {x_key!r}."
        )
    if x_unit != exp_x_unit:
        raise ValueError(
            f"Curve type {curve_type.value!r} requires canonical x_unit={exp_x_unit!r}, "
            f"got {x_unit!r}."
        )
    if y_key != exp_y_key:
        raise ValueError(
            f"Curve type {curve_type.value!r} requires canonical y_key={exp_y_key!r}, "
            f"got {y_key!r}."
        )
    if y_unit != exp_y_unit:
        raise ValueError(
            f"Curve type {curve_type.value!r} requires canonical y_unit={exp_y_unit!r}, "
            f"got {y_unit!r}."
        )


def _coerce_finite_float(value: Any, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number, got {value!r}")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    return 0.0 if fval == 0.0 else fval


def _normalize_points(
    points: Sequence[CurvePoint],
    *,
    curve_type: CurveType,
) -> list[CurvePoint]:
    """Sort points by x, average duplicate x values deterministically, and validate domain."""
    if len(points) < 2:
        raise ValueError(f"A behavioral curve requires at least 2 points; got {len(points)}.")

    sorted_pts = sorted(points, key=lambda p: p.x)
    if curve_type == CurveType.PSRR_VS_FREQ:
        for pt in sorted_pts:
            if pt.x <= 0.0:
                raise ValueError(
                    f"Curve type 'psrr_vs_freq' requires strictly positive frequency x > 0; "
                    f"got {pt.x!r}."
                )

    merged: list[CurvePoint] = []
    idx = 0
    total = len(sorted_pts)
    while idx < total:
        x_val = sorted_pts[idx].x
        y_sum = sorted_pts[idx].y
        count = 1
        while idx + count < total and sorted_pts[idx + count].x == x_val:
            y_sum += sorted_pts[idx + count].y
            count += 1
        merged.append(CurvePoint(x=x_val, y=y_sum / count))
        idx += count

    if len(merged) < 2:
        raise ValueError(
            "A behavioral curve requires at least 2 distinct x values after deduplication."
        )
    return merged


class CurvePoint(EpfModel):
    """Single finite (x, y) sample point in canonical SI units."""

    x: float
    y: float

    @field_validator("x", "y", mode="before")
    @classmethod
    def _validate_finite(cls, value: Any, info: Any) -> float:
        return _coerce_finite_float(value, field_name=str(info.field_name))


class BehavioralCurve(EpfModel):
    """Multi-point behavioral / derating curve persisted in ``behavioral_curves``."""

    curve_id: str = Field(default_factory=new_id)
    scope: Scope = Scope.GLOBAL
    base_electrical_key: str = Field(min_length=1)
    package_code: str = ""
    curve_type: CurveType
    x_key: str = Field(min_length=1)
    x_unit: str = ""
    y_key: str = Field(min_length=1)
    y_unit: str = ""
    conditions_json: dict[str, Any] = Field(default_factory=dict)
    points: list[CurvePoint]
    source_tier: SourceTier = SourceTier.MANUFACTURER_STRUCTURED
    source_vendor: str | None = None
    source_blob_sha256: str | None = None
    metadata_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @field_validator("source_blob_sha256")
    @classmethod
    def _validate_blob_sha(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return validate_sha256(value)

    @model_validator(mode="after")
    def _normalize_and_validate(self) -> BehavioralCurve:
        validate_canonical_curve_axes(
            self.curve_type,
            self.x_key,
            self.x_unit,
            self.y_key,
            self.y_unit,
        )
        self.points = _normalize_points(self.points, curve_type=self.curve_type)
        self.conditions_json = normalize_conditions(self.conditions_json)
        return self

    @property
    def interpolation_mode(self) -> InterpolationMode:
        return CURVE_TYPE_DEFAULTS[self.curve_type][6]

    @property
    def domain_min(self) -> float:
        return self.points[0].x

    @property
    def domain_max(self) -> float:
        return self.points[-1].x


class CurveEvaluationResult(EpfModel):
    """Deterministic interpolation result from evaluating a ``BehavioralCurve`` at ``x_value``."""

    value: float
    unit: str
    x_value: float
    curve_id: str
    source_tier: SourceTier
    extrapolated: bool = False
    domain_min: float
    domain_max: float
    interpolation_mode: InterpolationMode
    uncertainty_low: float | None = None
    uncertainty_high: float | None = None


class SimulationModelLink(EpfModel):
    """Content-addressed SPICE/IBIS/S2P/S4P/Touchstone simulation model record."""

    model_id: str = Field(default_factory=new_id)
    scope: Scope = Scope.GLOBAL
    base_electrical_key: str = Field(min_length=1)
    package_code: str = ""
    model_type: SimulationModelType
    blob_sha256: str
    filename: str | None = None
    source_url: str | None = None
    source_tier: SourceTier = SourceTier.MANUFACTURER_STRUCTURED
    conditions_json: dict[str, Any] = Field(default_factory=dict)
    metadata_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)

    @field_validator("blob_sha256")
    @classmethod
    def _validate_sha(cls, value: str) -> str:
        return validate_sha256(value)

    @model_validator(mode="after")
    def _norm_conds(self) -> SimulationModelLink:
        self.conditions_json = normalize_conditions(self.conditions_json)
        return self


class MlccAnalyticalEstimate(EpfModel):
    """Explicitly tagged analytical MLCC DC-bias derating fallback with uncertainty bounds."""

    nominal_cap_f: float
    estimated_eff_cap_f: float
    low_f: float
    high_f: float
    derating_ratio: float
    source_tier: SourceTier = SourceTier.ANALYTICAL_ESTIMATE
    assumptions: dict[str, Any] = Field(default_factory=dict)
    uncertainty_note: str


# ---------------------------------------------------------------------------
# Deterministic interpolation
# ---------------------------------------------------------------------------


def evaluate_curve(curve: BehavioralCurve, x_value: float) -> CurveEvaluationResult:
    """Evaluate ``curve`` at ``x_value`` using deterministic linear or log-x interpolation.

    Points outside ``[domain_min, domain_max]`` set ``extrapolated=True`` and return the
    nearest boundary y-value without silently certifying out-of-domain compliance.
    """
    try:
        validate_canonical_curve_axes(
            curve.curve_type,
            curve.x_key,
            curve.x_unit,
            curve.y_key,
            curve.y_unit,
        )
    except ValueError as exc:
        raise CurveError(str(exc)) from exc
    x = _coerce_finite_float(x_value, field_name="x_value")
    pts = _normalize_points(curve.points, curve_type=curve.curve_type)
    mode = curve.interpolation_mode

    if mode == InterpolationMode.LOG_X and x <= 0.0:
        raise CurveError(
            f"Log-x interpolation for {curve.curve_type.value!r} requires x_value > 0; got {x!r}."
        )

    domain_min = pts[0].x
    domain_max = pts[-1].x

    if x < domain_min:
        return CurveEvaluationResult(
            value=pts[0].y,
            unit=curve.y_unit,
            x_value=x,
            curve_id=curve.curve_id,
            source_tier=curve.source_tier,
            extrapolated=True,
            domain_min=domain_min,
            domain_max=domain_max,
            interpolation_mode=mode,
        )

    if x > domain_max:
        return CurveEvaluationResult(
            value=pts[-1].y,
            unit=curve.y_unit,
            x_value=x,
            curve_id=curve.curve_id,
            source_tier=curve.source_tier,
            extrapolated=True,
            domain_min=domain_min,
            domain_max=domain_max,
            interpolation_mode=mode,
        )

    xs = [p.x for p in pts]
    pos = bisect.bisect_left(xs, x)
    if pos < len(pts) and pts[pos].x == x:
        return CurveEvaluationResult(
            value=pts[pos].y,
            unit=curve.y_unit,
            x_value=x,
            curve_id=curve.curve_id,
            source_tier=curve.source_tier,
            extrapolated=False,
            domain_min=domain_min,
            domain_max=domain_max,
            interpolation_mode=mode,
        )

    lo = pts[pos - 1]
    hi = pts[pos]
    if mode == InterpolationMode.LOG_X:
        log_x0 = math.log10(lo.x)
        log_x1 = math.log10(hi.x)
        t = (math.log10(x) - log_x0) / (log_x1 - log_x0)
    else:
        t = (x - lo.x) / (hi.x - lo.x)

    val = lo.y + t * (hi.y - lo.y)
    return CurveEvaluationResult(
        value=val,
        unit=curve.y_unit,
        x_value=x,
        curve_id=curve.curve_id,
        source_tier=curve.source_tier,
        extrapolated=False,
        domain_min=domain_min,
        domain_max=domain_max,
        interpolation_mode=mode,
    )


# ---------------------------------------------------------------------------
# NDA / Scope Isolation Guards
# ---------------------------------------------------------------------------


def _assert_no_nda_leak_for_global_write(
    *,
    base_electrical_key: str,
    label: str,
    payload: Any,
    project_db: Database | None,
    project_blobs: BlobStore | None,
    global_blobs: BlobStore | None,
) -> None:
    """Block any attempt to write project-owned targets, private paths, or NDA digests globally."""
    from epf.bom.models import contains_private_path
    from epf.silicon_truth.service import (
        contains_project_only_digest,
        is_target_project_owned,
    )

    if is_target_project_owned(base_electrical_key, project_db=project_db):
        raise CurveError(
            f"Refusing to write global {label} for project-scoped/NDA target "
            f"{base_electrical_key!r}; use scope='project' or promote explicitly via "
            "'epf part promote --confirm-public'."
        )
    seen: set[int] = set()
    stack: list[Any] = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            if contains_private_path(node):
                raise CurveError(f"Refusing to write global {label} containing a private/NDA path.")
            if contains_project_only_digest(
                node,
                project_db=project_db,
                project_blobs=project_blobs,
                global_blobs=global_blobs,
            ):
                raise CurveError(
                    f"Refusing to write global {label} referencing a project-local NDA blob."
                )
        elif isinstance(node, dict):
            nid = id(node)
            if nid in seen:
                continue
            seen.add(nid)
            for k, v in node.items():
                stack.append(k)
                stack.append(v)
        elif isinstance(node, (list, tuple)):
            nid = id(node)
            if nid in seen:
                continue
            seen.add(nid)
            stack.extend(node)


# ---------------------------------------------------------------------------
# SQLite Store Helpers (Project-Over-Global Overlay)
# ---------------------------------------------------------------------------


def _row_to_curve(row: sqlite3.Row) -> BehavioralCurve:
    raw_pts = orjson.loads(row["points_json"])
    points = [CurvePoint(x=float(item["x"]), y=float(item["y"])) for item in raw_pts]
    return BehavioralCurve(
        curve_id=str(row["curve_id"]),
        scope=Scope(row["scope"]),
        base_electrical_key=str(row["base_electrical_key"]),
        package_code=str(row["package_code"] or ""),
        curve_type=CurveType(row["curve_type"]),
        x_key=str(row["x_key"]),
        x_unit=str(row["x_unit"] or ""),
        y_key=str(row["y_key"]),
        y_unit=str(row["y_unit"] or ""),
        conditions_json=dict(orjson.loads(row["conditions_json"])),
        points=points,
        source_tier=SourceTier(row["source_tier"]),
        source_vendor=row["source_vendor"],
        source_blob_sha256=row["source_blob_sha256"],
        metadata_json=dict(orjson.loads(row["metadata_json"])),
        created_at=datetime.fromisoformat(str(row["created_at"])),
        updated_at=datetime.fromisoformat(str(row["updated_at"])),
    )


def _row_to_sim_model(row: sqlite3.Row) -> SimulationModelLink:
    return SimulationModelLink(
        model_id=str(row["model_id"]),
        scope=Scope(row["scope"]),
        base_electrical_key=str(row["base_electrical_key"]),
        package_code=str(row["package_code"] or ""),
        model_type=SimulationModelType(row["model_type"]),
        blob_sha256=str(row["blob_sha256"]),
        filename=row["filename"],
        source_url=row["source_url"],
        source_tier=SourceTier(row["source_tier"]),
        conditions_json=dict(orjson.loads(row["conditions_json"])),
        metadata_json=dict(orjson.loads(row["metadata_json"])),
        created_at=datetime.fromisoformat(str(row["created_at"])),
    )


def upsert_curve(
    db: Database,
    curve: BehavioralCurve,
    *,
    project_db: Database | None = None,
    project_blobs: BlobStore | None = None,
    global_blobs: BlobStore | None = None,
) -> BehavioralCurve:
    """Persist a ``BehavioralCurve`` in ``db`` with strict NDA isolation checks for global scope."""
    if curve.scope == Scope.GLOBAL:
        _assert_no_nda_leak_for_global_write(
            base_electrical_key=curve.base_electrical_key,
            label="BehavioralCurve",
            payload=curve.model_dump(mode="json"),
            project_db=project_db,
            project_blobs=project_blobs,
            global_blobs=global_blobs,
        )

    now = utc_now()
    points_payload = [{"x": p.x, "y": p.y} for p in curve.points]
    cond_str = canonical_conditions_json(curve.conditions_json)

    with _tx(db) as conn:
        row = conn.execute(
            """
            INSERT INTO behavioral_curves (
                curve_id, scope, base_electrical_key, package_code, curve_type,
                x_key, x_unit, y_key, y_unit, conditions_json, points_json,
                source_tier, source_vendor, source_blob_sha256, metadata_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(curve_id) DO UPDATE SET
                scope = excluded.scope,
                base_electrical_key = excluded.base_electrical_key,
                package_code = excluded.package_code,
                curve_type = excluded.curve_type,
                x_key = excluded.x_key,
                x_unit = excluded.x_unit,
                y_key = excluded.y_key,
                y_unit = excluded.y_unit,
                conditions_json = excluded.conditions_json,
                points_json = excluded.points_json,
                source_tier = excluded.source_tier,
                source_vendor = excluded.source_vendor,
                source_blob_sha256 = excluded.source_blob_sha256,
                metadata_json = excluded.metadata_json,
                updated_at = excluded.updated_at
            RETURNING curve_id, created_at
            """,
            (
                curve.curve_id,
                curve.scope.value,
                curve.base_electrical_key,
                curve.package_code,
                curve.curve_type.value,
                curve.x_key,
                curve.x_unit,
                curve.y_key,
                curve.y_unit,
                cond_str,
                _dumps(points_payload),
                curve.source_tier.value,
                curve.source_vendor,
                curve.source_blob_sha256,
                _dumps(curve.metadata_json),
                curve.created_at.isoformat(),
                now.isoformat(),
            ),
        ).fetchone()
        assert row is not None
        persisted_id = str(row["curve_id"])
        persisted_created = datetime.fromisoformat(str(row["created_at"]))

    return curve.model_copy(
        update={"curve_id": persisted_id, "created_at": persisted_created, "updated_at": now}
    )


def get_curve(
    db: Database | None,
    curve_id: str,
    *,
    project_db: Database | None = None,
    scope: Scope | None = None,
) -> BehavioralCurve | None:
    """Retrieve a ``BehavioralCurve`` by ``curve_id`` with strict project-over-global precedence."""
    cid = curve_id.strip()
    if not cid:
        return None

    def _query_one(target: Database, expected_scope: Scope | None) -> BehavioralCurve | None:
        if not _has_table(target, "behavioral_curves"):
            return None
        if expected_scope is not None:
            row = target.connection.execute(
                "SELECT * FROM behavioral_curves WHERE curve_id = ? AND scope = ?",
                (cid, expected_scope.value),
            ).fetchone()
        else:
            row = target.connection.execute(
                "SELECT * FROM behavioral_curves WHERE curve_id = ?",
                (cid,),
            ).fetchone()
        return _row_to_curve(row) if row is not None else None

    if scope == Scope.PROJECT:
        proj_target = project_db if project_db is not None else db
        return _query_one(proj_target, Scope.PROJECT) if proj_target is not None else None

    if scope == Scope.GLOBAL:
        return _query_one(db, Scope.GLOBAL) if db is not None else None

    if project_db is not None:
        hit = _query_one(project_db, None)
        if hit is not None:
            return hit
    if db is not None:
        return _query_one(db, None)
    return None


def _query_curves_single_db(
    db: Database,
    base_electrical_key: str,
    *,
    curve_type: CurveType | None = None,
    package_code: str | None = None,
    include_empty_package: bool = True,
    scope: Scope | None = None,
) -> list[BehavioralCurve]:
    if not _has_table(db, "behavioral_curves"):
        return []
    clauses = ["base_electrical_key = ?"]
    params: list[Any] = [base_electrical_key]
    if scope is not None:
        clauses.append("scope = ?")
        params.append(scope.value)
    if curve_type is not None:
        clauses.append("curve_type = ?")
        params.append(curve_type.value)
    if package_code is not None:
        pkg = package_code.strip()
        if pkg:
            if include_empty_package:
                clauses.append("(UPPER(package_code) = UPPER(?) OR package_code = '')")
                params.append(pkg)
            else:
                clauses.append("UPPER(package_code) = UPPER(?)")
                params.append(pkg)
    sql = f"SELECT * FROM behavioral_curves WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC"
    rows = db.connection.execute(sql, params).fetchall()
    return [_row_to_curve(r) for r in rows]


def list_curves(
    db: Database | None,
    base_electrical_key: str,
    *,
    project_db: Database | None = None,
    curve_type: CurveType | str | None = None,
    package_code: str | None = None,
    include_empty_package: bool = True,
    scope: Scope | None = None,
) -> list[BehavioralCurve]:
    """List ``BehavioralCurve`` records with strict project-over-global overlay precedence."""
    ct: CurveType | None = None
    if curve_type is not None:
        ct = curve_type if isinstance(curve_type, CurveType) else CurveType(curve_type.strip())

    results: list[BehavioralCurve] = []
    seen_ids: set[str] = set()
    # Natural-key overlay set: project curves shadow identical global (pkg, type, conds) curves.
    project_overlay_keys: set[tuple[str, str, str]] = set()

    if scope != Scope.GLOBAL:
        proj_target = (
            project_db if project_db is not None else (db if scope == Scope.PROJECT else None)
        )
        if proj_target is not None:
            proj_curves = _query_curves_single_db(
                proj_target,
                base_electrical_key,
                curve_type=ct,
                package_code=package_code,
                include_empty_package=include_empty_package,
                scope=Scope.PROJECT if scope == Scope.PROJECT else None,
            )
            for c in proj_curves:
                if c.curve_id not in seen_ids:
                    seen_ids.add(c.curve_id)
                    results.append(c)
                    project_overlay_keys.add(
                        (
                            c.package_code.upper(),
                            c.curve_type.value,
                            canonical_conditions_json(c.conditions_json),
                        )
                    )

    if scope != Scope.PROJECT and db is not None:
        glob_curves = _query_curves_single_db(
            db,
            base_electrical_key,
            curve_type=ct,
            package_code=package_code,
            include_empty_package=include_empty_package,
            scope=Scope.GLOBAL if scope == Scope.GLOBAL else None,
        )
        for c in glob_curves:
            if c.curve_id in seen_ids:
                continue
            nat_key = (
                c.package_code.upper(),
                c.curve_type.value,
                canonical_conditions_json(c.conditions_json),
            )
            if nat_key in project_overlay_keys:
                continue
            seen_ids.add(c.curve_id)
            results.append(c)

    target_pkg = (package_code or "").strip().upper()
    results.sort(
        key=lambda c: (
            0 if c.scope == Scope.PROJECT else 1,
            0 if (target_pkg and c.package_code.upper() == target_pkg) else 1,
            c.source_tier.rank,
            -c.updated_at.timestamp(),
            c.curve_id,
        )
    )
    return results


def link_simulation_model(
    db: Database,
    blobs: BlobStore,
    base_electrical_key: str,
    model_type: SimulationModelType | str,
    file_path: Path,
    *,
    package_code: str = "",
    source_url: str | None = None,
    source_tier: SourceTier = SourceTier.MANUFACTURER_STRUCTURED,
    conditions_json: dict[str, Any] | None = None,
    metadata_json: dict[str, Any] | None = None,
    scope: Scope = Scope.GLOBAL,
    project_db: Database | None = None,
    project_blobs: BlobStore | None = None,
    global_blobs: BlobStore | None = None,
) -> SimulationModelLink:
    """Store a SPICE/IBIS/S2P/S4P/Touchstone model file in ``blobs`` and link it in ``db``."""
    mtype = (
        model_type
        if isinstance(model_type, SimulationModelType)
        else SimulationModelType(model_type.strip().lower())
    )
    if not file_path.is_file():
        raise CurveError(f"Simulation model file does not exist: {file_path}")

    raw_bytes = file_path.read_bytes()
    if not raw_bytes or not raw_bytes.strip():
        raise CurveError(f"Simulation model file is empty: {file_path.name}")
    raw_sha256 = hashlib.sha256(raw_bytes).hexdigest()

    # Lightweight structural validation for text-based model formats.
    if mtype in (
        SimulationModelType.SPICE,
        SimulationModelType.IBIS,
        SimulationModelType.S2P,
        SimulationModelType.S4P,
        SimulationModelType.TOUCHSTONE,
    ):
        try:
            text_preview = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            text_preview = raw_bytes.decode("latin-1")
        if mtype in (
            SimulationModelType.S2P,
            SimulationModelType.S4P,
            SimulationModelType.TOUCHSTONE,
        ) and not any(line.lstrip().startswith("#") for line in text_preview.splitlines()):
            raise CurveError(
                f"Invalid Touchstone file {file_path.name!r}: missing '#' option line."
            )

    # Always scan decoded text (including 'other' binary/text models) for NDA leaks.
    scan_text = raw_bytes.decode("utf-8", errors="replace")

    clean_filename = file_path.name
    clean_url = source_url.strip() if source_url and source_url.strip() else None
    norm_conds = normalize_conditions(conditions_json)
    meta = dict(metadata_json) if metadata_json else {}

    if scope == Scope.GLOBAL:
        from epf.silicon_truth.service import is_digest_project_only

        eff_global_blobs = global_blobs if global_blobs is not None else blobs
        if is_digest_project_only(
            raw_sha256,
            project_db=project_db,
            project_blobs=project_blobs,
            global_blobs=eff_global_blobs,
        ):
            raise CurveError(
                f"Refusing to write global SimulationModelLink: file digest {raw_sha256} "
                "exists only in project-local/NDA storage."
            )
        _assert_no_nda_leak_for_global_write(
            base_electrical_key=base_electrical_key,
            label="SimulationModelLink",
            payload={
                "base_electrical_key": base_electrical_key,
                "package_code": package_code,
                "filename": clean_filename,
                "source_url": clean_url,
                "conditions_json": norm_conds,
                "metadata_json": meta,
                "content": scan_text,
            },
            project_db=project_db,
            project_blobs=project_blobs,
            global_blobs=eff_global_blobs,
        )

    blob_rec = blobs.put_bytes(raw_bytes)
    db.register_blob(
        sha256=blob_rec.sha256,
        size_bytes=blob_rec.size_bytes,
        rel_path=blob_rec.rel_path,
        media_type=_MODEL_MEDIA_TYPES[mtype],
        source_url=clean_url,
        scope=scope,
    )

    link = SimulationModelLink(
        scope=scope,
        base_electrical_key=base_electrical_key,
        package_code=package_code.strip(),
        model_type=mtype,
        blob_sha256=blob_rec.sha256,
        filename=clean_filename,
        source_url=clean_url,
        source_tier=source_tier,
        conditions_json=norm_conds,
        metadata_json=meta,
    )

    with _tx(db) as conn:
        row = conn.execute(
            """
            INSERT INTO simulation_models (
                model_id, scope, base_electrical_key, package_code, model_type,
                blob_sha256, filename, source_url, source_tier, conditions_json,
                metadata_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope, base_electrical_key, package_code, model_type, blob_sha256)
            DO UPDATE SET
                filename = excluded.filename,
                source_url = COALESCE(excluded.source_url, simulation_models.source_url),
                source_tier = excluded.source_tier,
                conditions_json = excluded.conditions_json,
                metadata_json = excluded.metadata_json
            RETURNING model_id, created_at
            """,
            (
                link.model_id,
                link.scope.value,
                link.base_electrical_key,
                link.package_code,
                link.model_type.value,
                link.blob_sha256,
                link.filename,
                link.source_url,
                link.source_tier.value,
                canonical_conditions_json(link.conditions_json),
                _dumps(link.metadata_json),
                link.created_at.isoformat(),
            ),
        ).fetchone()
        assert row is not None
        persisted_id = str(row["model_id"])
        persisted_created = datetime.fromisoformat(str(row["created_at"]))

    return link.model_copy(update={"model_id": persisted_id, "created_at": persisted_created})


def _query_sim_models_single_db(
    db: Database,
    base_electrical_key: str,
    *,
    model_type: SimulationModelType | None = None,
    package_code: str | None = None,
    include_empty_package: bool = True,
    scope: Scope | None = None,
) -> list[SimulationModelLink]:
    if not _has_table(db, "simulation_models"):
        return []
    clauses = ["base_electrical_key = ?"]
    params: list[Any] = [base_electrical_key]
    if scope is not None:
        clauses.append("scope = ?")
        params.append(scope.value)
    if model_type is not None:
        clauses.append("model_type = ?")
        params.append(model_type.value)
    if package_code is not None:
        pkg = package_code.strip()
        if pkg:
            if include_empty_package:
                clauses.append("(UPPER(package_code) = UPPER(?) OR package_code = '')")
                params.append(pkg)
            else:
                clauses.append("UPPER(package_code) = UPPER(?)")
                params.append(pkg)
    sql = f"SELECT * FROM simulation_models WHERE {' AND '.join(clauses)} ORDER BY created_at DESC"
    rows = db.connection.execute(sql, params).fetchall()
    return [_row_to_sim_model(r) for r in rows]


def list_simulation_models(
    db: Database | None,
    base_electrical_key: str,
    *,
    project_db: Database | None = None,
    model_type: SimulationModelType | str | None = None,
    package_code: str | None = None,
    include_empty_package: bool = True,
    scope: Scope | None = None,
) -> list[SimulationModelLink]:
    """List simulation model links with strict project-over-global overlay precedence."""
    mt: SimulationModelType | None = None
    if model_type is not None:
        mt = (
            model_type
            if isinstance(model_type, SimulationModelType)
            else SimulationModelType(model_type.strip().lower())
        )

    results: list[SimulationModelLink] = []
    seen_keys: set[tuple[str, str, str, str]] = set()

    if scope != Scope.GLOBAL:
        proj_target = (
            project_db if project_db is not None else (db if scope == Scope.PROJECT else None)
        )
        if proj_target is not None:
            for item in _query_sim_models_single_db(
                proj_target,
                base_electrical_key,
                model_type=mt,
                package_code=package_code,
                include_empty_package=include_empty_package,
                scope=Scope.PROJECT if scope == Scope.PROJECT else None,
            ):
                k = (
                    item.base_electrical_key,
                    item.package_code.upper(),
                    item.model_type.value,
                    item.blob_sha256,
                )
                if k not in seen_keys:
                    seen_keys.add(k)
                    results.append(item)

    if scope != Scope.PROJECT and db is not None:
        for item in _query_sim_models_single_db(
            db,
            base_electrical_key,
            model_type=mt,
            package_code=package_code,
            include_empty_package=include_empty_package,
            scope=Scope.GLOBAL if scope == Scope.GLOBAL else None,
        ):
            k = (
                item.base_electrical_key,
                item.package_code.upper(),
                item.model_type.value,
                item.blob_sha256,
            )
            if k not in seen_keys:
                seen_keys.add(k)
                results.append(item)

    results.sort(
        key=lambda m: (
            0 if m.scope == Scope.PROJECT else 1,
            m.source_tier.rank,
            m.model_type.value,
            m.filename or "",
        )
    )
    return results


# ---------------------------------------------------------------------------
# Vendor CSV Importers (Murata SimSurfing, TDK CCV, KEMET K-Sim, Generic SI)
# ---------------------------------------------------------------------------

_SQUARE_BRACKET_UNIT_RE = re.compile(r"\[([^\[\]]*)\]")
_PAREN_UNIT_RE = re.compile(r"\(([^\(\)]*)\)")
_NUMBER_PREFIX_RE = re.compile(r"^\s*[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_PCT_WORD_RE = re.compile(r"(?i)(?:(?<=\d)|(?<=\s)|^)pct\b")
_NONFINITE_TOKENS: frozenset[str] = frozenset(
    {
        "nan",
        "+nan",
        "-nan",
        "inf",
        "+inf",
        "-inf",
        "infinity",
        "+infinity",
        "-infinity",
    }
)
_RECOGNIZED_VENDOR_FORMATS: frozenset[CurveCsvFormat] = frozenset(
    {
        CurveCsvFormat.MURATA,
        CurveCsvFormat.TDK,
        CurveCsvFormat.KEMET,
    }
)
_AXIS_HEADER_HINTS: frozenset[str] = frozenset(
    {
        "bias",
        "voltage",
        "vdc",
        "cap",
        "capacitance",
        "change",
        "percent",
        "pct",
        "current",
        "idc",
        "i_dc",
        "iout",
        "i_out",
        "load",
        "induct",
        "inductance",
        "eff",
        "efficiency",
        "eta",
        "freq",
        "frequency",
        "psrr",
        "rej",
        "x",
        "y",
    }
)


def _normalize_pct_unit(unit: str | None) -> str | None:
    if unit is None:
        return None
    cleaned = normalize_unit_text(unit).strip()
    if cleaned.lower() == "pct":
        return "%"
    return cleaned


def _parse_quantity_compat(text: str, *, default_unit: str | None = None) -> ParsedQuantity:
    """Parse quantity treating ``pct`` identically to ``%``."""
    cleaned = normalize_unit_text(text).strip()
    if not cleaned:
        raise UnitParseError("Empty quantity string")
    if _PCT_WORD_RE.search(cleaned):
        cleaned = _PCT_WORD_RE.sub("%", cleaned)
    return parse_quantity(cleaned, default_unit=_normalize_pct_unit(default_unit))


def _is_nonfinite_token(cell: str) -> bool:
    cleaned = cell.strip().lower()
    if not cleaned:
        return False
    first = cleaned.split()[0]
    return first in _NONFINITE_TOKENS


def _validate_unit_token(token: str, *, context: str) -> str:
    cleaned = normalize_unit_text(token).strip()
    if not cleaned or _NUMBER_PREFIX_RE.match(cleaned) or _is_nonfinite_token(cleaned):
        raise CurveError(f"Unknown unit token {token!r} in {context}.")
    if cleaned == "%" or cleaned.lower() == "pct":
        return "%"
    try:
        qty = parse_quantity(f"1 {cleaned}")
    except UnitParseError as exc:
        raise CurveError(f"Unknown unit token {token!r} in {context}.") from exc
    if not qty.unit:
        raise CurveError(f"Unknown unit token {token!r} in {context}.")
    return cleaned


def _extract_header_unit(header_cell: str, *, row_num: int) -> str | None:
    """Extract and strictly validate an explicit unit token from header brackets."""
    text = normalize_unit_text(header_cell)
    sq_matches = _SQUARE_BRACKET_UNIT_RE.findall(text)
    if sq_matches:
        return _validate_unit_token(
            sq_matches[-1],
            context=f"CSV header {header_cell!r} (row {row_num})",
        )
    paren_matches = _PAREN_UNIT_RE.findall(text)
    if paren_matches:
        return _validate_unit_token(
            paren_matches[-1],
            context=f"CSV header {header_cell!r} (row {row_num})",
        )
    return None


def _is_pure_unit_token(cell: str) -> bool:
    """Return True if a cell is a bare unit token such as ``'V'``, ``'uF'``, ``'%'``, ``'dB'``."""
    token = normalize_unit_text(cell).strip("[]() ")
    if not token or _NUMBER_PREFIX_RE.match(token) or _is_nonfinite_token(token):
        return False
    if token == "%" or token.lower() == "pct":
        return True
    try:
        qty = parse_quantity(f"1 {token}")
    except UnitParseError:
        return False
    return bool(qty.unit)


def _is_numeric_cell(cell: str) -> bool:
    cleaned = normalize_unit_text(cell).strip()
    if not cleaned:
        return False
    if not _NUMBER_PREFIX_RE.match(cleaned):
        return False
    try:
        _parse_quantity_compat(cleaned)
    except UnitParseError:
        return False
    return True


def _looks_like_partial_unit_row(cells: list[str]) -> bool:
    """Return True if a row mixes valid unit tokens with unknown bare unit-like tokens."""
    non_empty = [c.strip() for c in cells if c.strip()]
    if len(non_empty) < 2:
        return False
    unit_flags = [_is_pure_unit_token(c) for c in non_empty]
    if not any(unit_flags) or all(unit_flags):
        return False
    for cell, is_u in zip(non_empty, unit_flags, strict=True):
        if is_u:
            continue
        if "[" in cell or "(" in cell or " " in cell:
            return False
        low = cell.lower()
        if any(hint in low for hint in _AXIS_HEADER_HINTS):
            return False
    return True


def _detect_csv_format(raw_text: str) -> CurveCsvFormat:
    """Auto-detect explicit vendor signatures (Murata, TDK, KEMET) or generic SI CSV."""
    lower_text = raw_text.lower()
    if "simsurfing" in lower_text or "murata" in lower_text:
        return CurveCsvFormat.MURATA
    if "tdk" in lower_text or "ccv" in lower_text:
        return CurveCsvFormat.TDK
    if "k-sim" in lower_text or "ksim" in lower_text or "kemet" in lower_text:
        return CurveCsvFormat.KEMET
    return CurveCsvFormat.GENERIC


def _detect_preamble_vendor(preamble_rows: list[tuple[int, list[str]]]) -> str | None:
    """Extract an explicit manufacturer declared in preamble title/comment/metadata lines."""
    for _row_num, row in preamble_rows:
        non_empty = [c.strip() for c in row if c.strip()]
        if not non_empty:
            continue
        if len(non_empty) == 1 and ":" in non_empty[0]:
            k_part, v_part = non_empty[0].lstrip("# ").split(":", 1)
            key = k_part.strip().lower()
            val = v_part.strip()
            if any(tok in key for tok in ("manufacturer", "vendor", "maker", "brand")) and val:
                return canonicalize_manufacturer(val)
        elif len(non_empty) >= 2:
            key = non_empty[0].lstrip("# ").strip().lower()
            val = non_empty[1].strip()
            if any(tok in key for tok in ("manufacturer", "vendor", "maker", "brand")) and val:
                return canonicalize_manufacturer(val)

        joined = " ".join(non_empty).lower()
        if "simsurfing" in joined or "murata" in joined:
            return "murata"
        if "tdk" in joined:
            return "tdk"
        if "k-sim" in joined or "ksim" in joined or "kemet" in joined:
            return "kemet"
    return None


def _is_preamble_metadata_row(cells: list[str]) -> bool:
    """Return True if a multi-column preamble row is a key-value metadata line, not a header."""
    non_empty = [c.strip() for c in cells if c.strip()]
    if len(non_empty) != 2:
        return False
    col0, col1 = non_empty
    if "[" in col0 or "(" in col0:
        return False
    key = col0.lstrip("# ").strip().lower()
    if any(
        tok in key
        for tok in (
            "part number",
            "part name",
            "mpn",
            "manufacturer",
            "vendor",
            "maker",
            "brand",
            "nominal cap",
            "rated cap",
            "capacitance nominal",
            "nominal ind",
            "rated volt",
            "series",
            "dielectric",
            "package",
            "case size",
            "tolerance",
            "date",
            "source",
            "title",
            "description",
            "note",
            "model",
            "ac voltage",
            "osc level",
            "test condition",
        )
    ):
        return True
    if "temp" in key:
        try:
            qty = _parse_quantity_compat(col1)
            return qty.dimension in ("temperature", "dimensionless")
        except UnitParseError:
            return False
    if "freq" in key:
        try:
            qty = _parse_quantity_compat(col1)
            return qty.dimension == "frequency"
        except UnitParseError:
            return False
    return False


def _extract_preamble_metadata(
    preamble_rows: list[tuple[int, list[str]]],
) -> tuple[float | None, dict[str, Any], dict[str, Any]]:
    """Extract optional nominal capacitance, conditions, and identity metadata from preamble."""
    nominal_cap_f: float | None = None
    conditions: dict[str, Any] = {}
    meta: dict[str, Any] = {}

    for _row_num, row in preamble_rows:
        non_empty = [c.strip() for c in row if c.strip()]
        if not non_empty:
            continue
        if len(non_empty) == 1 and ":" in non_empty[0]:
            k_part, v_part = non_empty[0].lstrip("# ").split(":", 1)
            key = k_part.strip().lower()
            val = v_part.strip()
        elif len(non_empty) >= 2:
            key = non_empty[0].lstrip("# ").strip().lower()
            val = non_empty[1].strip()
        else:
            continue

        if any(tok in key for tok in ("nominal cap", "rated cap", "capacitance nominal")):
            try:
                qty = _parse_quantity_compat(val)
                if qty.dimension == "capacitance" and qty.value > 0:
                    nominal_cap_f = qty.value
            except UnitParseError:
                pass
        elif "temp" in key:
            try:
                qty = _parse_quantity_compat(val)
                if qty.dimension == "temperature":
                    conditions["temp_c"] = qty.value
            except UnitParseError:
                pass
        elif "freq" in key:
            try:
                qty = _parse_quantity_compat(val)
                if qty.dimension == "frequency" and qty.value > 0:
                    conditions["freq_hz"] = qty.value
            except UnitParseError:
                pass
        elif any(tok in key for tok in ("part number", "part name", "mpn")):
            if val:
                meta["csv_part_number"] = val
        elif any(tok in key for tok in ("manufacturer", "vendor", "maker", "brand")) and val:
            meta["csv_manufacturer"] = canonicalize_manufacturer(val)

    preamble_vendor = _detect_preamble_vendor(preamble_rows)
    if preamble_vendor and "csv_manufacturer" not in meta:
        meta["csv_manufacturer"] = preamble_vendor

    return nominal_cap_f, conditions, meta


def _parse_csv_table_structure(
    rows: list[list[str]],
) -> tuple[
    list[tuple[int, list[str]]],
    tuple[int, list[str]] | None,
    tuple[int, list[str]] | None,
    list[tuple[int, list[str]]],
]:
    """Parse a CSV strictly into ``(preamble_rows, header_row, unit_row, sample_rows)``.

    Grammar:
      1. Preamble / comment / metadata lines (blank lines allowed)
      2. Optional header row
      3. Optional standalone unit row (e.g. ``V,uF``)
      4. Contiguous sample rows (blank lines allowed between preamble/header/unit row and
         samples without losing the resolved header or units; blank lines after samples start
         terminate the table so multi-table CSVs are rejected).
    """
    state = "PREAMBLE"
    preamble_rows: list[tuple[int, list[str]]] = []
    header_row: tuple[int, list[str]] | None = None
    unit_row: tuple[int, list[str]] | None = None
    sample_rows: list[tuple[int, list[str]]] = []

    for idx, raw_row in enumerate(rows):
        row_num = idx + 1
        cells = [c.strip() for c in raw_row]
        while cells and cells[-1] == "":
            cells.pop()
        non_empty = [c for c in cells if c]

        if not non_empty:
            if state == "IN_SAMPLES":
                state = "AFTER_SAMPLES"
            continue

        if non_empty[0].startswith("#"):
            if state == "PREAMBLE":
                preamble_rows.append((row_num, cells))
            continue

        if state == "AFTER_SAMPLES":
            raise CurveError(
                f"Ambiguous multi-table or interrupted CSV at row {row_num}: "
                "unexpected data after blank line following sample rows."
            )

        if state == "IN_SAMPLES":
            sample_rows.append((row_num, cells))
            continue

        if state == "PREAMBLE":
            if len(non_empty) == 1:
                preamble_rows.append((row_num, cells))
                continue
            if _is_preamble_metadata_row(cells):
                preamble_rows.append((row_num, cells))
                continue
            # Numeric or non-finite values immediately start a headerless sample block.
            if any(_NUMBER_PREFIX_RE.match(c) or _is_nonfinite_token(c) for c in cells[:2] if c):
                state = "IN_SAMPLES"
                sample_rows.append((row_num, cells))
                continue
            # Standalone unit row without a preceding text header (e.g. "V,uF").
            if all(_is_pure_unit_token(c) for c in non_empty):
                unit_row = (row_num, cells)
                state = "AFTER_UNIT_ROW"
                continue
            if _looks_like_partial_unit_row(cells):
                raise CurveError(f"Unknown unit token in CSV unit row {row_num}: {non_empty!r}.")
            header_row = (row_num, cells)
            state = "AFTER_HEADER"
            continue

        if state == "AFTER_HEADER":
            if (
                len(non_empty) >= 2
                and not any(_is_numeric_cell(c) or _is_nonfinite_token(c) for c in non_empty)
                and all(_is_pure_unit_token(c) for c in non_empty)
            ):
                unit_row = (row_num, cells)
                state = "AFTER_UNIT_ROW"
                continue
            if _looks_like_partial_unit_row(cells):
                raise CurveError(f"Unknown unit token in CSV unit row {row_num}: {non_empty!r}.")
            state = "IN_SAMPLES"
            sample_rows.append((row_num, cells))
            continue

        if state == "AFTER_UNIT_ROW":
            state = "IN_SAMPLES"
            sample_rows.append((row_num, cells))
            continue

    if not sample_rows:
        raise CurveError("CSV contains no sample data rows.")

    return preamble_rows, header_row, unit_row, sample_rows


def _pick_columns(
    header_info: tuple[int, list[str]] | None,
    unit_info: tuple[int, list[str]] | None,
    *,
    fmt: CurveCsvFormat,
    curve_type: CurveType,
) -> tuple[int, int, bool, str | None, str | None]:
    """Select ``(x_col, y_col, y_is_pct_change, x_unit, y_unit)`` and validate explicit units."""
    _x_key, default_x_unit_raw, exp_x_dim, _y_key, default_y_unit_raw, exp_y_dim, _mode = (
        CURVE_TYPE_DEFAULTS[curve_type]
    )
    default_x_unit = default_x_unit_raw or None
    default_y_unit = _normalize_pct_unit(default_y_unit_raw) if default_y_unit_raw else None

    x_col = 0
    y_col = 1
    y_is_pct_change = False
    x_unit: str | None = None
    y_unit: str | None = None

    if header_info is not None:
        header_row_num, header = header_info
        norm_headers = [h.strip().lower() for h in header]

        if curve_type == CurveType.DC_BIAS_CAP_VS_V:
            for i, h in enumerate(norm_headers):
                if any(tok in h for tok in ("dc bias", "bias", "voltage", "vdc", "v_dc")):
                    x_col = i
                    break
            cap_col: int | None = None
            pct_col: int | None = None
            for i, h in enumerate(norm_headers):
                if i == x_col:
                    continue
                if "change" in h or "% change" in h or "pct" in h or "percent" in h:
                    pct_col = i
                elif "cap" in h:
                    cap_col = i
            if cap_col is not None:
                y_col = cap_col
                y_is_pct_change = False
            elif pct_col is not None:
                y_col = pct_col
                y_is_pct_change = True
            elif fmt == CurveCsvFormat.MURATA and len(norm_headers) >= 2:
                y_col = 1 if x_col == 0 else 0
                y_is_pct_change = "%" in norm_headers[y_col]
        elif curve_type == CurveType.INDUCTOR_L_VS_I:
            for i, h in enumerate(norm_headers):
                if any(tok in h for tok in ("current", "i_dc", "idc", "dc bias", "i (")):
                    x_col = i
                    break
            for i, h in enumerate(norm_headers):
                if i != x_col and any(tok in h for tok in ("induct", "l (", "l [", "l_")):
                    y_col = i
                    break
        elif curve_type == CurveType.EFFICIENCY_VS_IOUT:
            for i, h in enumerate(norm_headers):
                if any(tok in h for tok in ("iout", "i_out", "load", "current")):
                    x_col = i
                    break
            for i, h in enumerate(norm_headers):
                if i != x_col and any(tok in h for tok in ("eff", "eta")):
                    y_col = i
                    break
        elif curve_type == CurveType.PSRR_VS_FREQ:
            for i, h in enumerate(norm_headers):
                if any(tok in h for tok in ("freq", "hz")):
                    x_col = i
                    break
            for i, h in enumerate(norm_headers):
                if i != x_col and any(tok in h for tok in ("psrr", "db", "rej")):
                    y_col = i
                    break

        if x_col < len(header):
            x_unit = _extract_header_unit(header[x_col], row_num=header_row_num)
        if y_col < len(header):
            y_unit = _extract_header_unit(header[y_col], row_num=header_row_num)

    if unit_info is not None:
        unit_row_num, unit_row = unit_info
        if x_col >= len(unit_row) or y_col >= len(unit_row):
            raise CurveError(
                f"CSV unit row {unit_row_num} does not cover columns ({x_col}, {y_col})."
            )
        raw_ux = unit_row[x_col].strip()
        raw_uy = unit_row[y_col].strip()
        if raw_ux:
            ux = _validate_unit_token(raw_ux, context=f"CSV unit row {unit_row_num}")
            if x_unit is not None and _parse_quantity_compat(
                f"1 {x_unit}"
            ) != _parse_quantity_compat(f"1 {ux}"):
                raise CurveError(
                    f"Conflicting x-axis units in header ({x_unit!r}) and unit row "
                    f"{unit_row_num} ({ux!r})."
                )
            x_unit = ux
        if raw_uy:
            uy = _validate_unit_token(raw_uy, context=f"CSV unit row {unit_row_num}")
            if y_unit is not None and _parse_quantity_compat(
                f"1 {y_unit}"
            ) != _parse_quantity_compat(f"1 {uy}"):
                raise CurveError(
                    f"Conflicting y-axis units in header ({y_unit!r}) and unit row "
                    f"{unit_row_num} ({uy!r})."
                )
            y_unit = uy

    # Validate explicit resolved units against built-in axis dimensions once before sampling.
    if x_unit is not None and exp_x_dim:
        qx_check = _parse_quantity_compat(f"1 {x_unit}")
        if qx_check.dimension != exp_x_dim:
            raise CurveError(
                f"CSV x-axis unit {x_unit!r} has dimension {qx_check.dimension!r}; "
                f"expected {exp_x_dim!r} for {curve_type.value}."
            )
    if y_is_pct_change:
        if y_unit is not None:
            qy_check = _parse_quantity_compat(f"1 {y_unit}")
            if qy_check.dimension != "ratio":
                raise CurveError(
                    f"CSV '% Change' column unit {y_unit!r} has dimension {qy_check.dimension!r}; "
                    "expected ratio unit ('%' or 'ppm')."
                )
        else:
            y_unit = "%"
    elif y_unit is not None and exp_y_dim:
        qy_check = _parse_quantity_compat(f"1 {y_unit}")
        if qy_check.dimension != exp_y_dim:
            raise CurveError(
                f"CSV y-axis unit {y_unit!r} has dimension {qy_check.dimension!r}; "
                f"expected {exp_y_dim!r} for {curve_type.value}."
            )

    return (
        x_col,
        y_col,
        y_is_pct_change,
        x_unit or default_x_unit,
        y_unit or default_y_unit,
    )


def _validate_csv_preamble_identity(
    *,
    base_electrical_key: str,
    csv_part_number: str | None,
    csv_manufacturer: str | None,
    known_aliases: Iterable[tuple[str | None, str]] = (),
) -> None:
    """Validate explicit CSV preamble part number & manufacturer against target identity."""
    if not csv_part_number and not csv_manufacturer:
        return

    raw_target = base_electrical_key.strip()
    if ":" in raw_target:
        t_mfr_raw, t_mpn_raw = raw_target.split(":", 1)
        target_mfr: str | None = canonicalize_manufacturer(t_mfr_raw)
        if target_mfr == "unknown":
            target_mfr = None
        target_mpn = normalize_mpn(t_mpn_raw)
    else:
        target_mfr = None
        target_mpn = normalize_mpn(raw_target)

    decl_mfr = (
        canonicalize_manufacturer(csv_manufacturer)
        if csv_manufacturer and csv_manufacturer.strip()
        else None
    )
    if decl_mfr == "unknown":
        decl_mfr = None

    norm_aliases: list[tuple[str | None, str]] = []
    for a_mfr, a_mpn in known_aliases:
        am = canonicalize_manufacturer(a_mfr) if a_mfr and a_mfr.strip() else None
        if am == "unknown":
            am = None
        norm_aliases.append((am, normalize_mpn(a_mpn)))

    # 1. Check declared manufacturer against target manufacturer (allowing known alias match).
    if decl_mfr and target_mfr and decl_mfr != target_mfr:
        alias_mfr_match = False
        if csv_part_number:
            csv_mpn_norm = normalize_mpn(csv_part_number)
            for a_mfr, a_mpn in norm_aliases:
                if a_mpn == csv_mpn_norm and (a_mfr is None or a_mfr == decl_mfr):
                    alias_mfr_match = True
                    break
        if not alias_mfr_match:
            raise CurveError(
                f"CSV preamble manufacturer {decl_mfr!r} does not match target "
                f"{base_electrical_key!r} (expected {target_mfr!r})."
            )

    # 2. Check declared part number / MPN against target canonical key / packaging variant / alias.
    if csv_part_number and csv_part_number.strip():
        csv_mpn = normalize_mpn(csv_part_number)
        if csv_mpn == target_mpn:
            return

        eff_mfr = decl_mfr or target_mfr or "unknown"
        csv_derived = derive_base_electrical_key(eff_mfr, csv_mpn).split(":", 1)[1]
        target_derived = derive_base_electrical_key(target_mfr or eff_mfr, target_mpn).split(
            ":", 1
        )[1]
        if csv_derived == target_derived:
            return

        for a_mfr, a_mpn in norm_aliases:
            if decl_mfr and a_mfr and decl_mfr != a_mfr:
                continue
            if csv_mpn == a_mpn:
                return
            alias_mfr = a_mfr or eff_mfr
            if (
                derive_base_electrical_key(alias_mfr, csv_mpn).split(":", 1)[1]
                == derive_base_electrical_key(alias_mfr, a_mpn).split(":", 1)[1]
            ):
                return

        raise CurveError(
            f"CSV preamble declares part {csv_part_number!r} which does not match target "
            f"{base_electrical_key!r}."
        )


def _collect_known_aliases_for_key(
    base_electrical_key: str,
    *,
    db: Database | None,
    project_db: Database | None,
) -> list[tuple[str | None, str]]:
    """Load stored MPNs and ``mpn_aliases`` rows matching ``base_electrical_key``."""
    aliases: list[tuple[str | None, str]] = []
    seen: set[tuple[str | None, str]] = set()
    for target_db in (project_db, db):
        if target_db is None:
            continue
        if _has_table(target_db, "parts"):
            rows = target_db.connection.execute(
                "SELECT manufacturer_norm, mpn_norm FROM parts WHERE base_electrical_key = ?",
                (base_electrical_key,),
            ).fetchall()
            for r in rows:
                pair = (str(r["manufacturer_norm"]), str(r["mpn_norm"]))
                if pair not in seen:
                    seen.add(pair)
                    aliases.append(pair)
        if _has_table(target_db, "mpn_aliases"):
            rows = target_db.connection.execute(
                """
                SELECT alias_manufacturer_norm, alias_mpn_norm
                FROM mpn_aliases
                WHERE canonical_base_electrical_key = ?
                """,
                (base_electrical_key,),
            ).fetchall()
            for r in rows:
                pair = (str(r["alias_manufacturer_norm"]), str(r["alias_mpn_norm"]))
                if pair not in seen:
                    seen.add(pair)
                    aliases.append(pair)
    return aliases


def parse_curve_csv_text(
    raw_text: str,
    *,
    base_electrical_key: str,
    curve_type: CurveType | str = CurveType.DC_BIAS_CAP_VS_V,
    csv_format: CurveCsvFormat | str = CurveCsvFormat.AUTO,
    package_code: str = "",
    nominal_cap_f: float | None = None,
    conditions_json: dict[str, Any] | None = None,
    scope: Scope = Scope.GLOBAL,
    source_blob_sha256: str | None = None,
    source_vendor: str | None = None,
    known_aliases: Sequence[tuple[str | None, str]] = (),
) -> BehavioralCurve:
    """Parse Murata SimSurfing, TDK CCV, KEMET K-Sim, or generic SI CSV into a BehavioralCurve."""
    ct = curve_type if isinstance(curve_type, CurveType) else CurveType(curve_type.strip().lower())
    req_fmt = (
        csv_format
        if isinstance(csv_format, CurveCsvFormat)
        else CurveCsvFormat(csv_format.strip().lower())
    )

    cleaned = raw_text.lstrip("\ufeff")
    if not cleaned.strip():
        raise CurveError("CSV content is empty.")

    rows = list(csv.reader(io.StringIO(cleaned)))
    detected_fmt = _detect_csv_format(cleaned) if req_fmt == CurveCsvFormat.AUTO else req_fmt

    preamble_rows, header_info, unit_info, sample_rows = _parse_csv_table_structure(rows)
    preamble_nom_cap, preamble_conds, preamble_meta = _extract_preamble_metadata(preamble_rows)

    _validate_csv_preamble_identity(
        base_electrical_key=base_electrical_key,
        csv_part_number=preamble_meta.get("csv_part_number"),
        csv_manufacturer=preamble_meta.get("csv_manufacturer"),
        known_aliases=known_aliases,
    )

    eff_nom_cap = nominal_cap_f if nominal_cap_f is not None else preamble_nom_cap

    x_col, y_col, y_is_pct_change, x_unit_hint, y_unit_hint = _pick_columns(
        header_info,
        unit_info,
        fmt=detected_fmt,
        curve_type=ct,
    )

    if y_is_pct_change and eff_nom_cap is None:
        raise CurveError(
            "CSV provides '% Change' capacitance without an absolute Capacitance column; "
            "provide nominal_cap_f (or include 'Nominal Capacitance,<value>' in the CSV header)."
        )

    x_key, default_x_si, exp_x_dim, y_key, default_y_si, exp_y_dim, _mode = CURVE_TYPE_DEFAULTS[ct]

    points: list[CurvePoint] = []
    resolved_x_unit = default_x_si
    resolved_y_unit = default_y_si

    for row_num, cells in sample_rows:
        if header_info is not None and len(cells) > len(header_info[1]):
            raise CurveError(
                f"Malformed CSV sample row {row_num}: expected at most "
                f"{len(header_info[1])} columns, got {len(cells)}."
            )
        if any(_is_nonfinite_token(c) for c in cells):
            raise CurveError(f"Non-finite value in CSV sample row {row_num}: {cells!r}.")
        if x_col >= len(cells) or y_col >= len(cells):
            raise CurveError(
                f"Malformed CSV sample row {row_num}: expected at least "
                f"{max(x_col, y_col) + 1} columns, got {len(cells)}."
            )
        raw_x = cells[x_col].strip()
        raw_y = cells[y_col].strip()
        if not raw_x or not raw_y:
            raise CurveError(f"Malformed CSV sample row {row_num}: empty x or y value.")
        if _is_nonfinite_token(raw_x) or _is_nonfinite_token(raw_y):
            raise CurveError(
                f"Non-finite value in CSV sample row {row_num}: ({raw_x!r}, {raw_y!r})."
            )

        try:
            qx = _parse_quantity_compat(raw_x, default_unit=x_unit_hint)
            qy = _parse_quantity_compat(raw_y, default_unit=y_unit_hint)
        except UnitParseError as exc:
            raise CurveError(f"Invalid CSV sample row {row_num}: {exc}") from exc

        if not math.isfinite(qx.value) or not math.isfinite(qy.value):
            raise CurveError(
                f"Non-finite value in CSV sample row {row_num}: ({raw_x!r}, {raw_y!r})."
            )

        if exp_x_dim and qx.dimension != exp_x_dim:
            raise CurveError(
                f"CSV row {row_num} x-axis dimension mismatch for {ct.value}: "
                f"expected {exp_x_dim!r}, got {qx.dimension!r} from {raw_x!r}."
            )

        if y_is_pct_change:
            assert eff_nom_cap is not None
            if qy.dimension != "ratio":
                raise CurveError(
                    f"CSV row {row_num} '% Change' column requires ratio/percent dimension, "
                    f"got {qy.dimension!r} from {raw_y!r}."
                )
            pct_delta = (qy.value / 10_000.0) if qy.unit == "ppm" else qy.value
            y_val = eff_nom_cap * (1.0 + pct_delta / 100.0)
            if not math.isfinite(y_val) or y_val <= 0.0:
                raise CurveError(
                    f"CSV row {row_num} produces non-positive capacitance ({y_val} F) "
                    f"from % change {pct_delta}%."
                )
            resolved_y_unit = "F"
        else:
            if exp_y_dim and qy.dimension != exp_y_dim:
                raise CurveError(
                    f"CSV row {row_num} y-axis dimension mismatch for {ct.value}: "
                    f"expected {exp_y_dim!r}, got {qy.dimension!r} from {raw_y!r}."
                )
            if ct == CurveType.EFFICIENCY_VS_IOUT:
                y_val = (qy.value / 10_000.0) if qy.unit == "ppm" else qy.value
                resolved_y_unit = "pct"
            else:
                y_val = qy.value
                if ct == CurveType.CUSTOM and qy.unit:
                    resolved_y_unit = qy.unit

        if ct == CurveType.CUSTOM and qx.unit:
            resolved_x_unit = qx.unit

        points.append(CurvePoint(x=qx.value, y=y_val))

    if len(points) < 2:
        raise CurveError(f"Parsed fewer than 2 valid data points from CSV ({len(points)} found).")

    merged_conds = {**preamble_conds, **(conditions_json or {})}
    meta = {
        **preamble_meta,
        "csv_format": detected_fmt.value,
        "point_count": len(points),
    }
    if y_is_pct_change and eff_nom_cap is not None:
        meta["derived_from_pct_change"] = True
        meta["nominal_cap_f"] = eff_nom_cap

    explicit_vendor = source_vendor.strip() if source_vendor and source_vendor.strip() else None
    if explicit_vendor is not None and explicit_vendor.lower() in (
        "generic",
        "unknown",
        "none",
        "auto",
    ):
        explicit_vendor = None

    if detected_fmt in _RECOGNIZED_VENDOR_FORMATS:
        resolved_tier = SourceTier.MANUFACTURER_STRUCTURED
        resolved_vendor: str | None = explicit_vendor or detected_fmt.value
    elif explicit_vendor is not None:
        resolved_tier = SourceTier.MANUFACTURER_STRUCTURED
        resolved_vendor = explicit_vendor
    else:
        resolved_tier = SourceTier.DATASHEET_LLM_UNVERIFIED
        resolved_vendor = None

    try:
        return BehavioralCurve(
            scope=scope,
            base_electrical_key=base_electrical_key,
            package_code=package_code.strip(),
            curve_type=ct,
            x_key=x_key,
            x_unit=resolved_x_unit,
            y_key=y_key,
            y_unit=resolved_y_unit,
            conditions_json=merged_conds,
            points=points,
            source_tier=resolved_tier,
            source_vendor=resolved_vendor,
            source_blob_sha256=source_blob_sha256,
            metadata_json=meta,
        )
    except ValueError as exc:
        raise CurveError(str(exc)) from exc


def import_curve_csv(
    db: Database,
    blobs: BlobStore,
    base_electrical_key: str,
    file_path: Path,
    *,
    curve_type: CurveType | str = CurveType.DC_BIAS_CAP_VS_V,
    csv_format: CurveCsvFormat | str = CurveCsvFormat.AUTO,
    package_code: str = "",
    nominal_cap_f: float | None = None,
    conditions_json: dict[str, Any] | None = None,
    source_vendor: str | None = None,
    scope: Scope = Scope.GLOBAL,
    project_db: Database | None = None,
    project_blobs: BlobStore | None = None,
    global_blobs: BlobStore | None = None,
) -> BehavioralCurve:
    """Import a vendor/generic CSV file, content-address its raw blob, and persist the curve."""
    if not file_path.is_file():
        raise CurveError(f"Curve CSV file does not exist: {file_path}")

    raw_bytes = file_path.read_bytes()
    if not raw_bytes or not raw_bytes.strip():
        raise CurveError(f"Curve CSV file is empty: {file_path.name}")
    raw_sha256 = hashlib.sha256(raw_bytes).hexdigest()

    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raw_text = raw_bytes.decode("latin-1")
    scan_text = raw_bytes.decode("utf-8", errors="replace")

    eff_global_blobs = global_blobs if global_blobs is not None else blobs
    if scope == Scope.GLOBAL:
        from epf.silicon_truth.service import is_digest_project_only

        if is_digest_project_only(
            raw_sha256,
            project_db=project_db,
            project_blobs=project_blobs,
            global_blobs=eff_global_blobs,
        ):
            raise CurveError(
                f"Refusing to write global BehavioralCurve: file digest {raw_sha256} "
                "exists only in project-local/NDA storage."
            )
        _assert_no_nda_leak_for_global_write(
            base_electrical_key=base_electrical_key,
            label="BehavioralCurve",
            payload={
                "base_electrical_key": base_electrical_key,
                "package_code": package_code,
                "filename": file_path.name,
                "conditions_json": conditions_json or {},
                "source_vendor": source_vendor or "",
                "csv_text": scan_text,
            },
            project_db=project_db,
            project_blobs=project_blobs,
            global_blobs=eff_global_blobs,
        )

    known_aliases = _collect_known_aliases_for_key(
        base_electrical_key,
        db=db,
        project_db=project_db,
    )

    # Parse and validate completely BEFORE writing any blob or DB row.
    parsed_preview = parse_curve_csv_text(
        raw_text,
        base_electrical_key=base_electrical_key,
        curve_type=curve_type,
        csv_format=csv_format,
        package_code=package_code,
        nominal_cap_f=nominal_cap_f,
        conditions_json=conditions_json,
        scope=scope,
        source_vendor=source_vendor,
        known_aliases=known_aliases,
    )

    blob_rec = blobs.put_bytes(raw_bytes)
    db.register_blob(
        sha256=blob_rec.sha256,
        size_bytes=blob_rec.size_bytes,
        rel_path=blob_rec.rel_path,
        media_type="text/csv",
        source_url=None,
        scope=scope,
    )

    curve = parsed_preview.model_copy(
        update={
            "source_blob_sha256": blob_rec.sha256,
            "metadata_json": {**parsed_preview.metadata_json, "source_filename": file_path.name},
        }
    )
    return upsert_curve(
        db,
        curve,
        project_db=project_db,
        project_blobs=project_blobs,
        global_blobs=eff_global_blobs,
    )


# ---------------------------------------------------------------------------
# Analytical MLCC DC-Bias Estimator (SourceTier.ANALYTICAL_ESTIMATE)
# ---------------------------------------------------------------------------

_CLASS_I_DIELECTRICS: frozenset[str] = frozenset({"C0G", "NP0", "COG", "NPO"})

_DIELECTRIC_SUSCEPTIBILITY: dict[str, float] = {
    "C0G": 0.01,
    "NP0": 0.01,
    "X8R": 1.00,
    "X7R": 1.10,
    "X7S": 1.35,
    "X6S": 1.60,
    "X5R": 1.85,
    "Y5V": 3.20,
    "Z5U": 3.20,
}

# (package_sag_multiplier, approximate_dielectric_volume_mm3)
_PACKAGE_VOLUMETRICS: dict[str, tuple[float, float]] = {
    "01005": (1.65, 0.015),
    "0201": (1.45, 0.055),
    "0402": (1.20, 0.25),
    "0603": (0.95, 1.00),
    "0805": (0.78, 2.50),
    "1206": (0.62, 6.00),
    "1210": (0.50, 12.0),
    "1812": (0.42, 25.0),
    "2220": (0.38, 45.0),
}

_EIA_SIZE_RE = re.compile(r"\b(01005|0201|0402|0603|0805|1206|1210|1812|2220)\b")


def _normalize_dielectric(raw: str) -> str:
    cleaned = raw.strip().upper().replace("-", "").replace(" ", "")
    if cleaned in ("COG", "C0G"):
        return "C0G"
    if cleaned in ("NPO", "NP0"):
        return "NP0"
    for known in ("X8R", "X7R", "X7S", "X6S", "X5R", "Y5V", "Z5U"):
        if known in cleaned:
            return known
    return cleaned or "UNKNOWN"


def _normalize_mlcc_package(raw: str) -> str:
    cleaned = raw.strip().upper()
    match = _EIA_SIZE_RE.search(cleaned.replace("_", " ").replace("-", " "))
    if match:
        return match.group(1)
    for code in _PACKAGE_VOLUMETRICS:
        if code in cleaned:
            return code
    return cleaned or "UNKNOWN"


def estimate_mlcc_dc_bias(
    nominal_cap_f: float,
    voltage_rated_v: float,
    vdc_v: float,
    dielectric: str,
    package_code: str,
    *,
    tolerance_pct: float = 20.0,
) -> MlccAnalyticalEstimate:
    """Estimate MLCC effective capacitance under DC bias (explicitly ``ANALYTICAL_ESTIMATE``).

    Applies a deterministic volumetric & dielectric-aware empirical derating model with
    conservative ``[low_f, estimated_eff_cap_f, high_f]`` uncertainty bounds that strictly
    satisfy the physics sanity invariant ``high_f <= nominal_cap_f * (1 + tolerance_pct/100)``.
    """
    nom_f = _coerce_finite_float(nominal_cap_f, field_name="nominal_cap_f")
    v_rated = _coerce_finite_float(voltage_rated_v, field_name="voltage_rated_v")
    v_dc = _coerce_finite_float(vdc_v, field_name="vdc_v")
    tol_pct = _coerce_finite_float(tolerance_pct, field_name="tolerance_pct")

    if nom_f <= 0.0:
        raise CurveError(f"nominal_cap_f must be > 0; got {nom_f!r}.")
    if v_rated <= 0.0:
        raise CurveError(f"voltage_rated_v must be > 0; got {v_rated!r}.")
    if v_dc < 0.0:
        raise CurveError(f"vdc_v must be >= 0; got {v_dc!r}.")
    if tol_pct < 0.0:
        raise CurveError(f"tolerance_pct must be >= 0; got {tol_pct!r}.")

    diel = _normalize_dielectric(dielectric)
    pkg = _normalize_mlcc_package(package_code)
    physics_upper_f = nom_f * (1.0 + tol_pct / 100.0)
    v_ratio = v_dc / v_rated

    is_class_i = diel in _CLASS_I_DIELECTRICS
    k_diel = _DIELECTRIC_SUSCEPTIBILITY.get(diel, 2.00)
    k_pkg, vol_mm3 = _PACKAGE_VOLUMETRICS.get(pkg, (1.25, 0.25))

    if v_dc == 0.0:
        derating_ratio = 1.0
        k_vol = 1.0
    elif is_class_i:
        derating_ratio = max(0.95, 1.0 - 0.01 * min(v_ratio, 2.0))
        k_vol = 1.0
    else:
        # Higher CV density in a smaller package implies thinner dielectric layers -> stronger sag.
        cv_density = (nom_f * 1e6) * (v_rated / 6.3) / vol_mm3
        k_vol = min(2.2, max(0.75, 0.75 + 0.35 * math.log10(1.0 + max(0.0, cv_density))))
        k_total = k_diel * k_pkg * k_vol
        derating_ratio = 1.0 / (1.0 + k_total * (v_ratio**1.6))
        derating_ratio = min(1.0, max(0.05, derating_ratio))

    est_f = min(nom_f * derating_ratio, physics_upper_f)

    if is_class_i:
        spread = min(0.10, max(0.02, tol_pct / 100.0))
    else:
        bias_unc = 0.15 + 0.20 * (1.0 - derating_ratio)
        spread = min(0.45, bias_unc + 0.5 * (tol_pct / 100.0))

    low_f = max(est_f * (1.0 - spread), 0.02 * nom_f * derating_ratio)
    low_f = min(low_f, est_f)
    high_f = min(est_f * (1.0 + spread), physics_upper_f)
    high_f = max(high_f, est_f)

    over_voltage = v_dc > v_rated
    note_parts = [
        f"Analytical volumetric DC-bias estimate for {diel} {pkg} MLCC at "
        f"{v_dc:.3g} V / {v_rated:.3g} V rated (derating={derating_ratio:.2%}).",
        "Not a measured manufacturer curve; import SimSurfing/CCV/K-Sim CSV for verification.",
    ]
    if over_voltage:
        note_parts.append("WARNING: applied vdc_v exceeds voltage_rated_v.")

    return MlccAnalyticalEstimate(
        nominal_cap_f=nom_f,
        estimated_eff_cap_f=est_f,
        low_f=low_f,
        high_f=high_f,
        derating_ratio=derating_ratio,
        source_tier=SourceTier.ANALYTICAL_ESTIMATE,
        assumptions={
            "dielectric_norm": diel,
            "package_norm": pkg,
            "voltage_rated_v": v_rated,
            "vdc_v": v_dc,
            "voltage_ratio": round(v_ratio, 6),
            "tolerance_pct": tol_pct,
            "k_dielectric": k_diel,
            "k_package": k_pkg,
            "k_volumetric": round(k_vol, 4),
            "over_voltage": over_voltage,
        },
        uncertainty_note=" ".join(note_parts),
    )


__all__ = [
    "CURVE_TYPE_DEFAULTS",
    "BehavioralCurve",
    "CurveCsvFormat",
    "CurveError",
    "CurveEvaluationResult",
    "CurvePoint",
    "CurveType",
    "InterpolationMode",
    "MlccAnalyticalEstimate",
    "SimulationModelLink",
    "SimulationModelType",
    "estimate_mlcc_dc_bias",
    "evaluate_curve",
    "get_curve",
    "import_curve_csv",
    "link_simulation_model",
    "list_curves",
    "list_simulation_models",
    "normalize_package_code",
    "package_matches_candidate",
    "parse_curve_csv_text",
    "upsert_curve",
    "validate_canonical_curve_axes",
]
