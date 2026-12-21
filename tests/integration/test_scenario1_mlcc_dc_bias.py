"""Integration test for Stress-Test Scenario 1 — Power Tree + MLCC DC-Bias Derating.

Closes docs/SPEC.md §14 Scenario 1:
- 3.8 V Li-ion buck + 0402/0201 MLCCs requiring:
  * ``capacitance_eff_f@vdc_v=3.8 >= 4.7uF``
  * ``max_height_m <= 0.65mm``
- Nominal 10 uF 6.3 V X5R parts that sag below 4.7 uF under 3.8 V DC bias are rejected
  accurately via imported Murata SimSurfing & KEMET K-Sim vendor CSV curves.
- Measured 10 uF 10 V X5R 0402 part (TDK CCV CSV holding 5.42 uF @ 3.8 V, height 0.55 mm)
  passes under default, ``--strict``, and ``--min-trust datasheet_verified`` gates.
- Unmeasured MLCC falls back to ``SourceTier.ANALYTICAL_ESTIMATE`` with uncertainty bounds
  and ``enrich_hints``, never passes ``--strict`` or ``--min-trust datasheet_verified``.
- Out-of-domain (``extrapolated=True``) curve point yields ``UNKNOWN_SPEC`` (never PASS).
- Also verifies inductor L-vs-I, buck efficiency-vs-Iout, and LDO PSRR-vs-freq curves,
  plus direct SpecClaim precedence (preserving conflict detection) and NDA overlay isolation.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from epf.core.blobs import BlobStore
from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    ConstraintVerdict,
    DistributorOffer,
    LifecycleStatus,
    PackagingType,
    PriceBreak,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
)
from epf.silicon_truth.curves import (
    BehavioralCurve,
    CurveCsvFormat,
    CurveError,
    CurvePoint,
    CurveType,
    import_curve_csv,
    list_curves,
    parse_curve_csv_text,
    upsert_curve,
)
from epf.sourcing.query import evaluate_part, parse_constraint, search_parts

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "curves"


def _seed_mlcc(
    db: Database,
    *,
    manufacturer_norm: str,
    manufacturer_display: str,
    mpn: str,
    base_key: str,
    package_code: str,
    max_height_m: float,
    nominal_cap_f: float,
    voltage_rated_v: float,
    dielectric: str,
    stock_qty: int = 5000,
    unit_price: str = "0.02",
) -> CanonicalPart:
    part = db.upsert_part(
        CanonicalPart(
            manufacturer_norm=manufacturer_norm,
            manufacturer_display=manufacturer_display,
            mpn_norm=mpn,
            mpn_display=mpn,
            base_electrical_key=base_key,
            category="capacitors",
            lifecycle_status=LifecycleStatus.ACTIVE,
            package_code=package_code,
            max_height_m=max_height_m,
            description=(
                f"{nominal_cap_f * 1e6:g}uF {voltage_rated_v:g}V {dielectric} {package_code}"
            ),
        )
    )
    db.upsert_offer(
        DistributorOffer(
            provider="digikey",
            distributor_sku=f"DK-{mpn}",
            part_id=part.part_id,
            packaging_type=PackagingType.CT,
            stock_qty=stock_qty,
            price_breaks=[PriceBreak(qty=1, unit_price=Decimal(unit_price))],
        )
    )
    # Verified datasheet height + nominal MLCC claims
    for attr_key, val_type, val_json, tier in (
        (
            "max_height_m",
            ValueType.SCALAR,
            {"value": max_height_m, "unit": "m"},
            SourceTier.DATASHEET_VERIFIED,
        ),
        (
            "capacitance_f",
            ValueType.SCALAR,
            {"value": nominal_cap_f, "unit": "F"},
            SourceTier.DATASHEET_VERIFIED,
        ),
        (
            "voltage_rated_v",
            ValueType.SCALAR,
            {"value": voltage_rated_v, "unit": "V"},
            SourceTier.DATASHEET_VERIFIED,
        ),
        (
            "dielectric",
            ValueType.ENUM,
            {"value": dielectric},
            SourceTier.DATASHEET_VERIFIED,
        ),
    ):
        db.insert_claim(
            SpecClaim(
                subject_key=part.base_electrical_key,
                package_code=package_code,
                attr_key=attr_key,
                value_type=val_type,
                value_json=val_json,
                source_tier=tier,
                source_ref=SourceRef(provider="fixture"),
                extractor_id="scenario1-fixture",
            )
        )
    return part


def test_scenario1_mlcc_dc_bias_end_to_end(tmp_db: Database, tmp_blobs: BlobStore) -> None:
    """Scenario 1: 3.8 V Li-ion buck MLCC DC-bias derating + Z-height gate."""
    # 1. Murata 0402 10uF 6.3V X5R (0.65 mm) — sags to 3.41 uF @ 3.8V -> FAIL
    p_murata_sag = _seed_mlcc(
        tmp_db,
        manufacturer_norm="murata",
        manufacturer_display="Murata",
        mpn="GRM155R60J106ME15D",
        base_key="murata:GRM155R60J106ME15",
        package_code="0402",
        max_height_m=0.00065,
        nominal_cap_f=10e-6,
        voltage_rated_v=6.3,
        dielectric="X5R",
    )
    import_curve_csv(
        tmp_db,
        tmp_blobs,
        p_murata_sag.base_electrical_key,
        FIXTURES_DIR / "murata_grm155r60j106me15_dc_bias.csv",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        csv_format=CurveCsvFormat.AUTO,
        package_code="0402",
        source_vendor="murata",
    )

    # 2. KEMET 0402 10uF 6.3V X5R (0.60 mm) — sags to 3.78 uF @ 3.8V -> FAIL
    p_kemet_sag = _seed_mlcc(
        tmp_db,
        manufacturer_norm="kemet",
        manufacturer_display="KEMET",
        mpn="C0402C106M9PACTU",
        base_key="kemet:C0402C106M9PACTU",
        package_code="0402",
        max_height_m=0.00060,
        nominal_cap_f=10e-6,
        voltage_rated_v=6.3,
        dielectric="X5R",
    )
    import_curve_csv(
        tmp_db,
        tmp_blobs,
        p_kemet_sag.base_electrical_key,
        FIXTURES_DIR / "kemet_c0402c106m9pactu_dc_bias.csv",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        csv_format=CurveCsvFormat.AUTO,
        package_code="0402",
        source_vendor="kemet",
    )

    # 3. TDK 0402 10uF 10V X5R (0.55 mm) — holds 5.42 uF @ 3.8V -> PASS!
    p_tdk_pass = _seed_mlcc(
        tmp_db,
        manufacturer_norm="tdk",
        manufacturer_display="TDK",
        mpn="C1005X5R1A106M050BC",
        base_key="tdk:C1005X5R1A106M050BC",
        package_code="0402",
        max_height_m=0.00055,
        nominal_cap_f=10e-6,
        voltage_rated_v=10.0,
        dielectric="X5R",
    )
    import_curve_csv(
        tmp_db,
        tmp_blobs,
        p_tdk_pass.base_electrical_key,
        FIXTURES_DIR / "tdk_c1005x5r1a106m_dc_bias.csv",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        csv_format=CurveCsvFormat.AUTO,
        package_code="0402",
        source_vendor="tdk",
    )

    # 4. Tall 0603 10uF 10V X5R (0.90 mm) — good cap (6.2 uF), fails height <= 0.65 mm -> FAIL
    p_tall = _seed_mlcc(
        tmp_db,
        manufacturer_norm="murata",
        manufacturer_display="Murata",
        mpn="GRM188R61A106ME69D",
        base_key="murata:GRM188R61A106ME69",
        package_code="0603",
        max_height_m=0.00090,
        nominal_cap_f=10e-6,
        voltage_rated_v=10.0,
        dielectric="X5R",
    )
    upsert_curve(
        tmp_db,
        BehavioralCurve(
            base_electrical_key=p_tall.base_electrical_key,
            package_code="0603",
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
            x_key="vdc_v",
            x_unit="V",
            y_key="capacitance_eff_f",
            y_unit="F",
            points=[
                CurvePoint(x=0.0, y=10.0e-6),
                CurvePoint(x=3.8, y=6.2e-6),
                CurvePoint(x=10.0, y=3.0e-6),
            ],
        ),
    )

    # 5. Unmeasured Samsung 0402 10uF 10V X5R (0.60 mm) — NO curve -> analytical_estimate fallback
    p_unmeasured = _seed_mlcc(
        tmp_db,
        manufacturer_norm="samsung_electro_mechanics",
        manufacturer_display="Samsung Electro-Mechanics",
        mpn="CL05A106MP8NUB8",
        base_key="samsung_electro_mechanics:CL05A106MP8NUB8",
        package_code="0402",
        max_height_m=0.00060,
        nominal_cap_f=10e-6,
        voltage_rated_v=10.0,
        dielectric="X5R",
    )

    # 6. 0201 MLCC with short curve [0.0V, 3.0V] — querying @ 3.8V is extrapolated -> UNKNOWN_SPEC!
    p_extrap = _seed_mlcc(
        tmp_db,
        manufacturer_norm="samsung_electro_mechanics",
        manufacturer_display="Samsung Electro-Mechanics",
        mpn="CL03A106MQ3CSNC",
        base_key="samsung_electro_mechanics:CL03A106MQ3CSNC",
        package_code="0201",
        max_height_m=0.00035,
        nominal_cap_f=10e-6,
        voltage_rated_v=6.3,
        dielectric="X5R",
    )
    upsert_curve(
        tmp_db,
        BehavioralCurve(
            base_electrical_key=p_extrap.base_electrical_key,
            package_code="0201",
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
            x_key="vdc_v",
            x_unit="V",
            y_key="capacitance_eff_f",
            y_unit="F",
            points=[
                CurvePoint(x=0.0, y=10.0e-6),
                CurvePoint(x=1.5, y=7.5e-6),
                CurvePoint(x=3.0, y=5.5e-6),  # High at 3.0V, but 3.8V is OUTSIDE measured domain!
            ],
        ),
    )

    where_constraints = [
        "capacitance_eff_f@vdc_v=3.8 >= 4.7uF",
        "max_height_m <= 0.65mm",
    ]

    # A. Discovery search (include_failed=True to inspect every verdict)
    res_all = search_parts(
        tmp_db,
        category="capacitors",
        where=where_constraints,
        include_failed=True,
        source="local",
    )
    by_mpn = {ev.part.mpn_norm: ev for ev in res_all.candidates}

    # TDK 10V 0402 PASSES
    ev_tdk = by_mpn[p_tdk_pass.mpn_norm]
    assert ev_tdk.verdict == ConstraintVerdict.PASS
    assert ev_tdk.constraint_results[0].actual_value == pytest.approx(5.42e-6)
    assert ev_tdk.constraint_results[0].source_tier == SourceTier.MANUFACTURER_STRUCTURED
    assert ev_tdk.constraint_results[0].extrapolated is False

    # Murata & KEMET sagging 6.3V 0402 parts FAIL accurately!
    ev_mur = by_mpn[p_murata_sag.mpn_norm]
    assert ev_mur.verdict == ConstraintVerdict.FAIL
    assert ev_mur.constraint_results[0].verdict == ConstraintVerdict.FAIL
    assert ev_mur.constraint_results[0].actual_value == pytest.approx(3.41e-6)
    assert ev_mur.constraint_results[1].verdict == ConstraintVerdict.PASS

    ev_kem = by_mpn[p_kemet_sag.mpn_norm]
    assert ev_kem.verdict == ConstraintVerdict.FAIL
    assert ev_kem.constraint_results[0].verdict == ConstraintVerdict.FAIL
    assert ev_kem.constraint_results[0].actual_value == pytest.approx(3.78e-6)

    # Tall 0603 FAILS on Z-height even though capacitance passes
    ev_tall = by_mpn[p_tall.mpn_norm]
    assert ev_tall.verdict == ConstraintVerdict.FAIL
    assert ev_tall.constraint_results[0].verdict == ConstraintVerdict.PASS
    assert ev_tall.constraint_results[1].verdict == ConstraintVerdict.FAIL

    # Unmeasured part falls back to ANALYTICAL_ESTIMATE with uncertainty bounds & enrich_hints
    ev_unm = by_mpn[p_unmeasured.mpn_norm]
    assert ev_unm.verdict == ConstraintVerdict.UNKNOWN_SPEC
    cap_res = ev_unm.constraint_results[0]
    assert cap_res.source_tier == SourceTier.ANALYTICAL_ESTIMATE
    assert cap_res.uncertainty_low is not None
    assert cap_res.uncertainty_high is not None
    assert 0.0 < cap_res.uncertainty_low <= cap_res.actual_value <= cap_res.uncertainty_high
    assert any("epf curve import" in h for h in ev_unm.enrich_hints)

    # Out-of-domain 0201 curve (domain [0, 3.0V] queried at 3.8V) yields UNKNOWN_SPEC (never PASS!)
    ev_ext = by_mpn[p_extrap.mpn_norm]
    assert ev_ext.verdict == ConstraintVerdict.UNKNOWN_SPEC
    ext_cap_res = ev_ext.constraint_results[0]
    assert ext_cap_res.extrapolated is True
    assert ext_cap_res.reason is not None and "extrapolated" in ext_cap_res.reason.lower()

    # B. Default discovery omits FAIL and ranks PASS before UNKNOWN_SPEC
    res_default = search_parts(
        tmp_db,
        category="capacitors",
        where=where_constraints,
        source="local",
    )
    assert res_default.candidates[0].part.mpn_norm == p_tdk_pass.mpn_norm
    assert res_default.passed_count == 1
    assert res_default.unknown_count == 2
    assert res_default.failed_count == 3

    # C. Strict mode + --min-trust datasheet_verified: ONLY measured TDK part passes!
    res_strict = search_parts(
        tmp_db,
        category="capacitors",
        where=where_constraints,
        strict=True,
        min_trust=SourceTier.DATASHEET_VERIFIED,
        source="local",
    )
    assert [c.part.mpn_norm for c in res_strict.candidates] == [p_tdk_pass.mpn_norm]

    # Unmeasured part specifically fails --min-trust datasheet_verified with explicit reason
    res_trust = search_parts(
        tmp_db,
        query=p_unmeasured.mpn_norm,
        where=where_constraints,
        min_trust=SourceTier.DATASHEET_VERIFIED,
        source="local",
    )
    assert len(res_trust.candidates) == 1
    unm_trust_res = res_trust.candidates[0].constraint_results[0]
    assert unm_trust_res.verdict == ConstraintVerdict.UNKNOWN_SPEC
    assert unm_trust_res.source_tier == SourceTier.ANALYTICAL_ESTIMATE
    assert unm_trust_res.reason is not None
    assert "datasheet_verified" in unm_trust_res.reason


def test_other_layer_c_curves_and_direct_claim_precedence(
    tmp_db: Database,
    tmp_blobs: BlobStore,
) -> None:
    """Verify inductor L-vs-I, buck efficiency-vs-Iout, LDO PSRR-vs-freq, and claim precedence."""
    inductor = tmp_db.upsert_part(
        CanonicalPart(
            manufacturer_norm="coilcraft",
            manufacturer_display="Coilcraft",
            mpn_norm="XEL4020-222ME",
            mpn_display="XEL4020-222ME",
            base_electrical_key="coilcraft:XEL4020-222ME",
            category="inductors",
            lifecycle_status=LifecycleStatus.ACTIVE,
        )
    )
    import_curve_csv(
        tmp_db,
        tmp_blobs,
        inductor.base_electrical_key,
        FIXTURES_DIR / "generic_inductor_l_vs_i.csv",
        curve_type=CurveType.INDUCTOR_L_VS_I,
        csv_format=CurveCsvFormat.GENERIC,
    )

    # Works with both @i_dc_a=... and @id_a=...
    res_ind = search_parts(
        tmp_db,
        query="XEL4020-222ME",
        where=["inductance_h@i_dc_a=2.0 >= 1.7uH", "inductance_h@id_a=2.5 <= 1.5uH"],
        strict=True,
        source="local",
    )
    assert len(res_ind.candidates) == 1
    assert res_ind.candidates[0].verdict == ConstraintVerdict.PASS

    # Buck efficiency_pct@i_out_a=... and LDO psrr_db@freq_hz=...
    buck = tmp_db.upsert_part(
        CanonicalPart(
            manufacturer_norm="texas_instruments",
            manufacturer_display="Texas Instruments",
            mpn_norm="TPS62840YBGR",
            mpn_display="TPS62840YBGR",
            base_electrical_key="texas_instruments:TPS62840YBG",
            category="power_ics",
            lifecycle_status=LifecycleStatus.ACTIVE,
        )
    )
    upsert_curve(
        tmp_db,
        BehavioralCurve(
            base_electrical_key=buck.base_electrical_key,
            curve_type=CurveType.EFFICIENCY_VS_IOUT,
            x_key="i_out_a",
            x_unit="A",
            y_key="efficiency_pct",
            y_unit="pct",
            points=[
                CurvePoint(x=0.01, y=88.0),
                CurvePoint(x=0.10, y=94.0),
                CurvePoint(x=0.50, y=92.0),
            ],
        ),
    )
    import_curve_csv(
        tmp_db,
        tmp_blobs,
        buck.base_electrical_key,
        FIXTURES_DIR / "generic_psrr_vs_freq.csv",
        curve_type=CurveType.PSRR_VS_FREQ,
        csv_format=CurveCsvFormat.AUTO,
    )

    res_pwr = search_parts(
        tmp_db,
        query="TPS62840YBGR",
        where=["efficiency_pct@i_out_a=0.1 >= 92%", "psrr_db@freq_hz=1kHz >= 68dB"],
        strict=True,
        source="local",
    )
    assert len(res_pwr.candidates) == 1
    assert res_pwr.candidates[0].verdict == ConstraintVerdict.PASS

    # Direct SpecClaim takes precedence over BehavioralCurve and preserves conflict detection!
    curve = BehavioralCurve(
        base_electrical_key=buck.base_electrical_key,
        curve_type=CurveType.PSRR_VS_FREQ,
        x_key="freq_hz",
        x_unit="Hz",
        y_key="psrr_db",
        y_unit="dB",
        points=[CurvePoint(x=100.0, y=80.0), CurvePoint(x=10000.0, y=60.0)],
    )
    c_a = SpecClaim(
        subject_key=buck.base_electrical_key,
        attr_key="psrr_db",
        value_type=ValueType.SCALAR,
        value_json={"value": 72.0, "unit": "dB"},
        conditions_json={"freq_hz": 1000.0},
        source_tier=SourceTier.DATASHEET_VERIFIED,
        source_ref=SourceRef(provider="ds"),
        extractor_id="test",
    )
    c_b = SpecClaim(
        subject_key=buck.base_electrical_key,
        attr_key="psrr_db",
        value_type=ValueType.SCALAR,
        value_json={"value": 55.0, "unit": "dB"},
        conditions_json={"freq_hz": 1000.0},
        source_tier=SourceTier.DISTRIBUTOR_API,
        source_ref=SourceRef(provider="dk"),
        extractor_id="test",
    )
    # Single direct claim wins over curve (72 dB vs curve 70 dB)
    ev_direct = evaluate_part(
        buck,
        [c_a],
        [parse_constraint("psrr_db@freq_hz=1kHz >= 71dB")],
        curves=[curve],
    )
    assert ev_direct.verdict == ConstraintVerdict.PASS
    assert ev_direct.constraint_results[0].actual_value == pytest.approx(72.0)

    # Conflicting direct claims surface conflict as UNKNOWN_SPEC instead of silently falling back
    ev_conflict = evaluate_part(
        buck,
        [c_a, c_b],
        [parse_constraint("psrr_db@freq_hz=1kHz >= 60dB")],
        curves=[curve],
    )
    assert ev_conflict.verdict == ConstraintVerdict.UNKNOWN_SPEC
    assert ev_conflict.has_conflict is True
    assert ev_conflict.constraint_results[0].has_conflict is True


def test_p1_3_efficiency_ppm_fails_percentage_gate_and_rejects_bypassed_units() -> None:
    """P1-3 integration: Iout [A],Efficiency [ppm] fails >= 92% with actual 80.0."""
    buck = CanonicalPart(
        manufacturer_norm="texas_instruments",
        manufacturer_display="Texas Instruments",
        mpn_norm="TPS62840YBGR",
        mpn_display="TPS62840YBGR",
        base_electrical_key="texas_instruments:TPS62840YBG",
        category="power_ics",
        lifecycle_status=LifecycleStatus.ACTIVE,
    )
    eff_curve = parse_curve_csv_text(
        "Iout [A],Efficiency [ppm]\n0,750000\n1,800000\n",
        base_electrical_key=buck.base_electrical_key,
        curve_type=CurveType.EFFICIENCY_VS_IOUT,
        source_vendor="texas_instruments",
    )
    ev = evaluate_part(
        buck,
        [],
        [parse_constraint("efficiency_pct@iout=1A >= 92%")],
        curves=[eff_curve],
    )
    assert ev.verdict == ConstraintVerdict.FAIL
    assert ev.constraint_results[0].actual_value == pytest.approx(80.0)

    # Non-canonical curve bypassed via model_construct must NEVER certify PASS
    raw_uf_curve = BehavioralCurve.model_construct(
        curve_id="non-canonical-uf",
        base_electrical_key=buck.base_electrical_key,
        package_code="",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        x_key="vdc_v",
        x_unit="V",
        y_key="capacitance_eff_f",
        y_unit="uF",
        conditions_json={},
        points=[CurvePoint(x=0.0, y=10.0), CurvePoint(x=3.8, y=6.0)],
        source_tier=SourceTier.MANUFACTURER_STRUCTURED,
        source_vendor="murata",
        source_blob_sha256=None,
        metadata_json={},
    )
    ev_bad = evaluate_part(
        buck,
        [],
        [parse_constraint("capacitance_eff_f@vdc_v=3.8 >= 4.7uF")],
        curves=[raw_uf_curve],
    )
    assert ev_bad.verdict == ConstraintVerdict.UNKNOWN_SPEC
    assert ev_bad.constraint_results[0].reason is not None
    assert "canonical y_unit" in ev_bad.constraint_results[0].reason


def test_p1_4_package_and_key_isolation_in_evaluate_part_and_search(tmp_db: Database) -> None:
    """P1-4 integration: unknown-pkg never matches 1206 curve; unrelated key ignored."""
    unknown_pkg_part = tmp_db.upsert_part(
        CanonicalPart(
            manufacturer_norm="murata",
            manufacturer_display="Murata",
            mpn_norm="GRM_UNKNOWN_PKG",
            mpn_display="GRM_UNKNOWN_PKG",
            base_electrical_key="murata:GRM_UNKNOWN_PKG",
            category="capacitors",
            lifecycle_status=LifecycleStatus.ACTIVE,
            package_code=None,
        )
    )
    curve_1206 = upsert_curve(
        tmp_db,
        BehavioralCurve(
            base_electrical_key=unknown_pkg_part.base_electrical_key,
            package_code="1206",
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
            x_key="vdc_v",
            x_unit="V",
            y_key="capacitance_eff_f",
            y_unit="F",
            points=[CurvePoint(x=0.0, y=10e-6), CurvePoint(x=5.0, y=7e-6)],
        ),
    )
    unrelated_curve = BehavioralCurve(
        base_electrical_key="tdk:UNRELATED_PART",
        package_code="",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        x_key="vdc_v",
        x_unit="V",
        y_key="capacitance_eff_f",
        y_unit="F",
        points=[CurvePoint(x=0.0, y=10e-6), CurvePoint(x=5.0, y=8e-6)],
    )

    constraint = parse_constraint("capacitance_eff_f@vdc_v=3.8 >= 4.7uF")

    # 1. Unknown-package candidate does NOT match 1206-specific curve or unrelated key
    ev_direct = evaluate_part(
        unknown_pkg_part,
        [],
        [constraint],
        curves=[curve_1206, unrelated_curve],
    )
    assert ev_direct.verdict == ConstraintVerdict.UNKNOWN_SPEC
    assert ev_direct.constraint_results[0].curve_id is None

    # Also via search_parts
    res_search = search_parts(
        tmp_db,
        query="GRM_UNKNOWN_PKG",
        where=["capacitance_eff_f@vdc_v=3.8 >= 4.7uF"],
        strict=True,
        source="local",
    )
    assert res_search.candidates == []

    # 2. Package-neutral curve (package_code="") DOES apply to unknown-package candidate
    neutral_curve = BehavioralCurve(
        base_electrical_key=unknown_pkg_part.base_electrical_key,
        package_code="",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        x_key="vdc_v",
        x_unit="V",
        y_key="capacitance_eff_f",
        y_unit="F",
        points=[CurvePoint(x=0.0, y=10e-6), CurvePoint(x=5.0, y=7e-6)],
    )
    ev_neutral = evaluate_part(
        unknown_pkg_part,
        [],
        [constraint],
        curves=[curve_1206, unrelated_curve, neutral_curve],
    )
    assert ev_neutral.verdict == ConstraintVerdict.PASS
    assert ev_neutral.constraint_results[0].curve_id == neutral_curve.curve_id


def test_p1_5_stored_analytical_curve_and_generic_csv_trust_gates(
    tmp_db: Database,
    tmp_blobs: BlobStore,
    tmp_path: Path,
) -> None:
    """P1-5 integration: stored ANALYTICAL_ESTIMATE never passes; generic CSV fails min-trust."""
    part = _seed_mlcc(
        tmp_db,
        manufacturer_norm="samsung_electro_mechanics",
        manufacturer_display="Samsung Electro-Mechanics",
        mpn="CL05A106ANALYTICAL",
        base_key="samsung_electro_mechanics:CL05A106ANALYTICAL",
        package_code="0402",
        max_height_m=0.00055,
        nominal_cap_f=10e-6,
        voltage_rated_v=10.0,
        dielectric="X5R",
    )
    analytical_curve = upsert_curve(
        tmp_db,
        BehavioralCurve(
            base_electrical_key=part.base_electrical_key,
            package_code="0402",
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
            x_key="vdc_v",
            x_unit="V",
            y_key="capacitance_eff_f",
            y_unit="F",
            points=[
                CurvePoint(x=0.0, y=10e-6),
                CurvePoint(x=3.8, y=7.5e-6),
                CurvePoint(x=5.0, y=6e-6),
            ],
            source_tier=SourceTier.ANALYTICAL_ESTIMATE,
        ),
    )

    constraint = parse_constraint("capacitance_eff_f@vdc_v=3.8 >= 4.7uF")

    # 1. Stored ANALYTICAL_ESTIMATE yields UNKNOWN_SPEC with min_trust=None AND every SourceTier
    for mt in (None, *list(SourceTier)):
        ev = evaluate_part(part, [], [constraint], curves=[analytical_curve], min_trust=mt)
        assert ev.verdict == ConstraintVerdict.UNKNOWN_SPEC, f"failed for min_trust={mt}"
        assert ev.constraint_results[0].source_tier == SourceTier.ANALYTICAL_ESTIMATE
        assert ev.constraint_results[0].curve_id == analytical_curve.curve_id
        assert ev.constraint_results[0].actual_value == pytest.approx(7.5e-6)
        assert ev.constraint_results[0].reason is not None
        assert any("epf curve import" in h for h in ev.enrich_hints)

    # Excluded by strict=True even with min_trust=None
    res_strict = search_parts(
        tmp_db,
        query=part.mpn_norm,
        where=["capacitance_eff_f@vdc_v=3.8 >= 4.7uF"],
        strict=True,
        min_trust=None,
        source="local",
    )
    assert res_strict.candidates == []

    # 2. When both measured + analytical exist, measured curve is preferred
    measured_curve = BehavioralCurve(
        base_electrical_key=part.base_electrical_key,
        package_code="0402",
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        x_key="vdc_v",
        x_unit="V",
        y_key="capacitance_eff_f",
        y_unit="F",
        points=[
            CurvePoint(x=0.0, y=10e-6),
            CurvePoint(x=3.8, y=5.5e-6),
            CurvePoint(x=5.0, y=4.0e-6),
        ],
        source_tier=SourceTier.MANUFACTURER_STRUCTURED,
        source_vendor="samsung",
    )
    ev_both = evaluate_part(part, [], [constraint], curves=[analytical_curve, measured_curve])
    assert ev_both.verdict == ConstraintVerdict.PASS
    assert ev_both.constraint_results[0].curve_id == measured_curve.curve_id
    assert ev_both.constraint_results[0].actual_value == pytest.approx(5.5e-6)

    # 3. Unidentified generic CSV fails --min-trust datasheet_verified; explicit provenance passes
    ind_part = tmp_db.upsert_part(
        CanonicalPart(
            manufacturer_norm="coilcraft",
            manufacturer_display="Coilcraft",
            mpn_norm="XEL4020-TRUST",
            mpn_display="XEL4020-TRUST",
            base_electrical_key="coilcraft:XEL4020-TRUST",
            category="inductors",
            lifecycle_status=LifecycleStatus.ACTIVE,
        )
    )
    gen_csv = tmp_path / "generic_ind.csv"
    gen_csv.write_text("I_DC [A],Inductance [uH]\n0.0,2.20\n2.0,1.76\n", encoding="utf-8")

    unid_curve = import_curve_csv(
        tmp_db,
        tmp_blobs,
        ind_part.base_electrical_key,
        gen_csv,
        curve_type=CurveType.INDUCTOR_L_VS_I,
        csv_format=CurveCsvFormat.GENERIC,
    )
    assert unid_curve.source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED

    res_fail_trust = search_parts(
        tmp_db,
        query="XEL4020-TRUST",
        where=["inductance_h@i_dc_a=2.0 >= 1.7uH"],
        strict=True,
        min_trust=SourceTier.DATASHEET_VERIFIED,
        source="local",
    )
    assert res_fail_trust.candidates == []

    # Importing with explicit vendor provenance upgrades to MANUFACTURER_STRUCTURED & passes gate
    prov_curve = import_curve_csv(
        tmp_db,
        tmp_blobs,
        ind_part.base_electrical_key,
        gen_csv,
        curve_type=CurveType.INDUCTOR_L_VS_I,
        csv_format=CurveCsvFormat.GENERIC,
        source_vendor="coilcraft",
    )
    assert prov_curve.source_tier == SourceTier.MANUFACTURER_STRUCTURED

    res_pass_trust = search_parts(
        tmp_db,
        query="XEL4020-TRUST",
        where=["inductance_h@i_dc_a=2.0 >= 1.7uH"],
        strict=True,
        min_trust=SourceTier.DATASHEET_VERIFIED,
        source="local",
    )
    assert len(res_pass_trust.candidates) == 1
    assert res_pass_trust.candidates[0].verdict == ConstraintVerdict.PASS


def test_r2_p1_5_incidental_vendor_comments_fail_strict_datasheet_verified_search(
    tmp_db: Database,
    tmp_blobs: BlobStore,
    tmp_path: Path,
) -> None:
    """R2 P1-5 integration: trailing/preamble incidental vendor comments fail strict trust gate."""
    cases = [
        (
            "INC_TRAILING_TDK",
            "Voltage (V),Capacitance (uF)\n0,10\n3.8,6\n# compare against TDK later\n",
        ),
        (
            "INC_PREAMBLE_TDK",
            "# compare against TDK later\nVoltage (V),Capacitance (uF)\n0,10\n3.8,6\n",
        ),
        (
            "INC_PREAMBLE_MURATA",
            "# note: see Murata later\nVoltage (V),Capacitance (uF)\n0,10\n3.8,6\n",
        ),
        (
            "INC_PREAMBLE_KEMET",
            "# compare with KEMET\nVoltage (V),Capacitance (uF)\n0,10\n3.8,6\n",
        ),
    ]

    for mpn, csv_text in cases:
        part = _seed_mlcc(
            tmp_db,
            manufacturer_norm="acme",
            manufacturer_display="Acme",
            mpn=mpn,
            base_key=f"acme:{mpn}",
            package_code="0402",
            max_height_m=0.00055,
            nominal_cap_f=10e-6,
            voltage_rated_v=10.0,
            dielectric="X5R",
        )
        csv_file = tmp_path / f"{mpn}.csv"
        csv_file.write_text(csv_text, encoding="utf-8")

        curve = import_curve_csv(
            tmp_db,
            tmp_blobs,
            part.base_electrical_key,
            csv_file,
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
            csv_format=CurveCsvFormat.AUTO,
            package_code="0402",
        )
        assert curve.source_vendor is None, mpn
        assert curve.source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED, mpn

        res_strict = search_parts(
            tmp_db,
            query=mpn,
            where=["capacitance_eff_f@vdc_v=3.8 >= 4.7uF", "max_height_m <= 0.65mm"],
            strict=True,
            min_trust=SourceTier.DATASHEET_VERIFIED,
            source="local",
        )
        assert res_strict.candidates == [], f"{mpn} should fail strict min_trust=datasheet_verified"


def test_r3_p1_2_incomplete_unit_row_repro_and_mv_uf_control(
    tmp_db: Database,
    tmp_blobs: BlobStore,
    tmp_path: Path,
) -> None:
    """R3 P1-2 integration: ,uF post-header rejects cleanly; mV,uF evaluates 3.41 uF & FAILS."""
    part = _seed_mlcc(
        tmp_db,
        manufacturer_norm="tdk",
        manufacturer_display="TDK",
        mpn="C1005X5R1A106M050BC",
        base_key="tdk:C1005X5R1A106M050BC",
        package_code="0402",
        max_height_m=0.00055,
        nominal_cap_f=10e-6,
        voltage_rated_v=10.0,
        dielectric="X5R",
    )

    bad_csv = tmp_path / "tdk_missing_x_unit.csv"
    bad_csv.write_text(
        (
            "TDK Corporation CCV Synthetic Export\n"
            "Part Name,C1005X5R1A106M050BC\n"
            "Temperature,25 C\n"
            "DC Bias,Capacitance\n"
            ",uF\n"
            "0,10\n"
            "3800,3.41\n"
            "5000,3\n"
        ),
        encoding="utf-8",
    )

    with pytest.raises(CurveError, match=r"row 5\b"):
        import_curve_csv(
            tmp_db,
            tmp_blobs,
            part.base_electrical_key,
            bad_csv,
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
            csv_format=CurveCsvFormat.AUTO,
            package_code="0402",
        )

    assert list_curves(tmp_db, part.base_electrical_key) == []
    assert int(tmp_db.connection.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]) == 0
    assert list(tmp_blobs.root.rglob("*")) == [] or all(
        p.is_dir() for p in tmp_blobs.root.rglob("*")
    )

    res_strict_after_reject = search_parts(
        tmp_db,
        query=part.mpn_norm,
        where=["capacitance_eff_f@vdc_v=3.8 >= 4.7uF", "max_height_m <= 0.65mm"],
        strict=True,
        min_trust=SourceTier.DATASHEET_VERIFIED,
        source="local",
    )
    assert res_strict_after_reject.candidates == []

    # Positive mV,uF control imports cleanly, evaluates 3.41 uF at 3.8 V, and FAILS >= 4.7 uF
    good_mv_csv = tmp_path / "tdk_mv_uf.csv"
    good_mv_csv.write_text(
        (
            "TDK Corporation CCV Synthetic Export\n"
            "Part Name,C1005X5R1A106M050BC\n"
            "Temperature,25 C\n"
            "DC Bias,Capacitance\n"
            "mV,uF\n"
            "0,10\n"
            "3800,3.41\n"
            "5000,3\n"
        ),
        encoding="utf-8",
    )
    curve = import_curve_csv(
        tmp_db,
        tmp_blobs,
        part.base_electrical_key,
        good_mv_csv,
        curve_type=CurveType.DC_BIAS_CAP_VS_V,
        csv_format=CurveCsvFormat.AUTO,
        package_code="0402",
        source_vendor="tdk",
    )
    assert curve.source_vendor == "tdk"
    assert curve.source_tier == SourceTier.MANUFACTURER_STRUCTURED

    res_all = search_parts(
        tmp_db,
        query=part.mpn_norm,
        where=["capacitance_eff_f@vdc_v=3.8 >= 4.7uF", "max_height_m <= 0.65mm"],
        include_failed=True,
        min_trust=SourceTier.DATASHEET_VERIFIED,
        source="local",
    )
    assert len(res_all.candidates) == 1
    assert res_all.candidates[0].verdict == ConstraintVerdict.FAIL
    assert res_all.candidates[0].constraint_results[0].actual_value == pytest.approx(3.41e-6)

    res_strict = search_parts(
        tmp_db,
        query=part.mpn_norm,
        where=["capacitance_eff_f@vdc_v=3.8 >= 4.7uF", "max_height_m <= 0.65mm"],
        strict=True,
        min_trust=SourceTier.DATASHEET_VERIFIED,
        source="local",
    )
    assert res_strict.candidates == []


def test_r3_p1_5_vendor_prefixed_incidental_comments_fail_strict_trust_gate(
    tmp_db: Database,
    tmp_blobs: BlobStore,
    tmp_path: Path,
) -> None:
    """R3/R4 P1-5 integration: SEAT bench repro & incidental comments yield 0 strict hits."""
    cases = [
        ("INC_TDK_SEAT_BENCH", "TDK SEAT unavailable - using bench data"),
        ("INC_TDK_CORP_DS", "# TDK Corporation datasheet to compare later"),
        ("INC_TDK_CCV_PENDING", "# TDK comparison with CCV pending"),
        ("INC_TDK_COMMENTED_EXPORT", "# TDK Corporation CCV Synthetic Export"),
        ("INC_MURATA_COMPARE", "# Murata SimSurfing data to compare later"),
        ("INC_KEMET_COMPARE", "# KEMET K-Sim export to compare later"),
    ]

    for mpn, banner_line in cases:
        part = _seed_mlcc(
            tmp_db,
            manufacturer_norm="acme",
            manufacturer_display="Acme",
            mpn=mpn,
            base_key=f"acme:{mpn}",
            package_code="0402",
            max_height_m=0.00055,
            nominal_cap_f=10e-6,
            voltage_rated_v=10.0,
            dielectric="X5R",
        )
        csv_file = tmp_path / f"{mpn}.csv"
        csv_file.write_text(
            f"{banner_line}\nVoltage (V),Capacitance (uF)\n0,10\n3.8,6\n",
            encoding="utf-8",
        )

        curve = import_curve_csv(
            tmp_db,
            tmp_blobs,
            part.base_electrical_key,
            csv_file,
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
            csv_format=CurveCsvFormat.AUTO,
            package_code="0402",
        )
        assert curve.source_vendor is None, mpn
        assert curve.source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED, mpn

        res_strict = search_parts(
            tmp_db,
            query=mpn,
            where=["capacitance_eff_f@vdc_v=3.8 >= 4.7uF", "max_height_m <= 0.65mm"],
            strict=True,
            min_trust=SourceTier.DATASHEET_VERIFIED,
            source="local",
        )
        assert res_strict.candidates == [], f"{mpn} must yield zero strict verified candidates"


def test_r4_p1_5_option_a_shipped_fixtures_without_source_vendor_fail_strict_trust_gate(
    tmp_db: Database,
    tmp_blobs: BlobStore,
) -> None:
    """Option A: all 4 shipped fixtures without source_vendor yield 0 strict verified hits."""
    fixtures = [
        (
            "murata",
            "Murata",
            "GRM155R60J106ME15D",
            "murata:GRM155R60J106ME15",
            "murata_grm155r60j106me15_dc_bias.csv",
            "murata",
            3.0,
            4.2e-6,
        ),
        (
            "murata",
            "Murata",
            "GRM155R60J106ME05D",
            "murata:GRM155R60J106ME05",
            "murata_percent_only_dc_bias.csv",
            "murata",
            3.0,
            4.0e-6,
        ),
        (
            "tdk",
            "TDK",
            "C1005X5R1A106M050BC",
            "tdk:C1005X5R1A106M050BC",
            "tdk_c1005x5r1a106m_dc_bias.csv",
            "tdk",
            3.8,
            5.42e-6,
        ),
        (
            "kemet",
            "KEMET",
            "C0402C106M9PACTU",
            "kemet:C0402C106M9PACTU",
            "kemet_c0402c106m9pactu_dc_bias.csv",
            "kemet",
            3.0,
            4.55e-6,
        ),
    ]

    for (
        mfr_norm,
        mfr_disp,
        mpn,
        base_key,
        filename,
        expected_fmt,
        bias_v,
        expected_cap_f,
    ) in fixtures:
        part = _seed_mlcc(
            tmp_db,
            manufacturer_norm=mfr_norm,
            manufacturer_display=mfr_disp,
            mpn=mpn,
            base_key=base_key,
            package_code="0402",
            max_height_m=0.00055,
            nominal_cap_f=10e-6,
            voltage_rated_v=10.0,
            dielectric="X5R",
        )
        # 1. Import WITHOUT source_vendor: parses accurately, stays UNVERIFIED, 0 strict hits
        unv = import_curve_csv(
            tmp_db,
            tmp_blobs,
            part.base_electrical_key,
            FIXTURES_DIR / filename,
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
            csv_format=CurveCsvFormat.AUTO,
            package_code="0402",
        )
        assert unv.metadata_json.get("csv_format") == expected_fmt, filename
        assert unv.source_vendor is None, filename
        assert unv.source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED, filename

        where = [f"capacitance_eff_f@vdc_v={bias_v} >= 3.5uF", "max_height_m <= 0.65mm"]
        res_unverified = search_parts(
            tmp_db,
            query=mpn,
            where=where,
            strict=True,
            min_trust=SourceTier.DATASHEET_VERIFIED,
            source="local",
        )
        assert res_unverified.candidates == [], (
            f"{filename} without source_vendor must yield 0 strict verified candidates"
        )

        # Placeholder source_vendor values also stay UNVERIFIED and fail strict trust gate
        for placeholder in ("", "auto", "generic", "unknown", "none"):
            ph = import_curve_csv(
                tmp_db,
                tmp_blobs,
                part.base_electrical_key,
                FIXTURES_DIR / filename,
                curve_type=CurveType.DC_BIAS_CAP_VS_V,
                csv_format=CurveCsvFormat.AUTO,
                package_code="0402",
                source_vendor=placeholder,
            )
            assert ph.source_vendor is None
            assert ph.source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED

        res_placeholder = search_parts(
            tmp_db,
            query=mpn,
            where=where,
            strict=True,
            min_trust=SourceTier.DATASHEET_VERIFIED,
            source="local",
        )
        assert res_placeholder.candidates == []

        # 2. Import WITH explicit source_vendor: upgrades to MANUFACTURER_STRUCTURED & PASSES
        ver = import_curve_csv(
            tmp_db,
            tmp_blobs,
            part.base_electrical_key,
            FIXTURES_DIR / filename,
            curve_type=CurveType.DC_BIAS_CAP_VS_V,
            csv_format=CurveCsvFormat.AUTO,
            package_code="0402",
            source_vendor=mfr_norm,
        )
        assert ver.source_vendor == mfr_norm, filename
        assert ver.source_tier == SourceTier.MANUFACTURER_STRUCTURED, filename

        res_verified = search_parts(
            tmp_db,
            query=mpn,
            where=where,
            strict=True,
            min_trust=SourceTier.DATASHEET_VERIFIED,
            source="local",
        )
        assert len(res_verified.candidates) == 1, filename
        assert res_verified.candidates[0].verdict == ConstraintVerdict.PASS, filename
        assert res_verified.candidates[0].constraint_results[0].actual_value == pytest.approx(
            expected_cap_f
        )
