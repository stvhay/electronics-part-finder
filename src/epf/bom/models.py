"""Shared Pydantic v2 schemas, risk-flag enums, attrition math & YAML IO for BOM engine (M5)."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import Field, ValidationError, field_validator, model_validator

from epf.core.models import (
    ConstraintVerdict,
    EpfModel,
    LifecycleStatus,
    OpennessClass,
    PackagingType,
    PcbaTier,
    Scope,
    SourceTier,
    utc_now,
)
from epf.silicon_truth.pinmap_models import PinCompatibilityClass

_I2C_HEX_RE = re.compile(r"^(?:0[xX])?([0-9A-Fa-f]{1,2})[hH]?(?:\s*\([^)]*\))?$")
_I2C_DEC_RE = re.compile(r"^([0-9]{1,3})(?:\s*\([^)]*\))?$")

_URL_SAFE_CHAR = (
    r"(?:(?!,(?:/|~[/\\]|\.\.?[/\\]|[^\s,'\"`<>]*\.epf[/\\]|"
    r"[^\s,'\"`<>]*:[/\\]|[A-Za-z]:[/\\]|\\\\|file:/))"
    r"[^\s'\"`<>|;\[\]\(\)])"
)
_HTTP_URL_RE = re.compile(
    r"https?://"
    r"(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9._~%-]+)"
    r"(?::[0-9]{1,5})?"
    rf"(?:/{_URL_SAFE_CHAR}*)?"
    rf"(?:\?{_URL_SAFE_CHAR}*)?"
    rf"(?:#{_URL_SAFE_CHAR}*)?",
    re.IGNORECASE,
)

# Pattern matching non-POSIX/explicit-scheme private paths (file:/, ~/, ../, UNC, drive, .epf/).
_PRIVATE_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])file:/+[^\s'\"`<>]+|"
    r"(?<![A-Za-z0-9_])~[/\\][^\s'\"`<>]+|"
    r"(?<![A-Za-z0-9._-])\.\.[/\\][^\s'\"`<>]+|"
    r"\\\\[^\s'\"`<>\\]+\\[^\s'\"`<>]+|"
    r"(?<![A-Za-z0-9_])[A-Za-z]:[/\\][^\s'\"`<>]+|"
    r"(?<![A-Za-z0-9_])\.epf[/\\][^\s'\"`<>]+)",
    re.IGNORECASE,
)

_POSIX_START_FORBIDDEN_PREV = frozenset("._/\\-")
_POSIX_UNQUOTED_STOP = frozenset('\r\n\\<>|"`')
_POSIX_BAD_NEXT = frozenset("/\\<>|;\"'`\r\n")
_BENIGN_SHORT_SLASH_PAIRS: frozenset[tuple[str, str]] = frozenset(
    {
        ("i", "o"),
        ("r", "w"),
        ("n", "a"),
        ("a", "d"),
        ("d", "a"),
        ("h", "l"),
        ("p", "n"),
        ("0", "1"),
    }
)
_BENIGN_SIGNAL_SLASH_PAIRS: frozenset[tuple[str, str]] = frozenset(
    {
        ("scl", "sda"),
        ("sda", "scl"),
        ("tx", "rx"),
        ("rx", "tx"),
        ("txd", "rxd"),
        ("rxd", "txd"),
        ("mosi", "miso"),
        ("miso", "mosi"),
        ("copi", "cipo"),
        ("cipo", "copi"),
        ("sdi", "sdo"),
        ("sdo", "sdi"),
        ("rts", "cts"),
        ("cts", "rts"),
        ("swdio", "swclk"),
        ("swclk", "swdio"),
        ("jtag", "swd"),
        ("swd", "jtag"),
        ("i2c", "spi"),
        ("spi", "i2c"),
        ("adc", "dac"),
        ("dac", "adc"),
        ("vdd", "vss"),
        ("vcc", "gnd"),
        ("vdd", "gnd"),
        ("in", "out"),
        ("out", "in"),
        ("rd", "wr"),
        ("wr", "rd"),
        ("oe", "we"),
        ("we", "oe"),
        ("hi", "lo"),
        ("on", "off"),
        ("ac", "dc"),
        ("dc", "ac"),
        ("csi", "dsi"),
        ("dp", "dm"),
        ("dm", "dp"),
        ("tms", "tck"),
        ("tdi", "tdo"),
    }
)
_PROSE_CONJUNCTIONS: frozenset[str] = frozenset({"and", "or", "with", "via", "plus", "vs"})
_ABBREV_END_PUNCT = frozenset(",;:)]}>!?")
_SENTENCE_PERIOD_FOLLOW = frozenset(",;:)]}>'\"!?")
_OPEN_QUOTE_PREV = frozenset(",;:([{<=")


def _token_ends_cleanly(text: str, q: int) -> bool:
    n = len(text)
    if q >= n or text[q].isspace() or text[q] in _ABBREV_END_PUNCT:
        return True
    return text[q] == "." and (
        q + 1 >= n or text[q + 1].isspace() or text[q + 1] in _SENTENCE_PERIOD_FOLLOW
    )


def _is_opening_single_quote(text: str, q: int, line_end: int) -> bool:
    return (
        q + 1 < line_end
        and not text[q + 1].isspace()
        and (q == 0 or text[q - 1].isspace() or text[q - 1] in _OPEN_QUOTE_PREV)
    )


def _is_closing_single_quote(text: str, q: int, line_end: int) -> bool:
    if q == 0 or text[q - 1].isspace() or text[q - 1] in _OPEN_QUOTE_PREV:
        return False
    return (
        q + 1 >= line_end
        or text[q + 1].isspace()
        or text[q + 1] in _ABBREV_END_PUNCT
        or text[q + 1] == "."
    )


def _is_inline_prose_slash_pair(
    text: str, seg_start: int, slash_idx: int, after_slash: int, *, has_space: bool
) -> bool:
    """Detect benign EE slash notations (I/O, I/O-enabled, SCL/SDA, TX/RX) in prose."""
    if after_slash != slash_idx + 1 or not has_space:
        return False
    p = slash_idx - 1
    while p >= seg_start and text[p].isalnum():
        p -= 1
    left_tok = text[p + 1 : slash_idx]
    if not left_tok or p < seg_start or not text[p].isspace():
        return False

    n = len(text)
    q = after_slash
    while q < n and text[q].isalnum():
        q += 1
    right_tok = text[after_slash:q]
    if not right_tok:
        return False

    pair_lower = (left_tok.lower(), right_tok.lower())
    is_known_short = (
        len(left_tok) == 1 and len(right_tok) == 1 and pair_lower in _BENIGN_SHORT_SLASH_PAIRS
    )
    is_known_signal = (
        left_tok.isupper() and right_tok.isupper() and pair_lower in _BENIGN_SIGNAL_SLASH_PAIRS
    )

    if is_known_short or is_known_signal:
        if _token_ends_cleanly(text, q):
            return True
        if q < n and text[q] == "-":
            r = q + 1
            while r < n and (text[r].isalnum() or text[r] == "-"):
                r += 1
            return r > q + 1 and _token_ends_cleanly(text, r)
        return False

    if (
        2 <= len(left_tok) <= 5
        and 2 <= len(right_tok) <= 5
        and left_tok.isupper()
        and right_tok.isupper()
        and _token_ends_cleanly(text, q)
    ):
        w_end = p
        while w_end >= seg_start and text[w_end].isspace():
            w_end -= 1
        w_start = w_end
        while w_start >= seg_start and text[w_start].isalpha():
            w_start -= 1
        prev_word = text[w_start + 1 : w_end + 1].lower()
        return prev_word in _PROSE_CONJUNCTIONS

    return False


def _has_embedded_posix_path(text: str) -> bool:
    """Linear-time O(N) detector for embedded POSIX absolute paths."""
    n = len(text)
    i = 0
    cached_line_end = -1
    cached_next_slash = -2
    cached_next_quote = -2
    cached_close_end = -1
    cached_close_result = -1
    while i < n:
        i = text.find("/", i)
        if i == -1:
            return False

        run_start = i
        while i + 1 < n and text[i + 1] == "/":
            i += 1
        run_len = i - run_start + 1

        # Skip URL schemes like ftp://, ssh://, git:// (colon immediately before //).
        if run_len >= 2 and run_start > 0 and text[run_start - 1] == ":":
            i += 1
            continue
        if i + 1 >= n or text[i + 1].isspace() or text[i + 1] in _POSIX_BAD_NEXT:
            i += 1
            continue
        if run_start > 0 and (
            text[run_start - 1].isalnum() or text[run_start - 1] in _POSIX_START_FORBIDDEN_PREV
        ):
            i += 1
            continue

        opening_quote = (
            text[run_start - 1] if (run_start > 0 and text[run_start - 1] in "'\"`") else None
        )

        j = i + 1
        seen_space = False
        paren_depth = 0
        next_i = n
        while j < n:
            ch = text[j]
            if opening_quote is not None:
                if ch in "\r\n":
                    next_i = j + 1
                    break
                if ch == opening_quote:
                    # Allow embedded/possessive apostrophes inside single-quoted paths.
                    if opening_quote == "'":
                        if j + 1 < n and text[j + 1].isalnum():
                            j += 1
                            continue
                        if j > i + 1 and text[j - 1] in "sS" and j + 1 < n and text[j + 1] == " ":
                            if j + 1 > cached_line_end:
                                nl = text.find("\n", j + 1)
                                cached_line_end = n if nl == -1 else nl
                                cached_next_slash = -2
                                cached_next_quote = -2
                                cached_close_end = -1
                                cached_close_result = -1
                            if cached_next_slash == -2 or (
                                cached_next_slash != -1 and cached_next_slash <= j
                            ):
                                cached_next_slash = text.find("/", j + 1, cached_line_end)
                            if cached_next_quote == -2 or (
                                cached_next_quote != -1 and cached_next_quote <= j
                            ):
                                cached_next_quote = text.find("'", j + 1, cached_line_end)
                            if cached_next_slash > j and cached_next_quote > cached_next_slash:
                                if cached_next_quote > cached_close_end:
                                    q_scan = cached_next_quote
                                    res = -1
                                    while q_scan != -1:
                                        if _is_opening_single_quote(text, q_scan, cached_line_end):
                                            cached_close_end = q_scan
                                            break
                                        if _is_closing_single_quote(text, q_scan, cached_line_end):
                                            res = q_scan
                                            cached_close_end = q_scan
                                            break
                                        q_scan = text.find("'", q_scan + 1, cached_line_end)
                                    else:
                                        cached_close_end = cached_line_end
                                    cached_close_result = res
                                if cached_close_result > cached_next_slash:
                                    j += 1
                                    continue
                    next_i = j + 1
                    break
                if ch == "/":
                    k = j
                    while k + 1 < n and text[k + 1] == "/":
                        k += 1
                    if (
                        j > i + 1
                        and not text[j - 1].isspace()
                        and k + 1 < n
                        and text[k + 1] != opening_quote
                        and not text[k + 1].isspace()
                        and text[k + 1] not in "/\\\r\n"
                    ):
                        return True
                    next_i = k if k > j else j
                    break
            else:
                if ch in _POSIX_UNQUOTED_STOP:
                    next_i = j + 1
                    break
                if ch == " " or ch == "\t":
                    seen_space = True
                if ch == "(":
                    paren_depth += 1
                elif ch == ")":
                    if paren_depth == 0:
                        next_i = j + 1
                        break
                    paren_depth -= 1
                elif ch == "/":
                    if paren_depth > 0:
                        if text[j - 1].isalnum() or (j + 1 < n and text[j + 1].isspace()):
                            j += 1
                            continue
                        next_i = j
                        break
                    k = j
                    while k + 1 < n and text[k + 1] == "/":
                        k += 1
                    if (
                        j > i + 1
                        and not text[j - 1].isspace()
                        and text[j - 1] not in ",;"
                        and not (text[j - 1] == "'" and _is_opening_single_quote(text, j - 1, n))
                        and k + 1 < n
                        and not text[k + 1].isspace()
                        and text[k + 1] not in _POSIX_BAD_NEXT
                    ):
                        if _is_inline_prose_slash_pair(text, i + 1, j, k + 1, has_space=seen_space):
                            j = k + 1
                            continue
                        return True
                    next_i = j
                    break
            j += 1
        else:
            return False
        i = next_i
    return False


def contains_private_path(value: str) -> bool:
    """Return True if ``value`` looks like or embeds a private local filesystem path."""
    if not value:
        return False
    if Path(value.strip()).is_absolute():
        return True
    cleaned = _HTTP_URL_RE.sub(" ", value)
    return bool(_PRIVATE_PATH_RE.search(cleaned)) or _has_embedded_posix_path(cleaned)


def sanitize_private_text(
    value: str | None,
    *,
    replacement: str | None = None,
) -> str | None:
    """Replace ``value`` with ``replacement`` when it contains a private local path."""
    if value is None:
        return None
    if contains_private_path(value):
        return replacement
    return value


class BomSchemaError(ValueError):
    """Raised when a BOM/constraints/import file cannot be read, parsed, or validated."""


class RiskDomain(StrEnum):
    """Risk domains defined in docs/SPEC.md §12.3."""

    SUPPLY = "supply"
    ELECTRICAL = "electrical"
    SILICON_TRUTH = "silicon_truth"
    OPENNESS = "openness"


class RiskSeverity(StrEnum):
    """Severity levels for BOM risk and consistency findings."""

    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


class PcbaProfile(StrEnum):
    """Supported PCBA assembly feeder-fee profiles."""

    NONE = "none"
    JLCPCB = "jlcpcb"


class BomExportFormat(StrEnum):
    """Supported BOM export formats (docs/SPEC.md §12.5 & §13.1)."""

    DIGIKEY = "digikey"
    JLCPCB = "jlcpcb"
    KICAD = "kicad"
    JSON = "json"
    CSV = "csv"


class BomImportFormat(StrEnum):
    """Supported BOM import formats (docs/SPEC.md §12.5 & §13.1)."""

    KICAD = "kicad"
    CSV = "csv"
    JSON = "json"


class RiskFlagCode(StrEnum):
    """All 17 canonical SPEC.md §12.3 risk flags plus 2 Scenario-3 bus consistency flags."""

    # Supply & Lifecycle (6)
    LIFECYCLE_NRND_EOL = "LIFECYCLE_NRND_EOL"
    SINGLE_SOURCE = "SINGLE_SOURCE"
    STOCK_CLIFF = "STOCK_CLIFF"
    MOQ_PENALTY = "MOQ_PENALTY"
    LONG_LEAD_TIME = "LONG_LEAD_TIME"
    STALE_COMMERCIAL_DATA = "STALE_COMMERCIAL_DATA"

    # Electrical & Constraints (4 + 2 Scenario 3)
    UNVERIFIED_SPEC = "UNVERIFIED_SPEC"
    CONSTRAINT_UNKNOWN = "CONSTRAINT_UNKNOWN"
    CONSTRAINT_FAIL = "CONSTRAINT_FAIL"
    SPEC_CONFLICT = "SPEC_CONFLICT"
    I2C_ADDRESS_COLLISION = "I2C_ADDRESS_COLLISION"
    IO_VOLTAGE_DOMAIN_MISMATCH = "IO_VOLTAGE_DOMAIN_MISMATCH"

    # Silicon Truth & ECAD (4)
    UNVERIFIED_PINMAP = "UNVERIFIED_PINMAP"
    SYMBOL_PIN_MISMATCH = "SYMBOL_PIN_MISMATCH"
    ERRATA_UNACKNOWLEDGED = "ERRATA_UNACKNOWLEDGED"
    MISSING_ECAD = "MISSING_ECAD"

    # Openness (3)
    NO_MAINLINE_DRIVER = "NO_MAINLINE_DRIVER"
    NDA_LOCKED_SILICON = "NDA_LOCKED_SILICON"
    UNKNOWN_OPENNESS = "UNKNOWN_OPENNESS"


def normalize_i2c_address(raw: str | int | float) -> str:
    """Normalize a 7-bit I2C address to lowercase hex ``'0x68'``."""
    if isinstance(raw, bool):
        raise BomSchemaError(f"Invalid I2C address: {raw!r}")
    if isinstance(raw, int):
        addr = raw
    elif isinstance(raw, float):
        if math.isfinite(raw) and raw.is_integer():
            addr = int(raw)
        else:
            raise BomSchemaError(f"Invalid I2C address: {raw!r}")
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise BomSchemaError("Empty I2C address.")
        low = text.lower()
        has_hex_hint = "0x" in low or low.endswith("h") or bool(re.search(r"[a-f]", low))
        if has_hex_hint:
            hex_match = _I2C_HEX_RE.match(text)
            if not hex_match:
                raise BomSchemaError(f"Invalid I2C hex address: {raw!r}")
            addr = int(hex_match.group(1), 16)
        else:
            dec_match = _I2C_DEC_RE.match(text)
            if not dec_match:
                raise BomSchemaError(f"Invalid I2C address: {raw!r}")
            addr = int(dec_match.group(1), 10)
    else:
        raise BomSchemaError(f"Invalid I2C address: {raw!r}")
    if not (0x00 <= addr <= 0x7F):
        raise BomSchemaError(f"I2C address {raw!r} (0x{addr:x}) is out of 7-bit range 0x00..0x7f.")
    return f"0x{addr:02x}"


def _normalize_refdes_value(raw: str | Iterable[Any]) -> list[str]:
    if isinstance(raw, str):
        tokens = [tok.strip() for tok in re.split(r"[,\s;]+", raw) if tok.strip()]
    else:
        tokens = [
            part.strip() for item in raw for part in re.split(r"[,\s;]+", str(item)) if part.strip()
        ]
    if not tokens:
        raise ValueError("refdes must contain at least one reference designator")
    seen: set[str] = set()
    dups: set[str] = set()
    for tok in tokens:
        key = tok.upper()
        if key in seen:
            dups.add(tok)
        else:
            seen.add(key)
    if dups:
        raise ValueError(
            f"Duplicate reference designator(s) within line: {', '.join(sorted(dups))}"
        )
    return sorted(tokens)


class AttritionRule(EpfModel):
    """SMT feeder attrition rule keyed by package code substring/prefix patterns."""

    name: str
    package_patterns: list[str] = Field(default_factory=list)
    pct: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    min_extra: int = Field(default=0, ge=0)
    max_extra: int | None = Field(default=None, ge=0)

    @field_validator("package_patterns", mode="after")
    @classmethod
    def _upper_patterns(cls, value: list[str]) -> list[str]:
        return [p.strip().upper() for p in value if p.strip()]


def default_attrition_rules() -> list[AttritionRule]:
    """Return canonical SMT feeder attrition defaults from docs/SPEC.md §12.1."""
    return [
        AttritionRule(
            name="small_smd_passives",
            package_patterns=["01005", "0201", "0402", "0603"],
            pct=Decimal("0.05"),
            min_extra=10,
        ),
        AttritionRule(
            name="medium_smd_passives_discretes",
            package_patterns=[
                "0805",
                "1206",
                "1210",
                "SOT-23",
                "SOT23",
                "SOD-323",
                "SOD323",
                "SOD-123",
                "SOD123",
                "SC-70",
                "SC70",
                "SMA",
                "SMB",
                "DO-214",
                "DO214",
            ],
            pct=Decimal("0.02"),
            min_extra=2,
        ),
        AttritionRule(
            name="default_no_attrition",
            package_patterns=[],
            pct=Decimal("0"),
            min_extra=0,
        ),
    ]


def compute_attrition(
    package_code: str | None,
    base_qty: int,
    rules: Sequence[AttritionRule] | None = None,
) -> int:
    """Compute SMT attrition pieces for ``base_qty`` units of ``package_code``."""
    if base_qty <= 0:
        return 0
    active_rules = list(rules) if rules is not None else default_attrition_rules()
    pkg_upper = (package_code or "").strip().upper()

    selected: AttritionRule | None = None
    fallback: AttritionRule | None = None
    for rule in active_rules:
        if not rule.package_patterns:
            if fallback is None:
                fallback = rule
            continue
        if pkg_upper and any(pat in pkg_upper for pat in rule.package_patterns):
            selected = rule
            break

    chosen = selected if selected is not None else fallback
    if chosen is None:
        return 0
    if chosen.pct == Decimal("0") and chosen.min_extra == 0:
        return 0

    pct_extra = int((Decimal(base_qty) * chosen.pct).to_integral_value(rounding=ROUND_CEILING))
    extra = max(pct_extra, chosen.min_extra)
    if chosen.max_extra is not None:
        extra = min(extra, chosen.max_extra)
    return extra


class PcbaFeeSchedule(EpfModel):
    """Per-line PCBA feeder loading fees (default JLCPCB basic/preferred $0, extended $3)."""

    profile: PcbaProfile = PcbaProfile.JLCPCB
    currency: str = "USD"
    basic_fee: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    preferred_fee: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    extended_fee: Decimal = Field(default=Decimal("3.00"), ge=Decimal("0"))
    none_fee: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))

    def fee_for_tier(self, tier: PcbaTier) -> Decimal:
        if tier == PcbaTier.BASIC:
            return self.basic_fee
        if tier == PcbaTier.PREFERRED:
            return self.preferred_fee
        if tier == PcbaTier.EXTENDED:
            return self.extended_fee
        return self.none_fee


class BomAlternateRef(EpfModel):
    """An explicitly approved alternate MPN attached to a BOM line."""

    mpn: str
    manufacturer: str | None = None
    package_code: str | None = None
    notes: str | None = None


class BomLine(EpfModel):
    """Single canonical line in ``bom.yaml``."""

    refdes: list[str]
    qty_per_board: int = Field(default=0, ge=0)
    mpn: str
    manufacturer: str | None = None
    package_code: str | None = None
    category: str | None = None
    description: str | None = None
    value: str | None = None
    group: str | None = None
    dnp: bool = False
    scope: Scope = Scope.GLOBAL
    approved_alternates: list[BomAlternateRef] = Field(default_factory=list)
    preferred_skus: dict[str, str] = Field(default_factory=dict)
    bus_segment: str | None = None
    i2c_address: str | None = None
    i2c_addresses: list[str] = Field(default_factory=list)
    io_voltage_v: float | None = None
    symbol_path: str | None = None
    acknowledged_errata: list[str] = Field(default_factory=list)
    notes: str | None = None

    @field_validator("refdes", mode="before")
    @classmethod
    def _coerce_refdes(cls, value: Any) -> list[str]:
        if isinstance(value, (str, list, tuple, set)):
            return _normalize_refdes_value(value)
        raise ValueError(f"refdes must be a string or list of strings, got {type(value).__name__}")

    @field_validator("i2c_address", mode="before")
    @classmethod
    def _norm_i2c_addr(cls, value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, str) and not value.strip():
            return None
        return normalize_i2c_address(value)

    @field_validator("i2c_addresses", mode="before")
    @classmethod
    def _norm_i2c_addrs(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            return [normalize_i2c_address(value)]
        if isinstance(value, (list, tuple, set)):
            return [normalize_i2c_address(item) for item in value]
        raise BomSchemaError(f"Invalid I2C address list: {value!r}")

    @field_validator("io_voltage_v", mode="after")
    @classmethod
    def _finite_positive_voltage(cls, value: float | None) -> float | None:
        if value is not None and (not math.isfinite(value) or value <= 0.0):
            raise ValueError("io_voltage_v must be finite and > 0")
        return value

    @model_validator(mode="after")
    def _default_qty(self) -> BomLine:
        if self.qty_per_board == 0:
            self.qty_per_board = len(self.refdes)
        return self

    @property
    def line_id(self) -> str:
        """Deterministic identifier derived from sorted refdes tokens."""
        return ",".join(self.refdes)

    def all_i2c_addresses(self) -> list[str]:
        """Return deduplicated sorted 7-bit hex I2C addresses declared on this line."""
        items: set[str] = set(self.i2c_addresses)
        if self.i2c_address is not None:
            items.add(self.i2c_address)
        return sorted(items)


class BomDocument(EpfModel):
    """Git-committable ``bom.yaml`` document."""

    schema_version: Literal["epf.bom.v1"] = "epf.bom.v1"
    project_name: str = "unnamed-project"
    revision: str = "rev-a"
    currency: str = "USD"
    default_build_quantities: list[int] = Field(default_factory=lambda: [5, 100, 1000, 10000])
    attrition_rules: list[AttritionRule] = Field(default_factory=default_attrition_rules)
    pcba_fees: PcbaFeeSchedule = Field(default_factory=PcbaFeeSchedule)
    lines: list[BomLine] = Field(default_factory=list)

    @field_validator("default_build_quantities", mode="after")
    @classmethod
    def _validate_build_qtys(cls, value: list[int]) -> list[int]:
        if not value:
            raise ValueError("default_build_quantities must not be empty")
        cleaned = sorted({int(q) for q in value})
        if any(q < 1 for q in cleaned):
            raise ValueError("all build quantities must be >= 1")
        return cleaned

    @model_validator(mode="after")
    def _validate_unique_refdes(self) -> BomDocument:
        seen: set[str] = set()
        duplicates: set[str] = set()
        for line in self.lines:
            for ref in line.refdes:
                key = ref.upper()
                if key in seen:
                    duplicates.add(ref)
                else:
                    seen.add(key)
        if duplicates:
            joined = ", ".join(sorted(duplicates))
            raise ValueError(f"Duplicate reference designator(s) across BOM lines: {joined}")
        return self


class BusConstraint(EpfModel):
    """Electrical bus & I/O domain rules for cross-line BOM checks (Scenario 3)."""

    bus_segment: str
    protocol: str = "i2c"
    nominal_voltage_v: float | None = None
    min_voltage_v: float | None = None
    max_voltage_v: float | None = None
    voltage_tolerance_pct: float = Field(default=10.0, ge=0.0)
    allow_shared_addresses: list[str] = Field(default_factory=list)

    @field_validator("allow_shared_addresses", mode="before")
    @classmethod
    def _norm_allowed_addrs(cls, value: Any) -> list[str]:
        if not value:
            return []
        return [normalize_i2c_address(item) for item in value]

    @field_validator("nominal_voltage_v", "min_voltage_v", "max_voltage_v", mode="after")
    @classmethod
    def _finite_voltage(cls, value: float | None) -> float | None:
        if value is not None and (not math.isfinite(value) or value <= 0.0):
            raise ValueError("bus voltages must be finite and > 0")
        return value


class LineConstraintRule(EpfModel):
    """Typed SI constraint and policy rule targeting a refdes, group, or category."""

    rule_id: str | None = None
    refdes: list[str] = Field(default_factory=list)
    group: str | None = None
    category: str | None = None
    where: list[str] = Field(default_factory=list)
    min_trust: SourceTier | None = None
    openness_policy: str | None = None
    require_ecad: bool = False
    max_lead_time_weeks: float | None = Field(default=None, ge=0.0)

    @field_validator("refdes", mode="before")
    @classmethod
    def _coerce_optional_refdes(cls, value: Any) -> list[str]:
        if not value:
            return []
        return _normalize_refdes_value(value)


class ConstraintsDocument(EpfModel):
    """Git-committable ``constraints.yaml`` document."""

    schema_version: Literal["epf.constraints.v1"] = "epf.constraints.v1"
    openness_policy: str | None = None
    min_trust: SourceTier | None = None
    max_lead_time_weeks: float = Field(default=16.0, ge=0.0)
    require_ecad: bool = False
    buses: list[BusConstraint] = Field(default_factory=list)
    rules: list[LineConstraintRule] = Field(default_factory=list)


class OfferAllocation(EpfModel):
    """Selected commercial offer allocation for a single BOM line at one build quantity."""

    provider: str
    distributor_sku: str
    mpn: str
    manufacturer_norm: str
    packaging_type: PackagingType = PackagingType.UNKNOWN
    pcba_tier: PcbaTier = PcbaTier.NONE
    used_alternate: bool = False
    required_qty: int = Field(ge=0)
    order_qty: int = Field(ge=0)
    excess_qty: int = Field(default=0, ge=0)
    unit_price: Decimal = Field(ge=Decimal("0"))
    currency: str = "USD"
    parts_cost: Decimal = Field(ge=Decimal("0"))
    reel_fee: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    pcba_feeder_fee: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    total_outlay: Decimal = Field(ge=Decimal("0"))
    stock_qty: int = Field(default=0, ge=0)
    lead_time_weeks: float | None = None
    fetched_at: datetime | None = None
    is_stale: bool = False
    source_scope: Scope = Scope.GLOBAL


class LinePriceTier(EpfModel):
    """Pricing evaluation for a single BOM line at a single build quantity."""

    line_id: str
    refdes: list[str]
    primary_mpn: str
    selected_mpn: str | None = None
    qty_per_board: int = Field(ge=0)
    base_qty: int = Field(ge=0)
    attrition_qty: int = Field(default=0, ge=0)
    required_qty: int = Field(ge=0)
    dnp: bool = False
    in_stock: bool = False
    has_stock_cliff: bool = False
    has_moq_penalty: bool = False
    unpriced: bool = False
    allocation: OfferAllocation | None = None
    amortized_per_board: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    total_outlay: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    warnings: list[str] = Field(default_factory=list)


class BuildLadderTier(EpfModel):
    """Aggregated BOM cost summary for one build quantity tier (e.g. 5 / 100 / 1000 / 10000)."""

    build_qty: int = Field(ge=1)
    pcba_profile: PcbaProfile = PcbaProfile.NONE
    currency: str = "USD"
    amortized_per_board: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    total_parts_cost: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    total_reel_fees: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    total_pcba_feeder_fees: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    total_cash_outlay: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    outlay_per_board: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    unpriced_lines: list[str] = Field(default_factory=list)
    stock_cliff_lines: list[str] = Field(default_factory=list)
    moq_penalty_lines: list[str] = Field(default_factory=list)
    lines: list[LinePriceTier] = Field(default_factory=list)


class BomPricingReport(EpfModel):
    """Multi-quantity build-ladder pricing report."""

    project_name: str
    pcba_profile: PcbaProfile = PcbaProfile.NONE
    currency: str = "USD"
    evaluated_at: datetime = Field(default_factory=utc_now)
    tiers: list[BuildLadderTier] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class RiskFlag(EpfModel):
    """Single structured BOM risk or bus-consistency finding."""

    code: RiskFlagCode
    domain: RiskDomain
    severity: RiskSeverity
    message: str
    line_id: str | None = None
    refdes: list[str] = Field(default_factory=list)
    mpn: str | None = None
    bus_segment: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class BomLineAudit(EpfModel):
    """Audit result for a single BOM line across supply, specs, pin-truth, ECAD & openness."""

    line_id: str
    refdes: list[str]
    mpn: str
    scope: Scope = Scope.GLOBAL
    dnp: bool = False
    verdict: ConstraintVerdict
    openness_class: OpennessClass = OpennessClass.UNKNOWN
    lifecycle_status: LifecycleStatus = LifecycleStatus.UNKNOWN
    source_providers: list[str] = Field(default_factory=list)
    risk_flags: list[RiskFlag] = Field(default_factory=list)
    missing_attrs: list[str] = Field(default_factory=list)
    enrich_hints: list[str] = Field(default_factory=list)


class BomAuditReport(EpfModel):
    """Unified BOM check & risk audit report."""

    project_name: str
    strict: bool = False
    openness_policy: str | None = None
    ok: bool = True
    line_count: int = Field(default=0, ge=0)
    passed_count: int = Field(default=0, ge=0)
    unknown_count: int = Field(default=0, ge=0)
    failed_count: int = Field(default=0, ge=0)
    flag_counts: dict[str, int] = Field(default_factory=dict)
    lines: list[BomLineAudit] = Field(default_factory=list)
    bus_findings: list[RiskFlag] = Field(default_factory=list)
    all_flags: list[RiskFlag] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class BomLockLine(EpfModel):
    """Deterministic locked snapshot for a single BOM line."""

    line_id: str
    refdes: list[str]
    mpn: str
    manufacturer_norm: str = "unknown"
    qty_per_board: int = Field(ge=0)
    dnp: bool = False
    scope: Scope = Scope.GLOBAL
    is_custom_nda: bool = False
    verdict: ConstraintVerdict = ConstraintVerdict.UNKNOWN_SPEC
    lifecycle_status: LifecycleStatus = LifecycleStatus.UNKNOWN
    openness_class: OpennessClass = OpennessClass.UNKNOWN
    active_claims_sha256: str | None = None
    pinmap_content_hash: str | None = None
    ecad_readiness: str | None = None
    risk_flags: list[str] = Field(default_factory=list)
    tier_allocations: dict[str, OfferAllocation | None] = Field(default_factory=dict)
    tier_amortized_per_board: dict[str, Decimal] = Field(default_factory=dict)
    tier_cash_outlay: dict[str, Decimal] = Field(default_factory=dict)
    unpriced_tiers: list[str] = Field(default_factory=list)


class BomLockfile(EpfModel):
    """Deterministic, git-committable ``bom.lock.json`` snapshot."""

    schema_version: Literal["epf.bom.lock.v1"] = "epf.bom.lock.v1"
    project_name: str
    revision: str
    locked_at: datetime = Field(default_factory=utc_now)
    bom_sha256: str
    constraints_sha256: str | None = None
    pcba_profile: PcbaProfile = PcbaProfile.NONE
    currency: str = "USD"
    build_quantities: list[int] = Field(default_factory=list)
    tier_totals_amortized: dict[str, Decimal] = Field(default_factory=dict)
    tier_totals_outlay: dict[str, Decimal] = Field(default_factory=dict)
    lines: list[BomLockLine] = Field(default_factory=list)


class BomLockDiffEntry(EpfModel):
    """Single change detected between two ``bom.lock.json`` snapshots."""

    line_id: str
    kind: Literal[
        "added",
        "removed",
        "mpn_changed",
        "qty_changed",
        "price_changed",
        "allocation_changed",
        "metadata_changed",
        "verdict_changed",
        "risk_flags_changed",
        "claim_hash_changed",
        "pinmap_hash_changed",
        "openness_changed",
        "lifecycle_changed",
    ]
    field: str | None = None
    old_value: Any = None
    new_value: Any = None
    breaking: bool = False
    summary: str


class BomLockDiffReport(EpfModel):
    """Structured diff comparing an old and new ``bom.lock.json`` snapshot."""

    old_locked_at: datetime | None = None
    new_locked_at: datetime | None = None
    has_changes: bool = False
    has_breaking_changes: bool = False
    total_deltas_amortized: dict[str, Decimal] = Field(default_factory=dict)
    total_deltas_outlay: dict[str, Decimal] = Field(default_factory=dict)
    entries: list[BomLockDiffEntry] = Field(default_factory=list)


class AlternateCandidateReport(EpfModel):
    """Ranked candidate alternate part evaluated against PinMap, constraints & openness."""

    mpn: str
    mpn_norm: str
    manufacturer_display: str
    manufacturer_norm: str
    base_electrical_key: str
    sources: list[str] = Field(default_factory=list)
    pin_compatibility: PinCompatibilityClass | None = None
    pin_diff_summary: str | None = None
    verdict: ConstraintVerdict = ConstraintVerdict.UNKNOWN_SPEC
    openness_verdict: ConstraintVerdict | None = None
    openness_reasons: list[str] = Field(default_factory=list)
    best_unit_price: Decimal | None = None
    currency: str = "USD"
    total_stock: int = Field(default=0, ge=0)
    pcba_tier: PcbaTier = PcbaTier.NONE
    rank_score: int = 0
    approved: bool = False
    missing_attrs: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class AlternatesReport(EpfModel):
    """Structured result returned by ``find_alternates`` / ``epf part alternates``."""

    queried_mpn: str
    base_electrical_key: str | None = None
    package_code: str | None = None
    bom_line_id: str | None = None
    openness_policy: str | None = None
    degraded: bool = False
    warnings: list[str] = Field(default_factory=list)
    candidates: list[AlternateCandidateReport] = Field(default_factory=list)


def _read_yaml_mapping(path: Path, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise BomSchemaError(f"{label} file not found: {path}")
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BomSchemaError(f"Failed to read {label} file {path}: {exc}") from exc
    try:
        parsed = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise BomSchemaError(f"Invalid YAML in {label} file {path}: {exc}") from exc
    if parsed is None:
        return {}
    if not isinstance(parsed, dict):
        raise BomSchemaError(f"Expected YAML mapping at root of {label} file {path}")
    return parsed


def load_bom_yaml(path: Path) -> BomDocument:
    """Load and validate a ``bom.yaml`` document."""
    payload = _read_yaml_mapping(path, "BOM")
    try:
        return BomDocument.model_validate(payload)
    except ValidationError as exc:
        raise BomSchemaError(f"Invalid BOM schema in {path}: {exc}") from exc


def save_bom_yaml(doc: BomDocument, path: Path) -> None:
    """Write a ``BomDocument`` deterministically as YAML."""
    data = doc.model_dump(mode="json")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        rendered = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        path.write_text(rendered, encoding="utf-8")
    except OSError as exc:
        raise BomSchemaError(f"Failed to write BOM file {path}: {exc}") from exc


def load_constraints_yaml(path: Path) -> ConstraintsDocument:
    """Load and validate a ``constraints.yaml`` document."""
    payload = _read_yaml_mapping(path, "constraints")
    try:
        return ConstraintsDocument.model_validate(payload)
    except ValidationError as exc:
        raise BomSchemaError(f"Invalid constraints schema in {path}: {exc}") from exc


def save_constraints_yaml(doc: ConstraintsDocument, path: Path) -> None:
    """Write a ``ConstraintsDocument`` deterministically as YAML."""
    data = doc.model_dump(mode="json")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        rendered = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        path.write_text(rendered, encoding="utf-8")
    except OSError as exc:
        raise BomSchemaError(f"Failed to write constraints file {path}: {exc}") from exc


__all__ = [
    "AlternateCandidateReport",
    "AlternatesReport",
    "AttritionRule",
    "BomAlternateRef",
    "BomAuditReport",
    "BomDocument",
    "BomExportFormat",
    "BomImportFormat",
    "BomLine",
    "BomLineAudit",
    "BomLockDiffEntry",
    "BomLockDiffReport",
    "BomLockLine",
    "BomLockfile",
    "BomPricingReport",
    "BomSchemaError",
    "BuildLadderTier",
    "BusConstraint",
    "ConstraintsDocument",
    "LineConstraintRule",
    "LinePriceTier",
    "OfferAllocation",
    "PcbaFeeSchedule",
    "PcbaProfile",
    "RiskDomain",
    "RiskFlag",
    "RiskFlagCode",
    "RiskSeverity",
    "compute_attrition",
    "contains_private_path",
    "default_attrition_rules",
    "load_bom_yaml",
    "load_constraints_yaml",
    "normalize_i2c_address",
    "sanitize_private_text",
    "save_bom_yaml",
    "save_constraints_yaml",
]
