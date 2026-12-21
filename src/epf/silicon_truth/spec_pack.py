"""ToS-safe, NDA-safe portable engineering knowledge packs (epf.spec_pack.v1)."""

from __future__ import annotations

import gzip
import hashlib
import hmac
import io
import math
import os
import sqlite3
import stat
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Literal, cast

import orjson
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from epf.bom.models import contains_private_path
from epf.core.blobs import BlobError, BlobStore, validate_sha256
from epf.core.categories import get_attr_tolerances
from epf.core.db import Database
from epf.core.models import (
    EpfModel,
    OpennessClass,
    Scope,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
    VerificationStatus,
    any_pair_disagrees,
    new_id,
    utc_now,
    validate_spec_claim_payload,
)
from epf.core.units import (
    canonical_conditions_json,
    canonicalize_manufacturer,
    derive_base_electrical_key,
    normalize_mpn,
)
from epf.openness.models import OpennessOverride, validate_commit_sha40
from epf.openness.store import OpennessStore, normalize_identifier
from epf.silicon_truth.collateral import (
    CollateralSeverity,
    CollateralType,
    DesignCollateral,
)
from epf.silicon_truth.curves import (
    BehavioralCurve,
    CurvePoint,
    CurveType,
    validate_canonical_curve_axes,
)
from epf.silicon_truth.pinmap_models import (
    ActivePolarity,
    DiffPolarity,
    PinDirection,
    PinMap,
    PinRecord,
    PowerPhase,
    PowerSequenceRule,
)
from epf.silicon_truth.service import (
    contains_project_only_digest,
    is_digest_project_only,
)

SPEC_PACK_SCHEMA_VERSION: Literal["epf.spec_pack.v1"] = "epf.spec_pack.v1"
MAX_PACK_FILE_BYTES: int = 50 * 1024 * 1024  # 50 MiB compressed/JSON file cap.
MAX_UNCOMPRESSED_BYTES: int = 100 * 1024 * 1024  # 100 MiB cumulative decompressed stream cap.
MAX_MEMBER_BYTES: int = 100 * 1024 * 1024  # 100 MiB single-member cap.
MAX_TAR_MEMBERS: int = 8  # manifest.json + pack.json (tight safety margin).
MAX_TAR_METADATA_BYTES: int = 64 * 1024  # 64 KiB cap on PAX/GNU header metadata.
_TAR_STREAM_BUFSIZE: int = 512
_READ_CHUNK_SIZE: int = 65536

_SECTION_KEYS: frozenset[str] = frozenset(
    {
        "claims",
        "pinmaps",
        "openness_overrides",
        "design_collateral",
        "behavioral_curves",
    }
)

FORBIDDEN_COMMERCIAL_KEYS: frozenset[str] = frozenset(
    {
        "distributor_offers",
        "offers",
        "price_breaks",
        "stock_qty",
        "distributor_sku",
        "moq",
        "order_multiple",
        "reel_fee",
        "lead_time_weeks",
        "raw_payload",
        "raw_json",
        "raw_response",
        "ProductVariations",
        "my_pricing",
        "account_id",
    }
)
_FORBIDDEN_COMMERCIAL_KEYS_LOWER: frozenset[str] = frozenset(
    k.lower() for k in FORBIDDEN_COMMERCIAL_KEYS
)

PORTABLE_METADATA_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "parser",
        "extractor",
        "source_format",
        "verification_note",
        "note",
        "notes",
        "document_revision",
        "revision",
        "datasheet_revision",
        "section_ref",
        "page_ref",
        "table_ref",
        "figure_ref",
        "entity",
        "pin_map_name",
        "ref_name",
        "family",
        "line",
        "component_name",
        "ibis_version",
        "ecdtools_version",
        "xml_namespace",
        "delimiter",
        "design_warning",
        "partial_snippet",
        "port_count",
        "raw_pin_elements",
        "shared_bonded_positions",
        "diff_keyword_variant",
        "curve_note",
        "csv_format",
        "point_count",
        "csv_part_number",
        "csv_manufacturer",
        "derived_from_pct_change",
        "nominal_cap_f",
        "temperature_c",
        "vdd_v",
        "test_condition",
        "license",
        "spdx_id",
    }
)

PortableScalar = str | int | float | bool | None


class SpecPackError(ValueError):
    """Base error for spec-pack export, verify, and import failures."""


class ToSViolationError(SpecPackError):
    """Raised when forbidden distributor commercial data or distributor_api tiers appear."""


class NdaPackExportError(SpecPackError):
    """Raised when project-scoped/NDA records, NDA blobs, or private filesystem paths appear."""


class PackIntegrityError(SpecPackError):
    """Raised when archive structure, limits, manifest schema, or SHA-256 checksums fail."""


