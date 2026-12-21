"""Deterministic PDF text normalization, CMap corruption detection, and quote verification.

Implements the Spike S2 canonical normalization algorithm and CORRUPTED_PDF_CMAP guard
specified in docs/SPEC.md §5.3 and spikes/s2_silicon_truth/REPORT.md §3.
"""

from __future__ import annotations

import math
import re
import unicodedata
from enum import StrEnum

from pydantic import Field

from epf.core.models import EpfModel, SpecClaim, ValueType
from epf.core.units import UnitParseError, parse_quantity

CORRUPTED_PDF_CMAP_FLAG = "CORRUPTED_PDF_CMAP"

# Zero-width characters and soft hyphens stripped prior to wrap repair and translation.
ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff\u00ad]")

# Repair wrapped slashes and hyphenated line breaks before collapsing whitespace.
SLASH_WRAP_RE = re.compile(r"/\s*\n\s*")
HYPHEN_WRAP_RE = re.compile(r"(?<=[A-Za-z0-9/])-\s*\n\s*(?=[A-Za-z0-9])")
WORD_HYPHEN_WRAP_RE = re.compile(r"(?<=[A-Za-z])-\s*\n\s*(?=[a-z])")
WS_RE = re.compile(r"\s+")

# Control bytes U+0000..U+001F excluding tab (\x09), LF (\x0a), CR (\x0d).
# Covers U+0001..U+001D missing-ToUnicode CMap bytes observed in Spike S2.
CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
CID_ARTIFACT_RE = re.compile(r"\(cid:\d+\)")

# Explicit EE glyph normalization table applied before and after NFKC folding.
CHAR_MAP: dict[int, str] = str.maketrans(
    {
        # Micro / Mu variants -> 'u'
        "\u00b5": "u",  # MICRO SIGN
        "\u03bc": "u",  # GREEK SMALL LETTER MU
        "\uf06d": "u",  # Windows Symbol font PUA mu
        # Ohm / Omega variants -> 'ohm'
        "\u03a9": "ohm",  # GREEK CAPITAL LETTER OMEGA
        "\u2126": "ohm",  # OHM SIGN
        "\u03c9": "ohm",  # GREEK SMALL LETTER OMEGA
        "\uf057": "ohm",  # Windows Symbol font PUA Omega
        # Comparison & multiplication symbols -> ASCII equivalents
        "\uf0a3": "<=",  # Windows Symbol font PUA less-than-or-equal
        "\uf0b3": ">=",  # Windows Symbol font PUA greater-than-or-equal
        "\uf0b4": "x",  # Windows Symbol font PUA multiply
        "\uf02d": "-",  # Windows Symbol font PUA minus
        "\u2264": "<=",  # LESS-THAN OR EQUAL TO
        "\u2265": ">=",  # GREATER-THAN OR EQUAL TO
        "\u00d7": "x",  # MULTIPLICATION SIGN
        # Degree & Celsius variants -> 'deg' / 'degC'
        "\u00b0": "deg",  # DEGREE SIGN
        "\uf0b0": "deg",  # Windows Symbol font PUA degree
        "\u2103": "degC",  # DEGREE CELSIUS ligature
        # Plus-minus variants -> '+-'
        "\u00b1": "+-",  # PLUS-MINUS SIGN
        "\uf0b1": "+-",  # Windows Symbol font PUA plus-minus
        # Frequency f-with-hook -> 'f'
        "\u0192": "f",  # LATIN SMALL LETTER F WITH HOOK
        # Dash and minus variants -> ASCII '-'
        "\u2010": "-",  # HYPHEN
        "\u2011": "-",  # NON-BREAKING HYPHEN
        "\u2012": "-",  # FIGURE DASH
        "\u2013": "-",  # EN DASH
        "\u2014": "-",  # EM DASH
        "\u2015": "-",  # HORIZONTAL BAR
        "\u2212": "-",  # MINUS SIGN
        # Common typographic ligatures (also folded by NFKC)
        "\ufb00": "ff",  # LATIN SMALL LIGATURE FF
        "\ufb01": "fi",  # LATIN SMALL LIGATURE FI
        "\ufb02": "fl",  # LATIN SMALL LIGATURE FL
        "\ufb03": "ffi",  # LATIN SMALL LIGATURE FFI
        "\ufb04": "ffl",  # LATIN SMALL LIGATURE FFL
        # Curly quotes -> ASCII quotes
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        # Non-breaking & thin spaces -> ASCII space
        "\u00a0": " ",
        "\u2009": " ",
        "\u202f": " ",
    }
)


