"""Canonical Pydantic v2 domain models matching docs/SPEC.md §3-§6 & §9."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import IntEnum, StrEnum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator


def _assert_finite_json(obj: Any, path: str) -> None:
    """Recursively reject NaN, +Inf, and -Inf in JSON-like claim payloads."""
    if isinstance(obj, bool):
        return
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float at {path}: {obj!r}")
        return
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"Non-finite Decimal at {path}: {obj!r}")
        return
    if isinstance(obj, dict):
        for key, value in obj.items():
            _assert_finite_json(value, f"{path}.{key}")
        return
    if isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _assert_finite_json(item, f"{path}[{idx}]")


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


def validate_tolerances(rel_tol: float, abs_tol: float) -> None:
    """Validate that numeric tolerances are non-bool, finite, and non-negative."""
    for name, val in (("rel_tol", rel_tol), ("abs_tol", abs_tol)):
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(f"{name} must be a finite non-negative number, got {val!r}")
        try:
            fval = float(val)
        except OverflowError:
            raise ValueError(
                f"{name} must be a finite non-negative number, got {val!r}"
            ) from None
        if not math.isfinite(fval) or fval < 0.0:
            raise ValueError(f"{name} must be a finite non-negative number, got {val!r}")


def validate_spec_claim_payload(
    value_type: ValueType,
    value_json: dict[str, Any],
    conditions_json: dict[str, Any],
) -> None:
    """Validate finite JSON values and value_type-specific structure for a SpecClaim."""
    _assert_finite_json(conditions_json, "conditions_json")
    _assert_finite_json(value_json, "value_json")

    if value_type == ValueType.SCALAR:
        if "value" not in value_json or not _is_finite_number(value_json["value"]):
            raise ValueError("scalar claim value_json must contain a finite numeric 'value'")
        if "unit" not in value_json or not isinstance(value_json["unit"], str):
            raise ValueError("scalar claim value_json must contain a string 'unit'")
    elif value_type == ValueType.RANGE:
        lo = value_json.get("min")
        hi = value_json.get("max")
        if lo is None and hi is None:
            raise ValueError("range claim value_json must specify 'min' and/or 'max'")
        if lo is not None and not _is_finite_number(lo):
            raise ValueError("range claim 'min' must be a finite number")
        if hi is not None and not _is_finite_number(hi):
            raise ValueError("range claim 'max' must be a finite number")
        if lo is not None and hi is not None and lo > hi:
            raise ValueError(f"range claim 'min' ({lo}) must be <= 'max' ({hi})")
        if "unit" in value_json and not isinstance(value_json["unit"], str):
            raise ValueError("range claim 'unit' must be a string")
    elif value_type == ValueType.BOOL:
        if "value" not in value_json or not isinstance(value_json["value"], bool):
            raise ValueError("bool claim value_json must contain a boolean 'value'")
    elif value_type == ValueType.ENUM:
        if "value" not in value_json or not isinstance(value_json["value"], str):
            raise ValueError("enum claim value_json must contain a string 'value'")
    elif value_type == ValueType.LIST:
        if "values" in value_json:
            if not isinstance(value_json["values"], list):
                raise ValueError("list claim 'values' must be a list")
        elif "value" in value_json:
            if not isinstance(value_json["value"], list):
                raise ValueError("list claim 'value' must be a list")
        else:
            raise ValueError("list claim value_json must contain a list under 'values' or 'value'")
    elif value_type == ValueType.CURVE:
        if "points" in value_json:
            if not isinstance(value_json["points"], list):
                raise ValueError("curve claim 'points' must be a list")
        elif not (
            isinstance(value_json.get("x"), list) and isinstance(value_json.get("y"), list)
        ):
            raise ValueError("curve claim value_json must contain 'points' or 'x'/'y' lists")
    elif value_type == ValueType.TABLE and (
        "rows" not in value_json or not isinstance(value_json["rows"], list)
    ):
        raise ValueError("table claim value_json must contain a 'rows' list")


def utc_now() -> datetime:
    """Return timezone-aware current UTC timestamp."""
    return datetime.now(UTC)


def new_id() -> str:
    """Generate a compact UUID4 hex identifier."""
    return uuid4().hex


class SourceTier(StrEnum):
    """6-level trust hierarchy in exact precedence order (highest -> lowest)."""

    MANUFACTURER_STRUCTURED = "manufacturer_structured"
    UPSTREAM_REPO_VERIFIED = "upstream_repo_verified"
    DATASHEET_VERIFIED = "datasheet_verified"
    DISTRIBUTOR_API = "distributor_api"
    DATASHEET_LLM_UNVERIFIED = "datasheet_llm_unverified"
    ANALYTICAL_ESTIMATE = "analytical_estimate"

    @property
    def rank(self) -> int:
        """Return integer rank where 0 is highest trust and 5 is lowest."""
        return _SOURCE_TIER_RANK[self]

    def meets_min_trust(self, min_trust: SourceTier) -> bool:
        """Return True if this tier is at least as trustworthy as ``min_trust``."""
        return self.rank <= min_trust.rank


_SOURCE_TIER_RANK: dict[SourceTier, int] = {
    SourceTier.MANUFACTURER_STRUCTURED: 0,
    SourceTier.UPSTREAM_REPO_VERIFIED: 1,
    SourceTier.DATASHEET_VERIFIED: 2,
    SourceTier.DISTRIBUTOR_API: 3,
    SourceTier.DATASHEET_LLM_UNVERIFIED: 4,
    SourceTier.ANALYTICAL_ESTIMATE: 5,
}


class VerificationStatus(StrEnum):
    """Explicit verification gate status for claims and pin maps."""

    UNVERIFIED = "unverified"
    CROSS_CHECKED = "cross_checked"
    HUMAN_VERIFIED = "human_verified"

    @property
    def rank(self) -> int:
        """Return integer rank where 0 is highest verification."""
        return _VERIFICATION_RANK[self]


_VERIFICATION_RANK: dict[VerificationStatus, int] = {
    VerificationStatus.HUMAN_VERIFIED: 0,
    VerificationStatus.CROSS_CHECKED: 1,
    VerificationStatus.UNVERIFIED: 2,
}


class LifecycleStatus(StrEnum):
    """Component manufacturing lifecycle status."""

    ACTIVE = "active"
    NRND = "nrnd"
    LTB = "ltb"
    EOL = "eol"
    OBSOLETE = "obsolete"
    PREVIEW = "preview"
    UNKNOWN = "unknown"


class PackagingType(StrEnum):
    """Distributor packaging formats affecting MOQ, fees, and attrition."""

    CT = "CT"
    DKR = "DKR"
    TR = "TR"
    TUBE = "TUBE"
    TRAY = "TRAY"
    BULK = "BULK"
    UNKNOWN = "UNKNOWN"


class PcbaTier(StrEnum):
    """PCBA feeder classification (e.g., JLCPCB assembly tiers)."""

    BASIC = "basic"
    PREFERRED = "preferred"
    EXTENDED = "extended"
    NONE = "none"


class Scope(StrEnum):
    """Storage isolation scope (global KB vs. project-local NDA overlay)."""

    GLOBAL = "global"
    PROJECT = "project"


class ConstraintVerdict(StrEnum):
    """Three-valued constraint and gate evaluation outcome."""

    PASS = "PASS"
    FAIL = "FAIL"
    UNKNOWN_SPEC = "UNKNOWN_SPEC"
    UNKNOWN_OPENNESS = "UNKNOWN_OPENNESS"


class OpennessClass(StrEnum):
    """7-state Silicon Openness & Blob/NDA classification taxonomy."""

    OPEN_NO_BLOB = "open_no_blob"
    OPEN_DRIVER_REDISTRIBUTABLE_BLOB = "open_driver_redistributable_blob"
    OPEN_DRIVER_VENDOR_BLOB = "open_driver_vendor_blob"
    OUT_OF_TREE_VENDOR_SDK = "out_of_tree_vendor_sdk"
    NDA_LOCKED = "nda_locked"
    UNOBTAINABLE = "unobtainable"
    UNKNOWN = "unknown"


class ValueType(StrEnum):
    """Typed value representation for SpecClaim payloads."""

    SCALAR = "scalar"
    RANGE = "range"
    ENUM = "enum"
    BOOL = "bool"
    LIST = "list"
    CURVE = "curve"
    TABLE = "table"


class ExitCode(IntEnum):
    """Deterministic CLI exit codes per docs/SPEC.md §3.3."""

    OK = 0
    USAGE_ERROR = 2
    GATE_FAIL = 3
    CONFIG_ERROR = 4
    UPSTREAM_ERROR = 5


class EpfModel(BaseModel):
    """Strict base model for all epf domain contracts."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True, str_strip_whitespace=True)


