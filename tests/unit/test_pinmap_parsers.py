"""Unit tests for BSDL, IBIS (ecdtools), STM32 XML, pinmux CSV, and KiCad .kicad_sym parsers."""

from __future__ import annotations

from pathlib import Path

import pytest

from epf.core.models import SourceTier
from epf.silicon_truth.parsers import (
    BsdlParseError,
    IbisParseError,
    KicadSymParseError,
    PinmuxParseError,
    list_kicad_symbols,
    parse_bsdl_file,
    parse_bsdl_text,
    parse_ibis_file,
    parse_ibis_text,
    parse_kicad_sym_text,
    parse_pinmux_csv_file,
    parse_pinmux_csv_text,
    parse_pinmux_xml_file,
)
from epf.silicon_truth.pinmap_models import DiffPolarity, PinDirection

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "spikes" / "silicon_truth"


def test_parse_bsdl_stm32g4_real_snippet() -> None:
    path = FIXTURES / "snippet_stm32g4_ufbga64.bsd"
    pm = parse_bsdl_file(
        path,
        base_electrical_key="stmicroelectronics:STM32G431",
        package_code="UFBGA64",
    )
    assert pm.primary_source_tier == SourceTier.MANUFACTURER_STRUCTURED
    assert pm.source_doc_sha256 is not None and len(pm.source_doc_sha256) == 64
    assert pm.package_code == "UFBGA64"
    assert pm.pin_count == 17
    assert len(pm.pins) == 17

    by_ball = {p.ball_coord: p for p in pm.pins}
    assert by_ball["C6"].pin_name == "JTCK"
    assert by_ball["C6"].direction == PinDirection.IN
    assert by_ball["A5"].pin_name == "JTDO"
    assert by_ball["A5"].direction == PinDirection.OUT
    assert by_ball["D2"].pin_name == "PG10_NRST"
    assert by_ball["D2"].direction == PinDirection.IN
    assert by_ball["D6"].pin_name == "PA10"

    assert pm.metadata["entity"] == "STM32G431_441_UFBGA64"
    assert "Keep the PG10 pin low" in pm.metadata["design_warning"]


def test_parse_bsdl_lattice_ecp5_real_snippet_with_inline_secfnc_comments() -> None:
    path = FIXTURES / "snippet_ecp5_csfbga285.bsm"
    pm = parse_bsdl_file(
        path,
        base_electrical_key="lattice:LAE5UM-25F",
        package_code="CSFBGA285",
    )
    assert pm.pin_count == 23
    assert len(pm.pins) == 23

    by_ball = {p.ball_coord: p for p in pm.pins}
    assert by_ball["C12"].pin_name == "PL2A"
    assert by_ball["C15"].pin_name == "PL14C"
    assert "VREF1_7" in by_ball["C15"].alt_functions
    assert by_ball["B15"].pin_name == "PL20A"
    assert "GR_PCLK7_1" in by_ball["B15"].alt_functions
    assert by_ball["F17"].pin_name == "PL29A"
    assert "GR_PCLK6_0" in by_ball["F17"].alt_functions


def test_parse_bsdl_multi_ball_tuple_and_nested_port_parens() -> None:
    bsdl_src = """
    entity DEMO_BGA is
      generic (PHYSICAL_PIN_MAP : string := "BGA8");
      port (
        CLK_IN : in bit;
        DATA_IO : inout bit;
        VDD : linkage bit_vector (1 to 3);
        GND : linkage bit_vector (1 to 2);
        NC_PIN : linkage bit
      );
      constant BGA8 : PIN_MAP_STRING :=
        "CLK_IN : A1, " &
        "DATA_IO : A2, " &
        "VDD : (B1, B2, C1), " &
        "GND : (C2, D1), " &
        "NC_PIN : D2";
      attribute DESIGN_WARNING of DEMO_BGA : entity is
        "Strap CLK_IN low during reset.";
    end DEMO_BGA;
    """
    pm = parse_bsdl_text(bsdl_src, base_electrical_key="demo:BGA8")
    assert pm.package_code == "BGA8"
    assert pm.pin_count == 8
    by_ball = {p.ball_coord: p for p in pm.pins}
    assert by_ball["A1"].direction == PinDirection.IN
    assert by_ball["A2"].direction == PinDirection.BIDIR
    assert {b for b, p in by_ball.items() if p.pin_name == "VDD"} == {"B1", "B2", "C1"}
    assert by_ball["B1"].direction == PinDirection.POWER_IN
    assert {b for b, p in by_ball.items() if p.pin_name == "GND"} == {"C2", "D1"}
    assert by_ball["D2"].direction == PinDirection.NC
    assert "Strap CLK_IN low" in pm.metadata["design_warning"]


