"""Unit tests covering every single verify-symbol defect code individually."""

from __future__ import annotations

from epf.core.models import SourceTier
from epf.silicon_truth.parsers.kicad_sym import parse_kicad_sym_text
from epf.silicon_truth.pinmap_models import (
    DefectSeverity,
    DiffPolarity,
    OpenSymbolV1,
    PinDirection,
    PinMap,
    PinRecord,
    PowerPhase,
    PowerSequenceRule,
    SymbolDefectCode,
    SymbolPin,
)
from epf.silicon_truth.pinmap_store import merge_pinmap_overlay
from epf.silicon_truth.verify_symbol import verify_symbol


def _ground_truth_pinmap(*, tier: SourceTier = SourceTier.MANUFACTURER_STRUCTURED) -> PinMap:
    return PinMap(
        base_electrical_key="openphone:SOC_BGA",
        package_code="BGA-6",
        primary_source_tier=tier,
        pins=[
            PinRecord(
                pin_number="A1",
                ball_coord="A1",
                pin_name="CSI0_D0_P",
                direction=PinDirection.IN,
                power_domain="VDDA_1V8",
                diff_pair_group="MIPI_CSI0_D0",
                diff_polarity=DiffPolarity.P,
                power_sequence_group="SEQ_ANALOG_1V8",
                source_tier=tier,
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
                source_tier=tier,
            ),
            PinRecord(
                pin_number="B1",
                ball_coord="B1",
                pin_name="I2C0_SDA",
                direction=PinDirection.OPEN_DRAIN,
                power_domain="VDDIO_1V8",
                power_sequence_group="SEQ_IO_1V8",
                source_tier=tier,
            ),
            PinRecord(
                pin_number="B2",
                ball_coord="B2",
                pin_name="BOOT_CFG0",
                direction=PinDirection.IN,
                power_domain="VDDIO_1V8",
                strapping_role="10k pull-down to GND for eMMC",
                power_sequence_group="SEQ_IO_1V8",
                source_tier=tier,
            ),
            PinRecord(
                pin_number="C1",
                ball_coord="C1",
                pin_name="VDD_CORE",
                direction=PinDirection.POWER_IN,
                power_domain="VDD_CORE",
                power_sequence_group="SEQ_CORE_0V85",
                source_tier=tier,
            ),
            PinRecord(
                pin_number="C2",
                ball_coord="C2",
                pin_name="RESET_N",
                direction=PinDirection.IN,
                power_domain="VDDIO_1V8",
                errata_notes=["ERR-012: glitch sensitive below 1.2V"],
                power_sequence_group="SEQ_IO_1V8",
                source_tier=tier,
            ),
        ],
        power_sequencing=[
            PowerSequenceRule(
                rail_name="SEQ_CORE_0V85",
                nominal_v=0.85,
                direction_phase=PowerPhase.POWER_UP,
                order_index=0,
            ),
            PowerSequenceRule(
                rail_name="SEQ_IO_1V8",
                nominal_v=1.8,
                direction_phase=PowerPhase.POWER_UP,
                order_index=1,
            ),
            PowerSequenceRule(
                rail_name="SEQ_ANALOG_1V8",
                nominal_v=1.8,
                direction_phase=PowerPhase.POWER_UP,
                order_index=2,
            ),
        ],
    )


def _clean_symbol() -> OpenSymbolV1:
    return OpenSymbolV1(
        mpn="SOC_BGA",
        package="BGA-6",
        power_sequencing_groups=["SEQ_CORE_0V85", "SEQ_IO_1V8", "SEQ_ANALOG_1V8"],
        pins=[
            SymbolPin(
                pin_number="A1",
                ball_coord="A1",
                name="CSI0_D0_P",
                direction=PinDirection.IN,
                power_domain="VDDA_1V8",
                diff_pair_group="MIPI_CSI0_D0",
                diff_polarity=DiffPolarity.P,
            ),
            SymbolPin(
                pin_number="A2",
                ball_coord="A2",
                name="CSI0_D0_N",
                direction=PinDirection.IN,
                power_domain="VDDA_1V8",
                diff_pair_group="MIPI_CSI0_D0",
                diff_polarity=DiffPolarity.N,
            ),
            SymbolPin(
                pin_number="B1",
                ball_coord="B1",
                name="I2C0_SDA",
                direction=PinDirection.OPEN_DRAIN,
                power_domain="VDDIO_1V8",
            ),
            SymbolPin(
                pin_number="B2",
                ball_coord="B2",
                name="BOOT_CFG0",
                direction=PinDirection.IN,
                power_domain="VDDIO_1V8",
                strapping_role="10k pull-down to GND for eMMC",
            ),
            SymbolPin(
                pin_number="C1",
                ball_coord="C1",
                name="VDD_CORE",
                direction=PinDirection.POWER_IN,
                power_domain="VDD_CORE",
            ),
            SymbolPin(
                pin_number="C2",
                ball_coord="C2",
                name="RESET_N",
                direction=PinDirection.IN,
                power_domain="VDDIO_1V8",
            ),
        ],
    )


