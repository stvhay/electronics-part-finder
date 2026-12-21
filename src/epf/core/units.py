"""Deterministic EE SI-unit parser, range parser, condition normalizer, and alias canonicalizer."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, Overflow
from typing import Any

import orjson

# Unit translation table mapping exact suffix -> (canonical_unit, dimension, scale, offset).
# Value in canonical unit = raw_value * scale + offset (exact Decimal arithmetic).
_UNIT_MAP: dict[str, tuple[str, str, Decimal, Decimal]] = {
    # Resistance -> ohm
    "μΩ": ("ohm", "resistance", Decimal("1e-6"), Decimal("0")),
    "µΩ": ("ohm", "resistance", Decimal("1e-6"), Decimal("0")),
    "uΩ": ("ohm", "resistance", Decimal("1e-6"), Decimal("0")),
    "μω": ("ohm", "resistance", Decimal("1e-6"), Decimal("0")),
    "µω": ("ohm", "resistance", Decimal("1e-6"), Decimal("0")),
    "uω": ("ohm", "resistance", Decimal("1e-6"), Decimal("0")),
    "uohm": ("ohm", "resistance", Decimal("1e-6"), Decimal("0")),
    "mΩ": ("ohm", "resistance", Decimal("1e-3"), Decimal("0")),
    "mω": ("ohm", "resistance", Decimal("1e-3"), Decimal("0")),
    "mohm": ("ohm", "resistance", Decimal("1e-3"), Decimal("0")),
    "Ω": ("ohm", "resistance", Decimal("1"), Decimal("0")),
    "ω": ("ohm", "resistance", Decimal("1"), Decimal("0")),
    "ohm": ("ohm", "resistance", Decimal("1"), Decimal("0")),
    "ohms": ("ohm", "resistance", Decimal("1"), Decimal("0")),
    "R": ("ohm", "resistance", Decimal("1"), Decimal("0")),
    "k": ("ohm", "resistance", Decimal("1e3"), Decimal("0")),
    "kΩ": ("ohm", "resistance", Decimal("1e3"), Decimal("0")),
    "kω": ("ohm", "resistance", Decimal("1e3"), Decimal("0")),
    "kohm": ("ohm", "resistance", Decimal("1e3"), Decimal("0")),
    "KΩ": ("ohm", "resistance", Decimal("1e3"), Decimal("0")),
    "Kω": ("ohm", "resistance", Decimal("1e3"), Decimal("0")),
    "Kohm": ("ohm", "resistance", Decimal("1e3"), Decimal("0")),
    "M": ("ohm", "resistance", Decimal("1e6"), Decimal("0")),
    "MΩ": ("ohm", "resistance", Decimal("1e6"), Decimal("0")),
    "Mω": ("ohm", "resistance", Decimal("1e6"), Decimal("0")),
    "Mohm": ("ohm", "resistance", Decimal("1e6"), Decimal("0")),
    "GΩ": ("ohm", "resistance", Decimal("1e9"), Decimal("0")),
    "Gω": ("ohm", "resistance", Decimal("1e9"), Decimal("0")),
    "Gohm": ("ohm", "resistance", Decimal("1e9"), Decimal("0")),
    "uOhm": ("ohm", "resistance", Decimal("1e-6"), Decimal("0")),
    "μOhm": ("ohm", "resistance", Decimal("1e-6"), Decimal("0")),
    "µOhm": ("ohm", "resistance", Decimal("1e-6"), Decimal("0")),
    "mOhm": ("ohm", "resistance", Decimal("1e-3"), Decimal("0")),
    "Ohm": ("ohm", "resistance", Decimal("1"), Decimal("0")),
    "Ohms": ("ohm", "resistance", Decimal("1"), Decimal("0")),
    "kOhm": ("ohm", "resistance", Decimal("1e3"), Decimal("0")),
    "KOhm": ("ohm", "resistance", Decimal("1e3"), Decimal("0")),
    "MOhm": ("ohm", "resistance", Decimal("1e6"), Decimal("0")),
    "GOhm": ("ohm", "resistance", Decimal("1e9"), Decimal("0")),
    # Capacitance -> F
    "pF": ("F", "capacitance", Decimal("1e-12"), Decimal("0")),
    "nF": ("F", "capacitance", Decimal("1e-9"), Decimal("0")),
    "µF": ("F", "capacitance", Decimal("1e-6"), Decimal("0")),
    "μF": ("F", "capacitance", Decimal("1e-6"), Decimal("0")),
    "uF": ("F", "capacitance", Decimal("1e-6"), Decimal("0")),
    "mF": ("F", "capacitance", Decimal("1e-3"), Decimal("0")),
    "F": ("F", "capacitance", Decimal("1"), Decimal("0")),
    # Inductance -> H
    "pH": ("H", "inductance", Decimal("1e-12"), Decimal("0")),
    "nH": ("H", "inductance", Decimal("1e-9"), Decimal("0")),
    "µH": ("H", "inductance", Decimal("1e-6"), Decimal("0")),
    "μH": ("H", "inductance", Decimal("1e-6"), Decimal("0")),
    "uH": ("H", "inductance", Decimal("1e-6"), Decimal("0")),
    "mH": ("H", "inductance", Decimal("1e-3"), Decimal("0")),
    "H": ("H", "inductance", Decimal("1"), Decimal("0")),
    # Voltage -> V
    "nV": ("V", "voltage", Decimal("1e-9"), Decimal("0")),
    "µV": ("V", "voltage", Decimal("1e-6"), Decimal("0")),
    "μV": ("V", "voltage", Decimal("1e-6"), Decimal("0")),
    "uV": ("V", "voltage", Decimal("1e-6"), Decimal("0")),
    "mV": ("V", "voltage", Decimal("1e-3"), Decimal("0")),
    "V": ("V", "voltage", Decimal("1"), Decimal("0")),
    "kV": ("V", "voltage", Decimal("1e3"), Decimal("0")),
    "MV": ("V", "voltage", Decimal("1e6"), Decimal("0")),
    # Current -> A
    "nA": ("A", "current", Decimal("1e-9"), Decimal("0")),
    "µA": ("A", "current", Decimal("1e-6"), Decimal("0")),
    "μA": ("A", "current", Decimal("1e-6"), Decimal("0")),
    "uA": ("A", "current", Decimal("1e-6"), Decimal("0")),
    "mA": ("A", "current", Decimal("1e-3"), Decimal("0")),
    "A": ("A", "current", Decimal("1"), Decimal("0")),
    "MA": ("A", "current", Decimal("1e6"), Decimal("0")),
    # Power -> W
    "µW": ("W", "power", Decimal("1e-6"), Decimal("0")),
    "μW": ("W", "power", Decimal("1e-6"), Decimal("0")),
    "uW": ("W", "power", Decimal("1e-6"), Decimal("0")),
    "mW": ("W", "power", Decimal("1e-3"), Decimal("0")),
    "W": ("W", "power", Decimal("1"), Decimal("0")),
    "kW": ("W", "power", Decimal("1e3"), Decimal("0")),
    "MW": ("W", "power", Decimal("1e6"), Decimal("0")),
    # Frequency -> Hz
    "mHz": ("Hz", "frequency", Decimal("1e-3"), Decimal("0")),
    "Hz": ("Hz", "frequency", Decimal("1"), Decimal("0")),
    "kHz": ("Hz", "frequency", Decimal("1e3"), Decimal("0")),
    "MHz": ("Hz", "frequency", Decimal("1e6"), Decimal("0")),
    "GHz": ("Hz", "frequency", Decimal("1e9"), Decimal("0")),
    # Data rate -> bps
    "bps": ("bps", "data_rate", Decimal("1"), Decimal("0")),
    "kbps": ("bps", "data_rate", Decimal("1e3"), Decimal("0")),
    "Mbps": ("bps", "data_rate", Decimal("1e6"), Decimal("0")),
    "Gbps": ("bps", "data_rate", Decimal("1e9"), Decimal("0")),
    # Length -> m
    "nm": ("m", "length", Decimal("1e-9"), Decimal("0")),
    "µm": ("m", "length", Decimal("1e-6"), Decimal("0")),
    "μm": ("m", "length", Decimal("1e-6"), Decimal("0")),
    "um": ("m", "length", Decimal("1e-6"), Decimal("0")),
    "mm": ("m", "length", Decimal("1e-3"), Decimal("0")),
    "cm": ("m", "length", Decimal("1e-2"), Decimal("0")),
    "m": ("m", "length", Decimal("1"), Decimal("0")),
    "mil": ("m", "length", Decimal("2.54e-5"), Decimal("0")),
    "mils": ("m", "length", Decimal("2.54e-5"), Decimal("0")),
    "in": ("m", "length", Decimal("0.0254"), Decimal("0")),
    "inch": ("m", "length", Decimal("0.0254"), Decimal("0")),
    # Temperature -> C
    "°C": ("C", "temperature", Decimal("1"), Decimal("0")),
    "C": ("C", "temperature", Decimal("1"), Decimal("0")),
    "K": ("C", "temperature", Decimal("1"), Decimal("-273.15")),
    # Thermal resistance -> C_per_W
    "°C/W": ("C_per_W", "thermal_resistance", Decimal("1"), Decimal("0")),
    "C/W": ("C_per_W", "thermal_resistance", Decimal("1"), Decimal("0")),
    "K/W": ("C_per_W", "thermal_resistance", Decimal("1"), Decimal("0")),
    # TCR -> ppm_per_C
    "ppm/°C": ("ppm_per_C", "tcr", Decimal("1"), Decimal("0")),
    "ppm/C": ("ppm_per_C", "tcr", Decimal("1"), Decimal("0")),
    "ppm/K": ("ppm_per_C", "tcr", Decimal("1"), Decimal("0")),
    # Ratio / RF
    "%": ("pct", "ratio", Decimal("1"), Decimal("0")),
    "ppm": ("ppm", "ratio", Decimal("1"), Decimal("0")),
    "dB": ("dB", "ratio_db", Decimal("1"), Decimal("0")),
    "dBm": ("dBm", "power_dbm", Decimal("1"), Decimal("0")),
    # Time -> s
    "ps": ("s", "time", Decimal("1e-12"), Decimal("0")),
    "ns": ("s", "time", Decimal("1e-9"), Decimal("0")),
    "µs": ("s", "time", Decimal("1e-6"), Decimal("0")),
    "μs": ("s", "time", Decimal("1e-6"), Decimal("0")),
    "us": ("s", "time", Decimal("1e-6"), Decimal("0")),
    "ms": ("s", "time", Decimal("1e-3"), Decimal("0")),
    "s": ("s", "time", Decimal("1"), Decimal("0")),
    # Charge -> C (prefixed forms to disambiguate from Celsius 'C')
    "pC": ("C", "charge", Decimal("1e-12"), Decimal("0")),
    "nC": ("C", "charge", Decimal("1e-9"), Decimal("0")),
    "µC": ("C", "charge", Decimal("1e-6"), Decimal("0")),
    "μC": ("C", "charge", Decimal("1e-6"), Decimal("0")),
    "uC": ("C", "charge", Decimal("1e-6"), Decimal("0")),
    "mC": ("C", "charge", Decimal("1e-3"), Decimal("0")),
}

# Lowercase fallback for units whose prefix does not collide in case-sensitive form.
# Intentionally excludes 'm'/'M' prefixed ambiguous units (e.g. mhz/mohm) so m=milli and M=mega.
_CASE_INSENSITIVE_UNITS: dict[str, tuple[str, str, Decimal, Decimal]] = {
    "hz": ("Hz", "frequency", Decimal("1"), Decimal("0")),
    "khz": ("Hz", "frequency", Decimal("1e3"), Decimal("0")),
    "ghz": ("Hz", "frequency", Decimal("1e9"), Decimal("0")),
    "db": ("dB", "ratio_db", Decimal("1"), Decimal("0")),
    "dbm": ("dBm", "power_dbm", Decimal("1"), Decimal("0")),
    "bps": ("bps", "data_rate", Decimal("1"), Decimal("0")),
    "kbps": ("bps", "data_rate", Decimal("1e3"), Decimal("0")),
    "gbps": ("bps", "data_rate", Decimal("1e9"), Decimal("0")),
    "pf": ("F", "capacitance", Decimal("1e-12"), Decimal("0")),
    "nf": ("F", "capacitance", Decimal("1e-9"), Decimal("0")),
    "uf": ("F", "capacitance", Decimal("1e-6"), Decimal("0")),
    "ph": ("H", "inductance", Decimal("1e-12"), Decimal("0")),
    "nh": ("H", "inductance", Decimal("1e-9"), Decimal("0")),
    "uh": ("H", "inductance", Decimal("1e-6"), Decimal("0")),
    "ns": ("s", "time", Decimal("1e-9"), Decimal("0")),
    "us": ("s", "time", Decimal("1e-6"), Decimal("0")),
    "ms": ("s", "time", Decimal("1e-3"), Decimal("0")),
    "ps": ("s", "time", Decimal("1e-12"), Decimal("0")),
    "pc": ("C", "charge", Decimal("1e-12"), Decimal("0")),
    "nc": ("C", "charge", Decimal("1e-9"), Decimal("0")),
    "uc": ("C", "charge", Decimal("1e-6"), Decimal("0")),
    "degc": ("C", "temperature", Decimal("1"), Decimal("0")),
    "degc/w": ("C_per_W", "thermal_resistance", Decimal("1"), Decimal("0")),
    "ppm/degc": ("ppm_per_C", "tcr", Decimal("1"), Decimal("0")),
}

_CONDITION_SUFFIX_DIMENSIONS: tuple[tuple[str, str], ...] = (
    ("_ohm", "resistance"),
    ("_hz", "frequency"),
    ("_v", "voltage"),
    ("_a", "current"),
    ("_c", "temperature"),
    ("_f", "capacitance"),
    ("_h", "inductance"),
    ("_w", "power"),
    ("_m", "length"),
    ("_s", "time"),
)

_NUMBER_RE = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_QUANTITY_RE = re.compile(rf"^\s*(?P<num>{_NUMBER_RE})\s*(?P<unit>[^\s\d]+)?\s*$")
_RKM_RESISTANCE_RE = re.compile(r"^\s*(?P<lead>\d+)(?P<sep>[rRkKmM])(?P<frac>\d+)\s*$")

_RANGE_SEP_RE = re.compile(
    r"\s*(?:~|\.\.|\bto\b|[\u2013\u2014]|(?<=[0-9°a-zA-ZΩω%])\s+-\s+"
    r"|(?<=[0-9°a-zA-ZΩω%])(?<!\d[eE])-(?=[+-]?\d))\s*",
    re.IGNORECASE,
)

# Normalize visually equivalent Unicode characters before parsing.
_UNICODE_TRANSLATION = str.maketrans(
    {
        "\u03bc": "μ",  # Greek small mu (keep unified with map)
        "\u00b5": "μ",  # Micro sign -> Greek small mu
        "\u2126": "Ω",  # Ohm sign -> Greek capital omega
        "\u2103": "°C",  # Degree Celsius single char (handled via replace below)
        "\u2212": "-",  # Unicode minus sign
        "\u00a0": " ",  # Non-breaking space
        "\u2009": " ",  # Thin space
        "\u202f": " ",  # Narrow no-break space
    }
)


class UnitParseError(ValueError):
    """Raised when an EE quantity, range, or unit string cannot be parsed."""


@dataclass(frozen=True, slots=True)
class ParsedQuantity:
    """Normalized SI value with canonical unit and dimension."""

    value: float
    unit: str
    dimension: str


@dataclass(frozen=True, slots=True)
class ParsedRange:
    """Normalized SI range with canonical unit and dimension."""

    min_value: float
    max_value: float
    unit: str
    dimension: str


def normalize_unit_text(text: str) -> str:
    """Normalize Unicode micro/ohm/minus/whitespace variants without losing prefix case."""
    cleaned = text.replace("\u2103", "°C").replace("Ω", "Ω")
    cleaned = cleaned.translate(_UNICODE_TRANSLATION)
    # Remove leading ± if someone writes "±1%" — callers handle tolerance separately if needed.
    return " ".join(cleaned.strip().split())


def _lookup_unit(raw_unit: str) -> tuple[str, str, Decimal, Decimal]:
    unit = raw_unit.strip()
    if unit in _UNIT_MAP:
        return _UNIT_MAP[unit]
    low = unit.lower()
    if low in _CASE_INSENSITIVE_UNITS:
        return _CASE_INSENSITIVE_UNITS[low]
    raise UnitParseError(f"Unknown or unsupported SI unit: {raw_unit!r}")


def _decimal_to_canonical_float(value: Decimal, raw_text: str) -> float:
    if not value.is_finite():
        raise UnitParseError(f"Non-finite converted quantity: {raw_text!r}")
    if value == 0:
        return 0.0
    try:
        fval = float(value)
    except (InvalidOperation, Overflow, ValueError) as exc:
        raise UnitParseError(f"Non-finite converted quantity: {raw_text!r}") from exc
    if not math.isfinite(fval):
        raise UnitParseError(f"Quantity overflows float precision: {raw_text!r}")
    if fval == 0.0:
        raise UnitParseError(f"Quantity underflows float precision: {raw_text!r}")
    return fval


def _parse_quantity_decimal(
    text: str,
    *,
    default_unit: str | None = None,
) -> tuple[Decimal, str, str]:
    normalized = normalize_unit_text(text)
    if not normalized:
        raise UnitParseError("Empty quantity string")

    # Handle compact RKM resistor notation (e.g., 4R7 -> 4.7 ohm, 4m7 -> 0.0047 ohm,
    # 10k2 -> 10.2 kohm, 4M7 -> 4.7 Mohm). Case-sensitive: m = milli, M = mega.
    rkm = _RKM_RESISTANCE_RE.match(normalized)
    if rkm:
        lead = rkm.group("lead")
        sep = rkm.group("sep")
        frac = rkm.group("frac")
        try:
            raw_num = Decimal(f"{lead}.{frac}")
        except InvalidOperation as exc:
            raise UnitParseError(f"Cannot parse quantity: {text!r}") from exc
        if sep in ("r", "R"):
            scale = Decimal("1")
        elif sep == "m":
            scale = Decimal("1e-3")
        elif sep in ("k", "K"):
            scale = Decimal("1e3")
        else:
            scale = Decimal("1e6")
        return raw_num * scale, "ohm", "resistance"

    match = _QUANTITY_RE.match(normalized)
    if not match:
        raise UnitParseError(f"Cannot parse quantity: {text!r}")

    try:
        raw_val = Decimal(match.group("num"))
    except InvalidOperation as exc:
        raise UnitParseError(f"Cannot parse quantity: {text!r}") from exc
    if not raw_val.is_finite():
        raise UnitParseError(f"Non-finite quantity value: {text!r}")

    raw_unit = match.group("unit") or default_unit
    if raw_unit is None:
        return (Decimal("0") if raw_val == 0 else raw_val), "", "dimensionless"

    canonical_unit, dimension, scale, offset = _lookup_unit(raw_unit)
    try:
        scaled = raw_val * scale
    except (InvalidOperation, Overflow) as exc:
        raise UnitParseError(f"Non-finite converted quantity: {text!r}") from exc
    if raw_val != 0 and scaled == 0:
        raise UnitParseError(f"Quantity underflows precision: {text!r}")
    try:
        si_val = scaled + offset
    except (InvalidOperation, Overflow) as exc:
        raise UnitParseError(f"Non-finite converted quantity: {text!r}") from exc
    if not si_val.is_finite():
        raise UnitParseError(f"Non-finite converted quantity: {text!r}")
    return (Decimal("0") if si_val == 0 else si_val), canonical_unit, dimension


def parse_quantity(text: str, *, default_unit: str | None = None) -> ParsedQuantity:
    """Parse an EE quantity string (e.g., ``'10 µF'``, ``'4.7 mΩ'``, ``'4R7'``) to SI."""
    si_dec, canonical_unit, dimension = _parse_quantity_decimal(text, default_unit=default_unit)
    return ParsedQuantity(
        value=_decimal_to_canonical_float(si_dec, text),
        unit=canonical_unit,
        dimension=dimension,
    )


def _extract_raw_unit(text: str) -> str | None:
    match = _QUANTITY_RE.match(text)
    if match and match.group("unit"):
        return match.group("unit")
    return None


def parse_range(text: str) -> ParsedRange:
    """Parse range strings such as ``'-40°C ~ 85°C'`` or ``'-40 to 125 °C'`` into SI."""
    normalized = normalize_unit_text(text)
    if not normalized:
        raise UnitParseError("Empty range string")

    parts = [p.strip() for p in _RANGE_SEP_RE.split(normalized, maxsplit=1) if p.strip()]
    if len(parts) != 2:
        raise UnitParseError(f"Cannot parse range (expected two bounds): {text!r}")

    left_raw, right_raw = parts
    # Parse right side first so its full unit (including SI prefix) can propagate left.
    right_dec, right_unit, right_dim = _parse_quantity_decimal(right_raw)
    left_unit_raw = _extract_raw_unit(left_raw)
    right_unit_raw = _extract_raw_unit(right_raw)

    if not right_unit:
        left_dec, left_unit, left_dim = _parse_quantity_decimal(left_raw)
        if left_unit:
            # Propagate the original left unit (including SI prefix, e.g. 'mV', not bare 'V').
            right_dec, right_unit, right_dim = _parse_quantity_decimal(
                right_raw,
                default_unit=left_unit_raw or left_unit,
            )
    elif left_unit_raw is None and _QUANTITY_RE.match(left_raw):
        # Propagate the original right unit (including SI prefix, e.g. 'mV', not bare 'V').
        left_dec, left_unit, left_dim = _parse_quantity_decimal(
            left_raw,
            default_unit=right_unit_raw or right_unit,
        )
    else:
        left_dec, left_unit, left_dim = _parse_quantity_decimal(left_raw)

    if left_dim != right_dim:
        raise UnitParseError(
            f"Mismatched range dimensions: {left_dim!r} vs {right_dim!r} in {text!r}"
        )
    if left_dec >= right_dec:
        raise UnitParseError(
            f"Range minimum ({left_dec}) must be less than maximum ({right_dec}) in {text!r}"
        )
    min_value = _decimal_to_canonical_float(left_dec, text)
    max_value = _decimal_to_canonical_float(right_dec, text)
    if min_value >= max_value:
        raise UnitParseError(
            f"Range bounds collapse or invert after float conversion: {text!r}"
        )
    return ParsedRange(
        min_value=min_value,
        max_value=max_value,
        unit=right_unit,
        dimension=right_dim,
    )


def _expected_condition_dimension(norm_key: str) -> str | None:
    for suffix, dim in _CONDITION_SUFFIX_DIMENSIONS:
        if norm_key.endswith(suffix):
            return dim
    return None


def normalize_conditions(conditions: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize a condition mapping to sorted keys with exact SI-normalized scalar values."""
    if not conditions:
        return {}
    out: dict[str, Any] = {}
    for key in sorted(conditions):
        norm_key = str(key).strip().lower()
        val = conditions[key]
        if isinstance(val, str):
            try:
                si_dec, _unit, dim = _parse_quantity_decimal(val)
            except UnitParseError:
                out[norm_key] = val.strip()
            else:
                expected_dim = _expected_condition_dimension(norm_key)
                if expected_dim is not None and dim != "dimensionless" and dim != expected_dim:
                    raise UnitParseError(
                        f"Condition {norm_key!r} expects dimension {expected_dim!r}, "
                        f"got {dim!r} from {val!r}"
                    )
                out[norm_key] = _decimal_to_canonical_float(si_dec, val)
        elif isinstance(val, bool):
            out[norm_key] = val
        elif isinstance(val, (int, float)):
            fval = float(val)
            if not math.isfinite(fval):
                raise UnitParseError(f"Non-finite condition value for {norm_key!r}: {val!r}")
            out[norm_key] = 0.0 if fval == 0.0 else fval
        else:
            out[norm_key] = val
    return out


