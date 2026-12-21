"""Pydantic v2 schemas for PinMap, PowerSequencing, OpenSymbolV1, and verify-symbol."""

from __future__ import annotations

import hashlib
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

import orjson
from pydantic import Field, field_validator, model_validator

from epf.core.models import (
    EpfModel,
    Scope,
    SourceTier,
    VerificationStatus,
    new_id,
    utc_now,
)


def _blank_to_none(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return value


class PinDirection(StrEnum):
    """Canonical electrical direction of a physical pin/ball per docs/SPEC.md §7.1."""

    IN = "in"
    OUT = "out"
    BIDIR = "bidir"
    POWER_IN = "power_in"
    POWER_OUT = "power_out"
    OPEN_DRAIN = "open_drain"
    PASSIVE = "passive"
    NC = "nc"
    DNC = "dnc"


class ActivePolarity(StrEnum):
    """Active logic polarity for enable/reset/interrupt signals."""

    HIGH = "high"
    LOW = "low"
    NA = "na"


class DiffPolarity(StrEnum):
    """Differential pair polarity half."""

    P = "P"
    N = "N"
    NA = "na"


class PowerPhase(StrEnum):
    """Power-sequencing phase direction."""

    POWER_UP = "power_up"
    POWER_DOWN = "power_down"


class SymbolDefectCode(StrEnum):
    """Deterministic defect codes emitted by the verify-symbol gate (SPEC.md §7.4)."""

    PIN_COUNT_MISMATCH = "PIN_COUNT_MISMATCH"
    UNKNOWN_PIN_OR_BALL = "UNKNOWN_PIN_OR_BALL"
    MISSING_PIN_OR_BALL = "MISSING_PIN_OR_BALL"
    PIN_NAME_MISMATCH = "PIN_NAME_MISMATCH"
    DIFF_PAIR_POLARITY_SWAP = "DIFF_PAIR_POLARITY_SWAP"
    POWER_DOMAIN_MISMATCH = "POWER_DOMAIN_MISMATCH"
    DIRECTION_CONFLICT = "DIRECTION_CONFLICT"
    MISSING_STRAPPING_ANNOTATION = "MISSING_STRAPPING_ANNOTATION"
    UNVERIFIED_PINMAP_GROUND_TRUTH = "UNVERIFIED_PINMAP_GROUND_TRUTH"
    ACTIVE_ERRATA_ON_PIN = "ACTIVE_ERRATA_ON_PIN"
    MISSING_POWER_SEQUENCE_GROUP = "MISSING_POWER_SEQUENCE_GROUP"


class DefectSeverity(StrEnum):
    """Severity of a verify-symbol finding."""

    ERROR = "error"
    WARNING = "warning"


class PinCompatibilityClass(StrEnum):
    """Alternate pinout compatibility classification from PinMap diffing."""

    DROP_IN_PIN_COMPATIBLE = "drop_in_pin_compatible"
    FOOTPRINT_COMPATIBLE_REPIN = "footprint_compatible_repin"
    RE_LAYOUT = "re_layout"


class PinRecord(EpfModel):
    """Single physical pin or BGA ball record inside a PinMap."""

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
        "source_doc_sha256",
        "verbatim_quote",
        mode="before",
    )
    @classmethod
    def _normalize_optional_strings(cls, value: Any) -> Any:
        return _blank_to_none(value)

    @field_validator("diff_polarity", mode="before")
    @classmethod
    def _normalize_diff_polarity(cls, value: Any) -> Any:
        if value is None or (isinstance(value, str) and not value.strip()):
            return DiffPolarity.NA
        if isinstance(value, str):
            upper = value.strip().upper()
            if upper in ("P", "+"):
                return DiffPolarity.P
            if upper in ("N", "-"):
                return DiffPolarity.N
            if upper == "NA":
                return DiffPolarity.NA
        return value

    @field_validator("active_polarity", mode="before")
    @classmethod
    def _normalize_active_polarity(cls, value: Any) -> Any:
        if value is None or (isinstance(value, str) and not value.strip()):
            return ActivePolarity.NA
        return value

    @model_validator(mode="after")
    def _validate_invariants(self) -> PinRecord:
        if (
            self.abs_max_min_v is not None
            and self.abs_max_max_v is not None
            and self.abs_max_min_v >= self.abs_max_max_v
        ):
            raise ValueError(
                f"Pin {self.pin_number!r}: abs_max_min_v ({self.abs_max_min_v}) "
                f"must be strictly less than abs_max_max_v ({self.abs_max_max_v})"
            )

        if self.diff_pair_group is not None and self.diff_polarity == DiffPolarity.NA:
            raise ValueError(
                f"Pin {self.pin_number!r}: diff_pair_group {self.diff_pair_group!r} "
                "requires diff_polarity 'P' or 'N'"
            )

        if self.diff_pair_group is None and self.diff_polarity != DiffPolarity.NA:
            raise ValueError(
                f"Pin {self.pin_number!r}: diff_polarity {self.diff_polarity.value!r} "
                "requires a non-empty diff_pair_group"
            )

        return self


