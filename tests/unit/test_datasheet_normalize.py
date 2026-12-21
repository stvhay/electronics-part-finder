"""Unit tests for deterministic PDF normalization, CMap corruption detection, and quote matching."""

from __future__ import annotations

from typing import Any

import pymupdf
import pytest

from epf.core.models import SourceRef, SourceTier, SpecClaim, ValueType
from epf.silicon_truth.pdf_normalize import (
    CHAR_MAP,
    CORRUPTED_PDF_CMAP_FLAG,
    QuoteMatchMode,
    detect_corrupted_cmap,
    normalize_for_quote_match,
    validate_quote_for_claim,
    verify_quote_on_page,
)


def _new_pdf() -> Any:
    opener: Any = pymupdf.open
    return opener()


def _open_pdf(data: bytes) -> Any:
    opener: Any = pymupdf.open
    return opener(stream=data, filetype="pdf")


# 42 realistic semiconductor datasheet (quote, page_text) pairs spanning electrical tables,
# abs-max ratings, thermal tables, pin descriptions, mechanical notes, footnotes, Unicode
# micro/mu/ohm/omega/PUA/dashes/ligatures/soft-hyphens/wraps, and multi-column blocks.
REAL_STYLE_CLEAN_QUOTES: list[tuple[str, str, str]] = [
    # 1-6: Micro / Mu / Windows Symbol PUA micro (U+00B5, U+03BC, U+F06D, ASCII u)
    (
        "micro_sign_to_ascii",
        "80% efficiency at 1 uA IOUT (3.6 VIN to 1.8 VOUT)",
        "Features\n80% efficiency at 1 \u00b5A IOUT (3.6 VIN to 1.8 VOUT)\nUltra-low IQ",
    ),
    (
        "greek_mu_to_micro",
        "7.5µA active (maximum)",
        "Supply current: 7.5\u03bcA active (maximum) at 25\u00b0C",
    ),
    (
        "pua_mu_to_ascii",
        "Quiescent current 3.2 uA typical",
        "Electrical Characteristics\nQuiescent current 3.2 \uf06dA typical\nShutdown 0.5 \uf06dA",
    ),
    (
        "pua_mu_to_micro",
        "A 4.7-µF ceramic capacitor is required.",
        "Pin Description\nA 4.7-\uf06dF ceramic\ncapacitor is required.",
    ),
    (
        "mixed_mu_and_micro_same_page",
        "10 uF input cap and 22 uF output cap",
        "Recommended: 10 \u00b5F input cap and 22 \u03bcF output cap",
    ),
    (
        "microseconds_delay",
        "Startup time tSTART 150 us max",
        "Timing\nStartup time tSTART 150 \u00b5s max",
    ),
    # 7-12: Ohm / Omega / lowercase omega (U+03A9, U+2126, U+03C9, ASCII ohm)
    (
        "greek_omega_to_ohm",
        "a 100-pF capacitor discharged through a 1.5-kohm resistor",
        "Footnote (2): a 100-pF capacitor discharged through a 1.5-k\u03a9 resistor into each pin.",
    ),
    (
        "ohm_sign_u2126_to_greek",
        "Stereo line output load resistance 10 kΩ",
        "Audio Output\nStereo line output load resistance 10 k\u2126",
    ),
    (
        "lowercase_omega_to_ohm",
        "RDS(on) = 18 mohm at VGS = 1.8 V",
        "On-State Characteristics\nRDS(on) = 18 m\u03c9 at VGS = 1.8 V, ID = 2 A",
    ),
    (
        "mixed_ohm_variants_same_page",
        "Feedback divider 100 kohm to 1 Mohm",
        "R1/R2 range: Feedback divider 100 k\u2126 to 1 M\u03a9",
    ),
    (
        "esr_milliohm",
        "Equivalent series resistance 45 mΩ max",
        "Crystal Specs\nEquivalent series resistance 45 m\u03c9 max",
    ),
    (
        "pullup_kohm",
        "Internal pull-up resistance 50 kΩ typical",
        "I/O Pin\nInternal pull-up resistance 50 k\u2126 typical",
    ),
    # 13-18: Degree / Celsius / Windows Symbol PUA degree (U+F0B0) & plus-minus (U+F0B1)
    (
        "celsius_ligature_u2103",
        "Measured at 25°C",
        "Notes:\n(1) Measured at 25\u2103 unless otherwise specified.",
    ),
    (
        "pua_degree_to_degree_sign",
        "RθJA Junction-to-ambient thermal resistance 240.2 °C/W",
        "Thermal Information\nR\u03b8JA Junction-to-ambient thermal resistance 240.2 \uf0b0C/W",
    ),
    (
        "pua_degree_to_ascii_deg",
        "Operating junction temperature -40 degC to 125 degC",
        "Abs Max\nOperating junction temperature \u221240 \uf0b0C to 125 \uf0b0C",
    ),
    (
        "pua_plus_minus_to_unicode",
        "Gate-to-Source Voltage ±15 Vdc",
        "Maximum Ratings\nGate-to-Source Voltage \uf0b115 Vdc",
    ),
    (
        "pua_plus_minus_to_ascii",
        "Accuracy +-0.5 degC max",
        "Temperature Sensor\nAccuracy \uf0b10.5 \uf0b0C max",
    ),
    (
        "unicode_plus_minus_to_ascii",
        "ESD rating +-15 kV air discharge",
        "IEC 61000-4-2\nESD rating \u00b115 kV air discharge",
    ),
    # 19-24: Dashes (en-dash, em-dash, minus sign, non-breaking hyphen)
    (
        "en_dash_range",
        "Analog DAC voltage supply, 2.7 V-3.6 V",
        "Pin Functions\nAVDD | Analog DAC voltage supply, 2.7 V\u20133.6 V",
    ),
    (
        "em_dash_clause",
        "High-power output driver (left - or multi-functional)",
        "HPLOUT: High-power output driver (left \u2014 or multi-functional)",
    ),
    (
        "unicode_minus_negative_temp",
        "Industrial temperature range: -40°C to +125°C",
        "Features\nIndustrial temperature range: \u221240\u00b0C to +125\u00b0C",
    ),
    (
        "unicode_minus_abs_max",
        "Pin voltage -0.3 V to VDD + 0.3 V",
        "Absolute Maximum Ratings\nPin voltage \u22120.3 V to VDD + 0.3 V",
    ),
    (
        "non_breaking_hyphen_part",
        "JESD22-C101 charged device model",
        "ESD Ratings\nJESD22\u2011C101 charged device model",
    ),
    (
        "figure_dash_voltage",
        "Input voltage range 1.8 V-5.5 V",
        "Recommended Operating Conditions\nInput voltage range 1.8 V\u20125.5 V",
    ),
    # 25-30: Ligatures (fi, fl, ff, ffi, ffl) and soft hyphens / zero-width chars
    (
        "ligature_fi",
        "Internal low-pass filter cutoff 100 kHz",
        "Signal Chain\nInternal low-pass \ufb01lter cutoff 100 kHz",
    ),
    (
        "ligature_fl",
        "Reflow soldering peak temperature 260°C",
        "Package Info\nRe\ufb02ow soldering peak temperature 260\u00b0C",
    ),
    (
        "ligature_ff",
        "Input offset voltage 25 uV typical",
        "Op-Amp\nInput o\ufb00set voltage 25 \u00b5V typical",
    ),
    (
        "ligature_ffi_efficiency",
        "Peak efficiency 94% at 200 mA",
        "Buck Converter\nPeak e\ufb03ciency 94% at 200 mA",
    ),
    (
        "soft_hyphen_removal",
        "Typical junction capacitance 0.65 pF",
        "ESD Specs\nTypical junction ca\u00adpac\u00aditance 0.65 pF",
    ),
    (
        "zero_width_space_removal",
        "I2C address 0x48 selectable",
        "Interface\nI2C\u200b address\u200c 0x48\ufeff selectable",
    ),
    # 31-36: Line wraps (hyphenated part numbers, slash wraps, word wraps, table wraps)
    (
        "slash_line_wrap",
        "Human body model (HBM), per ANSI/ESDA/JEDEC JS-001",
        "ESD Ratings\nHuman body model (HBM), per ANSI/ESDA/\nJEDEC JS-001",
    ),
    (
        "hyphen_standard_wrap",
        "Charged-device model (CDM), per JESD22-C101",
        "ESD Ratings\nCharged-device model (CDM), per JESD22-\nC101",
    ),
    (
        "hyphenated_word_wrap_prose",
        "Operating junction temperature range",
        "Thermal Notes\nOperating junction tem-\nperature range",
    ),
    (
        "compound_hyphen_wrap",
        "Used for optional straight-through routing.",
        "Pin 3: NC | Used for optional straight-\nthrough routing.",
    ),
    (
        "multiline_table_cell",
        "Operating quiescent current into pin VIN STOP = High, VOUT = 1.8V 70 175 uA",
        "Operating quiescent current\ninto pin VIN\nSTOP = High,\nVOUT = 1.8V\n70   175  \u00b5A",
    ),
    (
        "footnote_wrapped_sentence",
        "Internally not connected. Can be tied to VDD, VDDIO, or GND.",
        "Pin 8\nInternally not connected.\nCan be tied to VDD,\nVDDIO, or GND.",
    ),
    # 37-42: Frequency f-hook, curly quotes, NBSP, multi-column text, exact match, case folding
    (
        "f_with_hook_frequency",
        "Line capacitance VIO = 2.5 V; f = 1 MHz, I/O to GND 0.65 pF",
        "Electrical\nLine capacitance VIO = 2.5 V; \u0192 = 1 MHz, I/O to GND 0.65 pF",
    ),
    (
        "curly_quotes_note",
        'Do not leave "EN" pin floating during power-up',
        "Application Note\nDo not leave \u201cEN\u201d pin floating during power-up",
    ),
    (
        "nbsp_and_thin_space",
        "Saturation current ISAT = 2.4 A (30% drop)",
        "Inductor\nSaturation current ISAT\u00a0=\u20092.4\u202fA (30% drop)",
    ),
    (
        "multi_column_electrical_table",
        "RDS(on) Static Drain-Source On-Resistance VGS = 1.8 V, ID = 1.0 A 14 18 mohm",
        (
            "Symbol   Parameter                       Conditions           Typ  Max  Unit\n"
            "RDS(on)  Static Drain-Source On-Resistance\n"
            "VGS = 1.8 V, ID = 1.0 A   14   18   m\u03a9\n"
            "VGS = 4.5 V, ID = 3.0 A   9    12   m\u03a9"
        ),
    ),
    (
        "exact_verbatim_match",
        "Shutdown supply current 0.15 uA max",
        "Electrical Table\nShutdown supply current 0.15 uA max\nEnd",
    ),
    (
        "case_insensitive_normalized",
        "maximum package height 0.60 mm",
        "Mechanical Dimensions\nMaximum Package Height 0.60 mm (0402 Metric)",
    ),
]