def canonical_conditions_json(conditions: dict[str, Any] | None) -> str:
    """Serialize normalized conditions as deterministic sorted-key JSON."""
    normalized = normalize_conditions(conditions)
    return orjson.dumps(normalized, option=orjson.OPT_SORT_KEYS).decode("utf-8")


# Manufacturer canonicalization table (lowercased stripped alias -> canonical snake_case).
_MANUFACTURER_ALIASES: dict[str, str] = {
    "ti": "texas_instruments",
    "texas instruments": "texas_instruments",
    "mur": "murata",
    "murata": "murata",
    "st": "stmicroelectronics",
    "stmicroelectronics": "stmicroelectronics",
    "stm": "stmicroelectronics",
    "adi": "analog_devices",
    "analog devices": "analog_devices",
    "infineon": "infineon",
    "infineon technologies": "infineon",
    "nxp": "nxp",
    "nxp semiconductors": "nxp",
    "tdk": "tdk",
    "kemet": "kemet",
    "yageo": "yageo",
    "vishay": "vishay",
    "vishay dale": "vishay",
    "vishay siliconix": "vishay",
    "microchip": "microchip",
    "microchip technology": "microchip",
    "nordic": "nordic_semiconductor",
    "nordic semiconductor": "nordic_semiconductor",
    "espressif": "espressif",
    "espressif systems": "espressif",
    "qualcomm": "qualcomm",
    "mediatek": "mediatek",
    "rockchip": "rockchip",
    "omnivision": "omnivision",
    "sony": "sony",
    "samsung": "samsung",
    "samsung electro-mechanics": "samsung_electro_mechanics",
    "samsung electro mechanics": "samsung_electro_mechanics",
    "bosch": "bosch_sensortec",
    "bosch sensortec": "bosch_sensortec",
    "mps": "mps",
    "monolithic power systems": "mps",
    "onsemi": "onsemi",
    "on semiconductor": "onsemi",
    "diodes": "diodes_inc",
    "diodes incorporated": "diodes_inc",
    "nexperia": "nexperia",
    "rohm": "rohm",
    "rohm semiconductor": "rohm",
    "panasonic": "panasonic",
    "taiyo yuden": "taiyo_yuden",
    "wurth": "wurth_elektronik",
    "wurth elektronik": "wurth_elektronik",
    "würth elektronik": "wurth_elektronik",
    "molex": "molex",
    "te": "te_connectivity",
    "te connectivity": "te_connectivity",
    "jst": "jst",
    "hirose": "hirose",
    "amphenol": "amphenol",
    "broadcom": "broadcom",
    "skyworks": "skyworks",
    "qorvo": "qorvo",
    # M3 JLCPCB/LCSC & Mouser vendor aliases
    "uni royal uniroyal elec": "uniroyal",
    "uniroyal": "uniroyal",
    "uni-royal": "uniroyal",
    "fh guangdong fenghua advanced tech": "fenghua",
    "fenghua": "fenghua",
    "jiangsu changjing electronics technology": "jscj",
    "jscj": "jscj",
    "changjiang": "jscj",
    "taiwan semiconductor": "taiwan_semiconductor",
    "littelfuse": "littelfuse",
    "bourns": "bourns",
    "coilcraft": "coilcraft",
    "maxim": "maxim",
    "maxim integrated": "maxim",
    "linear technology": "linear_technology",
    "renesas": "renesas",
    "renesas electronics": "renesas",
    "silicon labs": "silicon_labs",
    "silicon laboratories": "silicon_labs",
    "winbond": "winbond",
    "winbond electronics": "winbond",
    "gigadevice": "gigadevice",
    "micron": "micron",
    "kioxia": "kioxia",
    "kyocera": "kyocera",
    "avx": "kyocera_avx",
    "kyocera avx": "kyocera_avx",
    "nichicon": "nichicon",
    "epson": "epson",
    "txc": "txc",
    "abracon": "abracon",
    "murata electronics": "murata",
    "murata electronics north america": "murata",
    "tdk corporation": "tdk",
}