class PowerSequenceRule(EpfModel):
    """Ordered rail bring-up / shutdown dependency rule (docs/SPEC.md §7.2)."""

    seq_id: str = Field(default_factory=new_id)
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

    @field_validator("dependency_rule", "source_doc_sha256", "verbatim_quote", mode="before")
    @classmethod
    def _normalize_optional_strings(cls, value: Any) -> Any:
        return _blank_to_none(value)

    @model_validator(mode="after")
    def _validate_bounds(self) -> PowerSequenceRule:
        if self.min_v is not None and self.max_v is not None and self.min_v > self.max_v:
            raise ValueError(
                f"PowerSequenceRule {self.rail_name!r}: min_v ({self.min_v}) "
                f"must be <= max_v ({self.max_v})"
            )
        if (
            self.min_delay_s is not None
            and self.max_delay_s is not None
            and self.min_delay_s > self.max_delay_s
        ):
            raise ValueError(
                f"PowerSequenceRule {self.rail_name!r}: min_delay_s ({self.min_delay_s}) "
                f"must be <= max_delay_s ({self.max_delay_s})"
            )
        return self


class PinMap(EpfModel):
    """First-class package-scoped PinMap + PowerSequencing ground truth (SPEC.md §7.1)."""

    pinmap_id: str = Field(default_factory=new_id)
    scope: Scope = Scope.GLOBAL
    base_electrical_key: str = Field(min_length=1)
    package_code: str = Field(min_length=1)
    pin_count: int = Field(default=0, ge=0)
    primary_source_tier: SourceTier = SourceTier.DATASHEET_LLM_UNVERIFIED
    source_doc_sha256: str | None = None
    verification_status: VerificationStatus = VerificationStatus.UNVERIFIED
    pins: list[PinRecord] = Field(default_factory=list)
    power_sequencing: list[PowerSequenceRule] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    content_hash: str = ""
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @field_validator("source_doc_sha256", mode="before")
    @classmethod
    def _normalize_sha(cls, value: Any) -> Any:
        return _blank_to_none(value)

    def compute_content_hash(self) -> str:
        """Compute deterministic SHA-256 hash over engineering content (no IDs/timestamps)."""
        sorted_pins = sorted(
            self.pins,
            key=lambda p: (p.pin_number, (p.ball_coord or "").upper()),
        )
        sorted_seq = sorted(
            self.power_sequencing,
            key=lambda r: (r.direction_phase.value, r.order_index, r.rail_name),
        )
        canonical_payload = {
            "base_electrical_key": self.base_electrical_key,
            "package_code": self.package_code,
            "pin_count": self.pin_count,
            "primary_source_tier": self.primary_source_tier.value,
            "source_doc_sha256": self.source_doc_sha256,
            "verification_status": self.verification_status.value,
            "pins": [p.model_dump(mode="json") for p in sorted_pins],
            "power_sequencing": [
                r.model_dump(mode="json", exclude={"seq_id"}) for r in sorted_seq
            ],
            "metadata": self.metadata,
        }
        raw = orjson.dumps(canonical_payload, option=orjson.OPT_SORT_KEYS)
        return hashlib.sha256(raw).hexdigest()

    @model_validator(mode="after")
    def _validate_pinmap_invariants(self) -> PinMap:
        if self.pin_count == 0 and self.pins:
            self.pin_count = len(self.pins)
        elif self.pin_count < len(self.pins):
            raise ValueError(
                f"pin_count ({self.pin_count}) cannot be less than len(pins) ({len(self.pins)})"
            )

        seen_pins: set[str] = set()
        seen_balls: set[str] = set()
        diff_groups: dict[str, list[DiffPolarity]] = {}

        for pin in self.pins:
            if pin.pin_number in seen_pins:
                raise ValueError(f"Duplicate physical pin_number in PinMap: {pin.pin_number!r}")
            seen_pins.add(pin.pin_number)

            if pin.ball_coord is not None:
                norm_ball = pin.ball_coord.upper()
                if norm_ball in seen_balls:
                    raise ValueError(f"Duplicate ball_coord in PinMap: {pin.ball_coord!r}")
                seen_balls.add(norm_ball)

            if pin.diff_pair_group is not None:
                diff_groups.setdefault(pin.diff_pair_group, []).append(pin.diff_polarity)

        for group, polarities in diff_groups.items():
            p_count = polarities.count(DiffPolarity.P)
            n_count = polarities.count(DiffPolarity.N)
            if p_count != 1 or n_count != 1 or len(polarities) != 2:
                raise ValueError(
                    f"Differential pair group {group!r} must have exactly one 'P' and one 'N' "
                    f"pin (got P={p_count}, N={n_count})"
                )

        if not self.content_hash:
            self.content_hash = self.compute_content_hash()

        return self