class DeviceFamily(EpfModel):
    """Optional grouping for silicon/passive series sharing a datasheet or driver."""

    family_id: str = Field(default_factory=new_id)
    manufacturer_norm: str
    family_name: str
    description: str | None = None
    primary_datasheet_sha256: str | None = None
    metadata_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)


class CanonicalPart(EpfModel):
    """Universal Layer-1 canonical part record keyed by (manufacturer_norm, mpn_norm)."""

    part_id: str = Field(default_factory=new_id)
    manufacturer_norm: str
    manufacturer_display: str
    mpn_norm: str
    mpn_display: str
    base_electrical_key: str
    family_id: str | None = None
    category: str | None = None
    is_custom_nda: bool = False
    scope: Scope = Scope.GLOBAL

    # Lifecycle & compliance
    lifecycle_status: LifecycleStatus = LifecycleStatus.UNKNOWN
    rohs_status: str | None = None
    reach_status: str | None = None
    aec_q_grade: str | None = None
    msl_level: str | None = None

    # Mechanical & thermal envelope
    package_code: str | None = None
    length_m: float | None = None
    width_m: float | None = None
    max_height_m: float | None = None
    temp_min_c: float | None = None
    temp_max_c: float | None = None

    # Reference pointers & cached summaries
    primary_datasheet_sha256: str | None = None
    primary_datasheet_url: str | None = None
    ecad_readiness_summary: str | None = None
    pinmap_status_summary: str | None = None
    openness_class_summary: OpennessClass = OpennessClass.UNKNOWN

    description: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @field_validator("temp_max_c")
    @classmethod
    def _validate_temp_range(cls, value: float | None, info: Any) -> float | None:
        temp_min = info.data.get("temp_min_c")
        if value is not None and temp_min is not None and temp_min >= value:
            raise ValueError(f"temp_min_c ({temp_min}) must be less than temp_max_c ({value})")
        return value


