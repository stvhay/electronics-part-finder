"""Unit tests for canonical Pydantic v2 models, enums, trust ranking, and ClaimGroup."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from epf.core.models import (
    CanonicalPart,
    ClaimGroup,
    CliEnvelope,
    ConstraintVerdict,
    DeviceFamily,
    DistributorOffer,
    EnvelopeMeta,
    ExitCode,
    LifecycleStatus,
    OpennessClass,
    PackagingType,
    PcbaTier,
    PriceBreak,
    QuotaEntry,
    Scope,
    SourceTier,
    SpecClaim,
    ValueType,
    VerificationStatus,
)


def test_source_tier_precedence_order() -> None:
    expected = [
        SourceTier.MANUFACTURER_STRUCTURED,
        SourceTier.UPSTREAM_REPO_VERIFIED,
        SourceTier.DATASHEET_VERIFIED,
        SourceTier.DISTRIBUTOR_API,
        SourceTier.DATASHEET_LLM_UNVERIFIED,
        SourceTier.ANALYTICAL_ESTIMATE,
    ]
    assert list(SourceTier) == expected
    assert [t.rank for t in expected] == [0, 1, 2, 3, 4, 5]
    assert SourceTier.MANUFACTURER_STRUCTURED.meets_min_trust(SourceTier.DATASHEET_VERIFIED)
    assert SourceTier.DATASHEET_VERIFIED.meets_min_trust(SourceTier.DATASHEET_VERIFIED)
    assert not SourceTier.DISTRIBUTOR_API.meets_min_trust(SourceTier.DATASHEET_VERIFIED)
    assert not SourceTier.DATASHEET_LLM_UNVERIFIED.meets_min_trust(SourceTier.DATASHEET_VERIFIED)


def test_enums_cover_all_spec_values() -> None:
    assert [v.value for v in VerificationStatus] == [
        "unverified",
        "cross_checked",
        "human_verified",
    ]
    assert [v.value for v in LifecycleStatus] == [
        "active",
        "nrnd",
        "ltb",
        "eol",
        "obsolete",
        "preview",
        "unknown",
    ]
    assert [v.value for v in PackagingType] == [
        "CT",
        "DKR",
        "TR",
        "TUBE",
        "TRAY",
        "BULK",
        "UNKNOWN",
    ]
    assert [v.value for v in PcbaTier] == ["basic", "preferred", "extended", "none"]
    assert [v.value for v in Scope] == ["global", "project"]
    assert [v.value for v in ConstraintVerdict] == [
        "PASS",
        "FAIL",
        "UNKNOWN_SPEC",
        "UNKNOWN_OPENNESS",
    ]
    assert [v.value for v in OpennessClass] == [
        "open_no_blob",
        "open_driver_redistributable_blob",
        "open_driver_vendor_blob",
        "out_of_tree_vendor_sdk",
        "nda_locked",
        "unobtainable",
        "unknown",
    ]
    assert [v.value for v in ValueType] == [
        "scalar",
        "range",
        "enum",
        "bool",
        "list",
        "curve",
        "table",
    ]
    assert {e.name: int(e) for e in ExitCode} == {
        "OK": 0,
        "USAGE_ERROR": 2,
        "GATE_FAIL": 3,
        "CONFIG_ERROR": 4,
        "UPSTREAM_ERROR": 5,
    }


def test_canonical_part_rejects_inverted_temp_range() -> None:
    with pytest.raises(ValidationError, match="temp_min_c"):
        CanonicalPart(
            manufacturer_norm="texas_instruments",
            manufacturer_display="TI",
            mpn_norm="BADPART",
            mpn_display="BADPART",
            base_electrical_key="texas_instruments:BADPART",
            temp_min_c=125.0,
            temp_max_c=-40.0,
        )


def test_extra_fields_forbidden() -> None:
    with pytest.raises(ValidationError):
        DeviceFamily(
            manufacturer_norm="ti",
            family_name="TPS62840",
            unexpected="boom",  # type: ignore[call-arg]
        )


def test_distributor_offer_staleness_and_decimal_price() -> None:
    old = datetime.now(UTC) - timedelta(hours=2)
    offer = DistributorOffer(
        provider="digikey",
        distributor_sku="296-TPS62840YBGR-ND",
        part_id="p1",
        packaging_type=PackagingType.TR,
        moq=3000,
        order_multiple=3000,
        stock_qty=12000,
        price_breaks=[PriceBreak(qty=3000, unit_price=Decimal("0.42150"))],
        reel_fee=Decimal("7.00"),
        pcba_tier=PcbaTier.NONE,
        fetched_at=old,
        ttl_seconds=3600,
    )
    assert offer.is_stale is True
    assert offer.check_stale(now=old + timedelta(minutes=30)) is False
    assert offer.price_breaks[0].unit_price == Decimal("0.42150")


def test_claim_group_conflict_and_effective_resolution(
    make_claim: Callable[..., SpecClaim],
) -> None:
    dist_claim = make_claim(
        value_json={"value": 0.3e-12, "unit": "F"},
        source_tier=SourceTier.DISTRIBUTOR_API,
        confidence=0.95,
    )
    ds_claim = make_claim(
        value_json={"value": 0.65e-12, "unit": "F"},
        source_tier=SourceTier.DATASHEET_VERIFIED,
        confidence=0.9,
        verbatim_quote="Cj = 0.65 pF typ",
    )
    group = ClaimGroup(
        subject_key="texas_instruments:ESD123",
        attr_key="capacitance_j_f",
        conditions_json={"freq_hz": 1e6, "vdc_v": 0.0},
        claims=[dist_claim, ds_claim],
    )
    assert group.has_conflict is True
    assert group.effective_claim is not None
    assert group.effective_claim.claim_id == ds_claim.claim_id
    assert group.effective_at_min_trust(SourceTier.MANUFACTURER_STRUCTURED) is None
    assert group.effective_at_min_trust(SourceTier.DATASHEET_VERIFIED) == ds_claim


def test_claim_group_within_tolerance_has_no_conflict(
    make_claim: Callable[..., SpecClaim],
) -> None:
    c1 = make_claim(
        value_json={"value": 100.0, "unit": "ohm"},
        source_tier=SourceTier.DISTRIBUTOR_API,
    )
    c2 = make_claim(
        value_json={"value": 100.5, "unit": "ohm"},
        source_tier=SourceTier.DATASHEET_VERIFIED,
    )
    group = ClaimGroup(subject_key="x", attr_key="resistance_ohm", claims=[c1, c2])
    assert group.has_conflict is False
    assert group.effective_claim == c2


def test_cli_envelope_roundtrip() -> None:
    env = CliEnvelope(
        ok=True,
        data={"count": 1},
        warnings=[],
        meta=EnvelopeMeta(
            cache_hit=True,
            quota={"digikey": QuotaEntry(remaining_day=990, limit_day=1000)},
            timing_ms=12,
        ),
    )
    dumped = env.model_dump(mode="json")
    assert dumped["ok"] is True
    assert dumped["meta"]["schema_version"] == "1"
    assert dumped["meta"]["quota"]["digikey"]["remaining_day"] == 990


@pytest.mark.parametrize(
    ("value_type", "value_json", "conditions_json"),
    [
        (ValueType.SCALAR, {"value": float("nan"), "unit": "V"}, {}),
        (ValueType.SCALAR, {"value": float("inf"), "unit": "V"}, {}),
        (ValueType.SCALAR, {"value": float("-inf"), "unit": "V"}, {}),
        (ValueType.SCALAR, {"value": 1.0, "unit": "V"}, {"nested": [float("nan")]}),
        (ValueType.SCALAR, {"value": True, "unit": "V"}, {}),
        (ValueType.SCALAR, {"value": "1.0", "unit": "V"}, {}),
        (ValueType.SCALAR, {"value": 1.0}, {}),
        (ValueType.RANGE, {"min": 5.0, "max": 1.0, "unit": "V"}, {}),
        (ValueType.RANGE, {"min": True, "max": 2.0, "unit": "V"}, {}),
        (ValueType.RANGE, {"min": float("inf"), "unit": "V"}, {}),
        (ValueType.RANGE, {"unit": "V"}, {}),
        (ValueType.BOOL, {"value": 1}, {}),
        (ValueType.ENUM, {"value": 42}, {}),
    ],
)
def test_spec_claim_rejects_non_finite_and_malformed_payloads(
    make_claim: Callable[..., SpecClaim],
    value_type: ValueType,
    value_json: dict[str, object],
    conditions_json: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        make_claim(
            value_type=value_type,
            value_json=value_json,
            conditions_json=conditions_json,
        )


def test_spec_claim_rejects_large_int_reversed_range_bounds(
    make_claim: Callable[..., SpecClaim],
) -> None:
    with pytest.raises(ValidationError, match="min"):
        make_claim(
            value_type=ValueType.RANGE,
            value_json={"min": 2**53 + 1, "max": 2**53, "unit": "ohm"},
        )


@pytest.mark.parametrize(
    ("rel_tol", "abs_tol"),
    [
        (-1.0, 1e-18),
        (float("nan"), 1e-18),
        (float("inf"), 1e-18),
        (float("-inf"), 1e-18),
        (True, 1e-18),
        (False, 1e-18),
        (0.01, -1e-18),
        (0.01, float("nan")),
        (0.01, float("inf")),
        (0.01, True),
    ],
)
def test_claim_group_rejects_invalid_tolerances(rel_tol: object, abs_tol: object) -> None:
    with pytest.raises(ValidationError):
        ClaimGroup(
            subject_key="x",
            attr_key="resistance_ohm",
            rel_tol=rel_tol,  # type: ignore[arg-type]
            abs_tol=abs_tol,  # type: ignore[arg-type]
        )


def test_claim_group_detects_non_head_pairwise_conflict(
    make_claim: Callable[..., SpecClaim],
) -> None:
    # Highest-trust claim (100.9) agrees with both 100 and 101.8 at 1%,
    # but 100 and 101.8 disagree with each other -> group must report conflict.
    c_mid = make_claim(
        value_json={"value": 100.9, "unit": "ohm"},
        source_tier=SourceTier.MANUFACTURER_STRUCTURED,
    )
    c_lo = make_claim(
        value_json={"value": 100.0, "unit": "ohm"},
        source_tier=SourceTier.DATASHEET_VERIFIED,
    )
    c_hi = make_claim(
        value_json={"value": 101.8, "unit": "ohm"},
        source_tier=SourceTier.DISTRIBUTOR_API,
    )
    group = ClaimGroup(
        subject_key="x",
        attr_key="resistance_ohm",
        claims=[c_mid, c_lo, c_hi],
    )
    assert group.has_conflict is True


def test_spec_claim_rejects_float_overflowing_large_int(
    make_claim: Callable[..., SpecClaim],
) -> None:
    with pytest.raises(ValidationError):
        make_claim(value_json={"value": 10**400, "unit": "F"})
    with pytest.raises(ValidationError):
        make_claim(
            value_type="range",
            value_json={"min": -(10**400), "max": 10**400, "unit": "ohm"},
        )