def test_parse_bsdl_empty_raises() -> None:
    with pytest.raises(BsdlParseError):
        parse_bsdl_text("-- comment only\nentity EMPTY is end EMPTY;", base_electrical_key="x:y")


def test_parse_ibis_ds90cr288_real_snippet() -> None:
    path = FIXTURES / "snippet_ds90cr288.ibs"
    pm = parse_ibis_file(
        path,
        base_electrical_key="texas_instruments:DS90CR288MTD",
        package_code="TSSOP-56",
    )
    assert pm.primary_source_tier == SourceTier.MANUFACTURER_STRUCTURED
    assert pm.pin_count == 14
    assert pm.metadata["diff_keyword_variant"] == "[Diff_pin]"
    assert pm.metadata["partial_snippet"] is True

    by_num = {p.pin_number: p for p in pm.pins}
    assert by_num["1"].pin_name == "RxOUT22"
    assert by_num["1"].direction == PinDirection.OUT
    assert by_num["4"].pin_name == "GND"
    assert by_num["4"].direction == PinDirection.POWER_IN
    assert by_num["13"].pin_name == "LVDSVCC"
    assert by_num["13"].direction == PinDirection.POWER_IN

    # Differential pairs present in [Pin] snippet: (10, 9) and (12, 11)
    assert by_num["10"].diff_pair_group == "RxIN0"
    assert by_num["10"].diff_polarity == DiffPolarity.P
    assert by_num["9"].diff_pair_group == "RxIN0"
    assert by_num["9"].diff_polarity == DiffPolarity.N

    assert by_num["12"].diff_pair_group == "RxIN1"
    assert by_num["12"].diff_polarity == DiffPolarity.P
    assert by_num["11"].diff_pair_group == "RxIN1"
    assert by_num["11"].diff_polarity == DiffPolarity.N

    # RLC parasitics extracted cleanly in SI units
    p1_rlc = pm.metadata["pin_parasitics"]["1"]
    assert p1_rlc["r_ohm"] == pytest.approx(0.09)
    assert p1_rlc["l_h"] == pytest.approx(3.077e-9)
    assert p1_rlc["c_f"] == pytest.approx(0.122e-12)

    # Truncated pairs (16/15, 18/17, 20/19) recorded as orphan_diff_pairs without breaking PinMap
    assert len(pm.metadata["orphan_diff_pairs"]) == 3


@pytest.mark.parametrize("diff_kw", ["[Diff_pin]", "[Diff_Pin]", "[Diff Pin]"])
def test_parse_ibis_all_three_diff_pin_dialects(diff_kw: str) -> None:
    ibis_src = f"""
[IBIS Ver] 3.2
[File name] demo.ibs
[Component] DEMO_IC
[Manufacturer] DemoCorp
[Package]
R_pkg 10m NA NA
L_pkg 1.0n NA NA
C_pkg 0.5p NA NA
[Pin] signal_name model_name R_pin L_pin C_pin
A1 MIPI_D0_P HS_RX 15m 1.2n 0.2p
A2 MIPI_D0_N HS_RX 15m 1.2n 0.2p
B1 VDD_1V8 POWER 5m 0.5n 0.1p
{diff_kw} inv_pin vdiff tdelay_typ tdelay_min tdelay_max
A1 A2 0.1 0 0 0
[Model] HS_RX
Model_type Input
[End]
"""
    pm = parse_ibis_text(
        ibis_src,
        base_electrical_key="democorp:DEMO_IC",
        package_code="WLCSP-3",
    )
    assert pm.metadata["diff_keyword_variant"] == diff_kw
    assert pm.pin_count == 3
    by_ball = {p.ball_coord: p for p in pm.pins}
    assert by_ball["A1"].diff_pair_group == "MIPI_D0"
    assert by_ball["A1"].diff_polarity == DiffPolarity.P
    assert by_ball["A2"].diff_pair_group == "MIPI_D0"
    assert by_ball["A2"].diff_polarity == DiffPolarity.N
    assert by_ball["A1"].direction == PinDirection.IN
    assert by_ball["B1"].direction == PinDirection.POWER_IN