class QuoteMatchMode(StrEnum):
    """Deterministic quote-verification outcome mode."""

    EXACT = "exact"
    NORMALIZED = "normalized"
    CORRUPTED_CMAP = "corrupted_cmap"
    NOT_FOUND = "not_found"


class CorruptedCmapReport(EpfModel):
    """Diagnostic report for PDF pages with missing/broken ToUnicode CMap glyphs."""

    has_corrupted_cmap: bool = False
    flag: str | None = None
    control_char_count: int = 0
    cid_artifact_count: int = 0
    sample_codepoints: list[str] = Field(default_factory=list)
    sample_cid_tokens: list[str] = Field(default_factory=list)
    warning: str | None = None


class QuoteMatchResult(EpfModel):
    """Result of deterministic quote verification against a single PDF page."""

    matched: bool
    mode: QuoteMatchMode
    normalized_quote: str
    matched_span: tuple[int, int] | None = None
    corrupted_cmap: bool = False
    warning: str | None = None
    enrich_hint: str | None = None


def _normalize_preserve_case(text: str, *, join_word_hyphens: bool = False) -> str:
    # 1. Strip zero-width characters and soft hyphens.
    cleaned = ZERO_WIDTH_RE.sub("", text)
    # 2. Normalize line endings and repair line wraps before collapsing newlines.
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = SLASH_WRAP_RE.sub("/", cleaned)
    if join_word_hyphens:
        cleaned = WORD_HYPHEN_WRAP_RE.sub("", cleaned)
    cleaned = HYPHEN_WRAP_RE.sub("-", cleaned)
    # 3. Apply explicit EE glyph translation before NFKC.
    cleaned = cleaned.translate(CHAR_MAP)
    # 4. NFKC compatibility folding (ligatures, superscripts, fullwidth glyphs).
    cleaned = unicodedata.normalize("NFKC", cleaned)
    # 5. Re-apply EE glyph map for any characters revealed by NFKC.
    cleaned = cleaned.translate(CHAR_MAP)
    # 6. Collapse whitespace while preserving SI prefix case (e.g. m vs M).
    return WS_RE.sub(" ", cleaned).strip()


def _normalize_core(text: str, *, join_word_hyphens: bool = False) -> str:
    return _normalize_preserve_case(text, join_word_hyphens=join_word_hyphens).lower()


def normalize_for_quote_match(text: str) -> str:
    """Apply canonical Spike S2 normalization for deterministic quote matching & indexing."""
    return _normalize_core(text, join_word_hyphens=False)


_ALNUM_TOKEN_RE = re.compile(r"[a-z0-9]+")
_RKM_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+[rRkKmM]\d+)(?![A-Za-z0-9])")
_QUOTE_NUM_UNIT_RE = re.compile(
    r"(?:(?<![A-Za-z0-9.)])(?P<sign>\+-|[+-])|(?<![A-Za-z0-9.]))"
    r"(?P<num>\d+(?:\.\d+)?|\.\d+)(?P<exp>[eE][+-]?\d+)?"
    r"(?:(?:[ \t]+|-(?=[A-Za-z%]))?(?P<unit>[A-Za-z%]+(?:/[A-Za-z]+)?)(?![A-Za-z0-9])"
    r"|(?![A-Za-z0-9]))"
)