class _PortableModel(BaseModel):
    """Frozen, extra-forbidding schema base for portable spec packs."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        populate_by_name=True,
        str_strip_whitespace=True,
    )


def _blank_to_none(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return value


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        try:
            return math.isfinite(float(value))
        except OverflowError:
            return False
    if isinstance(value, float):
        return math.isfinite(value)
    return False


def _assert_no_private_paths(obj: Any, path: str) -> None:
    seen: set[int] = set()
    stack: list[tuple[Any, str]] = [(obj, path)]
    while stack:
        node, cur = stack.pop()
        if isinstance(node, str):
            if contains_private_path(node):
                raise NdaPackExportError(f"Private/local filesystem path rejected at {cur}.")
        elif isinstance(node, dict):
            nid = id(node)
            if nid in seen:
                continue
            seen.add(nid)
            for k, v in node.items():
                if isinstance(k, str) and contains_private_path(k):
                    raise NdaPackExportError(
                        f"Private/local filesystem path rejected in key at {cur}.{k}."
                    )
                stack.append((v, f"{cur}.{k}"))
        elif isinstance(node, (list, tuple)):
            nid = id(node)
            if nid in seen:
                continue
            seen.add(nid)
            for idx, item in enumerate(node):
                stack.append((item, f"{cur}[{idx}]"))


def _assert_durable_source_tier(tier: SourceTier, *, label: str) -> SourceTier:
    if tier == SourceTier.DISTRIBUTOR_API:
        raise ToSViolationError(
            f"Forbidden {label}='distributor_api' rejected in portable spec pack."
        )
    return tier


def _assert_global_scope(scope: Scope, *, label: str) -> Scope:
    if scope != Scope.GLOBAL:
        raise NdaPackExportError(
            f"Project/NDA-scoped {label} (scope={scope.value!r}) rejected in portable spec pack."
        )
    return scope


def _validate_optional_sha256(value: Any, *, field_name: str) -> str | None:
    cleaned = _blank_to_none(value)
    if cleaned is None:
        return None
    if not isinstance(cleaned, str):
        raise PackIntegrityError(f"Field {field_name!r} must be a 64-hex SHA-256 string.")
    if not cleaned.isascii():
        raise PackIntegrityError(
            f"Invalid SHA-256 in {field_name!r}: non-ASCII characters are forbidden."
        )
    try:
        return validate_sha256(cleaned)
    except BlobError as exc:
        raise PackIntegrityError(f"Invalid SHA-256 in {field_name!r}: {exc}") from exc


def _digests_equal(actual: str, expected: str, *, field_name: str) -> bool:
    """Compare two hex digests in constant time, rejecting non-ASCII cleanly."""
    try:
        actual_bytes = actual.strip().lower().encode("ascii")
        expected_bytes = expected.strip().lower().encode("ascii")
    except UnicodeEncodeError as exc:
        raise PackIntegrityError(f"Invalid non-ASCII checksum in {field_name!r}.") from exc
    return hmac.compare_digest(actual_bytes, expected_bytes)


def _validate_portable_metadata(raw: Any, *, field_path: str) -> dict[str, PortableScalar]:
    if not isinstance(raw, dict):
        raise PackIntegrityError(f"{field_path} must be a JSON object.")
    out: dict[str, PortableScalar] = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            raise PackIntegrityError(f"{field_path} keys must be strings.")
        child_path = f"{field_path}.{key}"
        if contains_private_path(key):
            raise NdaPackExportError(f"Private/local filesystem path rejected at {child_path}.")
        _assert_no_private_paths(value, child_path)
        key_low = key.strip().lower()
        if key in FORBIDDEN_COMMERCIAL_KEYS or key_low in _FORBIDDEN_COMMERCIAL_KEYS_LOWER:
            raise ToSViolationError(
                f"Forbidden commercial ToS key {key!r} rejected at {child_path}."
            )
        if isinstance(value, (dict, list, tuple)):
            raise ToSViolationError(
                f"Nested non-scalar metadata at {child_path} is forbidden in portable spec packs."
            )
        if key not in PORTABLE_METADATA_ALLOWED_KEYS:
            raise ToSViolationError(
                f"Non-portable metadata key {key!r} at {child_path} is forbidden; "
                "only allowlisted flat scalar engineering metadata keys are permitted."
            )
        if value is not None and not isinstance(value, (str, int, float, bool)):
            raise PackIntegrityError(f"Unsupported scalar value at {child_path}.")
        if isinstance(value, float) and not math.isfinite(value):
            raise PackIntegrityError(f"Non-finite float at {child_path}.")
        out[key] = value
    return out


def _validate_portable_conditions(raw: Any, *, field_path: str) -> dict[str, PortableScalar]:
    if not isinstance(raw, dict):
        raise PackIntegrityError(f"{field_path} must be a JSON object.")
    out: dict[str, PortableScalar] = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            raise PackIntegrityError(f"{field_path} keys must be strings.")
        child_path = f"{field_path}.{key}"
        if contains_private_path(key):
            raise NdaPackExportError(f"Private/local filesystem path rejected at {child_path}.")
        _assert_no_private_paths(value, child_path)
        key_low = key.strip().lower()
        if key in FORBIDDEN_COMMERCIAL_KEYS or key_low in _FORBIDDEN_COMMERCIAL_KEYS_LOWER:
            raise ToSViolationError(
                f"Forbidden commercial ToS key {key!r} rejected at {child_path}."
            )
        if isinstance(value, (dict, list, tuple)):
            raise ToSViolationError(
                f"Nested non-scalar condition value at {child_path} is forbidden in spec packs."
            )
        if value is not None and not isinstance(value, (str, int, float, bool)):
            raise PackIntegrityError(f"Unsupported condition value at {child_path}.")
        if isinstance(value, float) and not math.isfinite(value):
            raise PackIntegrityError(f"Non-finite float at {child_path}.")
        out[key] = value
    return out


_ANCILLARY_STRING_KEYS: frozenset[str] = frozenset({"note", "unit", "x_unit", "y_unit"})


def _validate_portable_value_json(
    value_type: ValueType,
    value_json: Any,
) -> dict[str, Any]:
    if not isinstance(value_json, dict):
        raise PackIntegrityError("SpecClaim value_json must be a JSON object.")
    assert_pack_tos_and_nda_safe(value_json, path="$.value_json")
    try:
        validate_spec_claim_payload(value_type, value_json, {})
    except ValueError as exc:
        raise PackIntegrityError(f"Invalid SpecClaim value_json: {exc}") from exc

    allowed_keys_map: dict[ValueType, frozenset[str]] = {
        ValueType.SCALAR: frozenset({"value", "unit", "typical", "min", "max", "note"}),
        ValueType.RANGE: frozenset({"min", "max", "typical", "unit", "note"}),
        ValueType.BOOL: frozenset({"value", "note"}),
        ValueType.ENUM: frozenset({"value", "note"}),
        ValueType.LIST: frozenset({"values", "value", "unit", "note"}),
        ValueType.CURVE: frozenset({"points", "x", "y", "x_unit", "y_unit", "note"}),
        ValueType.TABLE: frozenset({"headers", "rows", "note"}),
    }
    allowed_keys = allowed_keys_map[value_type]
    for key, val in value_json.items():
        if key not in allowed_keys:
            raise ToSViolationError(
                f"Unexpected key {key!r} in {value_type.value} SpecClaim value_json."
            )
        if key in _ANCILLARY_STRING_KEYS:
            if isinstance(val, (dict, list, tuple)):
                raise ToSViolationError(
                    f"Nested container not allowed at value_json.{key} for {value_type.value}."
                )
            if val is not None and not isinstance(val, str):
                raise PackIntegrityError(
                    f"Ancillary field value_json.{key} must be a scalar string or null "
                    f"for {value_type.value}."
                )
            continue
        if value_type in (ValueType.SCALAR, ValueType.RANGE, ValueType.BOOL, ValueType.ENUM):
            if isinstance(val, (dict, list, tuple)):
                raise ToSViolationError(
                    f"Nested container not allowed at value_json.{key} for {value_type.value}."
                )
            if (
                value_type in (ValueType.SCALAR, ValueType.RANGE)
                and key in ("value", "typical", "min", "max")
                and val is not None
                and not _is_finite_number(val)
            ):
                raise PackIntegrityError(
                    f"{value_type.value} claim {key!r} must be a finite number or null."
                )
        elif value_type == ValueType.LIST and key in ("values", "value"):
            if not isinstance(val, list):
                raise PackIntegrityError(f"LIST claim {key!r} must be a list.")
            for idx, item in enumerate(val):
                if isinstance(item, (dict, list, tuple)):
                    raise ToSViolationError(
                        f"LIST claim {key}[{idx}] must be a flat scalar in portable spec packs."
                    )
                if item is not None and not isinstance(item, (str, int, float, bool)):
                    raise PackIntegrityError(f"Unsupported scalar value at LIST {key}[{idx}].")
                if isinstance(item, float) and not math.isfinite(item):
                    raise PackIntegrityError(f"Non-finite float at LIST {key}[{idx}].")
        elif value_type == ValueType.CURVE:
            if key == "points":
                _validate_curve_points(val, field_path="$.value_json.points")
            elif key in ("x", "y"):
                if not isinstance(val, list):
                    raise PackIntegrityError(
                        f"CURVE claim {key!r} must be a list of finite numbers."
                    )
                for idx, item in enumerate(val):
                    if isinstance(item, (dict, list, tuple)):
                        raise ToSViolationError(
                            f"Nested container not allowed at CURVE value_json.{key}[{idx}]."
                        )
                    if not _is_finite_number(item):
                        raise PackIntegrityError(
                            f"CURVE claim {key}[{idx}] must be a finite number."
                        )
        elif value_type == ValueType.TABLE:
            if key == "headers":
                if not isinstance(val, list):
                    raise PackIntegrityError("TABLE claim 'headers' must be a list of strings.")
                for idx, h in enumerate(val):
                    if isinstance(h, (dict, list, tuple)):
                        raise ToSViolationError(
                            f"Nested container not allowed at TABLE headers[{idx}]."
                        )
                    if not isinstance(h, str):
                        raise PackIntegrityError("TABLE claim 'headers' must be a list of strings.")
            elif key == "rows":
                if not isinstance(val, list):
                    raise PackIntegrityError("TABLE claim 'rows' must be a list.")
                for r_idx, row in enumerate(val):
                    if isinstance(row, list):
                        for c_idx, cell in enumerate(row):
                            if isinstance(cell, (dict, list, tuple)):
                                raise ToSViolationError(
                                    f"Nested container not allowed in TABLE row[{r_idx}][{c_idx}]."
                                )
                            if cell is not None and not isinstance(cell, (str, int, float, bool)):
                                raise PackIntegrityError(
                                    f"Unsupported scalar cell in TABLE row[{r_idx}][{c_idx}]."
                                )
                            if isinstance(cell, float) and not math.isfinite(cell):
                                raise PackIntegrityError(
                                    f"Non-finite float in TABLE row[{r_idx}][{c_idx}]."
                                )
                    elif isinstance(row, dict):
                        for col_key, cell in row.items():
                            if not isinstance(col_key, str):
                                raise PackIntegrityError(
                                    f"TABLE row[{r_idx}] keys must be strings."
                                )
                            if isinstance(cell, (dict, list, tuple)):
                                raise ToSViolationError(
                                    f"Nested container not allowed in TABLE row[{r_idx}].{col_key}."
                                )
                            if cell is not None and not isinstance(cell, (str, int, float, bool)):
                                raise PackIntegrityError(
                                    f"Unsupported scalar cell in TABLE row[{r_idx}].{col_key}."
                                )
                            if isinstance(cell, float) and not math.isfinite(cell):
                                raise PackIntegrityError(
                                    f"Non-finite float in TABLE row[{r_idx}].{col_key}."
                                )
                    else:
                        raise PackIntegrityError(
                            f"TABLE claim row[{r_idx}] must be a flat list or flat scalar object."
                        )
    return dict(value_json)


def _validate_curve_points(
    raw: Any,
    *,
    field_path: str = "$.points_json",
) -> list[list[float]] | list[dict[str, float]]:
    if not isinstance(raw, list):
        raise PackIntegrityError(f"{field_path} must be a list of numeric [x, y] points.")
    if not raw:
        return []
    first = raw[0]
    if isinstance(first, (list, tuple)):
        pairs: list[list[float]] = []
        for idx, pt in enumerate(raw):
            if (
                not isinstance(pt, (list, tuple))
                or len(pt) != 2
                or not _is_finite_number(pt[0])
                or not _is_finite_number(pt[1])
            ):
                raise PackIntegrityError(
                    f"{field_path}[{idx}] must be a 2-element list of finite numbers."
                )
            pairs.append([float(pt[0]), float(pt[1])])
        return pairs
    if isinstance(first, dict):
        dicts: list[dict[str, float]] = []
        for idx, pt in enumerate(raw):
            if not isinstance(pt, dict) or set(pt.keys()) != {"x", "y"}:
                raise PackIntegrityError(
                    f"{field_path}[{idx}] must be an object with exact numeric keys 'x' and 'y'."
                )
            if not _is_finite_number(pt["x"]) or not _is_finite_number(pt["y"]):
                raise PackIntegrityError(f"{field_path}[{idx}] 'x' and 'y' must be finite numbers.")
            dicts.append({"x": float(pt["x"]), "y": float(pt["y"])})
        return dicts
    raise PackIntegrityError(f"{field_path} points must be [x, y] pairs or {{'x', 'y'}} objects.")


class PortableSourceRef(_PortableModel):
    """Frozen portable provenance anchor for a durable SpecClaim."""

    source_doc_sha256: str | None = None
    page_num: int | None = Field(default=None, ge=1)
    section_ref: str | None = None
    repo_url: str | None = None
    commit_sha: str | None = None
    file_path: str | None = None
    line_range: str | None = None
    provider: str | None = None
    fetched_at: datetime | None = None

    @field_validator("source_doc_sha256", mode="before")
    @classmethod
    def _val_sha(cls, value: Any) -> str | None:
        return _validate_optional_sha256(value, field_name="source_doc_sha256")

    @model_validator(mode="after")
    def _val_paths(self) -> PortableSourceRef:
        _assert_no_private_paths(self.model_dump(mode="json"), "$.source_ref")
        return self

    def to_domain(self) -> SourceRef:
        return SourceRef.model_validate(self.model_dump(mode="python"))


class PortableSpecClaim(_PortableModel):
    """Frozen portable durable SpecClaim forbidding distributor_api and project scope."""

    claim_id: str = Field(default_factory=new_id, min_length=1)
    scope: Scope = Scope.GLOBAL
    subject_key: str = Field(min_length=1)
    package_code: str | None = None
    attr_key: str = Field(min_length=1)
    value_type: ValueType
    value_json: dict[str, Any]
    conditions_json: dict[str, PortableScalar] = Field(default_factory=dict)
    source_tier: SourceTier
    source_ref: PortableSourceRef
    verbatim_quote: str | None = None
    extractor_id: str = Field(min_length=1)
    verification_status: VerificationStatus = VerificationStatus.UNVERIFIED
    confidence: float = Field(default=0.8, ge=0.0, le=1.0, allow_inf_nan=False)
    has_conflict: bool = False
    created_at: datetime = Field(default_factory=utc_now)
    superseded_by: str | None = None
    resolution_note: str | None = None

    @field_validator("scope", mode="after")
    @classmethod
    def _val_scope(cls, value: Scope) -> Scope:
        return _assert_global_scope(value, label="SpecClaim")

    @field_validator("source_tier", mode="after")
    @classmethod
    def _val_tier(cls, value: SourceTier) -> SourceTier:
        return _assert_durable_source_tier(value, label="SpecClaim.source_tier")

    @field_validator("conditions_json", mode="before")
    @classmethod
    def _val_conds(cls, value: Any) -> dict[str, PortableScalar]:
        return _validate_portable_conditions(value or {}, field_path="$.claim.conditions_json")

    @model_validator(mode="after")
    def _val_all(self) -> PortableSpecClaim:
        _validate_portable_value_json(self.value_type, self.value_json)
        _assert_no_private_paths(self.model_dump(mode="json"), "$.claim")
        return self

    def to_domain(self) -> SpecClaim:
        return SpecClaim(
            claim_id=self.claim_id,
            scope=self.scope,
            subject_key=self.subject_key,
            package_code=self.package_code,
            attr_key=self.attr_key,
            value_type=self.value_type,
            value_json=dict(self.value_json),
            conditions_json=dict(self.conditions_json),
            source_tier=self.source_tier,
            source_ref=self.source_ref.to_domain(),
            verbatim_quote=self.verbatim_quote,
            extractor_id=self.extractor_id,
            verification_status=self.verification_status,
            confidence=self.confidence,
            has_conflict=self.has_conflict,
            created_at=self.created_at,
            superseded_by=self.superseded_by,
            resolution_note=self.resolution_note,
        )


class PortablePinRecord(_PortableModel):
    """Frozen portable PinRecord forbidding distributor_api provenance."""

    pin_number: str = Field(min_length=1)
    ball_coord: str | None = None
    pin_name: str = Field(min_length=1)
    alt_functions: list[str] = Field(default_factory=list)
    power_domain: str | None = None
    abs_max_min_v: float | None = Field(default=None, allow_inf_nan=False)
    abs_max_max_v: float | None = Field(default=None, allow_inf_nan=False)
    direction: PinDirection = PinDirection.BIDIR
    active_polarity: ActivePolarity = ActivePolarity.NA
    diff_pair_group: str | None = None
    diff_polarity: DiffPolarity = DiffPolarity.NA
    strapping_role: str | None = None
    power_sequence_group: str | None = None
    errata_notes: list[str] = Field(default_factory=list)
    source_tier: SourceTier = SourceTier.DATASHEET_LLM_UNVERIFIED
    source_doc_sha256: str | None = None
    pdf_page: int | None = Field(default=None, ge=1)
    verbatim_quote: str | None = None

    @field_validator(
        "ball_coord",
        "power_domain",
        "diff_pair_group",
        "strapping_role",
        "power_sequence_group",
        "verbatim_quote",
        mode="before",
    )
    @classmethod
    def _norm_opt_str(cls, value: Any) -> Any:
        return _blank_to_none(value)

    @field_validator("source_doc_sha256", mode="before")
    @classmethod
    def _val_sha(cls, value: Any) -> str | None:
        return _validate_optional_sha256(value, field_name="PinRecord.source_doc_sha256")

    @field_validator("source_tier", mode="after")
    @classmethod
    def _val_tier(cls, value: SourceTier) -> SourceTier:
        return _assert_durable_source_tier(value, label="PinRecord.source_tier")

    @model_validator(mode="after")
    def _val_invariants(self) -> PortablePinRecord:
        PinRecord.model_validate(self.model_dump(mode="python"))
        _assert_no_private_paths(self.model_dump(mode="json"), "$.pinmap.pins")
        return self

    def to_domain(self) -> PinRecord:
        return PinRecord.model_validate(self.model_dump(mode="python"))


class PortablePowerSequenceRule(_PortableModel):
    """Frozen portable PowerSequenceRule."""

    seq_id: str = Field(default_factory=new_id, min_length=1)
    rail_name: str = Field(min_length=1)
    nominal_v: float | None = Field(default=None, allow_inf_nan=False)
    min_v: float | None = Field(default=None, allow_inf_nan=False)
    max_v: float | None = Field(default=None, allow_inf_nan=False)
    direction_phase: PowerPhase = PowerPhase.POWER_UP
    order_index: int = Field(ge=0)
    dependency_rule: str | None = None
    min_delay_s: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    max_delay_s: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    monotonic_required: bool = False
    source_doc_sha256: str | None = None
    pdf_page: int | None = Field(default=None, ge=1)
    verbatim_quote: str | None = None

    @field_validator("dependency_rule", "verbatim_quote", mode="before")
    @classmethod
    def _norm_opt_str(cls, value: Any) -> Any:
        return _blank_to_none(value)

    @field_validator("source_doc_sha256", mode="before")
    @classmethod
    def _val_sha(cls, value: Any) -> str | None:
        return _validate_optional_sha256(value, field_name="PowerSequenceRule.source_doc_sha256")

    @model_validator(mode="after")
    def _val_invariants(self) -> PortablePowerSequenceRule:
        PowerSequenceRule.model_validate(self.model_dump(mode="python"))
        _assert_no_private_paths(self.model_dump(mode="json"), "$.pinmap.power_sequencing")
        return self

    def to_domain(self) -> PowerSequenceRule:
        return PowerSequenceRule.model_validate(self.model_dump(mode="python"))


class PortablePinMap(_PortableModel):
    """Frozen portable PinMap forbidding distributor_api provenance and opaque metadata."""

    pinmap_id: str = Field(default_factory=new_id, min_length=1)
    scope: Scope = Scope.GLOBAL
    base_electrical_key: str = Field(min_length=1)
    package_code: str = Field(min_length=1)
    pin_count: int = Field(default=0, ge=0)
    primary_source_tier: SourceTier = SourceTier.DATASHEET_LLM_UNVERIFIED
    source_doc_sha256: str | None = None
    verification_status: VerificationStatus = VerificationStatus.UNVERIFIED
    pins: list[PortablePinRecord] = Field(default_factory=list)
    power_sequencing: list[PortablePowerSequenceRule] = Field(default_factory=list)
    metadata: dict[str, PortableScalar] = Field(default_factory=dict)
    content_hash: str = ""
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @field_validator("scope", mode="after")
    @classmethod
    def _val_scope(cls, value: Scope) -> Scope:
        return _assert_global_scope(value, label="PinMap")

    @field_validator("primary_source_tier", mode="after")
    @classmethod
    def _val_primary_tier(cls, value: SourceTier) -> SourceTier:
        return _assert_durable_source_tier(value, label="PinMap.primary_source_tier")

    @field_validator("source_doc_sha256", mode="before")
    @classmethod
    def _val_sha(cls, value: Any) -> str | None:
        return _validate_optional_sha256(value, field_name="PinMap.source_doc_sha256")

    @field_validator("metadata", mode="before")
    @classmethod
    def _val_meta(cls, value: Any) -> dict[str, PortableScalar]:
        return _validate_portable_metadata(value or {}, field_path="$.pinmap.metadata")

    @model_validator(mode="after")
    def _val_invariants(self) -> PortablePinMap:
        for pin in self.pins:
            _assert_durable_source_tier(pin.source_tier, label="PinRecord.source_tier")
        self.to_domain()
        _assert_no_private_paths(self.model_dump(mode="json"), "$.pinmap")
        return self

    def to_domain(self) -> PinMap:
        return PinMap(
            pinmap_id=self.pinmap_id,
            scope=self.scope,
            base_electrical_key=self.base_electrical_key,
            package_code=self.package_code,
            pin_count=self.pin_count,
            primary_source_tier=self.primary_source_tier,
            source_doc_sha256=self.source_doc_sha256,
            verification_status=self.verification_status,
            pins=[p.to_domain() for p in self.pins],
            power_sequencing=[r.to_domain() for r in self.power_sequencing],
            metadata=dict(self.metadata),
            content_hash=self.content_hash,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


class PortableOpennessOverride(_PortableModel):
    """Frozen portable OpennessOverride."""

    identifier: str = Field(min_length=1)
    openness_class: OpennessClass
    evidence_url_or_ref: str = Field(min_length=1)
    commit_sha: str | None = None
    file_path: str | None = None
    line_range: str | None = None
    compatible_string: str | None = None
    note: str | None = None
    created_at: datetime = Field(default_factory=utc_now)

    @field_validator("commit_sha", mode="after")
    @classmethod
    def _val_commit_sha(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_commit_sha40(value)

    @model_validator(mode="after")
    def _val_paths(self) -> PortableOpennessOverride:
        _assert_no_private_paths(self.model_dump(mode="json"), "$.openness_override")
        return self

    def to_domain(self) -> OpennessOverride:
        return OpennessOverride.model_validate(self.model_dump(mode="python"))


class PortableDesignCollateral(_PortableModel):
    """Frozen portable Layer-D DesignCollateral with strict metadata and scope guards."""

    collateral_id: str = Field(default_factory=new_id, min_length=1)
    scope: Scope = Scope.GLOBAL
    base_electrical_key: str = Field(min_length=1)
    package_code: str = ""
    collateral_type: CollateralType
    doc_code: str | None = None
    title: str = Field(min_length=1)
    summary: str | None = None
    severity: CollateralSeverity = CollateralSeverity.WARNING
    affected_pins: list[str] = Field(default_factory=list)
    affected_revisions: list[str] = Field(default_factory=list)
    source_url: str | None = None
    blob_sha256: str | None = None
    published_at: datetime | None = None
    acknowledged_default: bool = False
    metadata: dict[str, PortableScalar] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @field_validator("scope", mode="after")
    @classmethod
    def _val_scope(cls, value: Scope) -> Scope:
        return _assert_global_scope(value, label="DesignCollateral")

    @field_validator("blob_sha256", mode="before")
    @classmethod
    def _val_sha(cls, value: Any) -> str | None:
        return _validate_optional_sha256(value, field_name="DesignCollateral.blob_sha256")

    @field_validator("metadata", mode="before")
    @classmethod
    def _val_meta(cls, value: Any) -> dict[str, PortableScalar]:
        return _validate_portable_metadata(value or {}, field_path="$.design_collateral.metadata")

    @model_validator(mode="after")
    def _val_all(self) -> PortableDesignCollateral:
        self.to_domain()
        _assert_no_private_paths(self.model_dump(mode="json"), "$.design_collateral")
        return self

    def to_domain(self) -> DesignCollateral:
        return DesignCollateral(
            collateral_id=self.collateral_id,
            scope=self.scope,
            base_electrical_key=self.base_electrical_key,
            package_code=self.package_code,
            collateral_type=self.collateral_type,
            doc_code=self.doc_code,
            title=self.title,
            summary=self.summary,
            severity=self.severity,
            affected_pins=list(self.affected_pins),
            affected_revisions=list(self.affected_revisions),
            source_url=self.source_url,
            blob_sha256=self.blob_sha256,
            published_at=self.published_at,
            acknowledged_default=self.acknowledged_default,
            metadata=dict(self.metadata),
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


class PortableBehavioralCurve(_PortableModel):
    """Frozen portable BehavioralCurve matching Migration v4 ``behavioral_curves`` columns."""

    curve_id: str = Field(min_length=1)
    scope: Scope = Scope.GLOBAL
    base_electrical_key: str = Field(min_length=1)
    package_code: str = ""
    curve_type: CurveType
    x_key: str = Field(min_length=1)
    x_unit: str = ""
    y_key: str = Field(min_length=1)
    y_unit: str = ""
    conditions_json: dict[str, PortableScalar] = Field(default_factory=dict)
    points_json: list[list[float]] | list[dict[str, float]] = Field(default_factory=list)
    source_tier: SourceTier
    source_vendor: str | None = None
    source_blob_sha256: str | None = None
    metadata_json: dict[str, PortableScalar] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @field_validator("scope", mode="after")
    @classmethod
    def _val_scope(cls, value: Scope) -> Scope:
        return _assert_global_scope(value, label="BehavioralCurve")

    @field_validator("source_tier", mode="after")
    @classmethod
    def _val_tier(cls, value: SourceTier) -> SourceTier:
        return _assert_durable_source_tier(value, label="BehavioralCurve.source_tier")

    @field_validator("source_blob_sha256", mode="before")
    @classmethod
    def _val_sha(cls, value: Any) -> str | None:
        return _validate_optional_sha256(value, field_name="BehavioralCurve.source_blob_sha256")

    @field_validator("conditions_json", mode="before")
    @classmethod
    def _val_conds(cls, value: Any) -> dict[str, PortableScalar]:
        return _validate_portable_conditions(
            value or {}, field_path="$.behavioral_curve.conditions_json"
        )

    @field_validator("metadata_json", mode="before")
    @classmethod
    def _val_meta(cls, value: Any) -> dict[str, PortableScalar]:
        return _validate_portable_metadata(
            value or {}, field_path="$.behavioral_curve.metadata_json"
        )

    @field_validator("points_json", mode="before")
    @classmethod
    def _val_points(cls, value: Any) -> list[list[float]] | list[dict[str, float]]:
        return _validate_curve_points(value, field_path="$.behavioral_curve.points_json")

    @model_validator(mode="after")
    def _val_invariants(self) -> PortableBehavioralCurve:
        try:
            validate_canonical_curve_axes(
                self.curve_type,
                self.x_key,
                self.x_unit,
                self.y_key,
                self.y_unit,
            )
            self.to_domain()
        except ValueError as exc:
            raise PackIntegrityError(str(exc)) from exc
        _assert_no_private_paths(self.model_dump(mode="json"), "$.behavioral_curve")
        return self

    def to_domain(self) -> BehavioralCurve:
        pts = [
            CurvePoint(x=pt["x"], y=pt["y"])
            if isinstance(pt, dict)
            else CurvePoint(x=pt[0], y=pt[1])
            for pt in self.points_json
        ]
        return BehavioralCurve(
            curve_id=self.curve_id,
            scope=self.scope,
            base_electrical_key=self.base_electrical_key,
            package_code=self.package_code,
            curve_type=self.curve_type,
            x_key=self.x_key,
            x_unit=self.x_unit,
            y_key=self.y_key,
            y_unit=self.y_unit,
            conditions_json=dict(self.conditions_json),
            points=pts,
            source_tier=self.source_tier,
            source_vendor=self.source_vendor,
            source_blob_sha256=self.source_blob_sha256,
            metadata_json=dict(self.metadata_json),
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


class SpecPackPayload(_PortableModel):
    """Canonical durable owned engineering payload inside a spec pack."""

    schema_version: Literal["epf.spec_pack.v1"] = SPEC_PACK_SCHEMA_VERSION
    created_at: datetime = Field(default_factory=utc_now)
    mpn_filter: list[str] = Field(default_factory=list)
    claims: list[PortableSpecClaim] = Field(default_factory=list)
    pinmaps: list[PortablePinMap] = Field(default_factory=list)
    openness_overrides: list[PortableOpennessOverride] = Field(default_factory=list)
    design_collateral: list[PortableDesignCollateral] = Field(default_factory=list)
    behavioral_curves: list[PortableBehavioralCurve] = Field(default_factory=list)

    @model_validator(mode="after")
    def _val_paths(self) -> SpecPackPayload:
        _assert_no_private_paths(self.mpn_filter, "$.payload.mpn_filter")
        return self


class SpecPackManifest(_PortableModel):
    """Manifest describing a portable spec pack and SHA-256 checksums."""

    schema_version: Literal["epf.spec_pack.v1"] = SPEC_PACK_SCHEMA_VERSION
    created_at: datetime = Field(default_factory=utc_now)
    files: dict[str, str] = Field(default_factory=dict)
    payload_sha256: str | None = None
    counts: dict[str, int] = Field(default_factory=dict)

    @field_validator("files", mode="after")
    @classmethod
    def _val_files(cls, value: dict[str, str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for name, digest in value.items():
            if name != "pack.json":
                raise PackIntegrityError(f"Unexpected file entry in manifest.files: {name!r}")
            if not digest.isascii():
                raise PackIntegrityError(
                    f"Invalid manifest checksum for {name!r}: non-ASCII characters are forbidden."
                )
            try:
                out[name] = validate_sha256(digest)
            except BlobError as exc:
                raise PackIntegrityError(f"Invalid manifest checksum for {name!r}: {exc}") from exc
        return out

    @field_validator("payload_sha256", mode="before")
    @classmethod
    def _val_payload_sha(cls, value: Any) -> str | None:
        return _validate_optional_sha256(value, field_name="manifest.payload_sha256")

    @field_validator("counts", mode="after")
    @classmethod
    def _val_counts(cls, value: dict[str, int]) -> dict[str, int]:
        for key, count in value.items():
            if key not in _SECTION_KEYS:
                raise PackIntegrityError(f"Unexpected section key in manifest.counts: {key!r}")
            if isinstance(count, bool) or count < 0:
                raise PackIntegrityError(f"Invalid negative/bool count for {key!r}: {count!r}")
        return value


class SpecPackJsonWrapper(_PortableModel):
    """Strict top-level wrapper for JSON spec packs (forbids extra keys like 'offers')."""

    manifest: SpecPackManifest
    payload: SpecPackPayload


class SpecPackExportReport(EpfModel):
    """Result summary returned by ``export_spec_pack``."""

    out_path: str
    format: str
    schema_version: str = SPEC_PACK_SCHEMA_VERSION
    sha256: str
    counts: dict[str, int]
    skipped_distributor_claims: int = 0
    skipped_distributor_curves: int = 0


class SpecPackVerifyReport(EpfModel):
    """Result summary returned by ``verify_spec_pack``."""

    ok: bool
    pack_path: str
    format: str
    schema_version: str
    sha256: str
    counts: dict[str, int]
    warnings: list[str] = Field(default_factory=list)


class SpecPackImportReport(EpfModel):
    """Result summary returned by ``import_spec_pack``."""

    pack_path: str
    format: str
    schema_version: str
    dry_run: bool
    sha256: str
    counts: dict[str, int]
    imported: dict[str, int]
    skipped: dict[str, int]
    warnings: list[str] = Field(default_factory=list)


def _validate_portable_model[TModel: BaseModel](
    model_cls: type[TModel],
    raw_data: Any,
    *,
    context: str,
) -> TModel:
    """Validate against a strict portable model, preserving domain SpecPackError subclasses."""
    try:
        return model_cls.model_validate(raw_data)
    except ValidationError as exc:
        nda_err: NdaPackExportError | None = None
        tos_err: ToSViolationError | None = None
        integrity_err: PackIntegrityError | None = None
        for err in exc.errors():
            ctx = err.get("ctx")
            inner = ctx.get("error") if isinstance(ctx, dict) else None
            if isinstance(inner, NdaPackExportError) and nda_err is None:
                nda_err = inner
            elif isinstance(inner, ToSViolationError) and tos_err is None:
                tos_err = inner
            elif isinstance(inner, PackIntegrityError) and integrity_err is None:
                integrity_err = inner
            elif err.get("type") == "extra_forbidden":
                loc = err.get("loc") or ()
                offending = str(loc[-1]) if loc else ""
                if (
                    offending in FORBIDDEN_COMMERCIAL_KEYS
                    or offending.strip().lower() in _FORBIDDEN_COMMERCIAL_KEYS_LOWER
                ) and tos_err is None:
                    tos_err = ToSViolationError(
                        f"Forbidden commercial ToS key {offending!r} rejected in {context}."
                    )
        if nda_err is not None:
            raise nda_err from None
        if tos_err is not None:
            raise tos_err from None
        if integrity_err is not None:
            raise integrity_err from None
        raise PackIntegrityError(f"Invalid {context} schema: {exc}") from exc


def _canonical_json_bytes(obj: Any) -> bytes:
    return orjson.dumps(obj, option=orjson.OPT_SORT_KEYS)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _table_exists(db: Database, table_name: str) -> bool:
    row = db.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _counts_for_payload(payload: SpecPackPayload) -> dict[str, int]:
    return {
        "claims": len(payload.claims),
        "pinmaps": len(payload.pinmaps),
        "openness_overrides": len(payload.openness_overrides),
        "design_collateral": len(payload.design_collateral),
        "behavioral_curves": len(payload.behavioral_curves),
    }


def assert_pack_tos_and_nda_safe(data: Any, *, path: str = "$") -> None:
    """Recursively reject commercial ToS keys, distributor_api tiers, project scope, and paths."""
    seen: set[int] = set()
    stack: list[tuple[Any, str]] = [(data, path)]

    while stack:
        node, cur_path = stack.pop()
        if isinstance(node, str):
            if contains_private_path(node):
                raise NdaPackExportError(f"Private/local filesystem path rejected at {cur_path}.")
            continue
        if isinstance(node, dict):
            nid = id(node)
            if nid in seen:
                continue
            seen.add(nid)
            for key, value in node.items():
                key_str = str(key)
                key_low = key_str.strip().lower()
                child_path = f"{cur_path}.{key_str}"

                if (
                    key_str in FORBIDDEN_COMMERCIAL_KEYS
                    or key_low in _FORBIDDEN_COMMERCIAL_KEYS_LOWER
                ):
                    raise ToSViolationError(
                        f"Forbidden commercial ToS key {key_str!r} rejected at {child_path}."
                    )
                if (
                    key_low in ("source_tier", "primary_source_tier")
                    and isinstance(value, str)
                    and value.strip().lower() == SourceTier.DISTRIBUTOR_API.value
                ):
                    raise ToSViolationError(
                        f"Forbidden {key_low}='distributor_api' rejected at {child_path}."
                    )
                if (
                    key_low == "scope"
                    and isinstance(value, str)
                    and value.strip().lower() == Scope.PROJECT.value
                ):
                    raise NdaPackExportError(f"Project/NDA-scoped record rejected at {child_path}.")
                if key_low == "is_custom_nda" and bool(value):
                    raise NdaPackExportError(
                        f"Custom NDA record (is_custom_nda=true) rejected at {child_path}."
                    )
                if contains_private_path(key_str):
                    raise NdaPackExportError(
                        f"Private/local filesystem path rejected in key at {child_path}."
                    )
                stack.append((value, child_path))
            continue
        if isinstance(node, (list, tuple)):
            nid = id(node)
            if nid in seen:
                continue
            seen.add(nid)
            for idx, item in enumerate(node):
                stack.append((item, f"{cur_path}[{idx}]"))


def _assert_no_project_only_digests(
    data: Any,
    *,
    project_db: Database | None,
    project_blobs: BlobStore | None,
    global_blobs: BlobStore | None,
    path: str = "$",
) -> None:
    if project_db is None and project_blobs is None:
        return
    seen: set[int] = set()
    stack: list[tuple[Any, str]] = [(data, path)]
    while stack:
        node, cur_path = stack.pop()
        if isinstance(node, str):
            if is_digest_project_only(
                node,
                project_db=project_db,
                project_blobs=project_blobs,
                global_blobs=global_blobs,
            ) or contains_project_only_digest(
                node,
                project_db=project_db,
                project_blobs=project_blobs,
                global_blobs=global_blobs,
            ):
                raise NdaPackExportError(
                    f"Project-local NDA blob digest rejected in spec pack at {cur_path}."
                )
        elif isinstance(node, dict):
            nid = id(node)
            if nid in seen:
                continue
            seen.add(nid)
            for k, v in node.items():
                if isinstance(k, str) and contains_project_only_digest(
                    k,
                    project_db=project_db,
                    project_blobs=project_blobs,
                    global_blobs=global_blobs,
                ):
                    raise NdaPackExportError(
                        f"Project-local NDA blob digest rejected in key at {cur_path}.{k}."
                    )
                stack.append((v, f"{cur_path}.{k}"))
        elif isinstance(node, (list, tuple)):
            nid = id(node)
            if nid in seen:
                continue
            seen.add(nid)
            for idx, item in enumerate(node):
                stack.append((item, f"{cur_path}[{idx}]"))


def _collect_nda_part_identifiers(db: Database | None) -> tuple[set[str], set[str]]:
    """Return ``(nda_base_keys_lower, nda_mpns_upper)`` for parts with NDA/project ownership."""
    keys_low: set[str] = set()
    mpns_up: set[str] = set()
    if db is None or not _table_exists(db, "parts"):
        return keys_low, mpns_up
    rows = db.connection.execute(
        """
        SELECT base_electrical_key, mpn_norm, mpn_display
        FROM parts
        WHERE LOWER(scope) = 'project' OR is_custom_nda != 0
        """
    ).fetchall()
    for row in rows:
        bkey = str(row["base_electrical_key"] or "").strip()
        if bkey:
            keys_low.add(bkey.lower())
        for raw_mpn in (row["mpn_norm"], row["mpn_display"]):
            if raw_mpn:
                norm = normalize_mpn(str(raw_mpn))
                if norm:
                    mpns_up.add(norm)
    return keys_low, mpns_up


def _is_identifier_nda_owned(
    ident: str,
    *,
    nda_keys_low: set[str],
    nda_mpns_up: set[str],
) -> bool:
    cleaned = ident.strip()
    if not cleaned:
        return False
    if cleaned.lower() in nda_keys_low:
        return True
    if normalize_mpn(cleaned) in nda_mpns_up:
        return True
    if ":" in cleaned:
        prefix, suffix = cleaned.split(":", 1)
        if prefix.strip() and suffix.strip():
            derived = derive_base_electrical_key(
                canonicalize_manufacturer(prefix), normalize_mpn(suffix)
            )
            if derived.lower() in nda_keys_low:
                return True
    return False


def _preflight_payload_nda_ownership(
    payload: SpecPackPayload,
    *,
    global_db: Database | None,
    project_db: Database | None,
    project_blobs: BlobStore | None,
    global_blobs: BlobStore | None,
    context: str,
) -> None:
    """Batch ownership preflight rejecting NDA-owned targets and project-only blob digests."""
    g_keys, g_mpns = _collect_nda_part_identifiers(global_db)
    p_keys, p_mpns = _collect_nda_part_identifiers(project_db)
    nda_keys_low = g_keys | p_keys
    nda_mpns_up = g_mpns | p_mpns

    if nda_keys_low or nda_mpns_up:
        for claim in payload.claims:
            if _is_identifier_nda_owned(
                claim.subject_key, nda_keys_low=nda_keys_low, nda_mpns_up=nda_mpns_up
            ):
                raise NdaPackExportError(
                    f"Refusing to {context} SpecClaim {claim.claim_id!r} for NDA/project part "
                    f"{claim.subject_key!r}."
                )
        for pm in payload.pinmaps:
            if _is_identifier_nda_owned(
                pm.base_electrical_key, nda_keys_low=nda_keys_low, nda_mpns_up=nda_mpns_up
            ):
                raise NdaPackExportError(
                    f"Refusing to {context} PinMap {pm.pinmap_id!r} for NDA/project part "
                    f"{pm.base_electrical_key!r}."
                )
        for col in payload.design_collateral:
            if _is_identifier_nda_owned(
                col.base_electrical_key, nda_keys_low=nda_keys_low, nda_mpns_up=nda_mpns_up
            ):
                raise NdaPackExportError(
                    f"Refusing to {context} DesignCollateral {col.collateral_id!r} for NDA/project "
                    f"part {col.base_electrical_key!r}."
                )
        for curve in payload.behavioral_curves:
            if _is_identifier_nda_owned(
                curve.base_electrical_key, nda_keys_low=nda_keys_low, nda_mpns_up=nda_mpns_up
            ):
                raise NdaPackExportError(
                    f"Refusing to {context} BehavioralCurve {curve.curve_id!r} for NDA/project "
                    f"part {curve.base_electrical_key!r}."
                )
        for ov in payload.openness_overrides:
            if _is_identifier_nda_owned(
                ov.identifier, nda_keys_low=nda_keys_low, nda_mpns_up=nda_mpns_up
            ):
                raise NdaPackExportError(
                    f"Refusing to {context} OpennessOverride {ov.identifier!r} for NDA/project "
                    "part."
                )

    _assert_no_project_only_digests(
        payload.model_dump(mode="json"),
        project_db=project_db,
        project_blobs=project_blobs,
        global_blobs=global_blobs,
        path="$.payload",
    )


def _preflight_destination_scope_collisions(
    payload: SpecPackPayload,
    global_db: Database | None,
) -> None:
    """Reject importing global rows whose IDs collide with existing scope='project' rows."""
    if global_db is None:
        return
    conn = global_db.connection
    if payload.claims and _table_exists(global_db, "spec_claims"):
        for claim in payload.claims:
            row = conn.execute(
                "SELECT scope FROM spec_claims WHERE claim_id = ?",
                (claim.claim_id,),
            ).fetchone()
            if row is not None and str(row["scope"]).strip().lower() != Scope.GLOBAL.value:
                raise NdaPackExportError(
                    f"Cross-scope collision on spec_claims.claim_id={claim.claim_id!r}: "
                    f"existing destination scope is {row['scope']!r}."
                )

    if payload.pinmaps and _table_exists(global_db, "pinmaps"):
        for pm in payload.pinmaps:
            row = conn.execute(
                "SELECT scope FROM pinmaps WHERE pinmap_id = ?",
                (pm.pinmap_id,),
            ).fetchone()
            if row is not None and str(row["scope"]).strip().lower() != Scope.GLOBAL.value:
                raise NdaPackExportError(
                    f"Cross-scope collision on pinmaps.pinmap_id={pm.pinmap_id!r}: "
                    f"existing destination scope is {row['scope']!r}."
                )

    if payload.design_collateral and _table_exists(global_db, "design_collateral"):
        for col in payload.design_collateral:
            row = conn.execute(
                "SELECT scope FROM design_collateral WHERE collateral_id = ?",
                (col.collateral_id,),
            ).fetchone()
            if row is not None and str(row["scope"]).strip().lower() != Scope.GLOBAL.value:
                raise NdaPackExportError(
                    f"Cross-scope collision on design_collateral.collateral_id="
                    f"{col.collateral_id!r}: existing destination scope is {row['scope']!r}."
                )

    if payload.behavioral_curves and _table_exists(global_db, "behavioral_curves"):
        for curve in payload.behavioral_curves:
            row = conn.execute(
                "SELECT scope FROM behavioral_curves WHERE curve_id = ?",
                (curve.curve_id,),
            ).fetchone()
            if row is not None and str(row["scope"]).strip().lower() != Scope.GLOBAL.value:
                raise NdaPackExportError(
                    f"Cross-scope collision on behavioral_curves.curve_id={curve.curve_id!r}: "
                    f"existing destination scope is {row['scope']!r}."
                )


def _resolve_pack_format(out_path: Path, pack_format: str | None) -> str:
    if pack_format is not None:
        norm = pack_format.strip().lower()
        if norm in ("json", "tar.gz", "tgz"):
            return "tar.gz" if norm == "tgz" else norm
        raise SpecPackError(
            f"Unsupported pack format {pack_format!r}; expected 'json' or 'tar.gz'."
        )
    name_low = out_path.name.lower()
    if name_low.endswith(".tar.gz") or name_low.endswith(".tgz"):
        return "tar.gz"
    return "json"


def _atomic_write_bytes(target: Path, content: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(dir=target.parent, prefix=".tmp-pack-")
    tmp_path = Path(raw_tmp)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _resolve_allowed_keys(
    global_db: Database,
    mpn_filters: Sequence[str] | None,
    *,
    project_db: Database | None,
) -> tuple[set[str] | None, list[str]]:
    """Resolve MPN/canonical-key filters to ``base_electrical_key`` set; reject NDA targets."""
    if not mpn_filters:
        return None, []

    cleaned = [m.strip() for m in mpn_filters if m.strip()]
    if not cleaned:
        return None, []

    allowed_keys: set[str] = set()
    for target in cleaned:
        norm = normalize_mpn(target)
        derived: str | None = None
        mfr_norm: str | None = None
        mpn_part_norm: str | None = None
        if ":" in target:
            prefix, suffix = target.split(":", 1)
            if prefix.strip() and suffix.strip():
                mfr_norm = canonicalize_manufacturer(prefix)
                mpn_part_norm = normalize_mpn(suffix)
                derived = derive_base_electrical_key(mfr_norm, mpn_part_norm)

        # Refuse if target matches a project/NDA part in either DB.
        for candidate_db in (project_db, global_db):
            if candidate_db is None or not _table_exists(candidate_db, "parts"):
                continue
            rows = candidate_db.connection.execute(
                """
                SELECT base_electrical_key, scope, is_custom_nda
                FROM parts
                WHERE base_electrical_key = ?
                   OR base_electrical_key = ?
                   OR mpn_norm = ?
                   OR UPPER(mpn_display) = UPPER(?)
                   OR (manufacturer_norm = ? AND mpn_norm = ?)
                """,
                (
                    target,
                    derived or target,
                    norm,
                    target,
                    mfr_norm or "",
                    mpn_part_norm or "",
                ),
            ).fetchall()
            for row in rows:
                if str(row["scope"]).strip().lower() == Scope.PROJECT.value or bool(
                    row["is_custom_nda"]
                ):
                    raise NdaPackExportError(
                        f"Refusing to export project/NDA-scoped part {target!r}."
                    )
                if candidate_db is global_db:
                    allowed_keys.add(str(row["base_electrical_key"]))
        allowed_keys.add(target)
        if derived is not None:
            allowed_keys.add(derived)

    return allowed_keys, sorted(dict.fromkeys(cleaned))


def _load_curves_rows(
    db: Database,
    allowed_keys: set[str] | None,
) -> tuple[list[PortableBehavioralCurve], int]:
    if not _table_exists(db, "behavioral_curves"):
        return [], 0
    rows = db.connection.execute(
        "SELECT * FROM behavioral_curves "
        "ORDER BY base_electrical_key, package_code, curve_type, curve_id"
    ).fetchall()
    curves: list[PortableBehavioralCurve] = []
    skipped_dist = 0
    for row in rows:
        base_key = str(row["base_electrical_key"])
        if allowed_keys is not None and base_key not in allowed_keys:
            continue
        if str(row["scope"]).strip().lower() == Scope.PROJECT.value:
            raise NdaPackExportError(
                f"Refusing to export project/NDA-scoped behavioral curve {row['curve_id']!r}."
            )
        if str(row["source_tier"]).strip().lower() == SourceTier.DISTRIBUTOR_API.value:
            skipped_dist += 1
            continue
        meta_raw = orjson.loads(row["metadata_json"])
        if isinstance(meta_raw, dict) and "source_filename" in meta_raw:
            _assert_no_private_paths(
                meta_raw["source_filename"],
                "$.behavioral_curve.metadata_json.source_filename",
            )
            meta_clean: Any = {k: v for k, v in meta_raw.items() if k != "source_filename"}
        else:
            meta_clean = meta_raw
        raw_curve = {
            "curve_id": str(row["curve_id"]),
            "scope": str(row["scope"]),
            "base_electrical_key": base_key,
            "package_code": str(row["package_code"] or ""),
            "curve_type": str(row["curve_type"]),
            "x_key": str(row["x_key"]),
            "x_unit": str(row["x_unit"] or ""),
            "y_key": str(row["y_key"]),
            "y_unit": str(row["y_unit"] or ""),
            "conditions_json": orjson.loads(row["conditions_json"]),
            "points_json": orjson.loads(row["points_json"]),
            "source_tier": str(row["source_tier"]),
            "source_vendor": row["source_vendor"],
            "source_blob_sha256": row["source_blob_sha256"],
            "metadata_json": meta_clean,
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }
        curves.append(
            _validate_portable_model(
                PortableBehavioralCurve,
                raw_curve,
                context=f"behavioral_curve {row['curve_id']!r}",
            )
        )
    return curves, skipped_dist


def export_spec_pack(
    global_db: Database,
    out_path: Path,
    *,
    pack_format: str | None = None,
    mpn_filters: Sequence[str] | None = None,
    openness_db_path: Path | None = None,
    project_db: Database | None = None,
    project_blobs: BlobStore | None = None,
    global_blobs: BlobStore | None = None,
) -> SpecPackExportReport:
    """Export durable, non-NDA, non-commercial owned engineering data to a spec pack."""
    fmt = _resolve_pack_format(out_path, pack_format)
    allowed_keys, normalized_filters = _resolve_allowed_keys(
        global_db, mpn_filters, project_db=project_db
    )

    # Unfiltered global export must reject any NDA/project part present in global_db.
    if allowed_keys is None:
        g_nda_keys, _g_nda_mpns = _collect_nda_part_identifiers(global_db)
        if g_nda_keys:
            sample = ", ".join(sorted(g_nda_keys)[:5])
            raise NdaPackExportError(
                "Refusing unfiltered export while global DB contains project/NDA part(s): "
                f"{sample}."
            )

    # 1. SpecClaims (durable tiers only; block project scope).
    claims: list[PortableSpecClaim] = []
    skipped_distributor_claims = 0
    if _table_exists(global_db, "spec_claims"):
        rows = global_db.connection.execute(
            "SELECT * FROM spec_claims WHERE superseded_by IS NULL "
            "ORDER BY subject_key, attr_key, claim_id"
        ).fetchall()
        for row in rows:
            subj = str(row["subject_key"])
            if allowed_keys is not None and subj not in allowed_keys:
                continue
            if str(row["scope"]).strip().lower() == Scope.PROJECT.value:
                raise NdaPackExportError(
                    f"Refusing to export project/NDA-scoped SpecClaim {row['claim_id']!r}."
                )
            claim = global_db._row_to_claim(row)
            if claim.source_tier == SourceTier.DISTRIBUTOR_API:
                skipped_distributor_claims += 1
                continue
            claims.append(
                _validate_portable_model(
                    PortableSpecClaim,
                    claim.model_dump(mode="json"),
                    context=f"SpecClaim {claim.claim_id!r}",
                )
            )

    # 2. PinMaps + PowerSequencing (reject distributor_api tiers & non-portable metadata).
    pinmaps: list[PortablePinMap] = []
    if _table_exists(global_db, "pinmaps"):
        pm_rows = global_db.connection.execute(
            "SELECT * FROM pinmaps ORDER BY base_electrical_key, package_code"
        ).fetchall()
        from epf.silicon_truth.pinmap_store import _hydrate_pinmap

        for row in pm_rows:
            bkey = str(row["base_electrical_key"])
            if allowed_keys is not None and bkey not in allowed_keys:
                continue
            if str(row["scope"]).strip().lower() == Scope.PROJECT.value:
                raise NdaPackExportError(
                    f"Refusing to export project/NDA-scoped PinMap {row['pinmap_id']!r}."
                )
            pm = _hydrate_pinmap(global_db.connection, row)
            pinmaps.append(
                _validate_portable_model(
                    PortablePinMap,
                    pm.model_dump(mode="json"),
                    context=f"PinMap {pm.pinmap_id!r}",
                )
            )

    # 3. DesignCollateral.
    collateral_items: list[PortableDesignCollateral] = []
    if _table_exists(global_db, "design_collateral"):
        from epf.silicon_truth.collateral import _row_to_collateral

        c_rows = global_db.connection.execute(
            "SELECT * FROM design_collateral "
            "ORDER BY base_electrical_key, collateral_type, collateral_id"
        ).fetchall()
        for row in c_rows:
            bkey = str(row["base_electrical_key"])
            if allowed_keys is not None and bkey not in allowed_keys:
                continue
            if str(row["scope"]).strip().lower() == Scope.PROJECT.value:
                raise NdaPackExportError(
                    f"Refusing to export project/NDA-scoped collateral {row['collateral_id']!r}."
                )
            col = _row_to_collateral(row)
            collateral_items.append(
                _validate_portable_model(
                    PortableDesignCollateral,
                    col.model_dump(mode="json"),
                    context=f"DesignCollateral {col.collateral_id!r}",
                )
            )

    # 4. BehavioralCurves (optional Migration v4 table).
    curves, skipped_distributor_curves = _load_curves_rows(global_db, allowed_keys)

    # 5. OpennessOverrides (optional if openness_db_path passed and exists).
    overrides: list[PortableOpennessOverride] = []
    if openness_db_path is not None and openness_db_path.is_file():
        with OpennessStore(openness_db_path, read_only=True) as ostore:
            all_overrides = ostore.list_overrides()
            if allowed_keys is not None:
                allowed_low = {k.lower() for k in allowed_keys}
                allowed_norm = {normalize_mpn(k).lower() for k in allowed_keys}
                for key in allowed_keys:
                    if ":" in key:
                        allowed_norm.add(normalize_mpn(key.split(":", 1)[1]).lower())
                filtered_ov = [
                    ov
                    for ov in all_overrides
                    if ov.identifier.lower() in allowed_low
                    or normalize_mpn(ov.identifier).lower() in allowed_norm
                ]
            else:
                filtered_ov = all_overrides
            for ov in filtered_ov:
                overrides.append(
                    _validate_portable_model(
                        PortableOpennessOverride,
                        ov.model_dump(mode="json"),
                        context=f"OpennessOverride {ov.identifier!r}",
                    )
                )

    now = utc_now()
    payload = _validate_portable_model(
        SpecPackPayload,
        {
            "schema_version": SPEC_PACK_SCHEMA_VERSION,
            "created_at": now,
            "mpn_filter": normalized_filters,
            "claims": [c.model_dump(mode="json") for c in claims],
            "pinmaps": [p.model_dump(mode="json") for p in pinmaps],
            "openness_overrides": [o.model_dump(mode="json") for o in overrides],
            "design_collateral": [d.model_dump(mode="json") for d in collateral_items],
            "behavioral_curves": [b.model_dump(mode="json") for b in curves],
        },
        context="spec pack payload",
    )

    _preflight_payload_nda_ownership(
        payload,
        global_db=global_db,
        project_db=project_db,
        project_blobs=project_blobs,
        global_blobs=global_blobs,
        context="export",
    )

    payload_dict = payload.model_dump(mode="json")
    assert_pack_tos_and_nda_safe(payload_dict)

    payload_bytes = _canonical_json_bytes(payload_dict)
    payload_sha = _sha256_hex(payload_bytes)
    counts = _counts_for_payload(payload)

    if fmt == "json":
        manifest = _validate_portable_model(
            SpecPackManifest,
            {
                "schema_version": SPEC_PACK_SCHEMA_VERSION,
                "created_at": now,
                "payload_sha256": payload_sha,
                "counts": counts,
            },
            context="JSON spec pack manifest",
        )
        wrapper = _validate_portable_model(
            SpecPackJsonWrapper,
            {
                "manifest": manifest.model_dump(mode="json"),
                "payload": payload_dict,
            },
            context="JSON spec pack wrapper",
        )
        out_bytes = _canonical_json_bytes(wrapper.model_dump(mode="json"))
    else:
        manifest = _validate_portable_model(
            SpecPackManifest,
            {
                "schema_version": SPEC_PACK_SCHEMA_VERSION,
                "created_at": now,
                "files": {"pack.json": payload_sha},
                "payload_sha256": payload_sha,
                "counts": counts,
            },
            context="tar.gz spec pack manifest",
        )
        manifest_bytes = _canonical_json_bytes(manifest.model_dump(mode="json"))
        buf = io.BytesIO()
        with (
            gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz,
            tarfile.open(fileobj=gz, mode="w") as tf,
        ):
            for arc_name, data_bytes in (
                ("manifest.json", manifest_bytes),
                ("pack.json", payload_bytes),
            ):
                info = tarfile.TarInfo(name=arc_name)
                info.size = len(data_bytes)
                info.mtime = 0
                info.mode = 0o644
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                tf.addfile(info, io.BytesIO(data_bytes))
        out_bytes = buf.getvalue()

    _atomic_write_bytes(out_path, out_bytes)
    return SpecPackExportReport(
        out_path=str(out_path),
        format=fmt,
        schema_version=SPEC_PACK_SCHEMA_VERSION,
        sha256=_sha256_hex(out_bytes),
        counts=counts,
        skipped_distributor_claims=skipped_distributor_claims,
        skipped_distributor_curves=skipped_distributor_curves,
    )


class _HashingBoundedReader:
    """Streaming file wrapper computing SHA-256 while enforcing a hard compressed size cap."""

    def __init__(self, raw: BinaryIO, *, max_bytes: int) -> None:
        self._raw = raw
        self._max_bytes = max_bytes
        self._hasher = hashlib.sha256()
        self.bytes_read = 0

    def read(self, size: int = -1) -> bytes:
        remaining = self._max_bytes - self.bytes_read
        to_read = (remaining + 1) if size < 0 else min(size, remaining + 1)
        if to_read <= 0:
            probe = self._raw.read(1)
            if probe:
                raise PackIntegrityError(
                    f"Spec pack file exceeds maximum allowed size ({self._max_bytes} bytes)."
                )
            return b""
        chunk = self._raw.read(to_read)
        if not chunk:
            return b""
        self.bytes_read += len(chunk)
        if self.bytes_read > self._max_bytes:
            raise PackIntegrityError(
                f"Spec pack file exceeds maximum allowed size ({self._max_bytes} bytes)."
            )
        self._hasher.update(chunk)
        return chunk

    def read_all(self) -> bytes:
        chunks: list[bytes] = []
        while True:
            chunk = self.read(_READ_CHUNK_SIZE)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)

    def drain(self) -> None:
        while True:
            chunk = self.read(_READ_CHUNK_SIZE)
            if not chunk:
                break

    def hexdigest(self) -> str:
        return self._hasher.hexdigest()


class _PrefixedReader:
    """Prepend already-peeked magic bytes ahead of a streaming reader."""

    def __init__(self, prefix: bytes, inner: _HashingBoundedReader) -> None:
        self._prefix = prefix
        self._inner = inner

    def read(self, size: int = -1) -> bytes:
        if not self._prefix:
            return self._inner.read(size)
        if size < 0:
            head = self._prefix
            self._prefix = b""
            return head + self._inner.read(-1)
        if size <= len(self._prefix):
            head = self._prefix[:size]
            self._prefix = self._prefix[size:]
            return head
        head = self._prefix
        self._prefix = b""
        tail = self._inner.read(size - len(head))
        return head + tail


class _BoundedReadStream:
    """Bounded streaming wrapper enforcing cumulative decompressed byte and metadata limits."""

    def __init__(self, stream: BinaryIO, *, max_bytes: int, active_cap: int | None = None) -> None:
        self._stream = stream
        self._max_bytes = max_bytes
        self._active_cap = max_bytes if active_cap is None else min(max_bytes, active_cap)
        self.bytes_read = 0

    def set_active_cap(self, cap: int) -> None:
        self._active_cap = min(self._max_bytes, cap)

    def read(self, size: int = -1) -> bytes:
        effective_limit = min(self._max_bytes, self._active_cap)
        remaining = effective_limit - self.bytes_read
        if remaining < 0:
            raise PackIntegrityError(
                f"Decompressed spec pack exceeds allowed stream limit ({effective_limit} bytes)."
            )
        to_read = (remaining + 1) if size < 0 else min(size, remaining + 1)
        if to_read == 0:
            probe = self._stream.read(1)
            if probe:
                raise PackIntegrityError(
                    f"Decompressed spec pack exceeds allowed stream limit "
                    f"({effective_limit} bytes)."
                )
            return b""
        chunk = self._stream.read(to_read)
        if not chunk:
            return b""
        self.bytes_read += len(chunk)
        if self.bytes_read > effective_limit:
            raise PackIntegrityError(
                f"Decompressed spec pack exceeds allowed stream limit ({effective_limit} bytes)."
            )
        return chunk

    def drain(self) -> None:
        while True:
            chunk = self.read(_READ_CHUNK_SIZE)
            if not chunk:
                break


def _validate_tar_member(member: tarfile.TarInfo) -> str:
    if member.issym() or member.islnk():
        raise PackIntegrityError(f"Tar archive contains forbidden link member: {member.name!r}")
    if not member.isfile():
        raise PackIntegrityError(
            f"Tar archive contains forbidden non-regular member: {member.name!r}"
        )
    raw_name = member.name
    if not raw_name or "\\" in raw_name or raw_name.startswith("/"):
        raise PackIntegrityError(f"Tar archive contains unsafe member path: {raw_name!r}")
    posix = PurePosixPath(raw_name)
    if posix.is_absolute() or ".." in posix.parts:
        raise PackIntegrityError(f"Tar archive contains path traversal member: {raw_name!r}")
    if member.size < 0 or member.size > MAX_MEMBER_BYTES:
        raise PackIntegrityError(
            f"Tar archive member {raw_name!r} exceeds allowed size ({member.size} bytes)."
        )
    return posix.as_posix()


def _tar_member_metadata_bytes(member: tarfile.TarInfo, global_pax: Mapping[str, str]) -> int:
    total = 512
    total += len(member.name.encode("utf-8", errors="replace"))
    total += len(member.linkname.encode("utf-8", errors="replace"))
    for k, v in member.pax_headers.items():
        total += len(str(k).encode("utf-8", errors="replace"))
        total += len(str(v).encode("utf-8", errors="replace"))
    for k, v in global_pax.items():
        total += len(str(k).encode("utf-8", errors="replace"))
        total += len(str(v).encode("utf-8", errors="replace"))
    return total


def _read_and_verify_pack(
    pack_path: Path,
) -> tuple[str, str, SpecPackManifest, SpecPackPayload]:
    if not pack_path.exists():
        raise PackIntegrityError(f"Spec pack file does not exist: {pack_path}")

    try:
        raw_fh = pack_path.open("rb")
    except OSError as exc:
        raise PackIntegrityError(f"Unable to open spec pack {pack_path}: {exc}") from exc

    with raw_fh:
        st = os.fstat(raw_fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise PackIntegrityError(f"Spec pack path is not a regular file: {pack_path}")
        if st.st_size > MAX_PACK_FILE_BYTES:
            raise PackIntegrityError(
                f"Spec pack file exceeds maximum allowed size "
                f"({st.st_size} > {MAX_PACK_FILE_BYTES} bytes)."
            )

        raw_reader = _HashingBoundedReader(raw_fh, max_bytes=MAX_PACK_FILE_BYTES)
        magic = raw_reader.read(2)
        prefixed = _PrefixedReader(magic, raw_reader)
        is_gzip = len(magic) >= 2 and magic[:2] == b"\x1f\x8b"
        is_tar_ext = pack_path.name.lower().endswith((".tar.gz", ".tgz"))

        if is_gzip or is_tar_ext:
            fmt = "tar.gz"
            members_data: dict[str, bytes] = {}
            allowed_payload_bytes = 0
            total_declared_bytes = 0
            member_count = 0
            cumulative_meta_bytes = 0
            try:
                with gzip.GzipFile(fileobj=cast(BinaryIO, prefixed), mode="rb") as gz:
                    decompressed = _BoundedReadStream(
                        cast(BinaryIO, gz),
                        max_bytes=MAX_UNCOMPRESSED_BYTES,
                        active_cap=MAX_TAR_METADATA_BYTES,
                    )
                    with tarfile.open(
                        fileobj=cast(BinaryIO, decompressed),
                        mode="r|",
                        bufsize=_TAR_STREAM_BUFSIZE,
                    ) as tf:
                        while True:
                            member = tf.next()
                            if member is None:
                                break
                            member_count += 1
                            if member_count > MAX_TAR_MEMBERS:
                                raise PackIntegrityError(
                                    f"Tar archive exceeds maximum allowed member count "
                                    f"({MAX_TAR_MEMBERS})."
                                )
                            cumulative_meta_bytes += _tar_member_metadata_bytes(
                                member, tf.pax_headers
                            )
                            if cumulative_meta_bytes > MAX_TAR_METADATA_BYTES:
                                raise PackIntegrityError(
                                    f"Tar archive metadata/PAX headers exceed allowed limit "
                                    f"({MAX_TAR_METADATA_BYTES} bytes)."
                                )
                            clean_name = _validate_tar_member(member)
                            if clean_name in members_data:
                                raise PackIntegrityError(
                                    f"Tar archive contains duplicate member: {clean_name!r}"
                                )
                            if clean_name not in ("manifest.json", "pack.json"):
                                raise PackIntegrityError(
                                    f"Tar archive contains unexpected member: {clean_name!r}"
                                )
                            total_declared_bytes += member.size
                            if total_declared_bytes > MAX_UNCOMPRESSED_BYTES:
                                raise PackIntegrityError(
                                    f"Tar archive aggregate member size exceeds limit "
                                    f"({MAX_UNCOMPRESSED_BYTES} bytes)."
                                )

                            padded_member_bytes = ((member.size + 511) // 512) * 512
                            allowed_payload_bytes += padded_member_bytes
                            decompressed.set_active_cap(
                                allowed_payload_bytes + MAX_TAR_METADATA_BYTES
                            )

                            extracted = tf.extractfile(member)
                            if extracted is None:
                                raise PackIntegrityError(
                                    f"Unable to read tar member {clean_name!r}"
                                )
                            chunks: list[bytes] = []
                            member_read = 0
                            while True:
                                part = extracted.read(
                                    min(_READ_CHUNK_SIZE, MAX_MEMBER_BYTES - member_read + 1)
                                )
                                if not part:
                                    break
                                member_read += len(part)
                                if member_read > MAX_MEMBER_BYTES:
                                    raise PackIntegrityError(
                                        f"Tar archive member {clean_name!r} exceeded size limit."
                                    )
                                chunks.append(part)
                            members_data[clean_name] = b"".join(chunks)

                    # Drain remaining zero-block padding & verify gzip CRC32/ISIZE trailer.
                    eof_padding_budget = max(MAX_TAR_METADATA_BYTES, tarfile.RECORDSIZE)
                    decompressed.set_active_cap(allowed_payload_bytes + eof_padding_budget)
                    decompressed.drain()
                raw_reader.drain()
            except PackIntegrityError:
                raise
            except (tarfile.TarError, gzip.BadGzipFile, OSError, EOFError) as exc:
                raise PackIntegrityError(f"Invalid .tar.gz spec pack: {exc}") from exc

            file_sha = raw_reader.hexdigest()

            if "manifest.json" not in members_data or "pack.json" not in members_data:
                raise PackIntegrityError(
                    "Tar archive must contain both 'manifest.json' and 'pack.json'."
                )

            try:
                manifest_raw = orjson.loads(members_data["manifest.json"])
            except orjson.JSONDecodeError as exc:
                raise PackIntegrityError(f"Invalid manifest.json in spec pack: {exc}") from exc
            manifest = _validate_portable_model(
                SpecPackManifest, manifest_raw, context="tar.gz spec pack manifest"
            )

            expected_sha = manifest.files.get("pack.json")
            if not expected_sha:
                raise PackIntegrityError("manifest.json is missing checksum for 'pack.json'.")
            actual_sha = _sha256_hex(members_data["pack.json"])
            if not _digests_equal(
                actual_sha, expected_sha, field_name="manifest.files['pack.json']"
            ):
                raise PackIntegrityError(
                    f"Checksum mismatch for pack.json: expected {expected_sha}, got {actual_sha}."
                )
            if manifest.payload_sha256 is not None and not _digests_equal(
                actual_sha, manifest.payload_sha256, field_name="manifest.payload_sha256"
            ):
                raise PackIntegrityError(
                    f"Checksum mismatch for manifest.payload_sha256: "
                    f"expected {manifest.payload_sha256}, got {actual_sha}."
                )

            try:
                payload_raw = orjson.loads(members_data["pack.json"])
            except orjson.JSONDecodeError as exc:
                raise PackIntegrityError(f"Malformed pack.json: {exc}") from exc

            if manifest.schema_version != SPEC_PACK_SCHEMA_VERSION:
                raise PackIntegrityError(
                    f"Unsupported spec pack schema_version {manifest.schema_version!r}; "
                    f"expected {SPEC_PACK_SCHEMA_VERSION!r}."
                )
            assert_pack_tos_and_nda_safe(payload_raw)
            payload = _validate_portable_model(
                SpecPackPayload, payload_raw, context="tar.gz spec pack payload"
            )
            return fmt, file_sha, manifest, payload

        # JSON spec pack path (strictly bounded).
        fmt = "json"
        raw_bytes = prefixed.read(-1)
        if len(raw_bytes) > MAX_UNCOMPRESSED_BYTES:
            raise PackIntegrityError(
                f"JSON spec pack exceeds maximum allowed size ({MAX_UNCOMPRESSED_BYTES} bytes)."
            )
        file_sha = raw_reader.hexdigest()
        try:
            wrapper_raw = orjson.loads(raw_bytes)
        except orjson.JSONDecodeError as exc:
            raise PackIntegrityError(f"Malformed JSON spec pack: {exc}") from exc
        if not isinstance(wrapper_raw, dict):
            raise PackIntegrityError("JSON spec pack must be an object with manifest and payload.")

        # Check top-level extra keys & forbidden commercial payloads before schema validation.
        extra_keys = set(wrapper_raw.keys()) - {"manifest", "payload"}
        if extra_keys:
            for k in sorted(extra_keys):
                if k in FORBIDDEN_COMMERCIAL_KEYS or k.strip().lower() in (
                    _FORBIDDEN_COMMERCIAL_KEYS_LOWER
                ):
                    raise ToSViolationError(
                        f"Forbidden commercial ToS key {k!r} rejected at top-level JSON wrapper."
                    )
            raise PackIntegrityError(
                f"Unexpected top-level key(s) in JSON spec pack wrapper: {sorted(extra_keys)}."
            )
        if "manifest" not in wrapper_raw or "payload" not in wrapper_raw:
            assert_pack_tos_and_nda_safe(wrapper_raw)
            raise PackIntegrityError("JSON spec pack must contain 'manifest' and 'payload' keys.")

        manifest = _validate_portable_model(
            SpecPackManifest, wrapper_raw["manifest"], context="JSON spec pack manifest"
        )
        payload_raw = wrapper_raw["payload"]
        expected_sha = manifest.payload_sha256 or manifest.files.get("pack.json")
        if not expected_sha:
            raise PackIntegrityError("JSON spec pack manifest is missing 'payload_sha256'.")
        actual_sha = _sha256_hex(_canonical_json_bytes(payload_raw))
        if not _digests_equal(actual_sha, expected_sha, field_name="manifest.payload_sha256"):
            raise PackIntegrityError(
                f"Checksum mismatch for JSON payload: expected {expected_sha}, got {actual_sha}."
            )
        if (
            manifest.payload_sha256 is not None
            and "pack.json" in manifest.files
            and not _digests_equal(
                actual_sha,
                manifest.files["pack.json"],
                field_name="manifest.files['pack.json']",
            )
        ):
            raise PackIntegrityError(
                f"Checksum mismatch for manifest.files['pack.json']: "
                f"expected {manifest.files['pack.json']}, got {actual_sha}."
            )

        assert_pack_tos_and_nda_safe(wrapper_raw)
        wrapper = _validate_portable_model(
            SpecPackJsonWrapper, wrapper_raw, context="JSON spec pack wrapper"
        )
        return fmt, file_sha, wrapper.manifest, wrapper.payload


def verify_spec_pack(pack_path: Path) -> SpecPackVerifyReport:
    """Verify checksums, archive safety, schema, ToS, and NDA guards on a spec pack."""
    fmt, file_sha, manifest, payload = _read_and_verify_pack(pack_path)
    actual_counts = _counts_for_payload(payload)
    warnings: list[str] = []
    if manifest.counts and manifest.counts != actual_counts:
        raise PackIntegrityError(
            f"Manifest counts {manifest.counts} do not match payload counts {actual_counts}."
        )
    return SpecPackVerifyReport(
        ok=True,
        pack_path=str(pack_path),
        format=fmt,
        schema_version=payload.schema_version,
        sha256=file_sha,
        counts=actual_counts,
        warnings=warnings,
    )


def _insert_claim_in_conn(
    conn: sqlite3.Connection,
    global_db: Database,
    claim: SpecClaim,
) -> bool:
    """Insert a global SpecClaim inside an already-open transaction; return False if duplicate."""
    existing_same = conn.execute(
        "SELECT scope FROM spec_claims WHERE claim_id = ?",
        (claim.claim_id,),
    ).fetchone()
    if existing_same is not None:
        if str(existing_same["scope"]).strip().lower() != Scope.GLOBAL.value:
            raise NdaPackExportError(
                f"Cross-scope collision on spec_claims.claim_id={claim.claim_id!r}."
            )
        return False

    eff_rel, eff_abs = get_attr_tolerances(claim.attr_key)
    cond_str = canonical_conditions_json(claim.conditions_json)
    norm_cond = orjson.loads(cond_str)
    pkg_key = claim.package_code or ""

    existing_rows = conn.execute(
        """
        SELECT * FROM spec_claims
        WHERE scope = ?
          AND subject_key = ?
          AND COALESCE(package_code, '') = ?
          AND attr_key = ?
          AND conditions_json = ?
          AND superseded_by IS NULL
        """,
        (claim.scope.value, claim.subject_key, pkg_key, claim.attr_key, cond_str),
    ).fetchall()
    existing = [global_db._row_to_claim(r) for r in existing_rows]

    candidate = claim.model_copy(update={"conditions_json": norm_cond})
    active_claims = [*existing, candidate] if candidate.is_active else list(existing)
    group_has_conflict = any_pair_disagrees(active_claims, eff_rel, eff_abs) or any(
        c.has_conflict for c in active_claims
    )
    stored_conflict = group_has_conflict if candidate.is_active else candidate.has_conflict
    stored = candidate.model_copy(update={"has_conflict": stored_conflict})

    conn.execute(
        """
        INSERT INTO spec_claims (
            claim_id, scope, subject_key, package_code, attr_key,
            value_type, value_json, conditions_json, source_tier,
            source_ref_json, verbatim_quote, extractor_id,
            verification_status, confidence, has_conflict,
            created_at, superseded_by, resolution_note
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            stored.claim_id,
            stored.scope.value,
            stored.subject_key,
            stored.package_code,
            stored.attr_key,
            stored.value_type.value,
            _canonical_json_bytes(stored.value_json).decode("utf-8"),
            cond_str,
            stored.source_tier.value,
            stored.source_ref.model_dump_json(),
            stored.verbatim_quote,
            stored.extractor_id,
            stored.verification_status.value,
            stored.confidence,
            int(stored.has_conflict),
            stored.created_at.isoformat(),
            stored.superseded_by,
            stored.resolution_note,
        ),
    )

    if active_claims:
        active_ids = [c.claim_id for c in active_claims]
        placeholders = ",".join("?" for _ in active_ids)
        conn.execute(
            f"UPDATE spec_claims SET has_conflict = ? WHERE claim_id IN ({placeholders})",
            [int(group_has_conflict), *active_ids],
        )
    return True