def test_parse_ibis_invalid_raises() -> None:
    with pytest.raises(IbisParseError):
        parse_ibis_text("not an ibis file at all", base_electrical_key="x:y")


def test_parse_stm32_cubemx_xml_real_snippet_merges_shared_bonded_pads() -> None:
    path = FIXTURES / "snippet_stm32g031fx.xml"
    pm = parse_pinmux_xml_file(path, base_electrical_key="stmicroelectronics:STM32G031Fx")
    assert pm.package_code == "TSSOP20"
    assert pm.metadata["xml_namespace"] == "http://dummy.com"
    assert pm.metadata["raw_pin_elements"] == 4
    assert pm.metadata["shared_bonded_positions"] == 2
    assert pm.pin_count == 2

    by_num = {p.pin_number: p for p in pm.pins}
    assert by_num["1"].pin_name == "PB7/PB8"
    assert by_num["1"].direction == PinDirection.BIDIR
    assert "I2C1_SDA" in by_num["1"].alt_functions
    assert "I2C1_SCL" in by_num["1"].alt_functions
    assert "SPI2_MOSI" in by_num["1"].alt_functions
    assert "SPI2_SCK" in by_num["1"].alt_functions

    assert by_num["2"].pin_name == "PC14-OSC32_IN (PC14)/PB9"
    assert "RCC_OSC32_IN" in by_num["2"].alt_functions
    assert "SPI2_NSS" in by_num["2"].alt_functions
    assert pm.metadata["bonded_pads"]["1"] == ["PB7", "PB8"]
    assert pm.metadata["voltage_range_v"] == {"min_v": 1.7, "max_v": 3.6}


def test_parse_pinmux_csv_ti_sysconfig_fixture() -> None:
    path = FIXTURES / "snippet_pinmux_ti_sysconfig.csv"
    assert path.stat().st_size < 10_240
    pm = parse_pinmux_csv_file(
        path,
        base_electrical_key="texas_instruments:AM6254",
        package_code="FBGA-425",
    )
    assert pm.pin_count == 12
    by_ball = {p.ball_coord: p for p in pm.pins}

    assert by_ball["A1"].pin_name == "CSI0_RXP0"
    assert by_ball["A1"].power_domain == "VDDA_1V8_CSIRX0"
    assert by_ball["A1"].diff_pair_group == "MIPI_CSI0_D0"
    assert by_ball["A1"].diff_polarity == DiffPolarity.P
    assert by_ball["A1"].power_sequence_group == "SEQ_ANALOG_1V8"

    assert by_ball["A2"].diff_pair_group == "MIPI_CSI0_D0"
    assert by_ball["A2"].diff_polarity == DiffPolarity.N

    assert by_ball["B1"].direction == PinDirection.OPEN_DRAIN
    assert by_ball["B1"].alt_functions == ["I2C0_SCL", "GPIO1_30", "UART0_CTSn"]

    assert by_ball["C1"].strapping_role == "10k pull-down to GND for eMMC primary boot"
    assert by_ball["D1"].direction == PinDirection.POWER_IN
    assert by_ball["D1"].power_sequence_group == "SEQ_CORE_0V85"


def test_parse_pinmux_csv_duplicate_rows_and_mux_columns() -> None:
    csv_src = """
Pin;Signal;Type;IO_Supply;Mux0;Mux1
1;PA0;I/O;VDD_1V8;UART0_TX;SPI0_MOSI
1;PA0_ALT;I/O;VDD_1V8;TIM1_CH1;-
2;GND;GND;GND;-;-
"""
    pm = parse_pinmux_csv_text(
        csv_src,
        base_electrical_key="vendor:MCU1",
        package_code="QFN-2",
    )
    assert pm.pin_count == 2
    p1 = next(p for p in pm.pins if p.pin_number == "1")
    assert p1.pin_name == "PA0"
    assert set(p1.alt_functions) == {"UART0_TX", "SPI0_MOSI", "PA0_ALT", "TIM1_CH1"}


