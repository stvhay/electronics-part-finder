"""Deterministic EE SI-unit parser, range parser, condition normalizer, and alias canonicalizer."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

import orjson

# Unit translation table mapping exact suffix -> (canonical_unit, dimension, scale, offset).
# Value in canonical unit = raw_value * scale + offset.
_UNIT_MAP: dict[str, tuple[str, str, float, float]] = {
    # Resistance -> ohm
    "μΩ": ("ohm", "resistance", 1e-6, 0.0),
    "µΩ": ("ohm", "resistance", 1e-6, 0.0),
    "uΩ": ("ohm", "resistance", 1e-6, 0.0),
    "uohm": ("ohm", "resistance", 1e-6, 0.0),
    "mΩ": ("ohm", "resistance", 1e-3, 0.0),
    "mohm": ("ohm", "resistance", 1e-3, 0.0),
    "Ω": ("ohm", "resistance", 1.0, 0.0),
    "ω": ("ohm", "resistance", 1.0, 0.0),
    "ohm": ("ohm", "resistance", 1.0, 0.0),
    "ohms": ("ohm", "resistance", 1.0, 0.0),
    "R": ("ohm", "resistance", 1.0, 0.0),
    "kΩ": ("ohm", "resistance", 1e3, 0.0),
    "kohm": ("ohm", "resistance", 1e3, 0.0),
    "KΩ": ("ohm", "resistance", 1e3, 0.0),
    "Kohm": ("ohm", "resistance", 1e3, 0.0),
    "MΩ": ("ohm", "resistance", 1e6, 0.0),
    "Mohm": ("ohm", "resistance", 1e6, 0.0),
    "GΩ": ("ohm", "resistance", 1e9, 0.0),
    "Gohm": ("ohm", "resistance", 1e9, 0.0),
    # Capacitance -> F
    "pF": ("F", "capacitance", 1e-12, 0.0),
    "nF": ("F", "capacitance", 1e-9, 0.0),
    "µF": ("F", "capacitance", 1e-6, 0.0),
    "μF": ("F", "capacitance", 1e-6, 0.0),
    "uF": ("F", "capacitance", 1e-6, 0.0),
    "mF": ("F", "capacitance", 1e-3, 0.0),
    "F": ("F", "capacitance", 1.0, 0.0),
    # Inductance -> H
    "pH": ("H", "inductance", 1e-12, 0.0),
    "nH": ("H", "inductance", 1e-9, 0.0),
    "µH": ("H", "inductance", 1e-6, 0.0),
    "μH": ("H", "inductance", 1e-6, 0.0),
    "uH": ("H", "inductance", 1e-6, 0.0),
    "mH": ("H", "inductance", 1e-3, 0.0),
    "H": ("H", "inductance", 1.0, 0.0),
    # Voltage -> V
    "nV": ("V", "voltage", 1e-9, 0.0),
    "µV": ("V", "voltage", 1e-6, 0.0),
    "μV": ("V", "voltage", 1e-6, 0.0),
    "uV": ("V", "voltage", 1e-6, 0.0),
    "mV": ("V", "voltage", 1e-3, 0.0),
    "V": ("V", "voltage", 1.0, 0.0),
    "kV": ("V", "voltage", 1e3, 0.0),
    # Current -> A
    "nA": ("A", "current", 1e-9, 0.0),
    "µA": ("A", "current", 1e-6, 0.0),
    "μA": ("A", "current", 1e-6, 0.0),
    "uA": ("A", "current", 1e-6, 0.0),
    "mA": ("A", "current", 1e-3, 0.0),
    "A": ("A", "current", 1.0, 0.0),
    # Power -> W
    "µW": ("W", "power", 1e-6, 0.0),
    "μW": ("W", "power", 1e-6, 0.0),
    "uW": ("W", "power", 1e-6, 0.0),
    "mW": ("W", "power", 1e-3, 0.0),
    "W": ("W", "power", 1.0, 0.0),
    "kW": ("W", "power", 1e3, 0.0),
    # Frequency -> Hz
    "Hz": ("Hz", "frequency", 1.0, 0.0),
    "kHz": ("Hz", "frequency", 1e3, 0.0),
    "MHz": ("Hz", "frequency", 1e6, 0.0),
    "GHz": ("Hz", "frequency", 1e9, 0.0),
    # Data rate -> bps
    "bps": ("bps", "data_rate", 1.0, 0.0),
    "kbps": ("bps", "data_rate", 1e3, 0.0),
    "Mbps": ("bps", "data_rate", 1e6, 0.0),
    "Gbps": ("bps", "data_rate", 1e9, 0.0),
    # Length -> m
    "nm": ("m", "length", 1e-9, 0.0),
    "µm": ("m", "length", 1e-6, 0.0),
    "μm": ("m", "length", 1e-6, 0.0),
    "um": ("m", "length", 1e-6, 0.0),
    "mm": ("m", "length", 1e-3, 0.0),
    "cm": ("m", "length", 1e-2, 0.0),
    "m": ("m", "length", 1.0, 0.0),
    "mil": ("m", "length", 2.54e-5, 0.0),
    "mils": ("m", "length", 2.54e-5, 0.0),
    "in": ("m", "length", 0.0254, 0.0),
    "inch": ("m", "length", 0.0254, 0.0),
    # Temperature -> C
    "°C": ("C", "temperature", 1.0, 0.0),
    "C": ("C", "temperature", 1.0, 0.0),
    "K": ("C", "temperature", 1.0, -273.15),
    # Thermal resistance -> C_per_W
    "°C/W": ("C_per_W", "thermal_resistance", 1.0, 0.0),
    "C/W": ("C_per_W", "thermal_resistance", 1.0, 0.0),
    "K/W": ("C_per_W", "thermal_resistance", 1.0, 0.0),
    # TCR -> ppm_per_C
    "ppm/°C": ("ppm_per_C", "tcr", 1.0, 0.0),
    "ppm/C": ("ppm_per_C", "tcr", 1.0, 0.0),
    "ppm/K": ("ppm_per_C", "tcr", 1.0, 0.0),
    # Ratio / RF
    "%": ("pct", "ratio", 1.0, 0.0),
    "ppm": ("ppm", "ratio", 1.0, 0.0),
    "dB": ("dB", "ratio_db", 1.0, 0.0),
    "dBm": ("dBm", "power_dbm", 1.0, 0.0),
    # Time -> s
    "ps": ("s", "time", 1e-12, 0.0),
    "ns": ("s", "time", 1e-9, 0.0),
    "µs": ("s", "time", 1e-6, 0.0),
    "μs": ("s", "time", 1e-6, 0.0),
    "us": ("s", "time", 1e-6, 0.0),
    "ms": ("s", "time", 1e-3, 0.0),
    "s": ("s", "time", 1.0, 0.0),
    # Charge -> C (prefixed forms to disambiguate from Celsius 'C')
    "pC": ("C", "charge", 1e-12, 0.0),
    "nC": ("C", "charge", 1e-9, 0.0),
    "µC": ("C", "charge", 1e-6, 0.0),
    "μC": ("C", "charge", 1e-6, 0.0),
    "uC": ("C", "charge", 1e-6, 0.0),
    "mC": ("C", "charge", 1e-3, 0.0),
}

# Lowercase fallback for units whose prefix does not collide in case-sensitive form.
_CASE_INSENSITIVE_UNITS: dict[str, tuple[str, str, float, float]] = {
    "hz": ("Hz", "frequency", 1.0, 0.0),
    "khz": ("Hz", "frequency", 1e3, 0.0),
    "mhz": ("Hz", "frequency", 1e6, 0.0),
    "ghz": ("Hz", "frequency", 1e9, 0.0),
    "db": ("dB", "ratio_db", 1.0, 0.0),
    "dbm": ("dBm", "power_dbm", 1.0, 0.0),
    "bps": ("bps", "data_rate", 1.0, 0.0),
    "kbps": ("bps", "data_rate", 1e3, 0.0),
    "mbps": ("bps", "data_rate", 1e6, 0.0),
    "gbps": ("bps", "data_rate", 1e9, 0.0),
    "pf": ("F", "capacitance", 1e-12, 0.0),
    "nf": ("F", "capacitance", 1e-9, 0.0),
    "uf": ("F", "capacitance", 1e-6, 0.0),
    "ph": ("H", "inductance", 1e-12, 0.0),
    "nh": ("H", "inductance", 1e-9, 0.0),
    "uh": ("H", "inductance", 1e-6, 0.0),
    "ns": ("s", "time", 1e-9, 0.0),
    "us": ("s", "time", 1e-6, 0.0),
    "ms": ("s", "time", 1e-3, 0.0),
    "ps": ("s", "time", 1e-12, 0.0),
    "pc": ("C", "charge", 1e-12, 0.0),
    "nc": ("C", "charge", 1e-9, 0.0),
    "uc": ("C", "charge", 1e-6, 0.0),
    "degc": ("C", "temperature", 1.0, 0.0),
    "degc/w": ("C_per_W", "thermal_resistance", 1.0, 0.0),
    "ppm/degc": ("ppm_per_C", "tcr", 1.0, 0.0),
}

_NUMBER_RE = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_QUANTITY_RE = re.compile(rf"^\s*(?P<num>{_NUMBER_RE})\s*(?P<unit>[^\s\d]+)?\s*$")
_RKM_RESISTANCE_RE = re.compile(r"^\s*(?P<lead>\d+)(?P<sep>[RkKmM])(?P<frac>\d+)\s*$")

_RANGE_SEP_RE = re.compile(
    r"\s*(?:~|\.\.|\bto\b|[\u2013\u2014]|(?<=[0-9°a-zA-ZΩω%])\s+-\s+|(?<=[0-9°a-zA-ZΩω%])-(?=[+-]?\d))\s*",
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


def _lookup_unit(raw_unit: str) -> tuple[str, str, float, float]:
    unit = raw_unit.strip()
    if unit in _UNIT_MAP:
        return _UNIT_MAP[unit]
    low = unit.lower()
    if low in _CASE_INSENSITIVE_UNITS:
        return _CASE_INSENSITIVE_UNITS[low]
    raise UnitParseError(f"Unknown or unsupported SI unit: {raw_unit!r}")


def parse_quantity(text: str, *, default_unit: str | None = None) -> ParsedQuantity:
    """Parse an EE quantity string (e.g., ``'10 µF'``, ``'4.7 mΩ'``, ``'4R7'``) to SI."""
    normalized = normalize_unit_text(text)
    if not normalized:
        raise UnitParseError("Empty quantity string")

    # Handle compact RKM resistor notation (e.g., 4R7 -> 4.7 ohm, 10k2 -> 10.2 kohm)
    rkm = _RKM_RESISTANCE_RE.match(normalized)
    if rkm:
        lead = rkm.group("lead")
        sep = rkm.group("sep")
        frac = rkm.group("frac")
        raw_num = float(f"{lead}.{frac}")
        scale = 1.0 if sep == "R" else (1e3 if sep in ("k", "K") else 1e6)
        return ParsedQuantity(value=raw_num * scale, unit="ohm", dimension="resistance")

    match = _QUANTITY_RE.match(normalized)
    if not match:
        raise UnitParseError(f"Cannot parse quantity: {text!r}")

    raw_val = float(match.group("num"))
    if not math.isfinite(raw_val):
        raise UnitParseError(f"Non-finite quantity value: {text!r}")

    raw_unit = match.group("unit") or default_unit
    if raw_unit is None:
        return ParsedQuantity(value=raw_val, unit="", dimension="dimensionless")

    canonical_unit, dimension, scale, offset = _lookup_unit(raw_unit)
    si_val = raw_val * scale + offset
    if not math.isfinite(si_val):
        raise UnitParseError(f"Non-finite converted quantity: {text!r}")
    return ParsedQuantity(value=si_val, unit=canonical_unit, dimension=dimension)


def parse_range(text: str) -> ParsedRange:
    """Parse range strings such as ``'-40°C ~ 85°C'`` or ``'-40 to 125 °C'`` into SI."""
    normalized = normalize_unit_text(text)
    if not normalized:
        raise UnitParseError("Empty range string")

    parts = [p.strip() for p in _RANGE_SEP_RE.split(normalized, maxsplit=1) if p.strip()]
    if len(parts) != 2:
        raise UnitParseError(f"Cannot parse range (expected two bounds): {text!r}")

    left_raw, right_raw = parts
    # Parse right side first so its unit can propagate to a unitless left side.
    right = parse_quantity(right_raw)
    if not right.unit:
        left = parse_quantity(left_raw)
        if left.unit:
            right = ParsedQuantity(
                value=right.value,
                unit=left.unit,
                dimension=left.dimension,
            )
    else:
        left_match = _QUANTITY_RE.match(left_raw)
        if left_match and not left_match.group("unit"):
            # Extract original right unit so e.g. "-40 to 125 K" or "1.8 to 3.3 mV" works.
            right_match = _QUANTITY_RE.match(right_raw)
            right_orig_unit = right_match.group("unit") if right_match else right.unit
            left = parse_quantity(left_raw, default_unit=right_orig_unit)
        else:
            left = parse_quantity(left_raw)

    if left.dimension != right.dimension:
        raise UnitParseError(
            f"Mismatched range dimensions: {left.dimension!r} vs {right.dimension!r} in {text!r}"
        )
    if left.value >= right.value:
        raise UnitParseError(
            f"Range minimum ({left.value}) must be less than maximum ({right.value}) in {text!r}"
        )
    return ParsedRange(
        min_value=left.value,
        max_value=right.value,
        unit=right.unit,
        dimension=right.dimension,
    )


def normalize_conditions(conditions: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize a condition mapping to sorted keys with SI-normalized scalar values."""
    if not conditions:
        return {}
    out: dict[str, Any] = {}
    for key in sorted(conditions):
        norm_key = str(key).strip().lower()
        val = conditions[key]
        if isinstance(val, str):
            try:
                pq = parse_quantity(val)
            except UnitParseError:
                out[norm_key] = val.strip()
            else:
                out[norm_key] = pq.value
        elif isinstance(val, bool):
            out[norm_key] = val
        elif isinstance(val, (int, float)):
            fval = float(val)
            if not math.isfinite(fval):
                raise UnitParseError(f"Non-finite condition value for {norm_key!r}: {val!r}")
            out[norm_key] = fval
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
    "mps": "monolithic_power_systems",
    "monolithic power systems": "monolithic_power_systems",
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
}

