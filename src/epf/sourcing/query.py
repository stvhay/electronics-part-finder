"""Typed SI constraint parser, 3-valued evaluator, and local-first tiered search funnel."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

import httpx
from pydantic import Field

from epf.core.categories import CATEGORY_PROFILES
from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    ConstraintVerdict,
    DistributorOffer,
    EpfModel,
    OpennessClass,
    PcbaTier,
    QuotaEntry,
    Scope,
    SourceTier,
    SpecClaim,
    ValueType,
    any_pair_disagrees,
    utc_now,
)
from epf.core.units import (
    UnitParseError,
    _expected_condition_dimension,
    normalize_conditions,
    normalize_mpn,
    parse_quantity,
)
from epf.sourcing.base import (
    PartCandidate,
    PartDetailsResult,
    PartNotFoundError,
    ProviderAdapter,
    QuotaExhaustedError,
    SearchRequest,
    UpstreamError,
)
from epf.sourcing.dedup import deduplicate_candidates
from epf.sourcing.quota import (
    WARN_RATE_LIMIT_EXHAUSTED,
    WARN_STALE_CACHE_USED,
    RateLimitBudgeter,
)

if TYPE_CHECKING:
    from epf.silicon_truth.curves import BehavioralCurve
    from epf.sourcing.jlcpcb import JlcpcbCatalog

LIVE_PROVIDER_SOURCES: frozenset[str] = frozenset(
    {"digikey", "mouser", "arrow", "nexar", "farnell"}
)
VALID_SOURCES: frozenset[str] = frozenset({"auto", "local", "jlcpcb", "lcsc"}) | (
    LIVE_PROVIDER_SOURCES
)

# Hook signature allowing epf.openness.gate to plug in without circular imports:
# (part, policy_name) -> (verdict_str, reasons)
OpennessChecker = Callable[[CanonicalPart, str], tuple[str, list[str]]]

Operator = Literal["<=", ">=", "==", "!=", "<", ">"]

_CONSTRAINT_RE = re.compile(
    r"^\s*(?P<attr>[A-Za-z_][A-Za-z0-9_]*)"
    r"(?:@(?P<conds>[A-Za-z_][A-Za-z0-9_]*=[^,\s<>!]+(?:,[A-Za-z_][A-Za-z0-9_]*=[^,\s<>!]+)*))?"
    r"\s*(?P<op><=|>=|==|!=|<|>)\s*"
    r"(?P<rhs>.+?)\s*$"
)
_PCT_WORD_RE = re.compile(r"(?i)(?:(?<=\d)|(?<=\s)|^)pct\b")

# Shorthand condition names -> canonical SI condition keys (SPEC.md §5.1 & §6.2).
_CONDITION_KEY_ALIASES: dict[str, str] = {
    "vgs": "vgs_v",
    "vds": "vds_v",
    "vdc": "vdc_v",
    "id": "id_a",
    "i_dc": "i_dc_a",
    "idc": "i_dc_a",
    "if": "if_a",
    "ipp": "ipp_a",
    "iout": "i_out_a",
    "i_out": "i_out_a",
    "tj": "tj_c",
    "ta": "ta_c",
    "tc": "tc_c",
    "temp": "temp_c",
    "freq": "freq_hz",
}

# Unit string -> physical dimension for compatibility validation on constraints.
_UNIT_TO_DIMENSION: dict[str, str] = {
    "ohm": "resistance",
    "F": "capacitance",
    "H": "inductance",
    "V": "voltage",
    "A": "current",
    "W": "power",
    "Hz": "frequency",
    "bps": "data_rate",
    "m": "length",
    "C": "temperature",
    "C_per_W": "thermal_resistance",
    "ppm_per_C": "tcr",
    "pct": "ratio",
    "ppm": "ratio",
    "dB": "ratio_db",
    "dBm": "power_dbm",
    "s": "time",
}

# Layer-1 core attribute metadata: (canonical_unit, dimension, is_engineering_spec).
_CORE_ATTR_META: dict[str, tuple[str, str, bool]] = {
    "length_m": ("m", "length", True),
    "width_m": ("m", "length", True),
    "max_height_m": ("m", "length", True),
    "temp_min_c": ("C", "temperature", True),
    "temp_max_c": ("C", "temperature", True),
    "lifecycle_status": ("", "enum", False),
    "category": ("", "enum", False),
    "manufacturer_norm": ("", "enum", False),
    "mpn_norm": ("", "enum", False),
    "package_code": ("", "enum", False),
    "rohs_status": ("", "enum", False),
    "aec_q_grade": ("", "enum", False),
}

_ATTR_EXPECTED_DIMENSION: dict[str, str] = {}
for _prof in CATEGORY_PROFILES.values():
    for _akey, _aspec in _prof.attributes.items():
        if _aspec.unit == "C" and _akey == "q_g_c":
            _ATTR_EXPECTED_DIMENSION[_akey] = "charge"
        elif _aspec.unit in _UNIT_TO_DIMENSION:
            _ATTR_EXPECTED_DIMENSION[_akey] = _UNIT_TO_DIMENSION[_aspec.unit]
for _ckey, (_cunit, _cdim, _is_eng) in _CORE_ATTR_META.items():
    if _is_eng and _cdim:
        _ATTR_EXPECTED_DIMENSION[_ckey] = _cdim
_ATTR_EXPECTED_DIMENSION.setdefault("efficiency_pct", "ratio")

# Mapping from parametric constraint attribute to Layer-C curve type value & x condition keys.
_CONSTRAINT_CURVE_SPECS: dict[str, tuple[str, tuple[str, ...]]] = {
    "capacitance_eff_f": ("dc_bias_cap_vs_v", ("vdc_v",)),
    "inductance_h": ("inductor_l_vs_i", ("i_dc_a", "id_a")),
    "efficiency_pct": ("efficiency_vs_iout", ("i_out_a",)),
    "psrr_db": ("psrr_vs_freq", ("freq_hz",)),
}


def constraint_needs_curves(constraints: Sequence[ParsedConstraint]) -> bool:
    """Return True when any parsed constraint can be satisfied by a Layer-C behavioral curve."""
    return any(c.attr_key in _CONSTRAINT_CURVE_SPECS for c in constraints)


class ConstraintParseError(ValueError):
    """Raised when a ``--where`` constraint expression cannot be parsed or has mismatched units."""


class ParsedConstraint(EpfModel):
    """Parsed and SI-normalized parametric constraint."""

    raw: str
    attr_key: str
    conditions: dict[str, Any] = Field(default_factory=dict)
    operator: Operator
    target_num: float | None = None
    target_unit: str = ""
    target_dimension: str = ""
    target_bool: bool | None = None
    target_str: str | None = None

    def label(self) -> str:
        """Compact human-readable attribute + condition label."""
        if not self.conditions:
            return self.attr_key
        cond_str = ",".join(f"{k}={v}" for k, v in sorted(self.conditions.items()))
        return f"{self.attr_key}@{cond_str}"


class ConstraintCheckResult(EpfModel):
    """Three-valued evaluation outcome for a single constraint on a single part."""

    expression: str
    attr_key: str
    conditions: dict[str, Any] = Field(default_factory=dict)
    verdict: ConstraintVerdict
    actual_value: Any = None
    source_tier: SourceTier | None = None
    has_conflict: bool = False
    conflicting_values: list[dict[str, Any]] = Field(default_factory=list)
    reason: str | None = None
    curve_id: str | None = None
    extrapolated: bool = False
    uncertainty_low: float | None = None
    uncertainty_high: float | None = None


class EvaluatedCandidate(EpfModel):
    """Part candidate annotated with 3-valued constraint & openness evaluation."""

    part: CanonicalPart
    offers: list[DistributorOffer] = Field(default_factory=list)
    claims: list[SpecClaim] = Field(default_factory=list)
    verdict: ConstraintVerdict
    constraint_results: list[ConstraintCheckResult] = Field(default_factory=list)
    missing_attrs: list[str] = Field(default_factory=list)
    enrich_hints: list[str] = Field(default_factory=list)
    openness_verdict: ConstraintVerdict | None = None
    openness_reasons: list[str] = Field(default_factory=list)
    has_conflict: bool = False
    raw_payload: dict[str, Any] | None = None


class SearchQueryResponse(EpfModel):
    """Structured response returned by the tiered search funnel."""

    candidates: list[EvaluatedCandidate] = Field(default_factory=list)
    total_evaluated: int = 0
    passed_count: int = 0
    unknown_count: int = 0
    failed_count: int = 0
    cache_hit: bool = True
    stale: bool = False
    degraded: bool = False
    warnings: list[str] = Field(default_factory=list)
    quota: dict[str, QuotaEntry] = Field(default_factory=dict)


class PartLookupResponse(EpfModel):
    """Structured response returned by ``get_part_with_fallback``."""

    part: CanonicalPart
    offers: list[DistributorOffer] = Field(default_factory=list)
    claims: list[SpecClaim] = Field(default_factory=list)
    conflicts: list[dict[str, Any]] = Field(default_factory=list)
    cache_hit: bool = True
    stale: bool = False
    degraded: bool = False
    warnings: list[str] = Field(default_factory=list)
    quota: dict[str, QuotaEntry] = Field(default_factory=dict)
    raw_payload: dict[str, Any] | None = None


def _strip_quotes(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


def _parse_condition_list(raw_conds: str) -> dict[str, Any]:
    raw_map: dict[str, Any] = {}
    for pair in raw_conds.split(","):
        item = pair.strip()
        if not item:
            continue
        if "=" not in item:
            raise ConstraintParseError(f"Malformed condition {item!r}; expected key=value.")
        k_raw, v_raw = item.split("=", 1)
        k_norm = k_raw.strip().lower()
        if not k_norm:
            raise ConstraintParseError(f"Empty condition key in {item!r}.")
        canonical_key = _CONDITION_KEY_ALIASES.get(k_norm, k_norm)
        raw_map[canonical_key] = _strip_quotes(v_raw)
    try:
        normalized = normalize_conditions(raw_map)
    except UnitParseError as exc:
        raise ConstraintParseError(f"Invalid condition value: {exc}") from None
    for cond_key, cond_val in normalized.items():
        if _expected_condition_dimension(cond_key) is not None and (
            not isinstance(cond_val, (int, float)) or isinstance(cond_val, bool)
        ):
            raise ConstraintParseError(
                f"Condition {cond_key!r} requires a numeric/SI value, got {raw_map[cond_key]!r}."
            )
    return normalized


def _parse_constraint_quantity(rhs_raw: str, *, attr_key: str) -> tuple[float, str, str]:
    """Parse a constraint RHS quantity and normalize ratio scales (``ppm`` <-> ``pct``)."""
    cleaned = _PCT_WORD_RE.sub("%", rhs_raw) if _PCT_WORD_RE.search(rhs_raw) else rhs_raw
    qty = parse_quantity(cleaned)
    val = qty.value
    unit = qty.unit
    dim = qty.dimension
    if dim == "ratio":
        if attr_key.endswith("_pct") and unit == "ppm":
            val = val / 10_000.0
            unit = "pct"
        elif attr_key.endswith("_ppm") and unit == "pct":
            val = val * 10_000.0
            unit = "ppm"
    return val, unit, dim


def parse_constraint(expr: str) -> ParsedConstraint:
    """Parse a typed SI constraint expression such as ``'rds_on_ohm@vgs=1.8 <= 0.025'``."""
    match = _CONSTRAINT_RE.match(expr)
    if not match:
        raise ConstraintParseError(
            f"Invalid constraint expression {expr!r}; expected '<attr>[@cond=val] <op> <value>'."
        )
    attr_key = match.group("attr").strip().lower()
    raw_conds = match.group("conds")
    op_str = match.group("op")
    rhs_raw = _strip_quotes(match.group("rhs"))
    if not rhs_raw:
        raise ConstraintParseError(f"Missing target value in constraint {expr!r}.")

    conditions = _parse_condition_list(raw_conds) if raw_conds else {}
    op: Operator = op_str  # type: ignore[assignment]
    expected_dim = _ATTR_EXPECTED_DIMENSION.get(attr_key)

    if op in ("<", "<=", ">", ">="):
        try:
            q_val, q_unit, q_dim = _parse_constraint_quantity(rhs_raw, attr_key=attr_key)
        except UnitParseError as exc:
            raise ConstraintParseError(
                f"Ordering operator '{op}' requires a numeric/SI value in {expr!r}: {exc}"
            ) from None
        if expected_dim is not None and q_dim != "dimensionless" and q_dim != expected_dim:
            raise ConstraintParseError(
                f"Unit dimension mismatch for {attr_key!r}: expected {expected_dim!r}, "
                f"got {q_dim!r} from {rhs_raw!r}."
            )
        return ParsedConstraint(
            raw=expr.strip(),
            attr_key=attr_key,
            conditions=conditions,
            operator=op,
            target_num=q_val,
            target_unit=q_unit,
            target_dimension=q_dim,
        )

    # Equality / inequality: support bool, numeric/SI, or string/enum.
    low_rhs = rhs_raw.lower()
    if low_rhs in ("true", "false"):
        return ParsedConstraint(
            raw=expr.strip(),
            attr_key=attr_key,
            conditions=conditions,
            operator=op,
            target_bool=(low_rhs == "true"),
        )

    try:
        q_val, q_unit, q_dim = _parse_constraint_quantity(rhs_raw, attr_key=attr_key)
    except UnitParseError:
        return ParsedConstraint(
            raw=expr.strip(),
            attr_key=attr_key,
            conditions=conditions,
            operator=op,
            target_str=rhs_raw,
        )

    if expected_dim is not None and q_dim != "dimensionless" and q_dim != expected_dim:
        raise ConstraintParseError(
            f"Unit dimension mismatch for {attr_key!r}: expected {expected_dim!r}, "
            f"got {q_dim!r} from {rhs_raw!r}."
        )
    return ParsedConstraint(
        raw=expr.strip(),
        attr_key=attr_key,
        conditions=conditions,
        operator=op,
        target_num=q_val,
        target_unit=q_unit,
        target_dimension=q_dim,
    )


def _conditions_match(
    claim_conds: dict[str, Any],
    required_conds: dict[str, Any],
) -> bool:
    """Return True if ``claim_conds`` satisfies every key/value in ``required_conds``."""
    if not required_conds:
        return True
    norm_claim = normalize_conditions(claim_conds)
    for req_k, req_v in required_conds.items():
        if req_k not in norm_claim:
            return False
        actual_v = norm_claim[req_k]
        if isinstance(req_v, (int, float)) and not isinstance(req_v, bool):
            if not isinstance(actual_v, (int, float)) or isinstance(actual_v, bool):
                return False
            tol = max(1e-9, 0.01 * abs(float(req_v)))
            if abs(float(actual_v) - float(req_v)) > tol:
                return False
        elif str(actual_v).strip().lower() != str(req_v).strip().lower():
            return False
    return True


def _compare_numeric(actual: float, op: Operator, target: float) -> bool:
    eq_tol = max(1e-15, 1e-9 * max(abs(actual), abs(target)))
    if op == "<=":
        return actual <= target + eq_tol
    if op == ">=":
        return actual >= target - eq_tol
    if op == "<":
        return actual < target - eq_tol
    if op == ">":
        return actual > target + eq_tol
    if op == "==":
        return math.isclose(actual, target, rel_tol=1e-6, abs_tol=1e-15)
    return not math.isclose(actual, target, rel_tol=1e-6, abs_tol=1e-15)


def _evaluate_claim_value(claim: SpecClaim, constraint: ParsedConstraint) -> ConstraintVerdict:
    vj = claim.value_json
    op = constraint.operator

    if claim.value_type == ValueType.SCALAR and constraint.target_num is not None:
        raw_val = vj.get("value")
        if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
            ok = _compare_numeric(float(raw_val), op, constraint.target_num)
            return ConstraintVerdict.PASS if ok else ConstraintVerdict.FAIL
        return ConstraintVerdict.UNKNOWN_SPEC

    if claim.value_type == ValueType.RANGE and constraint.target_num is not None:
        lo = vj.get("min")
        hi = vj.get("max")
        target = constraint.target_num
        if op in ("<=", "<"):
            if hi is not None and _compare_numeric(float(hi), op, target):
                return ConstraintVerdict.PASS
            if lo is not None and not _compare_numeric(float(lo), op, target):
                return ConstraintVerdict.FAIL
            return ConstraintVerdict.UNKNOWN_SPEC
        if op in (">=", ">"):
            if lo is not None and _compare_numeric(float(lo), op, target):
                return ConstraintVerdict.PASS
            if hi is not None and not _compare_numeric(float(hi), op, target):
                return ConstraintVerdict.FAIL
            return ConstraintVerdict.UNKNOWN_SPEC
        return ConstraintVerdict.UNKNOWN_SPEC

    if claim.value_type == ValueType.BOOL and constraint.target_bool is not None:
        val = bool(vj.get("value"))
        ok = (val == constraint.target_bool) if op == "==" else (val != constraint.target_bool)
        return ConstraintVerdict.PASS if ok else ConstraintVerdict.FAIL

    if claim.value_type == ValueType.ENUM and constraint.target_str is not None:
        actual_s = str(vj.get("value") or "").strip().lower()
        target_s = constraint.target_str.strip().lower()
        ok = (actual_s == target_s) if op == "==" else (actual_s != target_s)
        return ConstraintVerdict.PASS if ok else ConstraintVerdict.FAIL

    if claim.value_type == ValueType.LIST:
        items = vj.get("values") if "values" in vj else vj.get("value", [])
        if isinstance(items, list) and constraint.target_str is not None:
            norm_items = {str(x).strip().lower() for x in items}
            target_s = constraint.target_str.strip().lower()
            present = target_s in norm_items
            ok = present if op == "==" else (not present)
            return ConstraintVerdict.PASS if ok else ConstraintVerdict.FAIL

    return ConstraintVerdict.UNKNOWN_SPEC


def _core_part_value(part: CanonicalPart, attr_key: str) -> tuple[Any, bool]:
    """Return ``(value, is_engineering_spec)`` for a Layer-1 CanonicalPart attribute."""
    mapping: dict[str, Any] = {
        "category": part.category,
        "lifecycle_status": part.lifecycle_status.value,
        "manufacturer_norm": part.manufacturer_norm,
        "mpn_norm": part.mpn_norm,
        "package_code": part.package_code,
        "rohs_status": part.rohs_status,
        "aec_q_grade": part.aec_q_grade,
        "length_m": part.length_m,
        "width_m": part.width_m,
        "max_height_m": part.max_height_m,
        "temp_min_c": part.temp_min_c,
        "temp_max_c": part.temp_max_c,
    }
    if attr_key not in mapping:
        return None, True
    meta = _CORE_ATTR_META.get(attr_key)
    is_eng = meta[2] if meta is not None else True
    return mapping[attr_key], is_eng


def _fallback_openness_eval(
    part: CanonicalPart, policy: str
) -> tuple[ConstraintVerdict, list[str]]:
    """Evaluate cached ``part.openness_class_summary`` when no live openness_checker hook is set."""
    cls = part.openness_class_summary
    pol = policy.strip().lower()
    if cls == OpennessClass.UNKNOWN:
        return ConstraintVerdict.UNKNOWN_OPENNESS, ["UNKNOWN_OPENNESS"]

    if pol in ("open-phone-strict", "strict"):
        if cls in (
            OpennessClass.OPEN_NO_BLOB,
            OpennessClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB,
        ):
            return ConstraintVerdict.PASS, [f"openness_class={cls.value}"]
        code = "NDA_LOCKED_SILICON" if cls == OpennessClass.NDA_LOCKED else "NO_MAINLINE_DRIVER"
        return ConstraintVerdict.FAIL, [code, f"openness_class={cls.value}"]

    if pol in ("open-phone-pragmatic", "pragmatic"):
        if cls in (
            OpennessClass.OPEN_NO_BLOB,
            OpennessClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB,
            OpennessClass.OPEN_DRIVER_VENDOR_BLOB,
        ):
            reasons = [f"openness_class={cls.value}"]
            if cls == OpennessClass.OPEN_DRIVER_VENDOR_BLOB:
                reasons.append("VENDOR_BLOB_WARNING")
            return ConstraintVerdict.PASS, reasons
        code = "NDA_LOCKED_SILICON" if cls == OpennessClass.NDA_LOCKED else "NO_MAINLINE_DRIVER"
        return ConstraintVerdict.FAIL, [code, f"openness_class={cls.value}"]

    # embedded-zephyr or custom fallback
    if cls == OpennessClass.NDA_LOCKED:
        return ConstraintVerdict.FAIL, ["NDA_LOCKED_SILICON"]
    if cls in (
        OpennessClass.OPEN_NO_BLOB,
        OpennessClass.OPEN_DRIVER_REDISTRIBUTABLE_BLOB,
    ):
        return ConstraintVerdict.PASS, [f"openness_class={cls.value}"]
    return ConstraintVerdict.FAIL, ["NO_MAINLINE_DRIVER", f"openness_class={cls.value}"]


def _coerce_openness_verdict(raw_verdict: str) -> ConstraintVerdict:
    upper = raw_verdict.strip().upper()
    if upper == "PASS":
        return ConstraintVerdict.PASS
    if upper == "FAIL":
        return ConstraintVerdict.FAIL
    return ConstraintVerdict.UNKNOWN_OPENNESS


def _resolve_curve_constraint(
    constraint: ParsedConstraint,
) -> tuple[str, str, float, dict[str, Any]] | None:
    """Map a conditional constraint to ``(curve_type_str, x_key, x_val, extra_conds)``."""
    spec = _CONSTRAINT_CURVE_SPECS.get(constraint.attr_key)
    if spec is None or constraint.target_num is None:
        return None
    curve_type_str, x_keys = spec
    for x_key in x_keys:
        if x_key in constraint.conditions:
            raw_x = constraint.conditions[x_key]
            if isinstance(raw_x, (int, float)) and not isinstance(raw_x, bool):
                extra = {k: v for k, v in constraint.conditions.items() if k != x_key}
                return (curve_type_str, x_key, float(raw_x), extra)
    return None


def _extract_mlcc_analytical_inputs(
    part: CanonicalPart,
    active_claims: Sequence[SpecClaim],
) -> tuple[float, float, str, str, float] | None:
    """Extract (nominal_cap_f, voltage_rated_v, dielectric, package_code, tol_pct) if present."""
    from epf.silicon_truth.curves import normalize_package_code, package_matches_candidate

    part_claims = [c for c in active_claims if c.subject_key == part.base_electrical_key]
    pkg = normalize_package_code(part.package_code)
    if not pkg:
        pkg_claims = [
            c
            for c in part_claims
            if c.attr_key == "package_code"
            and c.value_type == ValueType.ENUM
            and not normalize_package_code(c.package_code)
        ]
        pkg_claims.sort(key=lambda c: c.trust_sort_key())
        if pkg_claims:
            raw_pkg = pkg_claims[0].value_json.get("value")
            if isinstance(raw_pkg, str):
                pkg = normalize_package_code(raw_pkg)
    if not pkg:
        return None

    by_attr: dict[str, list[SpecClaim]] = {}
    for c in part_claims:
        if package_matches_candidate(c.package_code, pkg):
            by_attr.setdefault(c.attr_key, []).append(c)

    def _best_scalar(attr: str) -> float | None:
        items = [c for c in by_attr.get(attr, []) if c.value_type == ValueType.SCALAR]
        if not items:
            return None
        items.sort(key=lambda c: c.trust_sort_key())
        raw = items[0].value_json.get("value")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
        return None

    def _best_enum(attr: str) -> str | None:
        items = [c for c in by_attr.get(attr, []) if c.value_type == ValueType.ENUM]
        if not items:
            return None
        items.sort(key=lambda c: c.trust_sort_key())
        raw = items[0].value_json.get("value")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        return None

    nom_cap = _best_scalar("capacitance_f")
    v_rated = _best_scalar("voltage_rated_v")
    dielectric = _best_enum("dielectric")
    tol_pct = _best_scalar("tolerance_pct")

    if nom_cap is None or nom_cap <= 0.0:
        return None
    if v_rated is None or v_rated <= 0.0:
        return None
    if not dielectric:
        return None
    return (nom_cap, v_rated, dielectric, pkg, tol_pct if tol_pct is not None else 20.0)


def evaluate_part(
    part: CanonicalPart,
    claims: Sequence[SpecClaim],
    constraints: Sequence[ParsedConstraint],
    *,
    offers: Sequence[DistributorOffer] = (),
    curves: Sequence[BehavioralCurve] = (),
    min_trust: SourceTier | None = None,
    openness_policy: str | None = None,
    openness_checker: OpennessChecker | None = None,
    raw_payload: dict[str, Any] | None = None,
) -> EvaluatedCandidate:
    """Evaluate a part against typed SI constraints and optional openness gate (SPEC.md §5.5)."""
    active_claims = [c for c in claims if c.is_active]
    results: list[ConstraintCheckResult] = []
    missing_attrs: list[str] = []
    enrich_hints: list[str] = []
    any_conflict = any(c.has_conflict for c in active_claims)

    has_datasheet = bool(part.primary_datasheet_sha256 or part.primary_datasheet_url)

    for constraint in constraints:
        # Collect matching active claims for this attr & package & conditions.
        matching = [
            c
            for c in active_claims
            if c.attr_key == constraint.attr_key
            and (
                c.package_code is None
                or part.package_code is None
                or c.package_code == part.package_code
            )
            and _conditions_match(c.conditions_json, constraint.conditions)
        ]
        # Prefer unconditional claims if constraint has no conditions and both exist.
        if not constraint.conditions:
            uncond = [c for c in matching if not c.conditions_json]
            if uncond:
                matching = uncond

        # Filter by min_trust when requested.
        qualifying = (
            [c for c in matching if c.source_tier.meets_min_trust(min_trust)]
            if min_trust is not None
            else matching
        )
        qualifying.sort(key=lambda c: c.trust_sort_key())

        if qualifying:
            group_conflict = any(c.has_conflict for c in qualifying) or any_pair_disagrees(
                qualifying
            )
            if group_conflict:
                any_conflict = True
                conflict_summary = [
                    {
                        "claim_id": c.claim_id,
                        "value": c.value_json,
                        "source_tier": c.source_tier.value,
                    }
                    for c in qualifying
                ]
                results.append(
                    ConstraintCheckResult(
                        expression=constraint.raw,
                        attr_key=constraint.attr_key,
                        conditions=constraint.conditions,
                        verdict=ConstraintVerdict.UNKNOWN_SPEC,
                        actual_value=qualifying[0].value_json,
                        source_tier=qualifying[0].source_tier,
                        has_conflict=True,
                        conflicting_values=conflict_summary,
                        reason="Unresolved spec conflict blocks certainty.",
                    )
                )
                label = constraint.label()
                if label not in missing_attrs:
                    missing_attrs.append(label)
                hint = (
                    f"Unresolved spec conflict on '{constraint.attr_key}'; "
                    f"run `epf spec conflicts {part.mpn_display}`"
                )
                if hint not in enrich_hints:
                    enrich_hints.append(hint)
                continue

            best = qualifying[0]
            verdict = _evaluate_claim_value(best, constraint)
            results.append(
                ConstraintCheckResult(
                    expression=constraint.raw,
                    attr_key=constraint.attr_key,
                    conditions=constraint.conditions,
                    verdict=verdict,
                    actual_value=best.value_json.get("value", best.value_json),
                    source_tier=best.source_tier,
                )
            )
            if verdict == ConstraintVerdict.UNKNOWN_SPEC:
                label = constraint.label()
                if label not in missing_attrs:
                    missing_attrs.append(label)
            continue

        # Layer-C BehavioralCurve evaluation (precedence: direct SpecClaim -> Curve -> Analytical).
        curve_spec = _resolve_curve_constraint(constraint)
        matched_curve_below_trust = False
        if curve_spec is not None:
            from epf.silicon_truth.curves import (
                CURVE_TYPE_DEFAULTS,
                CurveError,
                CurveType,
                estimate_mlcc_dc_bias,
                evaluate_curve,
                normalize_package_code,
                package_matches_candidate,
                validate_canonical_curve_axes,
            )

            target_ct_str, _x_key, x_val, extra_conds = curve_spec
            target_ct = CurveType(target_ct_str)
            part_pkg = normalize_package_code(part.package_code)
            matching_curves = [
                c
                for c in curves
                if c.base_electrical_key == part.base_electrical_key
                and c.curve_type == target_ct
                and package_matches_candidate(c.package_code, part.package_code)
                and (not extra_conds or _conditions_match(c.conditions_json, extra_conds))
            ]
            # Separate measured curves from stored analytical estimates so analytical curves
            # ALWAYS route through the uncertain UNKNOWN_SPEC contract even when min_trust=None.
            measured_curves = [
                c for c in matching_curves if c.source_tier != SourceTier.ANALYTICAL_ESTIMATE
            ]
            analytical_curves = [
                c for c in matching_curves if c.source_tier == SourceTier.ANALYTICAL_ESTIMATE
            ]
            qualifying_measured = (
                [c for c in measured_curves if c.source_tier.meets_min_trust(min_trust)]
                if min_trust is not None
                else measured_curves
            )
            matched_curve_below_trust = bool(measured_curves) and not bool(qualifying_measured)
            if qualifying_measured:
                qualifying_measured.sort(
                    key=lambda c: (
                        0 if c.scope == Scope.PROJECT else 1,
                        0 if (c.domain_min <= x_val <= c.domain_max) else 1,
                        0
                        if (part_pkg and normalize_package_code(c.package_code) == part_pkg)
                        else 1,
                        c.source_tier.rank,
                        -c.updated_at.timestamp(),
                    )
                )
                best_curve = qualifying_measured[0]
                try:
                    validate_canonical_curve_axes(
                        best_curve.curve_type,
                        best_curve.x_key,
                        best_curve.x_unit,
                        best_curve.y_key,
                        best_curve.y_unit,
                    )
                    eval_res = evaluate_curve(best_curve, x_val)
                    exp_y_unit = CURVE_TYPE_DEFAULTS[target_ct][4]
                    if exp_y_unit and eval_res.unit != exp_y_unit:
                        raise CurveError(
                            f"Curve {best_curve.curve_id!r} returned non-canonical unit "
                            f"{eval_res.unit!r}; expected {exp_y_unit!r}."
                        )
                except (CurveError, ValueError) as exc:
                    label = constraint.label()
                    results.append(
                        ConstraintCheckResult(
                            expression=constraint.raw,
                            attr_key=constraint.attr_key,
                            conditions=constraint.conditions,
                            verdict=ConstraintVerdict.UNKNOWN_SPEC,
                            source_tier=best_curve.source_tier,
                            curve_id=best_curve.curve_id,
                            reason=str(exc),
                        )
                    )
                    if label not in missing_attrs:
                        missing_attrs.append(label)
                    continue

                if eval_res.extrapolated:
                    label = constraint.label()
                    x_unit_lbl = f" {best_curve.x_unit}" if best_curve.x_unit else ""
                    reason = (
                        f"Requested point {x_val:g}{x_unit_lbl} is outside measured curve domain "
                        f"[{eval_res.domain_min:g}, {eval_res.domain_max:g}]{x_unit_lbl} "
                        f"(extrapolated); cannot certify '{label}'."
                    )
                    results.append(
                        ConstraintCheckResult(
                            expression=constraint.raw,
                            attr_key=constraint.attr_key,
                            conditions=constraint.conditions,
                            verdict=ConstraintVerdict.UNKNOWN_SPEC,
                            actual_value=eval_res.value,
                            source_tier=eval_res.source_tier,
                            curve_id=eval_res.curve_id,
                            extrapolated=True,
                            reason=reason,
                        )
                    )
                    if label not in missing_attrs:
                        missing_attrs.append(label)
                    hint = (
                        f"Curve '{best_curve.curve_id}' does not cover {x_val:g}{x_unit_lbl}; "
                        f"import a wider curve via `epf curve import {part.mpn_display} "
                        f"--type {target_ct.value} --file <csv>`"
                    )
                    if hint not in enrich_hints:
                        enrich_hints.append(hint)
                    continue

                assert constraint.target_num is not None
                ok = _compare_numeric(eval_res.value, constraint.operator, constraint.target_num)
                verdict = ConstraintVerdict.PASS if ok else ConstraintVerdict.FAIL
                results.append(
                    ConstraintCheckResult(
                        expression=constraint.raw,
                        attr_key=constraint.attr_key,
                        conditions=constraint.conditions,
                        verdict=verdict,
                        actual_value=eval_res.value,
                        source_tier=eval_res.source_tier,
                        curve_id=eval_res.curve_id,
                        extrapolated=False,
                    )
                )
                continue

            # Stored ANALYTICAL_ESTIMATE curves ALWAYS route through UNKNOWN_SPEC (never PASS).
            if analytical_curves and not matched_curve_below_trust and not matching:
                analytical_curves.sort(
                    key=lambda c: (
                        0 if c.scope == Scope.PROJECT else 1,
                        0 if (c.domain_min <= x_val <= c.domain_max) else 1,
                        0
                        if (part_pkg and normalize_package_code(c.package_code) == part_pkg)
                        else 1,
                        -c.updated_at.timestamp(),
                    )
                )
                best_analytical = analytical_curves[0]
                label = constraint.label()
                actual_analytical: float | None = None
                extrap_analytical = False
                eval_err: str | None = None
                try:
                    validate_canonical_curve_axes(
                        best_analytical.curve_type,
                        best_analytical.x_key,
                        best_analytical.x_unit,
                        best_analytical.y_key,
                        best_analytical.y_unit,
                    )
                    a_res = evaluate_curve(best_analytical, x_val)
                    actual_analytical = a_res.value
                    extrap_analytical = a_res.extrapolated
                except (CurveError, ValueError) as exc:
                    eval_err = str(exc)

                if eval_err is not None:
                    reason = eval_err
                elif min_trust is not None and not SourceTier.ANALYTICAL_ESTIMATE.meets_min_trust(
                    min_trust
                ):
                    reason = (
                        f"Only stored analytical_estimate curve '{best_analytical.curve_id}' "
                        f"is available for '{label}', which does not meet --min-trust "
                        f"{min_trust.value}; import measured vendor CSV to certify."
                    )
                elif extrap_analytical:
                    reason = (
                        f"Stored analytical_estimate curve '{best_analytical.curve_id}' is "
                        f"extrapolated and unmeasured for '{label}'; import measured vendor "
                        "CSV to certify."
                    )
                else:
                    reason = (
                        f"Only stored analytical_estimate curve '{best_analytical.curve_id}' "
                        f"is available for '{label}'; unmeasured estimates cannot certify "
                        "compliance — import measured vendor CSV."
                    )
                results.append(
                    ConstraintCheckResult(
                        expression=constraint.raw,
                        attr_key=constraint.attr_key,
                        conditions=constraint.conditions,
                        verdict=ConstraintVerdict.UNKNOWN_SPEC,
                        actual_value=actual_analytical,
                        source_tier=SourceTier.ANALYTICAL_ESTIMATE,
                        curve_id=best_analytical.curve_id,
                        extrapolated=extrap_analytical,
                        reason=reason,
                    )
                )
                if label not in missing_attrs:
                    missing_attrs.append(label)
                hint = (
                    f"Analytical estimate curve '{best_analytical.curve_id}' only; "
                    f"import measured vendor CSV via `epf curve import {part.mpn_display} "
                    f"--type {target_ct.value} --file <csv>`"
                )
                if hint not in enrich_hints:
                    enrich_hints.append(hint)
                continue

            # Analytical MLCC DC-bias fallback (ONLY for capacitance_eff_f@vdc_v=...).
            if (
                target_ct == CurveType.DC_BIAS_CAP_VS_V
                and not matched_curve_below_trust
                and not matching
            ):
                mlcc_inputs = _extract_mlcc_analytical_inputs(part, active_claims)
                if mlcc_inputs is not None:
                    nom_cap, v_rated, dielectric, pkg_code, tol_pct = mlcc_inputs
                    try:
                        est = estimate_mlcc_dc_bias(
                            nom_cap,
                            v_rated,
                            x_val,
                            dielectric,
                            pkg_code,
                            tolerance_pct=tol_pct,
                        )
                    except CurveError:
                        est = None
                    if est is not None:
                        label = constraint.label()
                        if (
                            min_trust is not None
                            and not SourceTier.ANALYTICAL_ESTIMATE.meets_min_trust(min_trust)
                        ):
                            reason = (
                                f"Only analytical_estimate available for '{label}' "
                                f"({est.estimated_eff_cap_f * 1e6:.2f} uF, bounds "
                                f"[{est.low_f * 1e6:.2f}, {est.high_f * 1e6:.2f}] uF), "
                                f"which does not meet --min-trust {min_trust.value}."
                            )
                        else:
                            reason = (
                                f"Unmeasured MLCC DC-bias analytical_estimate for '{label}': "
                                f"{est.estimated_eff_cap_f * 1e6:.2f} uF "
                                f"(bounds [{est.low_f * 1e6:.2f}, {est.high_f * 1e6:.2f}] uF); "
                                "import measured vendor CSV to certify."
                            )
                        results.append(
                            ConstraintCheckResult(
                                expression=constraint.raw,
                                attr_key=constraint.attr_key,
                                conditions=constraint.conditions,
                                verdict=ConstraintVerdict.UNKNOWN_SPEC,
                                actual_value=est.estimated_eff_cap_f,
                                source_tier=SourceTier.ANALYTICAL_ESTIMATE,
                                uncertainty_low=est.low_f,
                                uncertainty_high=est.high_f,
                                reason=reason,
                            )
                        )
                        if label not in missing_attrs:
                            missing_attrs.append(label)
                        hint = (
                            f"Analytical MLCC DC-bias estimate only "
                            f"({est.estimated_eff_cap_f * 1e6:.2f} uF, bounds "
                            f"[{est.low_f * 1e6:.2f}, {est.high_f * 1e6:.2f}] uF); "
                            f"import vendor CSV via `epf curve import {part.mpn_display} "
                            "--type dc_bias_cap_vs_v --file <csv>`"
                        )
                        if hint not in enrich_hints:
                            enrich_hints.append(hint)
                        continue

        # Fallback to Layer-1 CanonicalPart fields when no conditions are required.
        if not constraint.conditions:
            core_val, is_eng = _core_part_value(part, constraint.attr_key)
            trust_allows_core = (
                not is_eng
                or min_trust is None
                or SourceTier.DISTRIBUTOR_API.meets_min_trust(min_trust)
            )
            if core_val is not None and trust_allows_core:
                if (
                    isinstance(core_val, (int, float))
                    and not isinstance(core_val, bool)
                    and constraint.target_num is not None
                ):
                    ok = _compare_numeric(
                        float(core_val), constraint.operator, constraint.target_num
                    )
                    verdict = ConstraintVerdict.PASS if ok else ConstraintVerdict.FAIL
                elif constraint.target_str is not None:
                    actual_s = str(core_val).strip().lower()
                    target_s = constraint.target_str.strip().lower()
                    ok = (
                        actual_s == target_s
                        if constraint.operator == "=="
                        else actual_s != target_s
                    )
                    verdict = ConstraintVerdict.PASS if ok else ConstraintVerdict.FAIL
                else:
                    verdict = ConstraintVerdict.UNKNOWN_SPEC

                results.append(
                    ConstraintCheckResult(
                        expression=constraint.raw,
                        attr_key=constraint.attr_key,
                        conditions=constraint.conditions,
                        verdict=verdict,
                        actual_value=core_val,
                        source_tier=SourceTier.DISTRIBUTOR_API if is_eng else None,
                    )
                )
                continue

        # No qualifying claim exists -> UNKNOWN_SPEC + actionable enrich_hint.
        label = constraint.label()
        reason = (
            f"No claim or curve for '{label}' meeting --min-trust {min_trust.value}."
            if ((matching or matched_curve_below_trust) and min_trust is not None)
            else f"No spec claim recorded for '{label}'."
        )
        results.append(
            ConstraintCheckResult(
                expression=constraint.raw,
                attr_key=constraint.attr_key,
                conditions=constraint.conditions,
                verdict=ConstraintVerdict.UNKNOWN_SPEC,
                reason=reason,
            )
        )
        if label not in missing_attrs:
            missing_attrs.append(label)
        if has_datasheet:
            hint = f"Datasheet available; run `epf datasheet locate {part.mpn_display} '{label}'`"
        else:
            hint = (
                f"Missing spec '{label}'; run `epf part get {part.mpn_display}` "
                f"or `epf spec put {part.mpn_display}`"
            )
        if hint not in enrich_hints:
            enrich_hints.append(hint)

    # Optional openness gate via injected openness_checker hook or cached summary.
    openness_verdict: ConstraintVerdict | None = None
    openness_reasons: list[str] = []
    if openness_policy:
        if openness_checker is not None:
            raw_v, raw_reasons = openness_checker(part, openness_policy)
            openness_verdict = _coerce_openness_verdict(raw_v)
            openness_reasons = list(raw_reasons)
        else:
            openness_verdict, openness_reasons = _fallback_openness_eval(part, openness_policy)
        if openness_verdict == ConstraintVerdict.UNKNOWN_OPENNESS:
            open_hint = (
                f"Openness unverified; run `epf openness check {part.mpn_display} "
                f"--policy {openness_policy}`"
            )
            if open_hint not in enrich_hints:
                enrich_hints.append(open_hint)

    # Aggregate 3-valued verdict: FAIL > UNKNOWN_SPEC / UNKNOWN_OPENNESS > PASS.
    verdicts = [r.verdict for r in results]
    if openness_verdict is not None:
        verdicts.append(openness_verdict)

    if ConstraintVerdict.FAIL in verdicts:
        overall = ConstraintVerdict.FAIL
    elif ConstraintVerdict.UNKNOWN_SPEC in verdicts:
        overall = ConstraintVerdict.UNKNOWN_SPEC
    elif ConstraintVerdict.UNKNOWN_OPENNESS in verdicts:
        overall = ConstraintVerdict.UNKNOWN_OPENNESS
    else:
        overall = ConstraintVerdict.PASS

    return EvaluatedCandidate(
        part=part,
        offers=list(offers),
        claims=list(active_claims),
        verdict=overall,
        constraint_results=results,
        missing_attrs=missing_attrs,
        enrich_hints=enrich_hints,
        openness_verdict=openness_verdict,
        openness_reasons=openness_reasons,
        has_conflict=any_conflict,
        raw_payload=raw_payload,
    )


def _query_db_parts(
    db: Database,
    *,
    query: str,
    category: str | None,
    limit: int,
) -> list[CanonicalPart]:
    """Query parts from a single SQLite KB using FTS5 + substring MPN fallback."""
    parts: list[CanonicalPart] = []
    seen: set[str] = set()
    cleaned_q = query.strip()
    cat_norm = category.strip().lower() if category else None

    if cleaned_q:
        # 1. Exact/prefix MPN lookup first (handles punctuation/hyphenated MPNs cleanly).
        mpn_like = f"%{normalize_mpn(cleaned_q)}%"
        rows = db.connection.execute(
            """
            SELECT * FROM parts
            WHERE mpn_norm LIKE ? OR UPPER(mpn_display) LIKE ?
            ORDER BY CASE WHEN mpn_norm = ? THEN 0 ELSE 1 END, mpn_norm ASC
            LIMIT ?
            """,
            (mpn_like, f"%{cleaned_q.upper()}%", normalize_mpn(cleaned_q), limit * 3),
        ).fetchall()
        for row in rows:
            part = db._row_to_part(row)
            if cat_norm and (part.category or "").lower() != cat_norm:
                continue
            if part.part_id not in seen:
                seen.add(part.part_id)
                parts.append(part)

        # 2. FTS5 search for keyword/description/manufacturer matches.
        try:
            fts_parts = db.search_parts_fts(cleaned_q, limit=limit * 3)
        except Exception:
            fts_parts = []
        for part in fts_parts:
            if cat_norm and (part.category or "").lower() != cat_norm:
                continue
            if part.part_id not in seen:
                seen.add(part.part_id)
                parts.append(part)
    else:
        if cat_norm:
            rows = db.connection.execute(
                "SELECT * FROM parts WHERE LOWER(category) = ? ORDER BY mpn_norm ASC LIMIT ?",
                (cat_norm, limit * 5),
            ).fetchall()
        else:
            rows = db.connection.execute(
                "SELECT * FROM parts ORDER BY mpn_norm ASC LIMIT ?",
                (limit * 5,),
            ).fetchall()
        for row in rows:
            part = db._row_to_part(row)
            if part.part_id not in seen:
                seen.add(part.part_id)
                parts.append(part)

    return parts


def _load_active_claims(db: Database, part: CanonicalPart) -> list[SpecClaim]:
    rows = db.connection.execute(
        """
        SELECT * FROM spec_claims
        WHERE subject_key IN (?, ?)
          AND superseded_by IS NULL
        ORDER BY created_at ASC
        """,
        (part.base_electrical_key, part.mpn_norm),
    ).fetchall()
    return [db._row_to_claim(r) for r in rows]


WARN_NDA_OUTBOUND_SUPPRESSED = (
    "NDA_OUTBOUND_SUPPRESSED: query matches a project-scoped part; "
    "external distributor lookup suppressed."
)


def _identifier_in_query(
    ident: str,
    *,
    q_raw: str,
    q_lower: str,
    q_norm: str,
    q_compact: str,
) -> bool:
    """Return True if ``ident`` matches ``q_raw`` as an exact or boundary-delimited identifier."""
    raw_id = ident.strip()
    if not raw_id:
        return False
    id_lower = raw_id.lower()
    id_norm = normalize_mpn(raw_id)
    if id_norm and q_norm and id_norm == q_norm:
        return True
    if id_lower == q_raw.strip(" \"'`()[]{}<>,;").lower():
        return True
    if len(raw_id) >= 2 and re.search(
        rf"(?<![A-Za-z0-9]){re.escape(raw_id)}(?![A-Za-z0-9])",
        q_raw,
        re.IGNORECASE,
    ):
        return True
    if (
        len(id_norm) >= 2
        and id_norm != raw_id.upper()
        and re.search(
            rf"(?<![A-Za-z0-9]){re.escape(id_norm)}(?![A-Za-z0-9])",
            q_raw,
            re.IGNORECASE,
        )
    ):
        return True
    return (
        (len(id_lower) >= 4 and id_lower in q_lower)
        or (len(id_norm) >= 4 and id_norm in q_compact)
        or (len(q_norm) >= 5 and bool(id_norm) and q_norm in id_norm)
    )


def query_matches_project_part(project_db: Database | None, query: str) -> bool:
    """Return True if ``query`` matches any project-scoped/NDA part or offer SKU."""
    if project_db is None or not query.strip():
        return False
    has_parts = (
        project_db.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='parts'"
        ).fetchone()
        is not None
    )
    if not has_parts:
        return False

    q_raw = query.strip()
    q_unquoted = q_raw.strip(" \"'`()[]{}<>,;")
    q_lower = q_raw.lower()
    q_norm = normalize_mpn(q_unquoted)
    q_compact = re.sub(r"[^A-Za-z0-9._-]+", "", q_raw).upper()

    rows = project_db.connection.execute(
        """
        SELECT part_id, mpn_norm, mpn_display, base_electrical_key
        FROM parts
        WHERE scope = 'project' OR is_custom_nda = 1
        """
    ).fetchall()
    if not rows:
        return False

    proj_part_ids: set[str] = set()
    for row in rows:
        r_id = str(row["part_id"]).strip()
        proj_part_ids.add(r_id)
        for ident in (
            r_id,
            str(row["mpn_norm"]),
            str(row["mpn_display"]),
            str(row["base_electrical_key"]),
        ):
            if _identifier_in_query(
                ident,
                q_raw=q_raw,
                q_lower=q_lower,
                q_norm=q_norm,
                q_compact=q_compact,
            ):
                return True

    has_offers = (
        project_db.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='distributor_offers'"
        ).fetchone()
        is not None
    )
    if has_offers and proj_part_ids:
        sku_rows = project_db.connection.execute(
            "SELECT part_id, distributor_sku FROM distributor_offers"
        ).fetchall()
        for sr in sku_rows:
            if str(sr["part_id"]) not in proj_part_ids:
                continue
            sku_raw = str(sr["distributor_sku"] or "").strip()
            if sku_raw and _identifier_in_query(
                sku_raw,
                q_raw=q_raw,
                q_lower=q_lower,
                q_norm=q_norm,
                q_compact=q_compact,
            ):
                return True

    return False


def _load_local_candidates(
    global_db: Database,
    *,
    project_db: Database | None,
    query: str,
    category: str | None,
    limit: int,
) -> dict[tuple[str, str], tuple[CanonicalPart, list[DistributorOffer], list[SpecClaim]]]:
    """Load local KB parts, merging ``project_db`` over ``global_db`` strictly in memory."""
    merged: dict[
        tuple[str, str], tuple[CanonicalPart, list[DistributorOffer], list[SpecClaim]]
    ] = {}

    for part in _query_db_parts(global_db, query=query, category=category, limit=limit):
        key = (part.manufacturer_norm, part.mpn_norm)
        offers = global_db.get_offers_for_part(part.part_id)
        claims = _load_active_claims(global_db, part)
        merged[key] = (part, offers, claims)

    if project_db is not None:
        for part in _query_db_parts(project_db, query=query, category=category, limit=limit):
            key = (part.manufacturer_norm, part.mpn_norm)
            proj_offers = project_db.get_offers_for_part(part.part_id)
            proj_claims = _load_active_claims(project_db, part)
            if key in merged:
                _g_part, g_offers, g_claims = merged[key]
                seen_offer_keys = {(o.provider, o.distributor_sku) for o in proj_offers}
                all_offers = [
                    *proj_offers,
                    *(
                        o
                        for o in g_offers
                        if (o.provider, o.distributor_sku) not in seen_offer_keys
                    ),
                ]
                seen_claim_ids = {c.claim_id for c in proj_claims}
                all_claims = [
                    *proj_claims,
                    *(c for c in g_claims if c.claim_id not in seen_claim_ids),
                ]
                merged[key] = (part, all_offers, all_claims)
            else:
                merged[key] = (part, proj_offers, proj_claims)

    return merged


def _best_unit_price(offers: Sequence[DistributorOffer]) -> Decimal:
    prices: list[Decimal] = []
    for offer in offers:
        for pb in offer.price_breaks:
            prices.append(pb.unit_price)
    return min(prices) if prices else Decimal("999999999")


def _total_stock(offers: Sequence[DistributorOffer]) -> int:
    return sum(o.stock_qty for o in offers)


def _verdict_rank(verdict: ConstraintVerdict) -> int:
    if verdict == ConstraintVerdict.PASS:
        return 0
    if verdict in (ConstraintVerdict.UNKNOWN_SPEC, ConstraintVerdict.UNKNOWN_OPENNESS):
        return 1
    return 2


def _has_pcba_basic_offer(offers: Sequence[DistributorOffer]) -> bool:
    return any(o.pcba_tier in (PcbaTier.BASIC, PcbaTier.PREFERRED) for o in offers)


def _normalize_source_name(source: str) -> str:
    src = source.strip().lower()
    if src not in VALID_SOURCES:
        raise ValueError(
            f"Invalid source {source!r}; expected one of: "
            "auto, local, jlcpcb, lcsc, digikey, mouser, arrow, nexar, farnell."
        )
    return "jlcpcb" if src == "lcsc" else src


def _collect_local_claims(
    global_db: Database,
    project_db: Database | None,
    part: CanonicalPart,
) -> tuple[list[DistributorOffer], list[SpecClaim]]:
    offers = global_db.get_offers_for_part(part.part_id)
    claims = _load_active_claims(global_db, part)
    if project_db is not None:
        proj_part = project_db.find_part_by_mpn(part.manufacturer_norm, part.mpn_norm)
        if proj_part is not None:
            proj_offers = project_db.get_offers_for_part(proj_part.part_id)
            seen_ok = {(o.provider, o.distributor_sku) for o in offers}
            offers.extend(o for o in proj_offers if (o.provider, o.distributor_sku) not in seen_ok)
            proj_claims = _load_active_claims(project_db, proj_part)
            seen_cids = {c.claim_id for c in claims}
            claims.extend(c for c in proj_claims if c.claim_id not in seen_cids)
    return offers, claims


def _query_jlcpcb_tier(
    jlcpcb_catalog: JlcpcbCatalog,
    *,
    global_db: Database,
    project_db: Database | None,
    query: str,
    category: str | None,
    parsed_constraints: Sequence[ParsedConstraint],
    pcba_basic: bool,
    in_stock: bool,
    limit: int,
) -> tuple[list[PartCandidate], list[str], bool]:
    cat_status = jlcpcb_catalog.status()
    if not cat_status.exists:
        return [], [], False
    tier_warnings = list(cat_status.warnings)
    tier_stale = cat_status.is_stale
    hits = jlcpcb_catalog.search(
        query=query,
        category=category,
        constraints=parsed_constraints,
        basic_or_preferred_only=pcba_basic,
        in_stock_only=in_stock,
        limit=limit,
    )
    enriched: list[PartCandidate] = []
    for cand in hits:
        kb_offers, kb_claims = _collect_local_claims(global_db, project_db, cand.part)
        enriched.append(
            cand.model_copy(
                update={
                    "offers": [*cand.offers, *kb_offers],
                    "claims": [*cand.claims, *kb_claims],
                }
            )
        )
    return enriched, tier_warnings, tier_stale


def _build_live_search_request(
    prov: ProviderAdapter,
    *,
    query: str,
    category: str | None,
    parsed_constraints: Sequence[ParsedConstraint],
    in_stock: bool,
    limit: int,
    raw: bool,
) -> SearchRequest:
    param_filters = []
    filter_builder = getattr(prov, "build_parameter_filters", None)
    if callable(filter_builder):
        built = filter_builder(category, parsed_constraints)
        if isinstance(built, list):
            param_filters = built
    return SearchRequest(
        query=query,
        category=category,
        parameter_filters=param_filters,
        in_stock_only=in_stock,
        limit=limit,
        raw=raw,
    )


def _close_factory_providers(created: Sequence[ProviderAdapter]) -> None:
    for prov in created:
        close_fn = getattr(prov, "close", None)
        if callable(close_fn):
            close_fn()


def _resolve_ordered_live(
    all_live: list[ProviderAdapter],
    src: str,
) -> list[ProviderAdapter]:
    if src in LIVE_PROVIDER_SOURCES:
        return [
            *[p for p in all_live if p.provider_name.lower() == src],
            *[p for p in all_live if p.provider_name.lower() != src],
        ]
    return all_live


def search_parts(
    global_db: Database,
    *,
    project_db: Database | None = None,
    provider: ProviderAdapter | None = None,
    providers: Sequence[ProviderAdapter] | None = None,
    provider_factory: Callable[[], Sequence[ProviderAdapter]] | None = None,
    close_factory_providers: bool = True,
    jlcpcb_catalog: JlcpcbCatalog | None = None,
    budgeter: RateLimitBudgeter | None = None,
    query: str = "",
    category: str | None = None,
    where: Sequence[str] = (),
    strict: bool = False,
    include_unknown: bool = True,
    include_failed: bool = False,
    min_trust: SourceTier | None = None,
    openness_policy: str | None = None,
    openness_checker: OpennessChecker | None = None,
    source: str = "auto",
    in_stock: bool = False,
    pcba_basic: bool = False,
    sort: str | None = None,
    limit: int = 20,
    raw: bool = False,
    record_aliases: bool = False,
    clock: Callable[[], datetime] = utc_now,
) -> SearchQueryResponse:
    """Run 3-tier search funnel: Local KB -> Offline JLCPCB -> Live DigiKey/Mouser."""
    src = _normalize_source_name(source)
    if sort is not None and sort.strip().lower() not in ("verdict", "price", "stock", "mpn"):
        raise ValueError(f"Invalid sort {sort!r}; expected 'verdict', 'price', 'stock', or 'mpn'.")
    bounded_limit = max(1, min(100, limit))
    parsed_constraints = [parse_constraint(expr) for expr in where]

    active_budgeter = budgeter or RateLimitBudgeter(global_db, clock=clock)
    warnings: list[str] = []
    degraded = False
    cache_hit = True
    stale = False
    raw_by_key: dict[tuple[str, str], dict[str, Any]] = {}

    all_live: list[ProviderAdapter] = (
        list(providers) if providers is not None else ([provider] if provider is not None else [])
    )
    ordered_live = _resolve_ordered_live(all_live, src)

    collected: list[PartCandidate] = []

    # Tier 0: Local KB (+ project overlay strictly in memory).
    if src != "jlcpcb":
        local_map = _load_local_candidates(
            global_db,
            project_db=project_db,
            query=query,
            category=category,
            limit=bounded_limit,
        )
        for part, offers, claims in local_map.values():
            if pcba_basic and not _has_pcba_basic_offer(offers):
                continue
            collected.append(PartCandidate(part=part, offers=offers, claims=claims))

    # Tier 1: Offline JLCPCB/LCSC SQLite mirror (0 live API calls).
    jlc_queried = False
    if jlcpcb_catalog is not None and src in ("auto", "jlcpcb"):
        jlc_queried = True
        jlc_hits, jlc_warnings, jlc_stale = _query_jlcpcb_tier(
            jlcpcb_catalog,
            global_db=global_db,
            project_db=project_db,
            query=query,
            category=category,
            parsed_constraints=parsed_constraints,
            pcba_basic=pcba_basic,
            in_stock=in_stock,
            limit=bounded_limit,
        )
        warnings.extend(jlc_warnings)
        stale = stale or jlc_stale
        collected.extend(jlc_hits)

    # Deduplicate Tier 0 + Tier 1 before deciding whether Tier 2 live APIs are needed.
    if collected:
        collected = deduplicate_candidates(
            collected,
            db=global_db,
            record_aliases=record_aliases,
        )

    project_owned_query = query_matches_project_part(project_db, query)
    if project_owned_query:
        need_live_tier = False
        warnings.append(WARN_NDA_OUTBOUND_SUPPRESSED)
    else:
        need_live_tier = src in LIVE_PROVIDER_SOURCES or (src == "auto" and len(collected) == 0)
    factory_created: list[ProviderAdapter] = []
    try:
        if need_live_tier and not ordered_live and provider_factory is not None:
            factory_created = list(provider_factory())
            ordered_live = _resolve_ordered_live(factory_created, src)

        should_call_live = bool(ordered_live) and need_live_tier

        if should_call_live:
            live_succeeded = False
            last_fatal_exc: QuotaExhaustedError | UpstreamError | None = None
            for idx, prov in enumerate(ordered_live):
                is_primary = idx == 0 or src == "auto"
                # Only hit secondary live providers when requested source failed or auto mode.
                if src in LIVE_PROVIDER_SOURCES and not is_primary and live_succeeded:
                    break
                try:
                    live_req = _build_live_search_request(
                        prov,
                        query=query,
                        category=category,
                        parsed_constraints=parsed_constraints,
                        in_stock=in_stock,
                        limit=bounded_limit,
                        raw=raw,
                    )
                    live_res = prov.search(live_req)
                    live_succeeded = True
                    cache_hit = False
                    warnings.extend(live_res.warnings)
                    for cand in live_res.candidates:
                        key = (cand.part.manufacturer_norm, cand.part.mpn_norm)
                        if raw and cand.raw_payload is not None:
                            raw_by_key[key] = cand.raw_payload
                        kb_offers, kb_claims = _collect_local_claims(
                            global_db, project_db, cand.part
                        )
                        collected.append(
                            cand.model_copy(
                                update={
                                    "offers": [*cand.offers, *kb_offers],
                                    "claims": [*cand.claims, *kb_claims],
                                }
                            )
                        )
                    if src == "auto" and live_res.candidates and len(ordered_live) == 1:
                        break
                except QuotaExhaustedError as exc:
                    degraded = True
                    last_fatal_exc = exc
                    warnings.append(WARN_RATE_LIMIT_EXHAUSTED)
                except (UpstreamError, httpx.HTTPError) as exc:
                    degraded = True
                    last_fatal_exc = (
                        exc
                        if isinstance(exc, UpstreamError)
                        else UpstreamError(
                            prov.provider_name,
                            f"Upstream search failed: {exc}",
                        )
                    )
                    warnings.append(f"UPSTREAM_ERROR: {exc}")

            if collected:
                collected = deduplicate_candidates(
                    collected,
                    db=global_db,
                    record_aliases=record_aliases,
                )

            # If any live provider degraded and JLCPCB wasn't checked yet, consult offline Tier 1.
            if degraded and not jlc_queried and jlcpcb_catalog is not None:
                jlc_hits, jlc_warnings, jlc_stale = _query_jlcpcb_tier(
                    jlcpcb_catalog,
                    global_db=global_db,
                    project_db=project_db,
                    query=query,
                    category=category,
                    parsed_constraints=parsed_constraints,
                    pcba_basic=pcba_basic,
                    in_stock=in_stock,
                    limit=bounded_limit,
                )
                warnings.extend(jlc_warnings)
                stale = stale or jlc_stale
                if jlc_hits:
                    collected = deduplicate_candidates(
                        [*collected, *jlc_hits],
                        db=global_db,
                        record_aliases=record_aliases,
                    )

            if degraded and not live_succeeded:
                if collected:
                    cache_hit = True
                    stale = True
                    warnings.append(WARN_STALE_CACHE_USED)
                elif last_fatal_exc is not None:
                    raise last_fatal_exc
    finally:
        if factory_created and close_factory_providers:
            _close_factory_providers(factory_created)

    now = clock()
    now_utc = now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)

    needs_curves = constraint_needs_curves(parsed_constraints)

    evaluated: list[EvaluatedCandidate] = []
    for cand in collected:
        part, offers, claims = cand.part, cand.offers, cand.claims
        key = (part.manufacturer_norm, part.mpn_norm)
        if in_stock and _total_stock(offers) <= 0:
            continue
        if pcba_basic and not _has_pcba_basic_offer(offers):
            continue
        if offers and any(o.check_stale(now_utc) for o in offers):
            stale = True
        part_curves: list[BehavioralCurve] = []
        if needs_curves:
            from epf.silicon_truth.curves import list_curves

            part_curves = list_curves(
                global_db,
                part.base_electrical_key,
                project_db=project_db,
                package_code=part.package_code,
            )
        ev = evaluate_part(
            part,
            claims,
            parsed_constraints,
            offers=offers,
            curves=part_curves,
            min_trust=min_trust,
            openness_policy=openness_policy,
            openness_checker=openness_checker,
            raw_payload=raw_by_key.get(key) if raw else None,
        )
        evaluated.append(ev)

    passed_count = sum(1 for e in evaluated if e.verdict == ConstraintVerdict.PASS)
    unknown_count = sum(
        1
        for e in evaluated
        if e.verdict in (ConstraintVerdict.UNKNOWN_SPEC, ConstraintVerdict.UNKNOWN_OPENNESS)
    )
    failed_count = sum(1 for e in evaluated if e.verdict == ConstraintVerdict.FAIL)

    # Apply visibility rules: strict => PASS only; default => PASS + UNKNOWN (omit FAIL).
    visible: list[EvaluatedCandidate] = []
    for ev in evaluated:
        if ev.verdict == ConstraintVerdict.PASS:
            visible.append(ev)
        elif ev.verdict in (ConstraintVerdict.UNKNOWN_SPEC, ConstraintVerdict.UNKNOWN_OPENNESS):
            if not strict and include_unknown:
                visible.append(ev)
        elif ev.verdict == ConstraintVerdict.FAIL and include_failed and not strict:
            visible.append(ev)

    sort_key = (sort or "verdict").strip().lower()
    if sort_key == "price":
        visible.sort(
            key=lambda e: (_verdict_rank(e.verdict), _best_unit_price(e.offers), e.part.mpn_norm)
        )
    elif sort_key == "stock":
        visible.sort(
            key=lambda e: (_verdict_rank(e.verdict), -_total_stock(e.offers), e.part.mpn_norm)
        )
    elif sort_key == "mpn":
        visible.sort(key=lambda e: (e.part.mpn_norm, e.part.manufacturer_norm))
    else:
        visible.sort(key=lambda e: (_verdict_rank(e.verdict), e.part.mpn_norm))

    if stale and cache_hit and degraded and WARN_STALE_CACHE_USED not in warnings:
        warnings.append(WARN_STALE_CACHE_USED)

    quota_map = active_budgeter.get_all_statuses()
    return SearchQueryResponse(
        candidates=visible[:bounded_limit],
        total_evaluated=len(evaluated),
        passed_count=passed_count,
        unknown_count=unknown_count,
        failed_count=failed_count,
        cache_hit=cache_hit,
        stale=stale,
        degraded=degraded,
        warnings=list(dict.fromkeys(warnings)),
        quota=quota_map,
    )


def _find_local_part(
    global_db: Database,
    mpn_or_sku: str,
    *,
    project_db: Database | None = None,
) -> tuple[CanonicalPart, list[DistributorOffer], list[SpecClaim]] | None:
    """Resolve an MPN or distributor SKU from local KB (project_db merged over global_db)."""
    ident = mpn_or_sku.strip()
    mpn_key = normalize_mpn(ident)

    def _lookup_one(db: Database) -> CanonicalPart | None:
        row = db.connection.execute(
            "SELECT * FROM parts WHERE mpn_norm = ? LIMIT 1",
            (mpn_key,),
        ).fetchone()
        if row is not None:
            return db._row_to_part(row)
        # Also try lookup by distributor_sku in distributor_offers.
        sku_row = db.connection.execute(
            """
            SELECT p.* FROM parts p
            JOIN distributor_offers o ON p.part_id = o.part_id
            WHERE UPPER(o.distributor_sku) = ?
            LIMIT 1
            """,
            (ident.upper(),),
        ).fetchone()
        return db._row_to_part(sku_row) if sku_row is not None else None

    proj_part = _lookup_one(project_db) if project_db is not None else None
    glob_part = _lookup_one(global_db)

    if proj_part is None and glob_part is None:
        return None

    primary = proj_part or glob_part
    assert primary is not None

    offers: list[DistributorOffer] = []
    claims: list[SpecClaim] = []
    seen_offers: set[tuple[str, str]] = set()
    seen_claims: set[str] = set()

    if proj_part is not None and project_db is not None:
        for o in project_db.get_offers_for_part(proj_part.part_id):
            offers.append(o)
            seen_offers.add((o.provider, o.distributor_sku))
        for c in _load_active_claims(project_db, proj_part):
            claims.append(c)
            seen_claims.add(c.claim_id)

    if glob_part is not None:
        for o in global_db.get_offers_for_part(glob_part.part_id):
            if (o.provider, o.distributor_sku) not in seen_offers:
                offers.append(o)
        for c in _load_active_claims(global_db, glob_part):
            if c.claim_id not in seen_claims:
                claims.append(c)

    return primary, offers, claims


def _lookup_jlcpcb_part(
    jlcpcb_catalog: JlcpcbCatalog,
    mpn_or_sku: str,
) -> tuple[list[PartCandidate], list[str], bool]:
    cat_status = jlcpcb_catalog.status()
    if not cat_status.exists:
        return [], [], False
    ident = mpn_or_sku.strip()
    hits: list[PartCandidate] = []
    if re.fullmatch(r"C[0-9]+", ident.upper()):
        exact = jlcpcb_catalog.get_by_lcsc(ident.upper())
        if exact is not None:
            hits.append(exact)
    if not hits:
        hits.extend(jlcpcb_catalog.lookup_by_mpn(normalize_mpn(ident)))
    return hits, list(cat_status.warnings), cat_status.is_stale


def get_part_with_fallback(
    global_db: Database,
    mpn_or_sku: str,
    *,
    project_db: Database | None = None,
    provider: ProviderAdapter | None = None,
    providers: Sequence[ProviderAdapter] | None = None,
    provider_factory: Callable[[], Sequence[ProviderAdapter]] | None = None,
    close_factory_providers: bool = True,
    jlcpcb_catalog: JlcpcbCatalog | None = None,
    budgeter: RateLimitBudgeter | None = None,
    source: str = "auto",
    raw: bool = False,
    record_aliases: bool = False,
    clock: Callable[[], datetime] = utc_now,
) -> PartLookupResponse:
    """Fetch a part across Local KB -> Offline JLCPCB -> Live DigiKey/Mouser with fallback."""
    src = _normalize_source_name(source)

    active_budgeter = budgeter or RateLimitBudgeter(global_db, clock=clock)
    local_hit = _find_local_part(global_db, mpn_or_sku, project_db=project_db)
    warnings: list[str] = []
    degraded = False
    cache_hit = True
    stale = False
    raw_payload: dict[str, Any] | None = None

    all_live: list[ProviderAdapter] = (
        list(providers) if providers is not None else ([provider] if provider is not None else [])
    )
    ordered_live = _resolve_ordered_live(all_live, src)

    collected: list[PartCandidate] = []
    if local_hit is not None and src != "jlcpcb":
        collected.append(PartCandidate(part=local_hit[0], offers=local_hit[1], claims=local_hit[2]))

    jlc_queried = False
    if jlcpcb_catalog is not None and src in ("auto", "jlcpcb"):
        jlc_queried = True
        jlc_hits, jlc_warnings, jlc_stale = _lookup_jlcpcb_part(jlcpcb_catalog, mpn_or_sku)
        warnings.extend(jlc_warnings)
        stale = stale or jlc_stale
        collected.extend(jlc_hits)

    project_owned_query = query_matches_project_part(project_db, mpn_or_sku)
    if project_owned_query:
        need_live_tier = False
        if src in LIVE_PROVIDER_SOURCES:
            warnings.append(WARN_NDA_OUTBOUND_SUPPRESSED)
    else:
        need_live_tier = src in LIVE_PROVIDER_SOURCES or (src == "auto" and not collected)
    factory_created: list[ProviderAdapter] = []
    try:
        if need_live_tier and not ordered_live and provider_factory is not None:
            factory_created = list(provider_factory())
            ordered_live = _resolve_ordered_live(factory_created, src)

        should_call_live = bool(ordered_live) and need_live_tier

        if should_call_live:
            live_succeeded = False
            last_fatal_exc: QuotaExhaustedError | UpstreamError | None = None
            for idx, prov in enumerate(ordered_live):
                if src in LIVE_PROVIDER_SOURCES and idx > 0 and live_succeeded:
                    break
                try:
                    details: PartDetailsResult = prov.get_part(mpn_or_sku, raw=raw)
                    live_succeeded = True
                    cache_hit = False
                    warnings.extend(details.warnings)
                    if raw_payload is None:
                        raw_payload = details.raw_payload
                    kb_offers, kb_claims = _collect_local_claims(
                        global_db, project_db, details.part
                    )
                    collected.append(
                        PartCandidate(
                            part=details.part,
                            offers=[*details.offers, *kb_offers],
                            claims=[*details.claims, *kb_claims],
                        )
                    )
                except PartNotFoundError:
                    continue
                except QuotaExhaustedError as exc:
                    degraded = True
                    last_fatal_exc = exc
                    warnings.append(WARN_RATE_LIMIT_EXHAUSTED)
                except (UpstreamError, httpx.HTTPError) as exc:
                    degraded = True
                    last_fatal_exc = (
                        exc
                        if isinstance(exc, UpstreamError)
                        else UpstreamError(
                            prov.provider_name,
                            f"Upstream lookup failed: {exc}",
                        )
                    )
                    warnings.append(f"UPSTREAM_ERROR: {exc}")

            if degraded and not jlc_queried and jlcpcb_catalog is not None:
                jlc_hits, jlc_warnings, jlc_stale = _lookup_jlcpcb_part(jlcpcb_catalog, mpn_or_sku)
                warnings.extend(jlc_warnings)
                stale = stale or jlc_stale
                collected.extend(jlc_hits)

            if degraded and not live_succeeded:
                if collected:
                    cache_hit = True
                    stale = True
                    warnings.append(WARN_STALE_CACHE_USED)
                elif last_fatal_exc is not None:
                    raise last_fatal_exc
    finally:
        if factory_created and close_factory_providers:
            _close_factory_providers(factory_created)

    if not collected:
        primary_name = ordered_live[0].provider_name if ordered_live else src
        raise PartNotFoundError(
            primary_name,
            mpn_or_sku,
            detail="Not present in local KB or queried providers.",
        )

    merged = deduplicate_candidates(
        collected,
        db=global_db,
        record_aliases=record_aliases,
    )
    winner = merged[0]
    part, offers, claims = winner.part, winner.offers, winner.claims
    now = clock()
    now_utc = now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)
    if offers and any(o.check_stale(now_utc) for o in offers):
        stale = True

    conflicts = [
        {
            "claim_id": c.claim_id,
            "attr_key": c.attr_key,
            "conditions": c.conditions_json,
            "value": c.value_json,
            "source_tier": c.source_tier.value,
        }
        for c in claims
        if c.has_conflict
    ]

    return PartLookupResponse(
        part=part,
        offers=offers,
        claims=claims,
        conflicts=conflicts,
        cache_hit=cache_hit,
        stale=stale,
        degraded=degraded,
        warnings=list(dict.fromkeys(warnings)),
        quota=active_budgeter.get_all_statuses(),
        raw_payload=raw_payload if raw else None,
    )