def test_parse_pinmux_csv_missing_headers_raises() -> None:
    with pytest.raises(PinmuxParseError):
        parse_pinmux_csv_text("Foo,Bar\n1,2\n", base_electrical_key="x:y", package_code="P")


def test_parse_kicad_sym_multi_unit_and_alternates() -> None:
    kicad_src = """
(kicad_symbol_lib (version 20231120) (generator "kicad_symbol_editor")
  (symbol "PHONE_SOC"
    (property "Reference" "U" (at 0 0 0))
    (property "Value" "PHONE-SOC-196" (at 0 0 0))
    (property "Footprint" "Package_BGA:BGA-196_12x12mm" (at 0 0 0))
    (property "epf_power_sequencing_groups" "SEQ_CORE_0V85,SEQ_IO_1V8" (at 0 0 0))
    (symbol "PHONE_SOC_1_1"
      (pin input line (at -10 2.54 0) (length 2.54)
        (name "CSI0_D0_P" (effects (font (size 1.27 1.27))))
        (number "A1" (effects (font (size 1.27 1.27))))
        (alternate "GPIO0_0" bidirectional line)
      )
      (pin input line (at -10 0 0) (length 2.54)
        (name "CSI0_D0_N" (effects (font (size 1.27 1.27))))
        (number "A2" (effects (font (size 1.27 1.27))))
      )
    )
    (symbol "PHONE_SOC_1_2"
      (pin input line (at -10 2.54 0) (length 2.54)
        (name "ALT_STYLE_IGNORED" (effects (font (size 1.27 1.27))))
        (number "A1" (effects (font (size 1.27 1.27))))
      )
    )
    (symbol "PHONE_SOC_2_1"
      (pin power_in line (at 0 10 270) (length 2.54)
        (name "VDD_CORE" (effects (font (size 1.27 1.27))))
        (number "D1" (effects (font (size 1.27 1.27))))
      )
      (pin open_collector line (at 10 0 180) (length 2.54)
        (name "I2C0_SDA" (effects (font (size 1.27 1.27))))
        (number "B2" (effects (font (size 1.27 1.27))))
      )
      (pin no_connect line (at 10 -2.54 180) (length 2.54)
        (name "NC" (effects (font (size 1.27 1.27))))
        (number "E5" (effects (font (size 1.27 1.27))))
      )
    )
  )
)
"""
    assert list_kicad_symbols(kicad_src) == ["PHONE_SOC"]
    sym = parse_kicad_sym_text(kicad_src)
    assert sym.mpn == "PHONE-SOC-196"
    assert sym.package == "BGA-196_12x12mm"
    assert sym.power_sequencing_groups == ["SEQ_CORE_0V85", "SEQ_IO_1V8"]
    assert len(sym.pins) == 5

    by_ball = {p.ball_coord: p for p in sym.pins}
    assert by_ball["A1"].name == "CSI0_D0_P"
    assert by_ball["A1"].direction == PinDirection.IN
    assert by_ball["A1"].alt_names == ["GPIO0_0"]
    assert by_ball["A1"].unit == 1
    assert by_ball["D1"].direction == PinDirection.POWER_IN
    assert by_ball["D1"].unit == 2
    assert by_ball["B2"].direction == PinDirection.OPEN_DRAIN
    assert by_ball["E5"].direction == PinDirection.NC


def test_parse_kicad_sym_malformed_raises() -> None:
    with pytest.raises(KicadSymParseError):
        parse_kicad_sym_text('(kicad_symbol_lib (symbol "UNCLOSED"')