_CORP_SUFFIX_RE = re.compile(
    r"\b(?:inc|incorporated|corp|corporation|co|company|ltd|limited|llc|gmbh|ag|sa|nv|plc|"
    r"electronics|electric|semiconductor|semiconductors|technologies|technology|"
    r"systems|america|americas|usa|group|holdings)\b\.?",
    re.IGNORECASE,
)


def canonicalize_manufacturer(name: str) -> str:
    """Canonicalize manufacturer names/aliases to deterministic snake_case IDs."""
    cleaned = " ".join(name.strip().replace(",", " ").replace(".", " ").split()).lower()
    if not cleaned:
        return "unknown"

    if cleaned in _MANUFACTURER_ALIASES:
        return _MANUFACTURER_ALIASES[cleaned]

    stripped = " ".join(_CORP_SUFFIX_RE.sub("", cleaned).split())
    if stripped in _MANUFACTURER_ALIASES:
        return _MANUFACTURER_ALIASES[stripped]

    # Fallback: check full stripped slug or keep sanitized snake_case of original (sans corp).
    target = stripped or cleaned
    slug = re.sub(r"[^a-z0-9]+", "_", target).strip("_")
    return slug or "unknown"


def normalize_mpn(mpn: str) -> str:
    """Normalize MPN for canonical matching (uppercase, trimmed, collapsed whitespace)."""
    return "".join(mpn.strip().upper().split())