def test_char_map_covers_required_mappings() -> None:
    """CHAR_MAP explicitly normalizes micro/omega/PUA/dashes/ligatures."""
    assert CHAR_MAP[ord("\u00b5")] == "u"
    assert CHAR_MAP[ord("\u03bc")] == "u"
    assert CHAR_MAP[ord("\uf06d")] == "u"
    assert CHAR_MAP[ord("\u03a9")] == "ohm"
    assert CHAR_MAP[ord("\u2126")] == "ohm"
    assert CHAR_MAP[ord("\u03c9")] == "ohm"
    assert CHAR_MAP[ord("\uf057")] == "ohm"
    assert CHAR_MAP[ord("\uf0a3")] == "<="
    assert CHAR_MAP[ord("\uf0b3")] == ">="
    assert CHAR_MAP[ord("\uf0b4")] == "x"
    assert CHAR_MAP[ord("\uf02d")] == "-"
    assert CHAR_MAP[ord("\u2264")] == "<="
    assert CHAR_MAP[ord("\u2265")] == ">="
    assert CHAR_MAP[ord("\u00d7")] == "x"
    assert CHAR_MAP[ord("\uf0b0")] == "deg"
    assert CHAR_MAP[ord("\uf0b1")] == "+-"
    assert CHAR_MAP[ord("\u2013")] == "-"
    assert CHAR_MAP[ord("\u2014")] == "-"
    assert CHAR_MAP[ord("\u2212")] == "-"
    assert CHAR_MAP[ord("\ufb01")] == "fi"
    assert CHAR_MAP[ord("\ufb02")] == "fl"
    assert CHAR_MAP[ord("\ufb00")] == "ff"