def test_parse_kicad_sym_diff_polarity_normalization_and_invalid_raises() -> None:
    meta_escaped = (
        '{\\"A1\\": {\\"diff_pair_group\\": \\"G0\\", \\"diff_polarity\\": \\"+\\"}, '
        '\\"A2\\": {\\"diff_pair_group\\": \\"G0\\", \\"diff_polarity\\": \\"-\\"}, '
        '\\"B1\\": {\\"diff_polarity\\": \\"na\\"}, '
        '\\"B2\\": {\\"diff_polarity\\": \\"\\"}}'
    )
    kicad_norm = f"""
(kicad_symbol_lib (version 20231120)
  (symbol "DIFF_TEST"
    (property "Value" "DIFF_TEST" (at 0 0 0))
    (property "epf_pin_metadata" "{meta_escaped}" (at 0 0 0))
    (symbol "DIFF_TEST_1_1"
      (pin input line (at 0 0 0) (length 2.54) (name "D0_P") (number "A1"))
      (pin input line (at 0 0 0) (length 2.54) (name "D0_N") (number "A2"))
      (pin input line (at 0 0 0) (length 2.54) (name "GPIO0") (number "B1"))
      (pin input line (at 0 0 0) (length 2.54) (name "GPIO1") (number "B2"))
    )
  )
)
"""
    sym = parse_kicad_sym_text(kicad_norm)
    by_ball = {p.ball_coord: p for p in sym.pins}
    assert by_ball["A1"].diff_polarity == DiffPolarity.P
    assert by_ball["A2"].diff_polarity == DiffPolarity.N
    assert by_ball["B1"].diff_polarity == DiffPolarity.NA
    assert by_ball["B2"].diff_polarity == DiffPolarity.NA

    kicad_invalid = """
(kicad_symbol_lib (version 20231120)
  (symbol "DIFF_BAD"
    (property "Value" "DIFF_BAD" (at 0 0 0))
    (property "epf_pin_metadata" "{\\"A1\\": {\\"diff_polarity\\": \\"bogus\\"}}" (at 0 0 0))
    (symbol "DIFF_BAD_1_1"
      (pin input line (at 0 0 0) (length 2.54) (name "D0_P") (number "A1"))
    )
  )
)
"""
    with pytest.raises(KicadSymParseError, match="Invalid diff_polarity"):
        parse_kicad_sym_text(kicad_invalid)


