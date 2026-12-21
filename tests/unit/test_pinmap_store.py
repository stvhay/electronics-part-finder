"""Unit tests for PinMap models, SQLite persistence, overlay merge, and PinMap diffing."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from epf.core.db import Database
from epf.core.models import Scope, SourceTier, VerificationStatus
from epf.silicon_truth.pinmap_models import (
    DiffPolarity,
    PinCompatibilityClass,
    PinDirection,
    PinMap,
    PinRecord,
    PowerPhase,
    PowerSequenceRule,
)
from epf.silicon_truth.pinmap_store import (
    get_pinmap,
    get_pinmap_by_id,
    list_pinmaps,
    merge_pinmap_overlay,
    sanitize_pinmap_put,
    upsert_pinmap,
    verify_pinmap,
)
from epf.silicon_truth.verify_symbol import diff_pinmaps


def _sample_pinmap(
    *,
    base_key: str = "texas_instruments:TPS62840",
    pkg: str = "WLCSP-16",
    scope: Scope = Scope.GLOBAL,
    pins: list[PinRecord] | None = None,
) -> PinMap:
    return PinMap(
        scope=scope,
        base_electrical_key=base_key,
        package_code=pkg,
        primary_source_tier=SourceTier.MANUFACTURER_STRUCTURED,
        pins=pins
        if pins is not None
        else [
            PinRecord(
                pin_number="A1",
                ball_coord="A1",
                pin_name="VIN",
                direction=PinDirection.POWER_IN,
                power_domain="VBAT_3V8",
                power_sequence_group="SEQ_VIN",
            ),
            PinRecord(
                pin_number="A2",
                ball_coord="A2",
                pin_name="EN",
                direction=PinDirection.IN,
                power_domain="VDDIO_1V8",
                abs_max_min_v=-0.3,
                abs_max_max_v=6.5,
            ),
            PinRecord(
                pin_number="B1",
                ball_coord="B1",
                pin_name="SW",
                direction=PinDirection.POWER_OUT,
            ),
            PinRecord(
                pin_number="B2",
                ball_coord="B2",
                pin_name="GND",
                direction=PinDirection.POWER_IN,
            ),
        ],
        power_sequencing=[
            PowerSequenceRule(
                rail_name="SEQ_VIN",
                nominal_v=3.8,
                min_v=2.7,
                max_v=5.5,
                direction_phase=PowerPhase.POWER_UP,
                order_index=0,
                monotonic_required=True,
            )
        ],
    )


def test_pin_record_and_pinmap_validation_invariants() -> None:
    # abs_max_min_v must be strictly less than abs_max_max_v
    with pytest.raises(ValidationError):
        PinRecord(pin_number="1", pin_name="IO", abs_max_min_v=3.6, abs_max_max_v=3.6)

    # diff_pair_group requires diff_polarity P or N
    with pytest.raises(ValidationError):
        PinRecord(pin_number="1", pin_name="D0_P", diff_pair_group="CSI0_D0")

    # diff_polarity P/N requires diff_pair_group
    with pytest.raises(ValidationError):
        PinRecord(pin_number="1", pin_name="D0_P", diff_polarity=DiffPolarity.P)

    # Duplicate physical pin_number rejected
    with pytest.raises(ValidationError):
        PinMap(
            base_electrical_key="demo:X",
            package_code="QFN-4",
            pins=[
                PinRecord(pin_number="1", pin_name="A"),
                PinRecord(pin_number="1", pin_name="B"),
            ],
        )

    # Duplicate ball_coord (case-insensitive) rejected
    with pytest.raises(ValidationError):
        PinMap(
            base_electrical_key="demo:X",
            package_code="BGA-4",
            pins=[
                PinRecord(pin_number="1", ball_coord="A1", pin_name="A"),
                PinRecord(pin_number="2", ball_coord="a1", pin_name="B"),
            ],
        )

    # Unpaired diff_pair_group rejected
    with pytest.raises(ValidationError):
        PinMap(
            base_electrical_key="demo:X",
            package_code="BGA-4",
            pins=[
                PinRecord(
                    pin_number="1",
                    ball_coord="A1",
                    pin_name="D0_P",
                    diff_pair_group="MIPI_D0",
                    diff_polarity=DiffPolarity.P,
                ),
            ],
        )


def test_content_hash_determinism_independent_of_pin_order() -> None:
    p1 = PinRecord(pin_number="1", ball_coord="A1", pin_name="VIN", direction=PinDirection.POWER_IN)
    p2 = PinRecord(pin_number="2", ball_coord="A2", pin_name="GND", direction=PinDirection.POWER_IN)
    pm_a = PinMap(base_electrical_key="ti:PART", package_code="WLCSP-2", pins=[p1, p2])
    pm_b = PinMap(base_electrical_key="ti:PART", package_code="WLCSP-2", pins=[p2, p1])

    assert len(pm_a.content_hash) == 64
    assert pm_a.content_hash == pm_b.content_hash
    assert pm_a.pinmap_id != pm_b.pinmap_id


def test_pinmap_persistence_and_package_isolation(tmp_db: Database) -> None:
    wlcsp = _sample_pinmap(pkg="WLCSP-16")
    qfn = _sample_pinmap(
        pkg="QFN-24",
        pins=[
            PinRecord(pin_number="1", pin_name="VIN", direction=PinDirection.POWER_IN),
            PinRecord(pin_number="2", pin_name="GND", direction=PinDirection.POWER_IN),
        ],
    )

    saved_wlcsp = upsert_pinmap(tmp_db, wlcsp)
    saved_qfn = upsert_pinmap(tmp_db, qfn)

    loaded_wlcsp = get_pinmap(tmp_db, "texas_instruments:TPS62840", "WLCSP-16")
    loaded_qfn = get_pinmap(tmp_db, "texas_instruments:TPS62840", "QFN-24")

    assert loaded_wlcsp is not None and loaded_qfn is not None
    assert loaded_wlcsp.pinmap_id == saved_wlcsp.pinmap_id
    assert loaded_qfn.pinmap_id == saved_qfn.pinmap_id
    assert loaded_wlcsp.pin_count == 4
    assert loaded_qfn.pin_count == 2
    assert len(loaded_wlcsp.power_sequencing) == 1
    assert loaded_wlcsp.power_sequencing[0].monotonic_required is True
    assert loaded_wlcsp.content_hash == saved_wlcsp.content_hash

    all_pms = list_pinmaps(tmp_db, base_electrical_key="texas_instruments:TPS62840")
    assert {pm.package_code for pm in all_pms} == {"QFN-24", "WLCSP-16"}


def test_project_local_db_overlay_without_global_leakage(tmp_path: Path) -> None:
    global_db = Database(tmp_path / "global.sqlite")
    project_db = Database(tmp_path / "project.sqlite")
    global_db.migrate()
    project_db.migrate()
    try:
        global_pm = _sample_pinmap(base_key="modem:NDA_5G", pkg="BGA-196", scope=Scope.GLOBAL)
        upsert_pinmap(global_db, global_pm)

        nda_pm = _sample_pinmap(
            base_key="modem:NDA_5G",
            pkg="BGA-196",
            scope=Scope.PROJECT,
            pins=[
                PinRecord(
                    pin_number="A1",
                    ball_coord="A1",
                    pin_name="NDA_RF_TX",
                    direction=PinDirection.OUT,
                ),
                PinRecord(
                    pin_number="A2",
                    ball_coord="A2",
                    pin_name="NDA_GND",
                    direction=PinDirection.POWER_IN,
                ),
            ],
        )
        upsert_pinmap(project_db, nda_pm)

        # Transparent overlay prefers project_db over global_db
        overlay_hit = get_pinmap(global_db, "modem:NDA_5G", "BGA-196", project_db=project_db)
        assert overlay_hit is not None
        assert overlay_hit.scope == Scope.PROJECT
        assert overlay_hit.pins[0].pin_name == "NDA_RF_TX"

        # Global DB remains strictly isolated
        global_only = get_pinmap(global_db, "modem:NDA_5G", "BGA-196", scope=Scope.GLOBAL)
        assert global_only is not None
        assert global_only.scope == Scope.GLOBAL
        assert global_only.pins[0].pin_name == "VIN"
    finally:
        global_db.close()
        project_db.close()


def test_mixed_source_overlay_merge_and_verify_pinmap(tmp_db: Database) -> None:
    bsdl_pm = PinMap(
        base_electrical_key="soc:PHONE_AP",
        package_code="BGA-196",
        primary_source_tier=SourceTier.MANUFACTURER_STRUCTURED,
        pins=[
            PinRecord(
                pin_number="A1",
                ball_coord="A1",
                pin_name="CSI0_D0_P",
                direction=PinDirection.IN,
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
            ),
            PinRecord(
                pin_number="A2",
                ball_coord="A2",
                pin_name="CSI0_D0_N",
                direction=PinDirection.IN,
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
            ),
            PinRecord(
                pin_number="C1",
                ball_coord="C1",
                pin_name="BOOT_CFG0",
                direction=PinDirection.IN,
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
            ),
        ],
    )
    pdf_overlay = PinMap(
        base_electrical_key="soc:PHONE_AP",
        package_code="BGA-196",
        primary_source_tier=SourceTier.DATASHEET_VERIFIED,
        pins=[
            PinRecord(
                pin_number="A1",
                ball_coord="A1",
                pin_name="CSI0_D0_P_PDF_ALIAS",
                direction=PinDirection.BIDIR,
                power_domain="VDDA_1V8",
                abs_max_min_v=-0.3,
                abs_max_max_v=2.1,
                diff_pair_group="MIPI_CSI0_D0",
                diff_polarity=DiffPolarity.P,
                power_sequence_group="SEQ_ANALOG_1V8",
                source_tier=SourceTier.DATASHEET_VERIFIED,
                pdf_page=42,
                verbatim_quote="A1 CSI0_D0_P VDDA_1V8",
            ),
            PinRecord(
                pin_number="A2",
                ball_coord="A2",
                pin_name="CSI0_D0_N",
                direction=PinDirection.IN,
                power_domain="VDDA_1V8",
                diff_pair_group="MIPI_CSI0_D0",
                diff_polarity=DiffPolarity.N,
                power_sequence_group="SEQ_ANALOG_1V8",
                source_tier=SourceTier.DATASHEET_VERIFIED,
                pdf_page=42,
                verbatim_quote="A2 CSI0_D0_N VDDA_1V8",
            ),
            PinRecord(
                pin_number="C1",
                ball_coord="C1",
                pin_name="BOOT_CFG0",
                direction=PinDirection.IN,
                strapping_role="10k pull-down to GND for eMMC boot",
                errata_notes=["ERR-104: requires 100ns hold after PORz"],
                source_tier=SourceTier.DATASHEET_VERIFIED,
                pdf_page=45,
                verbatim_quote="BOOT_CFG0 sampled on PORz rising edge",
            ),
        ],
        power_sequencing=[
            PowerSequenceRule(
                rail_name="SEQ_ANALOG_1V8",
                nominal_v=1.8,
                direction_phase=PowerPhase.POWER_UP,
                order_index=1,
                dependency_rule="after VDD_CORE >= 90%",
                min_delay_s=0.001,
                monotonic_required=True,
                pdf_page=58,
                verbatim_quote="VDDA_1V8 ramps >= 1 ms after VDD_CORE",
            )
        ],
    )

    merged = merge_pinmap_overlay(bsdl_pm, pdf_overlay)
    saved = upsert_pinmap(tmp_db, merged)

    # Higher-trust BSDL wins for pin_name/direction on A1, while PDF fills gaps cleanly.
    # Because PDF (datasheet_verified) contributed fields onto A1, weakest contributing tier wins.
    by_ball = {p.ball_coord: p for p in saved.pins}
    assert by_ball["A1"].pin_name == "CSI0_D0_P"
    assert by_ball["A1"].direction == PinDirection.IN
    assert by_ball["A1"].source_tier == SourceTier.DATASHEET_VERIFIED
    assert saved.primary_source_tier == SourceTier.DATASHEET_VERIFIED
    assert by_ball["A1"].power_domain == "VDDA_1V8"
    assert by_ball["A1"].abs_max_max_v == 2.1
    assert by_ball["A1"].diff_pair_group == "MIPI_CSI0_D0"
    assert by_ball["A1"].diff_polarity == DiffPolarity.P
    assert by_ball["A1"].pdf_page == 42
    assert by_ball["C1"].strapping_role == "10k pull-down to GND for eMMC boot"
    assert by_ball["C1"].errata_notes == ["ERR-104: requires 100ns hold after PORz"]
    assert len(saved.power_sequencing) == 1

    # Verify updates status and content_hash
    old_hash = saved.content_hash
    verified = verify_pinmap(
        tmp_db,
        saved.pinmap_id,
        status=VerificationStatus.HUMAN_VERIFIED,
        note="Cross-checked against Rev C datasheet",
    )
    assert verified.verification_status == VerificationStatus.HUMAN_VERIFIED
    assert verified.content_hash != old_hash
    reloaded = get_pinmap_by_id(tmp_db, saved.pinmap_id)
    assert reloaded is not None
    assert reloaded.verification_status == VerificationStatus.HUMAN_VERIFIED
    assert reloaded.metadata["verification_note"] == "Cross-checked against Rev C datasheet"


def test_diff_pinmaps_classifications() -> None:
    base = _sample_pinmap(base_key="vendor:A", pkg="WLCSP-16")
    identical = _sample_pinmap(base_key="vendor:B", pkg="WLCSP-16")

    r_drop_in = diff_pinmaps(base, identical)
    assert r_drop_in.compatibility == PinCompatibilityClass.DROP_IN_PIN_COMPATIBLE
    assert r_drop_in.differences == []
    assert r_drop_in.matched_pins == 4

    repin = _sample_pinmap(
        base_key="vendor:C",
        pkg="WLCSP-16",
        pins=[
            PinRecord(
                pin_number="A1",
                ball_coord="A1",
                pin_name="VIN",
                direction=PinDirection.POWER_IN,
                power_domain="VBAT_3V8",
            ),
            PinRecord(
                pin_number="A2",
                ball_coord="A2",
                pin_name="MODE_SEL",
                direction=PinDirection.IN,
                power_domain="VDDIO_3V3",
            ),
            PinRecord(
                pin_number="B1",
                ball_coord="B1",
                pin_name="SW",
                direction=PinDirection.POWER_OUT,
            ),
            PinRecord(
                pin_number="B2",
                ball_coord="B2",
                pin_name="GND",
                direction=PinDirection.POWER_IN,
            ),
        ],
    )
    r_repin = diff_pinmaps(base, repin)
    assert r_repin.compatibility == PinCompatibilityClass.FOOTPRINT_COMPATIBLE_REPIN
    kinds = {d.kind for d in r_repin.differences}
    assert {"renamed", "power_domain_changed"}.issubset(kinds)

    different_pkg = _sample_pinmap(base_key="vendor:D", pkg="QFN-24")
    r_relayout = diff_pinmaps(base, different_pkg)
    assert r_relayout.compatibility == PinCompatibilityClass.RE_LAYOUT


def test_pinmap_model_defaults_are_unverified_llm_tier() -> None:
    pin = PinRecord(pin_number="1", pin_name="VDD")
    pm = PinMap(base_electrical_key="demo:PART", package_code="QFN-4", pins=[pin])
    assert pin.source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED
    assert pm.primary_source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED
    assert pm.verification_status == VerificationStatus.UNVERIFIED


def test_sanitize_pinmap_put_strips_self_declared_trust_and_status() -> None:
    pm = PinMap(
        base_electrical_key="demo:PART",
        package_code="QFN-4",
        primary_source_tier=SourceTier.MANUFACTURER_STRUCTURED,
        verification_status=VerificationStatus.HUMAN_VERIFIED,
        pins=[
            PinRecord(
                pin_number="1",
                pin_name="VIN",
                direction=PinDirection.POWER_IN,
                source_tier=SourceTier.DATASHEET_VERIFIED,
            ),
            PinRecord(
                pin_number="2",
                pin_name="GND",
                direction=PinDirection.POWER_IN,
                source_tier=SourceTier.ANALYTICAL_ESTIMATE,
            ),
        ],
    )
    sanitized, warnings = sanitize_pinmap_put(pm)
    assert sanitized.primary_source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED
    assert sanitized.verification_status == VerificationStatus.UNVERIFIED
    by_pin = {p.pin_number: p for p in sanitized.pins}
    assert by_pin["1"].source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED
    # Weaker tier is preserved rather than promoted.
    assert by_pin["2"].source_tier == SourceTier.ANALYTICAL_ESTIMATE
    assert len(warnings) >= 3


def test_sanitize_pinmap_put_with_quote_verifier_promotes_only_verified_quotes() -> None:
    sha = "b" * 64
    pm = PinMap(
        base_electrical_key="demo:QUOTED",
        package_code="BGA-4",
        primary_source_tier=SourceTier.MANUFACTURER_STRUCTURED,
        verification_status=VerificationStatus.HUMAN_VERIFIED,
        pins=[
            PinRecord(
                pin_number="A1",
                ball_coord="A1",
                pin_name="VIN",
                direction=PinDirection.POWER_IN,
                source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
                source_doc_sha256=sha,
                pdf_page=10,
                verbatim_quote="A1 VIN supply",
            ),
            PinRecord(
                pin_number="A2",
                ball_coord="A2",
                pin_name="GND",
                direction=PinDirection.POWER_IN,
                source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
                source_doc_sha256=sha,
                pdf_page=10,
                verbatim_quote="A2 GND return",
            ),
        ],
        power_sequencing=[
            PowerSequenceRule(
                rail_name="SEQ_VIN",
                order_index=0,
                source_doc_sha256=sha,
                pdf_page=12,
                verbatim_quote="VIN ramps first",
            )
        ],
    )

    # All pins and sequencing quotes verify -> promoted to datasheet_verified / cross_checked.
    verified_pm, warnings_ok = sanitize_pinmap_put(
        pm,
        quote_verifier=lambda _sha, _page, _q: True,
    )
    assert verified_pm.primary_source_tier == SourceTier.DATASHEET_VERIFIED
    assert verified_pm.verification_status == VerificationStatus.CROSS_CHECKED
    assert all(p.source_tier == SourceTier.DATASHEET_VERIFIED for p in verified_pm.pins)
    assert any("verification_status" in w for w in warnings_ok)

    # Partial failure (A2 fails) -> A1 promoted, A2 clamped, header stays unverified.
    partial_pm, warnings_partial = sanitize_pinmap_put(
        pm,
        quote_verifier=lambda _sha, _page, quote: "A2" not in quote,
    )
    by_pin = {p.pin_number: p for p in partial_pm.pins}
    assert by_pin["A1"].source_tier == SourceTier.DATASHEET_VERIFIED
    assert by_pin["A2"].source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED
    assert partial_pm.primary_source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED
    assert partial_pm.verification_status == VerificationStatus.UNVERIFIED
    assert any("A2" in w for w in warnings_partial)

    # Uncited power_sequencing rule prevents header promotion even when all pins verify.
    uncited_seq = pm.model_copy(
        update={
            "power_sequencing": [
                PowerSequenceRule(rail_name="SEQ_UNCITED", order_index=0),
            ]
        }
    )
    seq_pm, warnings_seq = sanitize_pinmap_put(
        uncited_seq,
        quote_verifier=lambda _sha, _page, _q: True,
    )
    assert all(p.source_tier == SourceTier.DATASHEET_VERIFIED for p in seq_pm.pins)
    assert seq_pm.primary_source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED
    assert seq_pm.verification_status == VerificationStatus.UNVERIFIED
    assert any("SEQ_UNCITED" in w for w in warnings_seq)


def test_merge_overlay_downgrades_weakest_contributing_tier_and_verification(
    tmp_db: Database,
) -> None:
    base = PinMap(
        base_electrical_key="soc:BSDL_BASE",
        package_code="BGA-4",
        primary_source_tier=SourceTier.MANUFACTURER_STRUCTURED,
        verification_status=VerificationStatus.HUMAN_VERIFIED,
        pins=[
            PinRecord(
                pin_number="A1",
                ball_coord="A1",
                pin_name="BOOT0",
                direction=PinDirection.IN,
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
            ),
            PinRecord(
                pin_number="A2",
                ball_coord="A2",
                pin_name="GND",
                direction=PinDirection.POWER_IN,
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
            ),
        ],
    )

    # No-op overlay does not downgrade base trust or verification status.
    noop_overlay = PinMap(
        base_electrical_key="soc:BSDL_BASE",
        package_code="BGA-4",
        primary_source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
        verification_status=VerificationStatus.UNVERIFIED,
        pins=[
            PinRecord(
                pin_number="A2",
                ball_coord="A2",
                pin_name="GND",
                direction=PinDirection.POWER_IN,
                source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
            ),
        ],
    )
    merged_noop = merge_pinmap_overlay(base, noop_overlay)
    assert merged_noop.primary_source_tier == SourceTier.MANUFACTURER_STRUCTURED
    assert merged_noop.verification_status == VerificationStatus.HUMAN_VERIFIED
    assert all(p.source_tier == SourceTier.MANUFACTURER_STRUCTURED for p in merged_noop.pins)

    # Unverified overlay adding strapping_role on A1 downgrades A1 & header & verification_status.
    unverified_overlay = PinMap(
        base_electrical_key="soc:BSDL_BASE",
        package_code="BGA-4",
        primary_source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
        verification_status=VerificationStatus.UNVERIFIED,
        pins=[
            PinRecord(
                pin_number="A1",
                ball_coord="A1",
                pin_name="BOOT0",
                direction=PinDirection.IN,
                strapping_role="Pull low for SPI boot",
                source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
            ),
        ],
    )
    merged = merge_pinmap_overlay(base, unverified_overlay)
    by_pin = {p.pin_number: p for p in merged.pins}
    assert by_pin["A1"].source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED
    assert by_pin["A2"].source_tier == SourceTier.MANUFACTURER_STRUCTURED
    assert merged.primary_source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED
    assert merged.verification_status == VerificationStatus.UNVERIFIED

    # Persisting and running verify_pinmap promotes LLM-unverified tiers while keeping BSDL intact.
    saved = upsert_pinmap(tmp_db, merged)
    verified = verify_pinmap(tmp_db, saved.pinmap_id, status=VerificationStatus.HUMAN_VERIFIED)
    v_by_pin = {p.pin_number: p for p in verified.pins}
    assert verified.primary_source_tier == SourceTier.DATASHEET_VERIFIED
    assert v_by_pin["A1"].source_tier == SourceTier.DATASHEET_VERIFIED
    assert v_by_pin["A2"].source_tier == SourceTier.MANUFACTURER_STRUCTURED

    # Overlay adding only power_sequencing rules also downgrades header tier & status.
    seq_overlay = PinMap(
        base_electrical_key="soc:BSDL_BASE",
        package_code="BGA-4",
        primary_source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
        verification_status=VerificationStatus.UNVERIFIED,
        pins=[],
        power_sequencing=[PowerSequenceRule(rail_name="VDD_CORE", order_index=0)],
    )
    merged_seq = merge_pinmap_overlay(base, seq_overlay)
    assert merged_seq.primary_source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED
    assert merged_seq.verification_status == VerificationStatus.UNVERIFIED


@pytest.mark.parametrize(
    "target_status",
    [VerificationStatus.HUMAN_VERIFIED, VerificationStatus.CROSS_CHECKED],
)
def test_fu011_verify_pinmap_promotes_llm_unverified_and_analytical_estimate_consistently(
    tmp_db: Database,
    target_status: VerificationStatus,
) -> None:
    """FU-011: HUMAN_VERIFIED and CROSS_CHECKED promote both LLM-unverified and analytical tiers."""
    pm = PinMap(
        base_electrical_key=f"demo:EST_{target_status.value}",
        package_code="QFN-4",
        primary_source_tier=SourceTier.ANALYTICAL_ESTIMATE,
        verification_status=VerificationStatus.UNVERIFIED,
        pins=[
            PinRecord(
                pin_number="1",
                pin_name="VIN",
                direction=PinDirection.POWER_IN,
                source_tier=SourceTier.ANALYTICAL_ESTIMATE,
            ),
            PinRecord(
                pin_number="2",
                pin_name="EN",
                direction=PinDirection.IN,
                source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
            ),
            PinRecord(
                pin_number="3",
                pin_name="SW",
                direction=PinDirection.POWER_OUT,
                source_tier=SourceTier.MANUFACTURER_STRUCTURED,
            ),
            PinRecord(
                pin_number="4",
                pin_name="GND",
                direction=PinDirection.POWER_IN,
                source_tier=SourceTier.DATASHEET_VERIFIED,
            ),
        ],
    )
    saved = upsert_pinmap(tmp_db, pm)

    # Keeping status UNVERIFIED does not promote any tiers.
    still_unv = verify_pinmap(tmp_db, saved.pinmap_id, status=VerificationStatus.UNVERIFIED)
    assert still_unv.primary_source_tier == SourceTier.ANALYTICAL_ESTIMATE
    assert {p.pin_number: p.source_tier for p in still_unv.pins}["1"] == (
        SourceTier.ANALYTICAL_ESTIMATE
    )

    # Promoting via HUMAN_VERIFIED or CROSS_CHECKED promotes both weak tiers to DATASHEET_VERIFIED
    # while preserving higher tiers.
    verified = verify_pinmap(tmp_db, saved.pinmap_id, status=target_status)
    assert verified.verification_status == target_status
    assert verified.primary_source_tier == SourceTier.DATASHEET_VERIFIED
    by_pin = {p.pin_number: p.source_tier for p in verified.pins}
    assert by_pin["1"] == SourceTier.DATASHEET_VERIFIED
    assert by_pin["2"] == SourceTier.DATASHEET_VERIFIED
    assert by_pin["3"] == SourceTier.MANUFACTURER_STRUCTURED
    assert by_pin["4"] == SourceTier.DATASHEET_VERIFIED