def test_clean_symbol_passes_with_acknowledged_errata() -> None:
    pm = _ground_truth_pinmap()
    sym = _clean_symbol()
    rep = verify_symbol(
        pm,
        sym,
        strict=True,
        acknowledged_errata={"ERR-012: glitch sensitive below 1.2V"},
    )
    assert rep.ok is True
    assert rep.error_count == 0
    assert rep.warning_count == 0
    assert rep.defects == []


def test_defect_pin_count_and_missing_pin() -> None:
    pm = _ground_truth_pinmap()
    sym = _clean_symbol()
    sym.pins.pop()  # drop C2
    rep = verify_symbol(pm, sym)
    codes = {d.code for d in rep.defects}
    assert rep.ok is False
    assert SymbolDefectCode.PIN_COUNT_MISMATCH in codes
    assert SymbolDefectCode.MISSING_PIN_OR_BALL in codes


def test_defect_unknown_pin_or_ball() -> None:
    pm = _ground_truth_pinmap()
    sym = _clean_symbol()
    sym.pins[4] = SymbolPin(
        pin_number="Z99",
        ball_coord="Z99",
        name="VDD_CORE",
        direction=PinDirection.POWER_IN,
    )
    rep = verify_symbol(pm, sym)
    codes = {d.code for d in rep.defects}
    assert rep.ok is False
    assert SymbolDefectCode.UNKNOWN_PIN_OR_BALL in codes
    assert SymbolDefectCode.MISSING_PIN_OR_BALL in codes


def test_defect_pin_name_mismatch() -> None:
    pm = _ground_truth_pinmap()
    sym = _clean_symbol()
    sym.pins[2].name = "UART1_TX"
    rep = verify_symbol(pm, sym)
    assert rep.ok is False
    assert any(
        d.code == SymbolDefectCode.PIN_NAME_MISMATCH and d.pin_number == "B1" for d in rep.defects
    )


def test_defect_diff_pair_polarity_swap_json_and_kicad() -> None:
    pm = _ground_truth_pinmap()
    sym = _clean_symbol()
    sym.pins[0].diff_polarity = DiffPolarity.N
    sym.pins[1].diff_polarity = DiffPolarity.P
    rep = verify_symbol(pm, sym)
    assert rep.ok is False
    swaps = [d for d in rep.defects if d.code == SymbolDefectCode.DIFF_PAIR_POLARITY_SWAP]
    assert len(swaps) == 2

    # KiCad .kicad_sym without explicit diff_polarity metadata still catches swapped names!
    kicad_swapped = """
(kicad_symbol_lib (version 20231120)
  (symbol "SOC_BGA"
    (property "Value" "SOC_BGA" (at 0 0 0))
    (property "epf_power_sequencing_groups" "SEQ_CORE_0V85,SEQ_IO_1V8,SEQ_ANALOG_1V8" (at 0 0 0))
    (symbol "SOC_BGA_1_1"
      (pin input line (at 0 0 0) (length 2.54) (name "CSI0_D0_N") (number "A1"))
      (pin input line (at 0 0 0) (length 2.54) (name "CSI0_D0_P") (number "A2"))
      (pin open_collector line (at 0 0 0) (length 2.54) (name "I2C0_SDA") (number "B1"))
      (pin input line (at 0 0 0) (length 2.54) (name "BOOT_CFG0") (number "B2"))
      (pin power_in line (at 0 0 0) (length 2.54) (name "VDD_CORE") (number "C1"))
      (pin input line (at 0 0 0) (length 2.54) (name "RESET_N") (number "C2"))
    )
  )
)
"""
    ksym = parse_kicad_sym_text(kicad_swapped)
    krep = verify_symbol(pm, ksym)
    assert krep.ok is False
    kswaps = [d for d in krep.defects if d.code == SymbolDefectCode.DIFF_PAIR_POLARITY_SWAP]
    assert {d.ball_coord for d in kswaps} == {"A1", "A2"}


def test_defect_power_domain_mismatch() -> None:
    pm = _ground_truth_pinmap()
    sym = _clean_symbol()
    sym.pins[2].power_domain = "VDDIO_3V3"
    rep = verify_symbol(pm, sym)
    assert rep.ok is False
    assert any(
        d.code == SymbolDefectCode.POWER_DOMAIN_MISMATCH and d.pin_number == "B1"
        for d in rep.defects
    )


def test_defect_direction_conflict() -> None:
    pm = _ground_truth_pinmap()
    sym = _clean_symbol()
    sym.pins[4].direction = PinDirection.OUT
    rep = verify_symbol(pm, sym)
    assert rep.ok is False
    assert any(
        d.code == SymbolDefectCode.DIRECTION_CONFLICT and d.pin_number == "C1"
        for d in rep.defects
    )