class PriceBreak(EpfModel):
    """Quantity price break preserving exact Decimal precision."""

    qty: int = Field(ge=1)
    unit_price: Decimal = Field(ge=Decimal("0"))
    currency: str = "USD"


class DistributorOffer(EpfModel):
    """Short-TTL commercial offer keyed by (provider, distributor_sku)."""

    provider: str
    distributor_sku: str
    part_id: str
    packaging_type: PackagingType = PackagingType.UNKNOWN
    moq: int = Field(default=1, ge=1)
    order_multiple: int = Field(default=1, ge=1)
    stock_qty: int = Field(default=0, ge=0)
    lead_time_weeks: float | None = Field(default=None, ge=0.0)
    price_breaks: list[PriceBreak] = Field(default_factory=list)
    reel_fee: Decimal | None = Field(default=None, ge=Decimal("0"))
    pcba_tier: PcbaTier = PcbaTier.NONE
    product_url: str | None = None
    fetched_at: datetime = Field(default_factory=utc_now)
    ttl_seconds: int = Field(default=3600, ge=0)

    def check_stale(self, now: datetime | None = None) -> bool:
        """Return True if offer age exceeds ``ttl_seconds`` at timestamp ``now``."""
        ref = now if now is not None else utc_now()
        fetched = self.fetched_at if self.fetched_at.tzinfo else self.fetched_at.replace(tzinfo=UTC)
        ref_utc = ref if ref.tzinfo else ref.replace(tzinfo=UTC)
        return ref_utc >= fetched + timedelta(seconds=self.ttl_seconds)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def is_stale(self) -> bool:
        """Computed staleness flag evaluated against current UTC time."""
        return self.check_stale()