class SymbolPin(EpfModel):
    """Single pin inside an open canonical symbol (epf.symbol.v1 or parsed KiCad symbol)."""

    pin_number: str = Field(min_length=1)
    ball_coord: str | None = None
    name: str = Field(min_length=1)
    direction: PinDirection | None = None
    power_domain: str | None = None
    diff_pair_group: str | None = None
    diff_polarity: DiffPolarity = DiffPolarity.NA
    strapping_role: str | None = None
    power_sequence_group: str | None = None
    alt_names: list[str] = Field(default_factory=list)
    unit: int | None = Field(default=None, ge=0)

    @field_validator(
        "ball_coord",
        "power_domain",
        "diff_pair_group",
        "strapping_role",
        "power_sequence_group",
        mode="before",
    )
    @classmethod
    def _normalize_optional_strings(cls, value: Any) -> Any:
        return _blank_to_none(value)

    @field_validator("diff_polarity", mode="before")
    @classmethod
    def _normalize_diff_polarity(cls, value: Any) -> Any:
        if value is None or (isinstance(value, str) and not value.strip()):
            return DiffPolarity.NA
        if isinstance(value, str):
            upper = value.strip().upper()
            if upper in ("P", "+"):
                return DiffPolarity.P
            if upper in ("N", "-"):
                return DiffPolarity.N
            if upper == "NA":
                return DiffPolarity.NA
        return value


class OpenSymbolV1(EpfModel):
    """Open canonical JSON symbol contract (epf.symbol.v1) for EDA agents & sculta-variants."""

    schema_version: Literal["epf.symbol.v1"] = Field(
        default="epf.symbol.v1",
        alias="schema",
        serialization_alias="schema",
    )
    mpn: str = Field(min_length=1)
    package: str | None = None
    pins: list[SymbolPin] = Field(default_factory=list)
    power_sequencing_groups: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("package", mode="before")
    @classmethod
    def _normalize_package(cls, value: Any) -> Any:
        return _blank_to_none(value)


class SymbolDefect(EpfModel):
    """Single deterministic defect emitted by verify-symbol."""

    code: SymbolDefectCode
    severity: DefectSeverity
    message: str
    pin_number: str | None = None
    ball_coord: str | None = None
    expected: str | None = None
    actual: str | None = None


class SymbolVerificationReport(EpfModel):
    """Full deterministic output report of verify-symbol."""

    ok: bool
    strict: bool = False
    mpn: str
    base_electrical_key: str
    package_code: str
    pinmap_id: str
    pinmap_content_hash: str
    pinmap_source_tier: SourceTier
    min_trust: SourceTier
    symbol_format: str
    expected_pin_count: int = Field(ge=0)
    actual_pin_count: int = Field(ge=0)
    error_count: int = Field(ge=0)
    warning_count: int = Field(ge=0)
    defects: list[SymbolDefect] = Field(default_factory=list)


class PinMapDiffEntry(EpfModel):
    """Single pin-level difference between two PinMaps."""

    pin_number: str
    kind: Literal[
        "added",
        "removed",
        "ball_moved",
        "renamed",
        "direction_changed",
        "power_domain_changed",
        "diff_pair_changed",
    ]
    ball_coord_a: str | None = None
    ball_coord_b: str | None = None
    pin_name_a: str | None = None
    pin_name_b: str | None = None
    details: str


class PinMapDiffReport(EpfModel):
    """Pin-for-pin comparison report classifying alternate compatibility."""

    base_electrical_key_a: str
    package_code_a: str
    base_electrical_key_b: str
    package_code_b: str
    compatibility: PinCompatibilityClass
    same_package: bool
    same_pin_count: bool
    matched_pins: int = Field(ge=0)
    differences: list[PinMapDiffEntry] = Field(default_factory=list)
    summary: str