# Conservative manufacturer-specific packaging-only suffix rules (SPEC.md §4.1 & S1 §7 #9).
# Murata 18-char MLCC MPNs: final single letter [DJKLBE] is tape/reel/bulk packaging only;
# preceding 3 chars (e.g. E05 vs E15) encode thickness/spec and are ALWAYS preserved!
_MURATA_MLCC_RE = re.compile(
    r"^(G[A-Z]{2}\d{3}[A-Z0-9]{2}[A-Z0-9]{2}\d{3}[A-Z][A-Z0-9]{3})([DJKLBE])$"
)
# Texas Instruments tape-and-reel packaging suffix R (large reel) vs T (mini-reel) after a
# 3-letter package code (e.g., TPS62840YBGR / TPS62840YBGT -> TPS62840YBG).
_TI_REEL_SUFFIX_RE = re.compile(
    r"^((?:TPS|TLV|LM|LMR|INA|TMP|BQ|SN|ADS|DAC|MSP|CC|LP|UCC|DRV|TCA|TXS|TXB|PCA)[A-Z0-9]{3,10}[A-Z]{3})([RT])$"
)

_LEGAL_SUFFIX_RE = re.compile(
    r"\b(?:inc|incorporated|corp|corporation|co|company|ltd|limited|llc|gmbh|ag|sa|nv|plc|"
    r"america|americas|usa|group|holdings)\b\.?",
    re.IGNORECASE,
)

