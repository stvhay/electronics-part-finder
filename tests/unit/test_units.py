"""Unit tests for EE SI-unit parser, ranges, Unicode variants, conditions, and aliases."""

from __future__ import annotations

import math

import pytest

from epf.core.units import (
    UnitParseError,
    canonical_conditions_json,
    canonicalize_manufacturer,
    normalize_conditions,
    normalize_mpn,
    parse_quantity,
    parse_range,
)


@pytest.mark.parametrize(
    ("raw", "expected_val", "expected_unit", "expected_dim"),
    [
        # Resistance
        ("18 mΩ", 0.018, "ohm", "resistance"),
        ("18 mohm", 0.018, "ohm", "resistance"),
        ("10 Ω", 10.0, "ohm", "resistance"),
        ("10 ω", 10.0, "ohm", "resistance"),
        ("10 ohm", 10.0, "ohm", "resistance"),
        ("10 R", 10.0, "ohm", "resistance"),
        ("4R7", 4.7, "ohm", "resistance"),
        ("4.7 kΩ", 4700.0, "ohm", "resistance"),
        ("4.7 kohm", 4700.0, "ohm", "resistance"),
        ("1 MΩ", 1e6, "ohm", "resistance"),
        ("2.2 Mohm", 2.2e6, "ohm", "resistance"),
        ("4m7", 0.0047, "ohm", "resistance"),
        ("4M7", 4.7e6, "ohm", "resistance"),
        ("10k", 10000.0, "ohm", "resistance"),
        ("4.7k", 4700.0, "ohm", "resistance"),
        ("22 mω", 0.022, "ohm", "resistance"),
        ("10kω", 10000.0, "ohm", "resistance"),
        # Capacitance
        ("0.65 pF", 0.65e-12, "F", "capacitance"),
        ("100 nF", 100e-9, "F", "capacitance"),
        ("10 µF", 10e-6, "F", "capacitance"),  # U+00B5 micro sign
        ("10 μF", 10e-6, "F", "capacitance"),  # U+03BC Greek mu
        ("10 uF", 10e-6, "F", "capacitance"),
        ("1 mF", 1e-3, "F", "capacitance"),
        ("2.2 F", 2.2, "F", "capacitance"),
        # Inductance
        ("22 pH", 22e-12, "H", "inductance"),
        ("100 nH", 100e-9, "H", "inductance"),
        ("2.2 µH", 2.2e-6, "H", "inductance"),
        ("2.2 μH", 2.2e-6, "H", "inductance"),
        ("2.2 uH", 2.2e-6, "H", "inductance"),
        ("1 mH", 1e-3, "H", "inductance"),
        ("0.5 H", 0.5, "H", "inductance"),
        # Voltage / Current / Power
        ("50 nV", 50e-9, "V", "voltage"),
        ("10 µV", 10e-6, "V", "voltage"),
        ("10 μV", 10e-6, "V", "voltage"),
        ("10 uV", 10e-6, "V", "voltage"),
        ("330 mV", 0.33, "V", "voltage"),
        ("3.8 V", 3.8, "V", "voltage"),
        ("15 kV", 15000.0, "V", "voltage"),
        ("60 nA", 60e-9, "A", "current"),
        ("100 µA", 100e-6, "A", "current"),
        ("100 μA", 100e-6, "A", "current"),
        ("100 uA", 100e-6, "A", "current"),
        ("750 mA", 0.75, "A", "current"),
        ("2 A", 2.0, "A", "current"),
        ("125 mW", 0.125, "W", "power"),
        ("2 W", 2.0, "W", "power"),
        # Frequency / Data rate
        ("1 mHz", 0.001, "Hz", "frequency"),
        ("100 Hz", 100.0, "Hz", "frequency"),
        ("400 kHz", 4e5, "Hz", "frequency"),
        ("1 MHz", 1e6, "Hz", "frequency"),
        ("2.4 MHz", 2.4e6, "Hz", "frequency"),
        ("5.8 GHz", 5.8e9, "Hz", "frequency"),
        ("9600 bps", 9600.0, "bps", "data_rate"),
        ("400 kbps", 4e5, "bps", "data_rate"),
        ("480 Mbps", 4.8e8, "bps", "data_rate"),
        ("10 Gbps", 1e10, "bps", "data_rate"),
        # Length
        ("50 µm", 50e-6, "m", "length"),
        ("50 μm", 50e-6, "m", "length"),
        ("50 um", 50e-6, "m", "length"),
        ("0.65 mm", 0.65e-3, "m", "length"),
        ("1.5 m", 1.5, "m", "length"),
        ("10 mil", 2.54e-4, "m", "length"),
        ("1 in", 0.0254, "m", "length"),
        # Temperature / Thermal / TCR
        ("25 °C", 25.0, "C", "temperature"),
        ("-40 C", -40.0, "C", "temperature"),
        ("298.15 K", 25.0, "C", "temperature"),
        ("42 °C/W", 42.0, "C_per_W", "thermal_resistance"),
        ("42 K/W", 42.0, "C_per_W", "thermal_resistance"),
        ("100 ppm/°C", 100.0, "ppm_per_C", "tcr"),
        # Ratio / RF / Time / Charge
        ("5 %", 5.0, "pct", "ratio"),
        ("20 ppm", 20.0, "ppm", "ratio"),
        ("65 dB", 65.0, "dB", "ratio_db"),
        ("20 dBm", 20.0, "dBm", "power_dbm"),
        ("10 ns", 10e-9, "s", "time"),
        ("5 µs", 5e-6, "s", "time"),
        ("5 μs", 5e-6, "s", "time"),
        ("5 us", 5e-6, "s", "time"),
        ("2 ms", 2e-3, "s", "time"),
        ("1.5 s", 1.5, "s", "time"),
        ("100 pC", 100e-12, "C", "charge"),
        ("3.2 nC", 3.2e-9, "C", "charge"),
        ("1.5 µC", 1.5e-6, "C", "charge"),
        ("1.5 μC", 1.5e-6, "C", "charge"),
    ],
)
def test_parse_quantity_si_matrix(
    raw: str, expected_val: float, expected_unit: str, expected_dim: str
) -> None:
    parsed = parse_quantity(raw)
    assert math.isclose(parsed.value, expected_val, rel_tol=1e-9, abs_tol=1e-18)
    assert parsed.unit == expected_unit
    assert parsed.dimension == expected_dim