_DEFAULT_BARE_SCALES: tuple[float, ...] = (1e-3, 1.0, 1e3, 1e6)
_UNIT_ALLOWED_BARE_SCALES: dict[str, tuple[float, ...]] = {
    "ohm": (1e-3, 1.0, 1e3, 1e6),
    "F": (1e-12, 1e-9, 1e-6, 1e-3, 1.0),
    "H": (1e-9, 1e-6, 1e-3, 1.0),
    "V": (1e-6, 1e-3, 1.0, 1e3),
    "A": (1e-9, 1e-6, 1e-3, 1.0),
    "W": (1e-6, 1e-3, 1.0, 1e3),
    "Hz": (1.0, 1e3, 1e6, 1e9),
    "bps": (1.0, 1e3, 1e6, 1e9),
    "m": (1e-6, 1e-3, 1e-2, 1.0),
    "s": (1e-12, 1e-9, 1e-6, 1e-3, 1.0),
    "C": (1.0,),
    "C_per_W": (1.0,),
    "ppm_per_C": (1.0,),
    "pct": (1.0, 1e-2),
    "ppm": (1.0,),
    "dB": (1.0,),
    "dBm": (1.0,),
}
# Plausible SI value bounds used strictly to constrain unitless bare-number table-row scaling
# (FU-010). Explicit unit-qualified matches bypass these bounds.
_ATTR_PLAUSIBLE_RANGES: dict[str, tuple[float, float]] = {
    "rds_on_ohm": (1e-4, 1e3),
    "resistance_ohm": (1e-4, 1e10),
    "esr_ohm": (1e-5, 1e3),
    "dcr_ohm": (1e-5, 1e4),
    "impedance_ohm": (1e-2, 1e6),
    "capacitance_f": (1e-14, 1e2),
    "capacitance_eff_f": (1e-14, 1e2),
    "capacitance_j_f": (1e-15, 1e-5),
    "c_iss_f": (1e-14, 1e-4),
    "load_cap_f": (1e-13, 1e-8),
    "inductance_h": (1e-10, 10.0),
    "i_sat_a": (1e-4, 1e3),
    "i_rms_a": (1e-4, 1e3),
    "i_q_a": (1e-11, 1.0),
    "i_sleep_a": (1e-11, 1.0),
    "i_active_a": (1e-9, 1e2),
    "i_b_a": (1e-15, 1e-2),
    "i_d_cont_a": (1e-4, 1e3),
    "i_out_max_a": (1e-4, 1e3),
    "i_f_max_a": (1e-4, 1e3),
    "v_os_v": (1e-9, 1.0),
    "v_dropout_v": (1e-4, 10.0),
    "v_f_v": (1e-2, 20.0),
    "v_gs_th_v": (0.05, 20.0),
    "v_gs_max_v": (0.5, 100.0),
    "v_ds_max_v": (1.0, 1e4),
    "v_in_min_v": (0.1, 1e3),
    "v_in_max_v": (0.5, 1e4),
    "v_out_min_v": (0.05, 1e3),
    "v_out_max_v": (0.1, 1e4),
    "v_rwm_v": (0.1, 1e3),
    "v_br_v": (0.5, 1e4),
    "v_clamp_v": (0.5, 2e4),
    "max_height_m": (1e-5, 0.2),
    "length_m": (1e-5, 1.0),
    "width_m": (1e-5, 1.0),
    "pitch_m": (1e-5, 0.1),
    "pkg_ball_pitch_m": (1e-5, 0.01),
    "mated_height_m": (1e-4, 0.5),
    "temp_min_c": (-273.15, 150.0),
    "temp_max_c": (-55.0, 500.0),
    "operating_temp_c": (-273.15, 500.0),
    "r_theta_ja_c_per_w": (0.1, 2000.0),
    "tolerance_pct": (1e-4, 100.0),
    "freq_hz": (1.0, 1e11),
    "f_sw_hz": (10.0, 1e9),
    "gbw_hz": (1.0, 1e11),
    "srf_hz": (1e3, 1e11),
    "clock_max_hz": (1e3, 1e11),
}
_SIGNED_RANGE_UNITS: frozenset[str] = frozenset({"C"})
_UNIT_CONTEXT_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9.])[A-Za-z%]+(?:/[A-Za-z]+)?(?![A-Za-z0-9])")
_PRECEDED_BY_NUMBER_RE = re.compile(r"\d(?:\.\d+)?(?:[eE][+-]?\d+)?(?:[ \t]+|-)?$")
_UNIT_HEADER_PREFIX_RE = re.compile(r"(?:unit\s*[:=]?|units\s*[:=]?)\s*$", re.IGNORECASE)
_SINGLE_OR_AMBIGUOUS_UNIT_TOKENS: frozenset[str] = frozenset(
    {"in", "a", "s", "m", "v", "f", "h", "w", "c", "g"}
)
_AMBIGUOUS_WORD_UNITS: frozenset[str] = frozenset({"in", "a", "s", "m"})
_FALLBACK_UNIT_CASE: dict[str, str] = {
    "v": "V",
    "nv": "nV",
    "uv": "uV",
    "mv": "mV",
    "kv": "kV",
    "vdc": "V",
    "vac": "V",
    "vrms": "V",
    "a": "A",
    "na": "nA",
    "ua": "uA",
    "ma": "mA",
    "w": "W",
    "uw": "uW",
    "mw": "mW",
    "kw": "kW",
    "f": "F",
    "h": "H",
    "c": "C",
    "c/w": "C/W",
    "k/w": "K/W",
    "ppm/c": "ppm/C",
    "ppm/k": "ppm/K",
    "gohm": "Gohm",
    "mbps": "Mbps",
    "mhz": "MHz",
}
_KNOWN_SI_CANONICAL_UNITS: frozenset[str] = frozenset(
    {
        "ohm",
        "F",
        "H",
        "V",
        "A",
        "W",
        "Hz",
        "bps",
        "m",
        "C",
        "C_per_W",
        "ppm_per_C",
        "pct",
        "ppm",
        "dB",
        "dBm",
        "s",
    }
)