def _upsert_pinmap_in_conn(conn: sqlite3.Connection, pinmap: PinMap, now: datetime) -> None:
    """Upsert a global PinMap and its children inside an already-open transaction."""
    existing_by_id = conn.execute(
        "SELECT scope FROM pinmaps WHERE pinmap_id = ?",
        (pinmap.pinmap_id,),
    ).fetchone()
    if existing_by_id is not None and str(existing_by_id["scope"]).strip().lower() != (
        Scope.GLOBAL.value
    ):
        raise NdaPackExportError(
            f"Cross-scope collision on pinmaps.pinmap_id={pinmap.pinmap_id!r}."
        )

    content_hash = pinmap.compute_content_hash()
    updated = pinmap.model_copy(update={"content_hash": content_hash, "updated_at": now})

    row = conn.execute(
        """
        INSERT INTO pinmaps (
            pinmap_id, scope, base_electrical_key, package_code, pin_count,
            primary_source_tier, source_doc_sha256, verification_status,
            content_hash, metadata_json, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(scope, base_electrical_key, package_code) DO UPDATE SET
            pin_count = excluded.pin_count,
            primary_source_tier = excluded.primary_source_tier,
            source_doc_sha256 = excluded.source_doc_sha256,
            verification_status = excluded.verification_status,
            content_hash = excluded.content_hash,
            metadata_json = excluded.metadata_json,
            updated_at = excluded.updated_at
        WHERE pinmaps.scope = 'global'
        RETURNING pinmap_id
        """,
        (
            updated.pinmap_id,
            Scope.GLOBAL.value,
            updated.base_electrical_key,
            updated.package_code,
            updated.pin_count,
            updated.primary_source_tier.value,
            updated.source_doc_sha256,
            updated.verification_status.value,
            updated.content_hash,
            _canonical_json_bytes(updated.metadata).decode("utf-8"),
            updated.created_at.isoformat(),
            updated.updated_at.isoformat(),
        ),
    ).fetchone()
    if row is None:
        raise NdaPackExportError(
            f"Cross-scope collision while upserting PinMap {updated.pinmap_id!r}."
        )
    persisted_id = str(row["pinmap_id"])

    conn.execute("DELETE FROM pin_records WHERE pinmap_id = ?", (persisted_id,))
    conn.execute("DELETE FROM power_sequencing WHERE pinmap_id = ?", (persisted_id,))

    if updated.pins:
        conn.executemany(
            """
            INSERT INTO pin_records (
                pinmap_id, pin_number, ball_coord, pin_name, alt_functions_json,
                power_domain, abs_max_min_v, abs_max_max_v, direction,
                active_polarity, diff_pair_group, diff_polarity, strapping_role,
                power_sequence_group, errata_notes_json, source_tier,
                source_doc_sha256, pdf_page, verbatim_quote
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    persisted_id,
                    p.pin_number,
                    p.ball_coord,
                    p.pin_name,
                    _canonical_json_bytes(p.alt_functions).decode("utf-8"),
                    p.power_domain,
                    p.abs_max_min_v,
                    p.abs_max_max_v,
                    p.direction.value,
                    p.active_polarity.value,
                    p.diff_pair_group,
                    p.diff_polarity.value,
                    p.strapping_role,
                    p.power_sequence_group,
                    _canonical_json_bytes(p.errata_notes).decode("utf-8"),
                    p.source_tier.value,
                    p.source_doc_sha256,
                    p.pdf_page,
                    p.verbatim_quote,
                )
                for p in updated.pins
            ],
        )

    if updated.power_sequencing:
        conn.executemany(
            """
            INSERT INTO power_sequencing (
                seq_id, pinmap_id, rail_name, nominal_v, min_v, max_v,
                direction_phase, order_index, dependency_rule, min_delay_s,
                max_delay_s, monotonic_required, source_doc_sha256, pdf_page,
                verbatim_quote
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    r.seq_id,
                    persisted_id,
                    r.rail_name,
                    r.nominal_v,
                    r.min_v,
                    r.max_v,
                    r.direction_phase.value,
                    r.order_index,
                    r.dependency_rule,
                    r.min_delay_s,
                    r.max_delay_s,
                    int(r.monotonic_required),
                    r.source_doc_sha256,
                    r.pdf_page,
                    r.verbatim_quote,
                )
                for r in updated.power_sequencing
            ],
        )