def test_real_style_quote_corpus_achieves_above_95_percent() -> None:
    """At least 40 real-style datasheet quotes verify at >= 95% accuracy."""
    assert len(REAL_STYLE_CLEAN_QUOTES) >= 40
    passed = 0
    failures: list[str] = []
    for name, quote, page_text in REAL_STYLE_CLEAN_QUOTES:
        result = verify_quote_on_page(quote, page_text)
        if result.matched and result.mode in (QuoteMatchMode.EXACT, QuoteMatchMode.NORMALIZED):
            passed += 1
        else:
            failures.append(f"{name}: mode={result.mode}, warning={result.warning}")
    pass_rate = passed / len(REAL_STYLE_CLEAN_QUOTES)
    assert pass_rate >= 0.95, f"Pass rate {pass_rate:.1%} < 95%; failures: {failures}"
    assert passed == len(REAL_STYLE_CLEAN_QUOTES)


def test_exact_vs_normalized_match_modes() -> None:
    exact = verify_quote_on_page("RDS(on) = 18 mohm", "Spec: RDS(on) = 18 mohm typical")
    assert exact.matched is True
    assert exact.mode == QuoteMatchMode.EXACT
    assert exact.matched_span == (6, 23)
    assert exact.corrupted_cmap is False

    norm = verify_quote_on_page("RDS(on) = 18 mohm", "Spec: RDS(on) = 18 m\u03a9 typical")
    assert norm.matched is True
    assert norm.mode == QuoteMatchMode.NORMALIZED
    assert norm.matched_span is not None
    assert norm.corrupted_cmap is False