def test_defect_missing_strapping_annotation_warning_and_strict() -> None:
    pm = _ground_truth_pinmap()
    sym = _clean_symbol()
    sym.pins[3].strapping_role = None

    rep_lenient = verify_symbol(
        pm, sym, strict=False, acknowledged_errata={"ERR-012: glitch sensitive below 1.2V"}
    )
    assert rep_lenient.ok is True
    assert rep_lenient.warning_count == 1
    assert rep_lenient.defects[0].code == SymbolDefectCode.MISSING_STRAPPING_ANNOTATION
    assert rep_lenient.defects[0].severity == DefectSeverity.WARNING

    rep_strict = verify_symbol(
        pm, sym, strict=True, acknowledged_errata={"ERR-012: glitch sensitive below 1.2V"}
    )
    assert rep_strict.ok is False


def test_defect_unverified_pinmap_ground_truth() -> None:
    pm = _ground_truth_pinmap(tier=SourceTier.DATASHEET_LLM_UNVERIFIED)
    sym = _clean_symbol()
    rep = verify_symbol(pm, sym, min_trust=SourceTier.DATASHEET_VERIFIED)
    assert rep.ok is False
    assert any(d.code == SymbolDefectCode.UNVERIFIED_PINMAP_GROUND_TRUTH for d in rep.defects)


def test_defect_active_errata_on_pin_warning_and_ack() -> None:
    pm = _ground_truth_pinmap()
    sym = _clean_symbol()

    rep_unack = verify_symbol(pm, sym, strict=True)
    assert rep_unack.ok is False
    assert any(
        d.code == SymbolDefectCode.ACTIVE_ERRATA_ON_PIN and d.pin_number == "C2"
        for d in rep_unack.defects
    )

    rep_ack = verify_symbol(pm, sym, strict=True, acknowledged_errata={"RESET_N"})
    assert rep_ack.ok is True
    assert rep_ack.defects == []


def test_defect_missing_power_sequence_group() -> None:
    pm = _ground_truth_pinmap()
    sym = _clean_symbol()
    sym.power_sequencing_groups = ["SEQ_CORE_0V85", "SEQ_IO_1V8"]  # dropped SEQ_ANALOG_1V8
    rep = verify_symbol(pm, sym)
    assert rep.ok is False
    missing_seq = [
        d for d in rep.defects if d.code == SymbolDefectCode.MISSING_POWER_SEQUENCE_GROUP
    ]
    assert len(missing_seq) == 1
    assert missing_seq[0].expected == "SEQ_ANALOG_1V8"


def test_defect_unverified_per_pin_ground_truth_even_when_header_trusted() -> None:
    pm = _ground_truth_pinmap(tier=SourceTier.MANUFACTURER_STRUCTURED)
    degraded_pins = [
        (
            p.model_copy(update={"source_tier": SourceTier.DATASHEET_LLM_UNVERIFIED})
            if p.pin_number == "B2"
            else p
        )
        for p in pm.pins
    ]
    pm_mixed = pm.model_copy(update={"pins": degraded_pins})
    sym = _clean_symbol()

    rep = verify_symbol(pm_mixed, sym, min_trust=SourceTier.DATASHEET_VERIFIED)
    assert rep.ok is False
    trust_defects = [
        d for d in rep.defects if d.code == SymbolDefectCode.UNVERIFIED_PINMAP_GROUND_TRUTH
    ]
    assert len(trust_defects) == 1
    assert "B2" in trust_defects[0].message


def test_unverified_overlay_merged_onto_bsdl_caught_by_verify_symbol() -> None:
    base = _ground_truth_pinmap(tier=SourceTier.MANUFACTURER_STRUCTURED)
    overlay = PinMap(
        base_electrical_key=base.base_electrical_key,
        package_code=base.package_code,
        primary_source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
        pins=[
            PinRecord(
                pin_number="B1",
                ball_coord="B1",
                pin_name="I2C0_SDA",
                direction=PinDirection.OPEN_DRAIN,
                errata_notes=["ERR-999: unverified LLM note"],
                source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
            )
        ],
    )
    merged = merge_pinmap_overlay(base, overlay)
    assert merged.primary_source_tier == SourceTier.DATASHEET_LLM_UNVERIFIED

    rep = verify_symbol(merged, _clean_symbol(), min_trust=SourceTier.DATASHEET_VERIFIED)
    assert rep.ok is False
    trust_defects = [
        d for d in rep.defects if d.code == SymbolDefectCode.UNVERIFIED_PINMAP_GROUND_TRUTH
    ]
    assert trust_defects
    assert any("B1" in d.message for d in trust_defects)