def _upsert_collateral_in_conn(
    conn: sqlite3.Connection,
    record: DesignCollateral,
    now: datetime,
) -> None:
    """Upsert a global DesignCollateral row inside an already-open transaction."""
    row = conn.execute(
        """
        INSERT INTO design_collateral (
            collateral_id, scope, base_electrical_key, package_code, collateral_type,
            doc_code, title, summary, severity, affected_pins_json,
            affected_revisions_json, source_url, blob_sha256, published_at,
            acknowledged_default, metadata_json, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(collateral_id) DO UPDATE SET
            scope = excluded.scope,
            base_electrical_key = excluded.base_electrical_key,
            package_code = excluded.package_code,
            collateral_type = excluded.collateral_type,
            doc_code = excluded.doc_code,
            title = excluded.title,
            summary = excluded.summary,
            severity = excluded.severity,
            affected_pins_json = excluded.affected_pins_json,
            affected_revisions_json = excluded.affected_revisions_json,
            source_url = excluded.source_url,
            blob_sha256 = excluded.blob_sha256,
            published_at = excluded.published_at,
            acknowledged_default = excluded.acknowledged_default,
            metadata_json = excluded.metadata_json,
            updated_at = excluded.updated_at
        WHERE design_collateral.scope = 'global'
        RETURNING collateral_id
        """,
        (
            record.collateral_id,
            Scope.GLOBAL.value,
            record.base_electrical_key,
            record.package_code,
            record.collateral_type.value,
            record.doc_code,
            record.title,
            record.summary,
            record.severity.value,
            _canonical_json_bytes(record.affected_pins).decode("utf-8"),
            _canonical_json_bytes(record.affected_revisions).decode("utf-8"),
            record.source_url,
            record.blob_sha256,
            record.published_at.isoformat() if record.published_at is not None else None,
            int(record.acknowledged_default),
            _canonical_json_bytes(record.metadata).decode("utf-8"),
            record.created_at.isoformat(),
            now.isoformat(),
        ),
    ).fetchone()
    if row is None:
        raise NdaPackExportError(
            f"Cross-scope collision on design_collateral.collateral_id={record.collateral_id!r}."
        )