def test_hallucinated_and_empty_quotes_rejected() -> None:
    page = "Static Drain-Source On-Resistance RDS(on) VGS = 4.5 V 42 m\u03a9 max"
    hallucinated = verify_quote_on_page("RDS(on) VGS = 1.8 V 12 m\u03a9 max", page)
    assert hallucinated.matched is False
    assert hallucinated.mode == QuoteMatchMode.NOT_FOUND
    assert hallucinated.corrupted_cmap is False
    assert hallucinated.warning is not None
    assert hallucinated.enrich_hint is not None

    empty = verify_quote_on_page("   ", page)
    assert empty.matched is False
    assert empty.mode == QuoteMatchMode.NOT_FOUND


def test_detect_corrupted_cmap_control_bytes_and_cid_tokens() -> None:
    # Clean text with tabs, newlines, and CR must NOT trigger false positive.
    clean = "Param\tTyp\tMax\r\nRDS(on)\t14\t18 m\u03a9\n"
    clean_report = detect_corrupted_cmap(clean)
    assert clean_report.has_corrupted_cmap is False
    assert clean_report.flag is None
    assert clean_report.control_char_count == 0
    assert clean_report.cid_artifact_count == 0

    # Control bytes U+0002 (missing Omega) and U+0004 (missing theta) as observed in Spike S2.
    ctrl_text = "Drain-Source On-Resistance 65 m\x02 max\nThermal R\x04JA 100 C/W"
    ctrl_report = detect_corrupted_cmap(ctrl_text)
    assert ctrl_report.has_corrupted_cmap is True
    assert ctrl_report.flag == CORRUPTED_PDF_CMAP_FLAG
    assert ctrl_report.control_char_count == 2
    assert ctrl_report.sample_codepoints == ["U+0002", "U+0004"]
    assert ctrl_report.warning is not None
    assert CORRUPTED_PDF_CMAP_FLAG in ctrl_report.warning

    # (cid:N) artifacts from broken ToUnicode tables.
    cid_text = "On-Resistance 65 m(cid:2) max at VGS = 4.5 V; R(cid:4)JA = 100 C/W"
    cid_report = detect_corrupted_cmap(cid_text)
    assert cid_report.has_corrupted_cmap is True
    assert cid_report.flag == CORRUPTED_PDF_CMAP_FLAG
    assert cid_report.cid_artifact_count == 2
    assert "(cid:2)" in cid_report.sample_cid_tokens
    assert "(cid:4)" in cid_report.sample_cid_tokens


def test_verify_quote_flags_corrupted_cmap_on_mismatch() -> None:
    broken_page = "Drain-Source On-Resistance RDS(on) VGS = 4.5 V 65 m\x02 max"
    result = verify_quote_on_page("RDS(on) VGS = 4.5 V 65 mΩ max", broken_page)
    assert result.matched is False
    assert result.mode == QuoteMatchMode.CORRUPTED_CMAP
    assert result.corrupted_cmap is True
    assert result.warning is not None
    assert CORRUPTED_PDF_CMAP_FLAG in result.warning
    assert result.enrich_hint is not None
    assert "--dpi 200" in result.enrich_hint