_DESCRIPTOR_SUFFIX_RE = re.compile(
    r"\b(?:electronics|electric|semiconductor|semiconductors|technologies|technology|systems)\b\.?",
    re.IGNORECASE,
)


def canonicalize_manufacturer(name: str) -> str:
    """Canonicalize manufacturer names/aliases to deterministic snake_case IDs."""
    cleaned = " ".join(name.strip().replace(",", " ").replace(".", " ").split()).lower()
    if not cleaned:
        return "unknown"

    if cleaned in _MANUFACTURER_ALIASES:
        return _MANUFACTURER_ALIASES[cleaned]

    legal_stripped = " ".join(_LEGAL_SUFFIX_RE.sub("", cleaned).split())
    if legal_stripped in _MANUFACTURER_ALIASES:
        return _MANUFACTURER_ALIASES[legal_stripped]

    desc_stripped = " ".join(_DESCRIPTOR_SUFFIX_RE.sub("", legal_stripped).split())
    if desc_stripped in _MANUFACTURER_ALIASES:
        return _MANUFACTURER_ALIASES[desc_stripped]

    # Fallback: keep sanitized snake_case of stripped name.
    target = desc_stripped or legal_stripped or cleaned
    slug = re.sub(r"[^a-z0-9]+", "_", target).strip("_")
    return slug or "unknown"


def normalize_mpn(mpn: str) -> str:
    """Normalize MPN for canonical matching (uppercase, trimmed, collapsed whitespace)."""
    return "".join(mpn.strip().upper().split())


def derive_base_electrical_key(
    manufacturer_norm: str,
    mpn_norm: str,
    category: str | None = None,
) -> str:
    """Derive a conservative ``base_electrical_key`` without merging distinct specs/packages.

    Never blindly trusts DigiKey ``BaseProductNumber`` (S1 proved ``GRM155R60J`` merges
    mechanically distinct ``0.70 mm`` and ``0.65 mm`` MLCCs).
    """
    _ = category
    mfr = manufacturer_norm.strip().lower() or "unknown"
    mpn = normalize_mpn(mpn_norm)

    if mfr == "murata":
        match = _MURATA_MLCC_RE.match(mpn)
        if match:
            return f"{mfr}:{match.group(1)}"

    if mfr == "texas_instruments":
        match = _TI_REEL_SUFFIX_RE.match(mpn)
        if match:
            return f"{mfr}:{match.group(1)}"

    return f"{mfr}:{mpn}"