def _upsert_curve_in_conn(
    conn: sqlite3.Connection,
    curve: BehavioralCurve,
) -> None:
    """Upsert a global BehavioralCurve row inside an already-open transaction."""
    points_payload = [{"x": p.x, "y": p.y} for p in curve.points]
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
        WHERE behavioral_curves.scope = 'global'
        RETURNING curve_id
        """,
        (
            curve.curve_id,
            Scope.GLOBAL.value,
            curve.base_electrical_key,
            curve.package_code,
            curve.curve_type.value,
            curve.x_key,
            curve.x_unit,
            curve.y_key,
            curve.y_unit,
            canonical_conditions_json(curve.conditions_json),
            _canonical_json_bytes(points_payload).decode("utf-8"),
            curve.source_tier.value,
            curve.source_vendor,
            curve.source_blob_sha256,
            _canonical_json_bytes(curve.metadata_json).decode("utf-8"),
            curve.created_at.isoformat(),
            curve.updated_at.isoformat(),
        ),
    ).fetchone()
    if row is None:
        raise NdaPackExportError(
            f"Cross-scope collision on behavioral_curves.curve_id={curve.curve_id!r}."
        )


def _put_override_in_conn(conn: sqlite3.Connection, override: OpennessOverride) -> None:
    """Upsert an OpennessOverride inside an already-open OpennessStore transaction."""
    key = normalize_identifier(override.identifier)
    conn.execute(
        """
        INSERT INTO openness_overrides (
            identifier, identifier_raw, openness_class, evidence_url_or_ref,
            commit_sha, file_path, line_range, compatible_string, note, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(identifier) DO UPDATE SET
            identifier_raw = excluded.identifier_raw,
            openness_class = excluded.openness_class,
            evidence_url_or_ref = excluded.evidence_url_or_ref,
            commit_sha = excluded.commit_sha,
            file_path = excluded.file_path,
            line_range = excluded.line_range,
            compatible_string = excluded.compatible_string,
            note = excluded.note,
            created_at = excluded.created_at
        """,
        (
            key,
            override.identifier,
            override.openness_class.value,
            override.evidence_url_or_ref,
            override.commit_sha,
            override.file_path,
            override.line_range,
            override.compatible_string,
            override.note,
            override.created_at.isoformat(),
        ),
    )


def import_spec_pack(
    pack_path: Path,
    global_db: Database | None,
    *,
    openness_db_path: Path | None = None,
    dry_run: bool = False,
    project_db: Database | None = None,
    project_blobs: BlobStore | None = None,
    global_blobs: BlobStore | None = None,
) -> SpecPackImportReport:
    """Strictly verify and import a spec pack into ``global_db`` (and optional openness DB).

    When ``dry_run=True``, ``global_db`` may be ``None`` (no global DB file created on disk)
    while still running full pack verification, schema/ToS/NDA validation, and project-overlay
    ownership/digest checks.

    Commit boundary note: SQLite does not support atomic cross-database commits across two
    separate database files (``kb.sqlite`` and ``openness/upstream.sqlite``). All mutations
    are staged inside one ``BEGIN IMMEDIATE`` transaction per database before committing; if
    ``kb.sqlite`` commits and the subsequent ``openness/upstream.sqlite`` commit fails, a
    contextual ``SpecPackError`` is raised stating that the KB commit succeeded while the
    openness commit failed and can be safely retried idempotently.
    """
    if not dry_run and global_db is None:
        raise SpecPackError("global_db is required when dry_run=False.")

    # 1. Identical upfront verification & validation for both dry_run=True and dry_run=False.
    fmt, file_sha, manifest, payload = _read_and_verify_pack(pack_path)
    counts = _counts_for_payload(payload)
    if manifest.counts and manifest.counts != counts:
        raise PackIntegrityError(
            f"Manifest counts {manifest.counts} do not match payload counts {counts}."
        )

    _preflight_payload_nda_ownership(
        payload,
        global_db=global_db,
        project_db=project_db,
        project_blobs=project_blobs,
        global_blobs=global_blobs,
        context="import",
    )
    _preflight_destination_scope_collisions(payload, global_db)

    # Pre-materialize every domain object upfront so no conversion can fail mid-transaction.
    domain_claims = [c.to_domain() for c in payload.claims]
    domain_pinmaps = [p.to_domain() for p in payload.pinmaps]
    domain_collateral = [d.to_domain() for d in payload.design_collateral]
    domain_overrides = [o.to_domain() for o in payload.openness_overrides]
    domain_curves = [b.to_domain() for b in payload.behavioral_curves]

    has_collateral_table = (
        True if global_db is None else _table_exists(global_db, "design_collateral")
    )
    has_curves_table = True if global_db is None else _table_exists(global_db, "behavioral_curves")

    imported = {k: 0 for k in counts}
    skipped = {k: 0 for k in counts}
    warnings: list[str] = []

    if domain_collateral and not has_collateral_table:
        warnings.append("Target database has no design_collateral table; migrate to schema v4.")
    if domain_curves and not has_curves_table:
        warnings.append("Target database has no behavioral_curves table; migrate to schema v4.")
    if domain_overrides and openness_db_path is None:
        warnings.append("No openness_db_path provided; skipped importing openness_overrides.")

    if dry_run:
        return SpecPackImportReport(
            pack_path=str(pack_path),
            format=fmt,
            schema_version=payload.schema_version,
            dry_run=True,
            sha256=file_sha,
            counts=counts,
            imported=imported,
            skipped=skipped,
            warnings=warnings,
        )

    # 2. Execute ALL KB mutations inside ONE single atomic SQLite transaction,
    #    staged alongside ONE atomic OpennessStore transaction before sequential commit.
    assert global_db is not None
    now = utc_now()
    conn = global_db.connection
    ostore: OpennessStore | None = None
    kb_committed = False

    conn.execute("BEGIN IMMEDIATE")
    try:
        for claim in domain_claims:
            if _insert_claim_in_conn(conn, global_db, claim):
                imported["claims"] += 1
            else:
                skipped["claims"] += 1

        for pinmap in domain_pinmaps:
            _upsert_pinmap_in_conn(conn, pinmap, now)
            imported["pinmaps"] += 1

        if domain_collateral:
            if has_collateral_table:
                for item in domain_collateral:
                    _upsert_collateral_in_conn(conn, item, now)
                    imported["design_collateral"] += 1
            else:
                skipped["design_collateral"] += len(domain_collateral)

        if domain_curves:
            if has_curves_table:
                for curve in domain_curves:
                    _upsert_curve_in_conn(conn, curve)
                    imported["behavioral_curves"] += 1
            else:
                skipped["behavioral_curves"] += len(domain_curves)

        if domain_overrides:
            if openness_db_path is not None:
                ostore = OpennessStore(openness_db_path)
                ostore._conn.execute("BEGIN IMMEDIATE")
                for ov in domain_overrides:
                    _put_override_in_conn(ostore._conn, ov)
                    imported["openness_overrides"] += 1
            else:
                skipped["openness_overrides"] += len(domain_overrides)

        conn.execute("COMMIT")
        kb_committed = True
        if ostore is not None and ostore._conn.in_transaction:
            try:
                ostore._conn.execute("COMMIT")
            except BaseException as exc:
                if ostore._conn.in_transaction:
                    ostore._conn.execute("ROLLBACK")
                if isinstance(exc, Exception):
                    raise SpecPackError(
                        "Partial spec-pack import: knowledge base commit succeeded "
                        f"({global_db.path}), but openness database commit failed "
                        f"({openness_db_path}): {exc}. Re-running import is idempotent "
                        "and will apply the remaining openness overrides."
                    ) from exc
                raise
    except BaseException:
        if ostore is not None and ostore._conn.in_transaction:
            ostore._conn.execute("ROLLBACK")
        if not kb_committed and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        if ostore is not None:
            ostore.close()

    return SpecPackImportReport(
        pack_path=str(pack_path),
        format=fmt,
        schema_version=payload.schema_version,
        dry_run=False,
        sha256=file_sha,
        counts=counts,
        imported=imported,
        skipped=skipped,
        warnings=warnings,
    )


__all__ = [
    "FORBIDDEN_COMMERCIAL_KEYS",
    "MAX_MEMBER_BYTES",
    "MAX_PACK_FILE_BYTES",
    "MAX_TAR_MEMBERS",
    "MAX_TAR_METADATA_BYTES",
    "MAX_UNCOMPRESSED_BYTES",
    "PORTABLE_METADATA_ALLOWED_KEYS",
    "SPEC_PACK_SCHEMA_VERSION",
    "NdaPackExportError",
    "PackIntegrityError",
    "PortableBehavioralCurve",
    "PortableDesignCollateral",
    "PortableOpennessOverride",
    "PortablePinMap",
    "PortablePinRecord",
    "PortablePowerSequenceRule",
    "PortableSourceRef",
    "PortableSpecClaim",
    "SpecPackError",
    "SpecPackExportReport",
    "SpecPackImportReport",
    "SpecPackJsonWrapper",
    "SpecPackManifest",
    "SpecPackPayload",
    "SpecPackVerifyReport",
    "ToSViolationError",
    "assert_pack_tos_and_nda_safe",
    "export_spec_pack",
    "import_spec_pack",
    "verify_spec_pack",
]