def test_synthetic_pdf_roundtrip_normalization() -> None:
    """Verify PyMuPDF extraction + normalize_for_quote_match on a freshly built PDF."""
    doc = _new_pdf()
    page = doc.new_page()
    page.insert_text(
        (50, 72),
        "Electrical Characteristics\n"
        "Line capacitance VIO = 2.5 V; f = 1 MHz 0.65 pF\n"
        "Operating temperature -40 to +125 degC\n"
        "JESD22-\nC101 ESD rating",
        fontsize=11,
    )
    pdf_bytes = bytes(doc.tobytes())
    doc.close()

    read_doc = _open_pdf(pdf_bytes)
    raw_text = str(read_doc[0].get_text("text"))
    read_doc.close()

    res1 = verify_quote_on_page("Line capacitance VIO = 2.5 V; f = 1 MHz 0.65 pF", raw_text)
    assert res1.matched is True
    res2 = verify_quote_on_page("JESD22-C101 ESD rating", raw_text)
    assert res2.matched is True
    assert normalize_for_quote_match("10 µF  —  1.5 kΩ") == "10 uf - 1.5 kohm"


def test_pua_symbol_font_omega_comparisons_multiply_and_minus() -> None:
    """P2-A5: Windows Symbol-font PUA omega/le/ge/mul/minus and Unicode le/ge/mul normalize."""
    page_text = (
        "Electrical Table\n"
        "RDS(on) \uf0a3 18 m\uf057 at VGS \uf0b3 1.8 V\n"
        "Package 2.0 \uf0b4 1.25 mm, Temp \uf02d40 \uf0b0C to 125 \uf0b0C"
    )
    assert normalize_for_quote_match("18 m\uf057 \u2264 25 m\u03a9") == "18 mohm <= 25 mohm"
    assert (
        normalize_for_quote_match("VGS \u2265 1.8 V, 2.0 \u00d7 1.25") == "vgs >= 1.8 v, 2.0 x 1.25"
    )

    res_rds = verify_quote_on_page("RDS(on) <= 18 mohm at VGS >= 1.8 V", page_text)
    assert res_rds.matched is True
    assert res_rds.mode == QuoteMatchMode.NORMALIZED

    res_pkg = verify_quote_on_page("Package 2.0 x 1.25 mm, Temp -40 degC to 125 degC", page_text)
    assert res_pkg.matched is True
    assert res_pkg.mode == QuoteMatchMode.NORMALIZED


def test_validate_quote_for_claim_substance_and_value_binding() -> None:
    """P1-A3: validate_quote_for_claim enforces quote substance and value binding."""
    base_ref = SourceRef(source_doc_sha256="a" * 64, page_num=1)

    scalar_claim = SpecClaim(
        subject_key="vishay:SI2302",
        attr_key="rds_on_ohm",
        value_type=ValueType.SCALAR,
        value_json={"value": 0.018, "unit": "ohm"},
        source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
        source_ref=base_ref,
        extractor_id="agent-tier2",
    )
    # 1-char quote fails substance check.
    ok_short, reason_short = validate_quote_for_claim(scalar_claim, "V")
    assert ok_short is False
    assert reason_short is not None and "QUOTE_VALUE_MISMATCH" in reason_short

    # Unit-qualified match passes; bare datasheet table row also passes.
    assert validate_quote_for_claim(scalar_claim, "RDS(on) VGS = 1.8 V, 18 m\u03a9 max")[0] is True
    assert validate_quote_for_claim(scalar_claim, "RDS(on) VGS = 1.8 V 18 25")[0] is True

    # Fabricated 0.0005 ohm claim rejected against 18 mOhm quote and bare table row.
    fabricated = scalar_claim.model_copy(update={"value_json": {"value": 0.0005, "unit": "ohm"}})
    assert validate_quote_for_claim(fabricated, "RDS(on) VGS = 1.8 V, 18 m\u03a9 max")[0] is False
    assert validate_quote_for_claim(fabricated, "RDS(on) VGS = 1.8 V 18 25")[0] is False

    # 1000x unit mismatch (18 ohm vs 18 mOhm) rejected when unit is explicit in quote.
    wrong_scale = scalar_claim.model_copy(update={"value_json": {"value": 18.0, "unit": "ohm"}})
    assert validate_quote_for_claim(wrong_scale, "RDS(on) VGS = 1.8 V, 18 m\u03a9 max")[0] is False

    # Zero value explicitly requires 0 in quote.
    zero_claim = scalar_claim.model_copy(
        update={"attr_key": "v_offset_v", "value_json": {"value": 0.0, "unit": "V"}}
    )
    assert validate_quote_for_claim(zero_claim, "Input offset voltage 18 mV max")[0] is False
    assert validate_quote_for_claim(zero_claim, "Input offset voltage 0 mV typ")[0] is True

    # RANGE requires every non-None bound to bind in quote.
    range_claim = SpecClaim(
        subject_key="vishay:SI2302",
        attr_key="operating_temp_c",
        value_type=ValueType.RANGE,
        value_json={"min": -40.0, "max": 125.0, "unit": "C"},
        source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
        source_ref=base_ref,
        extractor_id="agent-tier2",
    )
    assert validate_quote_for_claim(range_claim, "Operating temp -40 degC to +125 degC")[0] is True
    assert validate_quote_for_claim(range_claim, "Operating temp -40 degC to +85 degC")[0] is False

    # ENUM and LIST require normalized value match in quote.
    enum_claim = SpecClaim(
        subject_key="vishay:SI2302",
        attr_key="package_type",
        value_type=ValueType.ENUM,
        value_json={"value": "SOT-23-3"},
        source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
        source_ref=base_ref,
        extractor_id="agent-tier2",
    )
    assert validate_quote_for_claim(enum_claim, "Package outline SOT-23-3 plastic")[0] is True
    assert validate_quote_for_claim(enum_claim, "Package outline QFN-16 plastic")[0] is False

    list_claim = SpecClaim(
        subject_key="ti:TMP117",
        attr_key="interfaces",
        value_type=ValueType.LIST,
        value_json={"values": ["I2C", "SMBus"]},
        source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
        source_ref=base_ref,
        extractor_id="agent-tier2",
    )
    assert validate_quote_for_claim(list_claim, "Digital interface: I2C compatible")[0] is True
    assert validate_quote_for_claim(list_claim, "Digital interface: SPI 4-wire only")[0] is False