def _try_parse_unit_quantity(num_str: str, unit_str: str) -> tuple[float, str] | None:
    try:
        parsed = parse_quantity(f"{num_str} {unit_str}")
        return (parsed.value, parsed.unit)
    except UnitParseError:
        pass
    mapped = _FALLBACK_UNIT_CASE.get(unit_str.lower())
    if mapped is not None and mapped != unit_str:
        try:
            parsed = parse_quantity(f"{num_str} {mapped}")
            return (parsed.value, parsed.unit)
        except UnitParseError:
            pass
    return None


def _extract_quote_quantities(
    quote: str,
    *,
    claim_unit: str,
) -> tuple[list[tuple[float, str]], list[float]]:
    """Extract SI-unit-qualified quantities and bare numeric tokens from ``quote``."""
    text = _normalize_preserve_case(quote)
    si_quantities: list[tuple[float, str]] = []
    bare_numbers: list[float] = []

    for rkm_match in _RKM_TOKEN_RE.finditer(text):
        try:
            parsed = parse_quantity(rkm_match.group(1))
        except UnitParseError:
            continue
        si_quantities.append((parsed.value, parsed.unit))

    for match in _QUOTE_NUM_UNIT_RE.finditer(text):
        sign = match.group("sign") or ""
        num_core = match.group("num") + (match.group("exp") or "")
        unit_str = match.group("unit")

        signs = ["+", "-"] if sign == "+-" else [sign]
        for sgn in signs:
            signed_num_str = f"{sgn}{num_core}"
            try:
                raw_val = float(signed_num_str)
            except ValueError:
                continue
            if not math.isfinite(raw_val):
                continue

            if unit_str:
                parsed_pair = _try_parse_unit_quantity(signed_num_str, unit_str)
                if parsed_pair is not None:
                    si_quantities.append(parsed_pair)
                    if unit_str in _AMBIGUOUS_WORD_UNITS and parsed_pair[1] != claim_unit:
                        bare_numbers.append(0.0 if raw_val == 0.0 else raw_val)
                    continue
            bare_numbers.append(0.0 if raw_val == 0.0 else raw_val)

    return (si_quantities, bare_numbers)


def _numbers_match(
    target: float,
    candidate: float,
    *,
    rel_tol: float = 0.02,
    abs_tol: float = 1e-18,
) -> bool:
    if target == 0.0:
        return candidate == 0.0
    return abs(target - candidate) <= max(abs_tol, rel_tol * max(abs(target), abs(candidate)))


def _canonicalize_target_value(raw_val: float, raw_unit: str) -> tuple[float, str]:
    unit = raw_unit.strip()
    if not unit or unit in _KNOWN_SI_CANONICAL_UNITS:
        return (0.0 if raw_val == 0.0 else float(raw_val), unit)
    parsed = _try_parse_unit_quantity(str(raw_val), unit)
    if parsed is not None:
        return parsed
    return (0.0 if raw_val == 0.0 else float(raw_val), unit)