class SourceRef(EpfModel):
    """Auditable provenance anchor for a SpecClaim."""

    source_doc_sha256: str | None = None
    page_num: int | None = Field(default=None, ge=1)
    section_ref: str | None = None
    repo_url: str | None = None
    commit_sha: str | None = None
    file_path: str | None = None
    line_range: str | None = None
    provider: str | None = None
    fetched_at: datetime | None = None


class SpecClaim(EpfModel):
    """Immutable-history, evidence-backed engineering or openness specification claim."""

    claim_id: str = Field(default_factory=new_id)
    scope: Scope = Scope.GLOBAL
    subject_key: str
    package_code: str | None = None
    attr_key: str
    value_type: ValueType
    value_json: dict[str, Any]
    conditions_json: dict[str, Any] = Field(default_factory=dict)
    source_tier: SourceTier
    source_ref: SourceRef
    verbatim_quote: str | None = None
    extractor_id: str
    verification_status: VerificationStatus = VerificationStatus.UNVERIFIED
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    has_conflict: bool = False
    created_at: datetime = Field(default_factory=utc_now)
    superseded_by: str | None = None
    resolution_note: str | None = None

    @model_validator(mode="after")
    def _validate_payload(self) -> SpecClaim:
        validate_spec_claim_payload(self.value_type, self.value_json, self.conditions_json)
        return self

    @property
    def is_active(self) -> bool:
        """Return True when this claim has not been superseded."""
        return self.superseded_by is None

    def trust_sort_key(self) -> tuple[int, int, float, float]:
        """Deterministic sort key: lower tuple sorts first (higher trust)."""
        ts = self.created_at.timestamp()
        return (
            self.source_tier.rank,
            self.verification_status.rank,
            -self.confidence,
            -ts,
        )


def _numbers_disagree(
    a: int | float,
    b: int | float,
    *,
    rel_tol: float,
    abs_tol: float,
) -> bool:
    if a == b:
        return False
    if rel_tol == 0.0 and abs_tol == 0.0:
        return True
    fa = float(a)
    fb = float(b)
    diff = abs(fa - fb)
    limit = max(abs_tol, rel_tol * max(abs(fa), abs(fb)))
    return diff > limit


def claims_disagree(
    a: SpecClaim,
    b: SpecClaim,
    *,
    rel_tol: float = 0.01,
    abs_tol: float = 1e-18,
) -> bool:
    """Return True if two claims for the same key/conditions disagree past tolerance."""
    validate_tolerances(rel_tol, abs_tol)
    if a.value_type != b.value_type:
        return True
    va = a.value_json
    vb = b.value_json
    if a.value_type == ValueType.SCALAR:
        na = va.get("value")
        nb = vb.get("value")
        if va.get("unit") != vb.get("unit"):
            return True
        if (
            isinstance(na, (int, float))
            and not isinstance(na, bool)
            and isinstance(nb, (int, float))
            and not isinstance(nb, bool)
        ):
            return _numbers_disagree(na, nb, rel_tol=rel_tol, abs_tol=abs_tol)
        return na != nb
    if a.value_type == ValueType.RANGE:
        if va.get("unit") != vb.get("unit"):
            return True
        for bound in ("min", "max"):
            ba = va.get(bound)
            bb = vb.get(bound)
            if (ba is None) != (bb is None):
                return True
            if ba is not None and bb is not None and _numbers_disagree(
                ba, bb, rel_tol=rel_tol, abs_tol=abs_tol
            ):
                return True
        return False
    return va != vb


