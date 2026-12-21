"""Deterministic machine-readable silicon parsers (BSDL, IBIS, pinmux XML/CSV, KiCad sym)."""

from epf.silicon_truth.parsers.bsdl import (
    BsdlParseError,
    parse_bsdl_file,
    parse_bsdl_text,
    strip_vhdl_comments,
)
from epf.silicon_truth.parsers.ibis import (
    IbisParseError,
    parse_ibis_file,
    parse_ibis_text,
)
from epf.silicon_truth.parsers.kicad_sym import (
    KicadSymParseError,
    list_kicad_symbols,
    parse_kicad_sym_file,
    parse_kicad_sym_text,
)
from epf.silicon_truth.parsers.pinmux import (
    PinmuxParseError,
    parse_pinmux_csv_file,
    parse_pinmux_csv_text,
    parse_pinmux_xml_file,
    parse_pinmux_xml_text,
)

__all__ = [
    "BsdlParseError",
    "IbisParseError",
    "KicadSymParseError",
    "PinmuxParseError",
    "list_kicad_symbols",
    "parse_bsdl_file",
    "parse_bsdl_text",
    "parse_ibis_file",
    "parse_ibis_text",
    "parse_kicad_sym_file",
    "parse_kicad_sym_text",
    "parse_pinmux_csv_file",
    "parse_pinmux_csv_text",
    "parse_pinmux_xml_file",
    "parse_pinmux_xml_text",
    "strip_vhdl_comments",
]