def _extract_quote_unit_scales(quote: str, target_unit: str) -> tuple[float, ...]:
    """Detect explicit standalone unit-header context scales matching ``target_unit``."""
    if not target_unit or target_unit not in _KNOWN_SI_CANONICAL_UNITS:
        return ()
    text = _normalize_preserve_case(quote)
    detected: list[float] = []
    for match in _UNIT_CONTEXT_TOKEN_RE.finditer(text):
        token = match.group(0)
        start, end = match.span()
        before = text[:start]
        if _PRECEDED_BY_NUMBER_RE.search(before):
            continue
        is_wrapped = (
            start > 0
            and end < len(text)
            and (
                (text[start - 1] == "(" and text[end] == ")")
                or (text[start - 1] == "[" and text[end] == "]")
            )
        )
        is_header_labeled = bool(
            _UNIT_HEADER_PREFIX_RE.search(before) or (start > 0 and text[start - 1] == "/")
        )
        if token.lower() in _SINGLE_OR_AMBIGUOUS_UNIT_TOKENS and not (
            is_wrapped or is_header_labeled
        ):
            continue
        parsed = _try_parse_unit_quantity("1", token)
        if parsed is None:
            continue
        scale, base_unit = parsed
        if (
            base_unit == target_unit
            and math.isfinite(scale)
            and scale > 0.0
            and not any(
                math.isclose(scale, existing, rel_tol=1e-9, abs_tol=0.0) for existing in detected
            )
        ):
            detected.append(scale)
    return tuple(detected)


def _within_plausible_range(
    target_val: float,
    target_unit: str,
    attr_key: str | None,
) -> bool:
    if not attr_key:
        return True
    bounds = _ATTR_PLAUSIBLE_RANGES.get(attr_key.strip().lower())
    if bounds is None:
        return True
    lo, hi = bounds
    probe = target_val if target_unit in _SIGNED_RANGE_UNITS else abs(target_val)
    return lo <= probe <= hi


def _quote_binds_number(
    target_val: float,
    target_unit: str,
    si_quantities: list[tuple[float, str]],
    bare_numbers: list[float],
    *,
    rel_tol: float = 0.02,
    abs_tol: float = 1e-18,
    attr_key: str | None = None,
    quote_context_scales: tuple[float, ...] = (),
) -> bool:
    # 1. Check unit-qualified SI quantities extracted from the quote (no plausible-range clamp).
    for q_val, q_unit in si_quantities:
        unit_compatible = (
            not target_unit or target_unit not in _KNOWN_SI_CANONICAL_UNITS or q_unit == target_unit
        )
        if unit_compatible and _numbers_match(target_val, q_val, rel_tol=rel_tol, abs_tol=abs_tol):
            return True

    # 2. Check bare numeric tokens constrained by explicit table/quote unit context and
    #    attribute plausible ranges (FU-010).
    if quote_context_scales:
        scales = quote_context_scales
    else:
        scales = _UNIT_ALLOWED_BARE_SCALES.get(target_unit, _DEFAULT_BARE_SCALES)

    for bare in bare_numbers:
        if target_val == 0.0:
            if bare == 0.0:
                return True
            continue
        if not _within_plausible_range(target_val, target_unit, attr_key):
            return False
        for scale in scales:
            if _numbers_match(target_val, bare * scale, rel_tol=rel_tol, abs_tol=abs_tol):
                return True
    return False


def _enum_in_quote(value: str, norm_quote: str) -> bool:
    norm_val = normalize_for_quote_match(value)
    if not norm_val:
        return False
    if norm_val in norm_quote:
        return True
    if "_" in norm_val:
        return norm_val.replace("_", " ") in norm_quote or norm_val.replace("_", "-") in norm_quote
    return False


