"""Unit tests for the 12 typed SI category profiles, extra_specs, and physics invariants."""

from __future__ import annotations

from epf.core.categories import (
    CATEGORY_PROFILES,
    build_extra_spec_claim,
    check_physics_invariants,
    get_attr_tolerances,
    get_category_profile,
    is_known_attr,
)
from epf.core.models import SourceRef, SourceTier, ValueType


def test_all_12_category_profiles_present() -> None:
    expected = {
        "resistors",
        "capacitors",
        "inductors",
        "diodes_tvs",
        "mosfets_bjts",
        "power_ics",
        "opamps_comparators",
        "crystals_oscillators",
        "mcus_socs_memory",
        "rf_frontend",
        "sensors_cameras_displays",
        "connectors",
    }
    assert set(CATEGORY_PROFILES.keys()) == expected
    assert len(CATEGORY_PROFILES) == 12
    assert is_known_attr("mosfets_bjts", "rds_on_ohm") is True
    assert is_known_attr("mosfets_bjts", "haptic_resonant_freq_hz") is False
    assert get_category_profile("capacitors").display_name == "Capacitors / MLCCs"


def test_extra_spec_claim_helper() -> None:
    claim = build_extra_spec_claim(
        subject_key="vendor:HAPTIC1",
        attr_key="HAPTIC_RESONANT_FREQ_HZ",
        value_type=ValueType.SCALAR,
        value_json={"value": 170.0, "unit": "Hz"},
        source_tier=SourceTier.DATASHEET_VERIFIED,
        source_ref=SourceRef(source_doc_sha256="a" * 64, page_num=4),
        extractor_id="agent-tier2",
    )
    assert claim.attr_key == "haptic_resonant_freq_hz"
    assert claim.value_json["value"] == 170.0


def test_physics_invariants_valid_specs_pass() -> None:
    violations = check_physics_invariants(
        {
            "temp_min_c": -40.0,
            "temp_max_c": 125.0,
            "vgs_th_max_v": 1.2,
            "vgs_max_v": 12.0,
            "vrwm_v": 5.0,
            "vbr_v": 6.2,
            "vclamp_v": 10.5,
            "abs_max_min_v": -0.3,
            "abs_max_max_v": 6.0,
            "i_sat_a": 2.4,
            "nominal_cap_f": 10e-6,
            "tolerance_pct": 20.0,
            "dc_bias_cap_f": 5.8e-6,
        }
    )
    assert violations == []


def test_physics_invariants_catch_all_violations() -> None:
    violations = check_physics_invariants(
        {
            "temp_min_c": 85.0,
            "temp_max_c": -40.0,
            "vgs_th_max_v": 12.0,
            "vgs_max_v": 8.0,
            "vrwm_v": 7.0,
            "vbr_v": 6.0,
            "vclamp_v": 5.5,
            "abs_max_min_v": 5.0,
            "abs_max_max_v": 3.0,
            "i_sat_a": 0.0,
            "nominal_cap_f": 10e-6,
            "tolerance_pct": 10.0,
            "dc_bias_cap_f": 12e-6,
        }
    )
    rules = {v.rule for v in violations}
    assert {
        "temp_min_lt_max",
        "vgs_th_lt_vgs_max",
        "vrwm_lt_vbr",
        "vbr_le_vclamp",
        "abs_max_min_lt_max",
        "i_sat_positive",
        "dc_bias_cap_le_nominal_upper",
    }.issubset(rules)


def test_physics_invariants_allow_zero_ohm_jumper_only() -> None:
    assert check_physics_invariants({"resistance_ohm": 0.0}) == []
    neg_r = check_physics_invariants({"resistance_ohm": -0.1})
    assert {v.rule for v in neg_r} == {"resistance_ohm_non_negative"}
    zero_c_l = check_physics_invariants({"capacitance_f": 0.0, "inductance_h": 0.0})
    assert {v.rule for v in zero_c_l} == {"capacitance_f_positive", "inductance_h_positive"}


def test_get_attr_tolerances_uses_category_profiles_and_defaults() -> None:
    rel, abs_ = get_attr_tolerances("resistance_ohm", "resistors")
    assert rel == CATEGORY_PROFILES["resistors"].attributes["resistance_ohm"].rel_tol
    assert abs_ == CATEGORY_PROFILES["resistors"].attributes["resistance_ohm"].abs_tol
    assert get_attr_tolerances("custom_unknown_attr") == (0.01, 1e-18)