def test_parse_quantity_errors() -> None:
    with pytest.raises(UnitParseError):
        parse_quantity("")
    with pytest.raises(UnitParseError):
        parse_quantity("10 frobnitz")
    with pytest.raises(UnitParseError):
        parse_quantity("NaN V")


@pytest.mark.parametrize(
    ("raw", "expected_min", "expected_max", "expected_unit"),
    [
        ("-40°C ~ 85°C", -40.0, 85.0, "C"),
        ("-40 to 125 °C", -40.0, 125.0, "C"),
        ("\u221240°C\u2013105°C", -40.0, 105.0, "C"),
        ("1.8 V .. 5.5 V", 1.8, 5.5, "V"),
        ("2.7V - 5.5V", 2.7, 5.5, "V"),
        ("-40 to -10 °C", -40.0, -10.0, "C"),
        ("100 mV to 1.8 V", 0.1, 1.8, "V"),
        ("1e-6 V to 2e-6 V", 1e-6, 2e-6, "V"),
        ("-1e-3 A ~ 2e-3 A", -1e-3, 2e-3, "A"),
        ("1 mV to 2", 0.001, 0.002, "V"),
        ("1 to 2 mV", 0.001, 0.002, "V"),
    ],
)
def test_parse_range(
    raw: str, expected_min: float, expected_max: float, expected_unit: str
) -> None:
    rng = parse_range(raw)
    assert math.isclose(rng.min_value, expected_min, rel_tol=1e-9, abs_tol=1e-12)
    assert math.isclose(rng.max_value, expected_max, rel_tol=1e-9, abs_tol=1e-12)
    assert rng.unit == expected_unit


def test_parse_range_rejects_inverted_or_mismatched() -> None:
    with pytest.raises(UnitParseError):
        parse_range("125°C ~ -40°C")
    with pytest.raises(UnitParseError):
        parse_range("1.8 V to 500 mA")


@pytest.mark.parametrize(
    "raw",
    [
        "1e-400 V",
        "-1e-400 V",
        "1e400 V",
        "-1e400 V",
        "1e-10000000 V",
    ],
)
def test_parse_quantity_rejects_float_underflow_and_overflow(raw: str) -> None:
    with pytest.raises(UnitParseError):
        parse_quantity(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "1e-400 V to 2e-400 V",
        "1e400 V to 2e400 V",
        "1.0000000000000000001 V to 1.0000000000000000002 V",
    ],
)
def test_parse_range_rejects_float_underflow_overflow_and_collapse(raw: str) -> None:
    with pytest.raises(UnitParseError):
        parse_range(raw)


def test_canonical_conditions_json_sorted_and_normalized() -> None:
    c1 = canonical_conditions_json({"vgs_v": "1800 mV", "id_a": 1, "tj_c": "25 °C"})
    c2 = canonical_conditions_json({"tj_c": 25.0, "vgs_v": 1.8, "id_a": "1000 mA"})
    assert c1 == c2
    assert c1 == '{"id_a":1.0,"tj_c":25.0,"vgs_v":1.8}'
    assert normalize_conditions({"Mode": "typ"}) == {"mode": "typ"}
    # Exact Decimal conversion avoids 3300 * 0.001 == 3.3000000000000003.
    assert canonical_conditions_json({"vgs_v": "3300 mV"}) == '{"vgs_v":3.3}'
    assert canonical_conditions_json({"vgs_v": "3.3 V"}) == '{"vgs_v":3.3}'


def test_normalize_conditions_rejects_dimension_mismatch() -> None:
    with pytest.raises(ValueError, match="voltage"):
        normalize_conditions({"vgs_v": "3.3 A"})
    with pytest.raises(ValueError, match="frequency"):
        normalize_conditions({"freq_hz": "5 mV"})
    with pytest.raises(ValueError, match="current"):
        normalize_conditions({"id_a": "10 ohm"})


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("TI", "texas_instruments"),
        ("Texas Instruments", "texas_instruments"),
        ("TEXAS INSTRUMENTS INC.", "texas_instruments"),
        ("MUR", "murata"),
        ("Murata Electronics", "murata"),
        ("ST", "stmicroelectronics"),
        ("STMicroelectronics", "stmicroelectronics"),
        ("Analog Devices Inc.", "analog_devices"),
        ("Infineon Technologies AG", "infineon"),
        ("ON Semiconductor Inc.", "onsemi"),
        ("Monolithic Power Systems, Inc.", "mps"),
        ("Custom Foundry Labs LLC", "custom_foundry_labs"),
    ],
)
def test_canonicalize_manufacturer(raw: str, expected: str) -> None:
    assert canonicalize_manufacturer(raw) == expected


def test_normalize_mpn() -> None:
    assert normalize_mpn(" tps62840 ybgr ") == "TPS62840YBGR"