def test_parse_kicad_sym_extends_single_and_multilevel_inheritance_with_overrides() -> None:
    """FU-011: KiCad (extends ...) inherits pins, units, and properties with child overrides."""
    base_meta = (
        '{\\"1\\": {\\"power_domain\\": \\"VIN_5V\\"}, '
        '\\"2\\": {\\"power_domain\\": \\"VIO_1V8\\"}}'
    )
    child_meta = '{\\"2\\": {\\"strapping_role\\": \\"Pull high to enable\\"}}'
    kicad_src = f"""
(kicad_symbol_lib (version 20231120) (generator "kicad_symbol_editor")
  (symbol "REG_BASE"
    (property "Reference" "U" (at 0 0 0))
    (property "Value" "REG_BASE" (at 0 0 0))
    (property "Footprint" "Package_SO:SOIC-8_3.9x4.9mm" (at 0 0 0))
    (property "epf_power_sequencing_groups" "SEQ_VIN,SEQ_VOUT" (at 0 0 0))
    (property "epf_pin_metadata" "{base_meta}" (at 0 0 0))
    (symbol "REG_BASE_1_1"
      (pin power_in line (at -10 2.54 0) (length 2.54) (name "VIN") (number "1"))
      (pin input line (at -10 0 0) (length 2.54) (name "EN") (number "2"))
    )
    (symbol "REG_BASE_2_1"
      (pin power_out line (at 10 2.54 180) (length 2.54) (name "VOUT") (number "3"))
      (pin power_in line (at 0 -10 90) (length 2.54) (name "GND") (number "4"))
    )
  )
  (symbol "REG_CHILD"
    (extends "REG_BASE")
    (property "Value" "REG_CHILD_3V3" (at 0 0 0))
    (property "Footprint" "Package_DFN_QFN:DFN-8_3x3mm" (at 0 0 0))
    (property "epf_pin_metadata" "{child_meta}" (at 0 0 0))
  )
  (symbol "REG_GRANDCHILD"
    (extends "REG_CHILD")
    (property "Value" "REG_GRANDCHILD_1V8" (at 0 0 0))
    (symbol "REG_GRANDCHILD_1_1"
      (pin bidirectional line (at -10 0 0) (length 2.54) (name "EN_PG") (number "2"))
    )
    (symbol "REG_GRANDCHILD_3_1"
      (pin power_in line (at 0 -12.7 90) (length 2.54) (name "EP") (number "5"))
    )
  )
)
"""
    assert list_kicad_symbols(kicad_src) == ["REG_BASE", "REG_CHILD", "REG_GRANDCHILD"]

    # Direct child inherits all 4 pins across units 1 & 2, overrides Value/Footprint,
    # merges epf_pin_metadata without losing parent's pin 1 power_domain.
    child = parse_kicad_sym_text(kicad_src, symbol_name="REG_CHILD")
    assert child.mpn == "REG_CHILD_3V3"
    assert child.package == "DFN-8_3x3mm"
    assert child.power_sequencing_groups == ["SEQ_VIN", "SEQ_VOUT"]
    assert child.metadata["units"] == [1, 2]
    assert child.metadata["extends_chain"] == ["REG_BASE"]
    assert len(child.pins) == 4
    c_by_num = {p.pin_number: p for p in child.pins}
    assert c_by_num["1"].name == "VIN"
    assert c_by_num["1"].power_domain == "VIN_5V"
    assert c_by_num["2"].name == "EN"
    assert c_by_num["2"].power_domain == "VIO_1V8"
    assert c_by_num["2"].strapping_role == "Pull high to enable"
    assert c_by_num["3"].unit == 2
    assert c_by_num["4"].unit == 2

    # Multi-level grandchild inherits REG_BASE -> REG_CHILD, overrides pin 2, adds unit 3 pin 5.
    grandchild = parse_kicad_sym_text(kicad_src, symbol_name="REG_GRANDCHILD")
    assert grandchild.mpn == "REG_GRANDCHILD_1V8"
    assert grandchild.package == "DFN-8_3x3mm"
    assert grandchild.metadata["units"] == [1, 2, 3]
    assert grandchild.metadata["extends_chain"] == ["REG_BASE", "REG_CHILD"]
    assert len(grandchild.pins) == 5
    gc_by_num = {p.pin_number: p for p in grandchild.pins}
    assert gc_by_num["1"].name == "VIN"
    assert gc_by_num["2"].name == "EN_PG"
    assert gc_by_num["2"].direction == PinDirection.BIDIR
    assert gc_by_num["2"].strapping_role == "Pull high to enable"
    assert gc_by_num["5"].name == "EP"
    assert gc_by_num["5"].unit == 3


def test_parse_kicad_sym_extends_rejects_missing_parent_and_cycles() -> None:
    """FU-011: missing parents and circular (extends ...) chains raise KicadSymParseError."""
    missing_parent = """
(kicad_symbol_lib (version 20231120)
  (symbol "ORPHAN"
    (extends "DOES_NOT_EXIST")
    (property "Value" "ORPHAN" (at 0 0 0))
  )
)
"""
    with pytest.raises(KicadSymParseError, match="missing parent"):
        parse_kicad_sym_text(missing_parent, symbol_name="ORPHAN")

    self_cycle = """
(kicad_symbol_lib (version 20231120)
  (symbol "SELF_LOOP"
    (extends "SELF_LOOP")
    (property "Value" "SELF_LOOP" (at 0 0 0))
  )
)
"""
    with pytest.raises(KicadSymParseError, match="Circular"):
        parse_kicad_sym_text(self_cycle, symbol_name="SELF_LOOP")

    three_cycle = """
(kicad_symbol_lib (version 20231120)
  (symbol "A" (extends "B") (property "Value" "A" (at 0 0 0)))
  (symbol "B" (extends "C") (property "Value" "B" (at 0 0 0)))
  (symbol "C" (extends "A") (property "Value" "C" (at 0 0 0)))
)
"""
    with pytest.raises(KicadSymParseError, match="Circular"):
        parse_kicad_sym_text(three_cycle, symbol_name="A")