@pytest.mark.parametrize("ctrl_byte", ["\x01", "\x02", "\x04", "\x1d"])
def test_detect_corrupted_cmap_control_byte_range(ctrl_byte: str) -> None:
    report = detect_corrupted_cmap(f"Value 10{ctrl_byte}A")
    assert report.has_corrupted_cmap is True
    assert report.flag == CORRUPTED_PDF_CMAP_FLAG


def test_bare_number_scaling_constrained_by_header_unit_and_plausible_range() -> None:
    """FU-010: bare table-row numbers respect table unit headers and attribute SI bounds."""
    base_ref = SourceRef(source_doc_sha256="b" * 64, page_num=1)

    def _rds(val_ohm: float) -> SpecClaim:
        return SpecClaim(
            subject_key="vishay:SI2302",
            attr_key="rds_on_ohm",
            value_type=ValueType.SCALAR,
            value_json={"value": val_ohm, "unit": "ohm"},
            source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
            source_ref=base_ref,
            extractor_id="agent-tier2",
        )

    # mΩ header binds 25 -> 0.025 ohm, rejects 25.0 ohm (1000x unit mix-up).
    assert validate_quote_for_claim(_rds(0.025), "RDS(on) (mΩ) VGS = 1.8 V 25 30")[0] is True
    assert validate_quote_for_claim(_rds(25.0), "RDS(on) (mΩ) VGS = 1.8 V 25 30")[0] is False

    # Ω header binds 25 -> 25.0 ohm, rejects 0.025 ohm (1000x unit mix-up).
    assert validate_quote_for_claim(_rds(25.0), "RDS(on) (Ω) VGS = 1.8 V 25 30")[0] is True
    assert validate_quote_for_claim(_rds(0.025), "RDS(on) (Ω) VGS = 1.8 V 25 30")[0] is False

    # Wild 10^12 / 10^-12 jumps rejected on unitless bare-number table rows.
    assert validate_quote_for_claim(_rds(25e9), "RDS(on) VGS = 1.8 V 18 25")[0] is False
    assert validate_quote_for_claim(_rds(25e-12), "RDS(on) VGS = 1.8 V 18 25")[0] is False
    assert validate_quote_for_claim(_rds(18e6), "RDS(on) VGS = 1.8 V 18 25")[0] is False
    # Plausible bare mΩ row still passes when header omits unit.
    assert validate_quote_for_claim(_rds(0.018), "RDS(on) VGS = 1.8 V 18 25")[0] is True

    # Temperature cannot wildly scale by 10^3 or 10^-3 on bare numbers.
    temp_claim = SpecClaim(
        subject_key="vishay:SI2302",
        attr_key="temp_max_c",
        value_type=ValueType.SCALAR,
        value_json={"value": 125_000.0, "unit": "C"},
        source_tier=SourceTier.DATASHEET_LLM_UNVERIFIED,
        source_ref=base_ref,
        extractor_id="agent-tier2",
    )
    assert validate_quote_for_claim(temp_claim, "Operating temperature max 125")[0] is False