def validate_quote_for_claim(claim: SpecClaim, quote: str) -> tuple[bool, str | None]:
    """Verify quote substance (>=8 non-ws chars, >=2 alnum tokens) and claimed-value binding."""
    norm_quote = normalize_for_quote_match(quote)
    non_ws_len = sum(1 for ch in norm_quote if not ch.isspace())
    alnum_tokens = _ALNUM_TOKEN_RE.findall(norm_quote)
    if non_ws_len < 8 or len(alnum_tokens) < 2:
        return (
            False,
            (
                "QUOTE_VALUE_MISMATCH: verbatim quote lacks substance "
                f"(got {non_ws_len} non-whitespace chars and {len(alnum_tokens)} alphanumeric "
                "token(s); requires >= 8 non-whitespace chars and >= 2 alphanumeric tokens)."
            ),
        )

    val_json = claim.value_json
    if claim.value_type == ValueType.SCALAR:
        raw_val = float(val_json["value"])
        raw_unit = str(val_json.get("unit", ""))
        target_val, target_unit = _canonicalize_target_value(raw_val, raw_unit)
        si_quantities, bare_numbers = _extract_quote_quantities(quote, claim_unit=target_unit)
        context_scales = _extract_quote_unit_scales(quote, target_unit)
        if not _quote_binds_number(
            target_val,
            target_unit,
            si_quantities,
            bare_numbers,
            attr_key=claim.attr_key,
            quote_context_scales=context_scales,
        ):
            return (
                False,
                (
                    f"QUOTE_VALUE_MISMATCH: verbatim quote does not bind claimed scalar value "
                    f"{target_val:g} {target_unit}".strip()
                    + f" for {claim.attr_key}."
                ),
            )
        return (True, None)

    if claim.value_type == ValueType.RANGE:
        raw_unit = str(val_json.get("unit", ""))
        bounds: list[tuple[str, float, str]] = []
        for bound_name in ("min", "max"):
            raw_bound = val_json.get(bound_name)
            if raw_bound is not None:
                b_val, b_unit = _canonicalize_target_value(float(raw_bound), raw_unit)
                bounds.append((bound_name, b_val, b_unit))
        effective_unit = bounds[0][2] if bounds else raw_unit.strip()
        si_quantities, bare_numbers = _extract_quote_quantities(quote, claim_unit=effective_unit)
        context_scales = _extract_quote_unit_scales(quote, effective_unit)
        for bound_name, b_val, b_unit in bounds:
            if not _quote_binds_number(
                b_val,
                b_unit,
                si_quantities,
                bare_numbers,
                attr_key=claim.attr_key,
                quote_context_scales=context_scales,
            ):
                return (
                    False,
                    (
                        f"QUOTE_VALUE_MISMATCH: verbatim quote does not bind range {bound_name} "
                        f"bound {b_val:g} {b_unit}".strip()
                        + f" for {claim.attr_key}."
                    ),
                )
        return (True, None)

    if claim.value_type == ValueType.ENUM:
        enum_val = str(val_json["value"])
        if not _enum_in_quote(enum_val, norm_quote):
            return (
                False,
                (
                    f"QUOTE_VALUE_MISMATCH: verbatim quote does not contain enum value "
                    f"{enum_val!r} for {claim.attr_key}."
                ),
            )
        return (True, None)

    if claim.value_type == ValueType.LIST:
        raw_items = val_json["values"] if "values" in val_json else val_json.get("value", [])
        if not isinstance(raw_items, list) or not raw_items:
            return (
                False,
                f"QUOTE_VALUE_MISMATCH: list claim for {claim.attr_key} has no items to bind.",
            )
        si_quantities, bare_numbers = _extract_quote_quantities(quote, claim_unit="")
        matched_any = False
        for item in raw_items:
            if isinstance(item, str) and _enum_in_quote(item, norm_quote):
                matched_any = True
                break
            if (
                isinstance(item, (int, float))
                and not isinstance(item, bool)
                and _quote_binds_number(float(item), "", si_quantities, bare_numbers)
            ):
                matched_any = True
                break
        if not matched_any:
            return (
                False,
                (
                    f"QUOTE_VALUE_MISMATCH: verbatim quote does not match any item in list "
                    f"for {claim.attr_key}."
                ),
            )
        return (True, None)

    return (True, None)


def detect_corrupted_cmap(raw_text: str) -> CorruptedCmapReport:
    """Detect ASCII control bytes (U+0001..U+001D, excl. whitespace) and ``(cid:N)`` artifacts."""
    ctrl_matches = CONTROL_CHAR_RE.findall(raw_text)
    cid_matches = CID_ARTIFACT_RE.findall(raw_text)

    if not ctrl_matches and not cid_matches:
        return CorruptedCmapReport(has_corrupted_cmap=False)

    unique_codepoints = sorted({f"U+{ord(ch):04X}" for ch in ctrl_matches})[:10]
    unique_cids = sorted(set(cid_matches))[:10]

    details: list[str] = []
    if ctrl_matches:
        details.append(f"{len(ctrl_matches)} control byte(s) ({', '.join(unique_codepoints)})")
    if cid_matches:
        details.append(f"{len(cid_matches)} CID token(s) ({', '.join(unique_cids)})")

    warning = (
        f"{CORRUPTED_PDF_CMAP_FLAG}: detected {' and '.join(details)}; "
        "verify affected specs visually via `epf datasheet slice --dpi 200`."
    )
    return CorruptedCmapReport(
        has_corrupted_cmap=True,
        flag=CORRUPTED_PDF_CMAP_FLAG,
        control_char_count=len(ctrl_matches),
        cid_artifact_count=len(cid_matches),
        sample_codepoints=unique_codepoints,
        sample_cid_tokens=unique_cids,
        warning=warning,
    )