def any_pair_disagrees(
    claims: Sequence[SpecClaim],
    rel_tol: float = 0.01,
    abs_tol: float = 1e-18,
) -> bool:
    """Return True if any pair of claims disagrees past the given tolerances."""
    validate_tolerances(rel_tol, abs_tol)
    for idx, head in enumerate(claims):
        if any(
            claims_disagree(head, other, rel_tol=rel_tol, abs_tol=abs_tol)
            for other in claims[idx + 1 :]
        ):
            return True
    return False


class ClaimGroup(EpfModel):
    """Group of claims sharing (scope, subject_key, package_code, attr_key, conditions_json)."""

    scope: Scope = Scope.GLOBAL
    subject_key: str
    package_code: str | None = None
    attr_key: str
    conditions_json: dict[str, Any] = Field(default_factory=dict)
    claims: list[SpecClaim] = Field(default_factory=list)
    rel_tol: float = Field(default=0.01, ge=0.0, allow_inf_nan=False)
    abs_tol: float = Field(default=1e-18, ge=0.0, allow_inf_nan=False)

    @field_validator("rel_tol", "abs_tol", mode="before")
    @classmethod
    def _reject_bool_tolerances(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("Tolerance must be a finite non-negative number, not bool")
        return value

    @model_validator(mode="after")
    def _validate_group_tolerances(self) -> ClaimGroup:
        validate_tolerances(self.rel_tol, self.abs_tol)
        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def active_claims(self) -> list[SpecClaim]:
        """Return non-superseded claims ordered by trust hierarchy."""
        active = [c for c in self.claims if c.is_active]
        return sorted(active, key=lambda c: c.trust_sort_key())

    @computed_field  # type: ignore[prop-decorator]
    @property
    def has_conflict(self) -> bool:
        """Return True if any active claim is flagged or any pair of active claims disagrees."""
        active = self.active_claims
        if any(c.has_conflict for c in active):
            return True
        return any_pair_disagrees(active, rel_tol=self.rel_tol, abs_tol=self.abs_tol)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def effective_claim(self) -> SpecClaim | None:
        """Return highest-trust active claim, or None if no active claims exist."""
        active = self.active_claims
        return active[0] if active else None

    def effective_at_min_trust(self, min_trust: SourceTier) -> SpecClaim | None:
        """Return highest-trust active claim meeting ``min_trust``, if any."""
        for claim in self.active_claims:
            if claim.source_tier.meets_min_trust(min_trust):
                return claim
        return None


class QuotaEntry(EpfModel):
    """Per-provider API rate-limit snapshot embedded in EnvelopeMeta."""

    remaining_day: int | None = None
    limit_day: int | None = None
    remaining_minute: int | None = None
    limit_minute: int | None = None
    reset_at: datetime | None = None


class EnvelopeMeta(EpfModel):
    """Standard metadata section for CLI JSON envelopes."""

    schema_version: str = "1"
    cache_hit: bool = False
    stale: bool = False
    degraded: bool = False
    quota: dict[str, QuotaEntry] = Field(default_factory=dict)
    timing_ms: int = Field(default=0, ge=0)


class CliEnvelope[T](EpfModel):
    """Standardized JSON response envelope per docs/SPEC.md §3.3."""

    ok: bool
    data: T
    warnings: list[str] = Field(default_factory=list)
    meta: EnvelopeMeta = Field(default_factory=EnvelopeMeta)