def verify_quote_on_page(quote: str, page_raw_text: str) -> QuoteMatchResult:
    """Deterministically verify that ``quote`` appears on ``page_raw_text``."""
    cmap = detect_corrupted_cmap(page_raw_text)
    norm_quote = normalize_for_quote_match(quote)
    if not quote.strip() or not norm_quote:
        return QuoteMatchResult(
            matched=False,
            mode=QuoteMatchMode.NOT_FOUND,
            normalized_quote="",
            corrupted_cmap=cmap.has_corrupted_cmap,
            warning="Verbatim quote must not be empty.",
        )

    # 1. Exact substring match in raw page text.
    exact_idx = page_raw_text.find(quote)
    if exact_idx != -1:
        return QuoteMatchResult(
            matched=True,
            mode=QuoteMatchMode.EXACT,
            normalized_quote=norm_quote,
            matched_span=(exact_idx, exact_idx + len(quote)),
            corrupted_cmap=cmap.has_corrupted_cmap,
            warning=cmap.warning,
            enrich_hint=(
                "Page contains CORRUPTED_PDF_CMAP glyphs; render PNG crop with "
                "`epf datasheet slice --dpi 200` to visually confirm."
                if cmap.has_corrupted_cmap
                else None
            ),
        )

    # 2. Canonical normalized substring match.
    norm_page = normalize_for_quote_match(page_raw_text)
    norm_idx = norm_page.find(norm_quote)
    if norm_idx != -1:
        return QuoteMatchResult(
            matched=True,
            mode=QuoteMatchMode.NORMALIZED,
            normalized_quote=norm_quote,
            matched_span=(norm_idx, norm_idx + len(norm_quote)),
            corrupted_cmap=cmap.has_corrupted_cmap,
            warning=cmap.warning,
            enrich_hint=(
                "Page contains CORRUPTED_PDF_CMAP glyphs; render PNG crop with "
                "`epf datasheet slice --dpi 200` to visually confirm."
                if cmap.has_corrupted_cmap
                else None
            ),
        )

    # 3. Line-break word-hyphenation join fallback (only when an actual -\n break exists).
    if WORD_HYPHEN_WRAP_RE.search(page_raw_text):
        dehyph_page = _normalize_core(page_raw_text, join_word_hyphens=True)
        dehyph_quote = _normalize_core(quote, join_word_hyphens=True)
        didx = dehyph_page.find(dehyph_quote)
        if didx != -1:
            return QuoteMatchResult(
                matched=True,
                mode=QuoteMatchMode.NORMALIZED,
                normalized_quote=dehyph_quote,
                matched_span=(didx, didx + len(dehyph_quote)),
                corrupted_cmap=cmap.has_corrupted_cmap,
                warning=cmap.warning,
                enrich_hint=(
                    "Page contains CORRUPTED_PDF_CMAP glyphs; render PNG crop with "
                    "`epf datasheet slice --dpi 200` to visually confirm."
                    if cmap.has_corrupted_cmap
                    else None
                ),
            )

    # 4. Unmatched: classify corrupted CMap vs clean not_found.
    if cmap.has_corrupted_cmap:
        tokens = [tok for tok in norm_quote.split() if len(tok) >= 3]
        present = sum(1 for tok in tokens if tok in norm_page)
        overlap_note = f" ({present}/{len(tokens)} tokens matched on page)" if tokens else ""
        return QuoteMatchResult(
            matched=False,
            mode=QuoteMatchMode.CORRUPTED_CMAP,
            normalized_quote=norm_quote,
            corrupted_cmap=True,
            warning=(
                f"{CORRUPTED_PDF_CMAP_FLAG}: quote could not be text-verified due to corrupted "
                f"PDF CMap glyphs{overlap_note}."
            ),
            enrich_hint=(
                "Run `epf datasheet slice <mpn> --pages <page> --dpi 200` to inspect a high-DPI "
                "PNG crop and confirm via `epf spec verify`."
            ),
        )

    return QuoteMatchResult(
        matched=False,
        mode=QuoteMatchMode.NOT_FOUND,
        normalized_quote=norm_quote,
        corrupted_cmap=False,
        warning="Verbatim quote not found on cited page after deterministic normalization.",
        enrich_hint=(
            "Run `epf datasheet locate <mpn> <query>` or `epf datasheet slice <mpn> "
            "--pages <page>` to confirm the exact quote and page number."
        ),
    )
