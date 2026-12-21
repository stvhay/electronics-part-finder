"""Offline JLCPCB/LCSC SQLite catalog mirror syncer and SI-indexed query engine (M3)."""

from __future__ import annotations

import math
import os
import re
import sqlite3
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse
from uuid import uuid4

import httpx
import orjson
from pydantic import Field

from epf.core.db import open_readonly_sqlite_connection, resolve_catalogs_dir
from epf.core.models import (
    CanonicalPart,
    DistributorOffer,
    EpfModel,
    PackagingType,
    PcbaTier,
    PriceBreak,
    QuotaEntry,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
    utc_now,
)
from epf.core.units import (
    UnitParseError,
    canonicalize_manufacturer,
    derive_base_electrical_key,
    normalize_mpn,
    parse_quantity,
    parse_range,
)
from epf.sourcing.base import (
    PartCandidate,
    PartDetailsResult,
    PartNotFoundError,
    PricingStockResult,
    SearchRequest,
    SearchResult,
    SubstitutionResult,
    UpstreamError,
)
from epf.sourcing.query import ParsedConstraint, parse_constraint

JLCPCB_PROVIDER = "lcsc"
JLCPCB_CATALOG_FILENAME = "jlcpcb.sqlite"
CDFER_DEFAULT_URL = "https://cdfer.github.io/jlcpcb-parts-database/jlcpcb-components.sqlite3"
CDFER_EXPECTED_FORMAT = "source-db-v2"
STALE_CATALOG_DAYS = 7
WARN_STALE_CATALOG_MIRROR = "STALE_CATALOG_MIRROR"
JLCPCB_MIN_STOCK = 5
CATALOG_SCHEMA_VERSION = "1"
JLCPCB_EXTRACTOR_ID = "epf.sourcing.jlcpcb.v1"

# Datasheet URLs hosted on JLCPCB's file-system endpoint frequently reject anonymous curl/HTTP
# clients without browser-like User-Agent and Referer headers. Exported for M2a fetchers.
JLCPCB_DATASHEET_URL_PREFIX = "https://jlcpcb.com/api/file/downloadByFileSystemAccessId/"
JLCPCB_DATASHEET_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://jlcpcb.com/",
    "Accept": "application/pdf,application/octet-stream;q=0.9,*/*;q=0.8",
}

_REQUIRED_UPSTREAM_COLUMNS: frozenset[str] = frozenset(
    {
        "lcsc",
        "mfr",
        "package",
        "stock",
        "price",
        "attributes",
        "category",
        "subcategory",
        "manufacturer",
        "library_type",
        "preferred",
        "description",
        "datasheet",
        "attrition",
    }
)

_FAMILY_TABLES: tuple[str, ...] = (
    "si_capacitors",
    "si_resistors",
    "si_mosfets",
    "si_inductors",
    "si_diodes_tvs",
    "si_power_ics",
)

_CATEGORY_ALIASES: dict[str, str] = {
    "capacitor": "capacitors",
    "capacitors": "capacitors",
    "mlcc": "capacitors",
    "mlccs": "capacitors",
    "resistor": "resistors",
    "resistors": "resistors",
    "mosfet": "mosfets_bjts",
    "mosfets": "mosfets_bjts",
    "mosfets_bjts": "mosfets_bjts",
    "transistor": "mosfets_bjts",
    "transistors": "mosfets_bjts",
    "bjt": "mosfets_bjts",
    "inductor": "inductors",
    "inductors": "inductors",
    "ferrite": "inductors",
    "diode": "diodes_tvs",
    "diodes": "diodes_tvs",
    "tvs": "diodes_tvs",
    "esd": "diodes_tvs",
    "diodes_tvs": "diodes_tvs",
    "power_ic": "power_ics",
    "power_ics": "power_ics",
    "pmic": "power_ics",
    "ldo": "power_ics",
    "opamp": "opamps_comparators",
    "opamps": "opamps_comparators",
    "opamps_comparators": "opamps_comparators",
    "comparator": "opamps_comparators",
    "crystal": "crystals_oscillators",
    "crystals": "crystals_oscillators",
    "crystals_oscillators": "crystals_oscillators",
    "mcu": "mcus_socs_memory",
    "mcus_socs_memory": "mcus_socs_memory",
    "rf": "rf_frontend",
    "rf_frontend": "rf_frontend",
    "sensor": "sensors_cameras_displays",
    "sensors": "sensors_cameras_displays",
    "sensors_cameras_displays": "sensors_cameras_displays",
    "connector": "connectors",
    "connectors": "connectors",
}

_CATEGORY_TO_FAMILY_TABLE: dict[str, str] = {
    "capacitors": "si_capacitors",
    "resistors": "si_resistors",
    "mosfets_bjts": "si_mosfets",
    "inductors": "si_inductors",
    "diodes_tvs": "si_diodes_tvs",
    "power_ics": "si_power_ics",
}

# Vendor aliases specific to JLCPCB's raw manufacturer strings after punctuation cleanup.
_JLC_VENDOR_NORMALIZE_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsemicon\b", re.IGNORECASE), "semiconductor"),
)

_PARENS_STRIP_RE = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_VENDOR_PUNCT_RE = re.compile(r"[()\[\]{},./\\\-_]+")
_NON_ASCII_RE = re.compile(r"[^\x20-\x7E]+")

_PRICE_BREAK_RE = re.compile(r"^(\d+)-(\d*):(\d+(?:\.\d+)?)$")
_PKG_PREFIX_RE = re.compile(r"^(01005|0201|0402|0603|0805|1206|1210|1806|1812|2010|2220|2512)\b")

_CAP_DESC_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*([pnuµμm])F\b")
_RES_DESC_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*([mMkKµμu]?)\s*(?:Ω|ω|ohm)\b")
_IND_DESC_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*([pnuµμm])H\b")
_VOLT_DESC_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*([mkK]?)V\b")
_TOL_PCT_RE = re.compile(r"[±+-]?\s*(\d+(?:\.\d+)?)\s*%")
_TCR_RE = re.compile(r"[±+-]?\s*(\d+(?:\.\d+)?)\s*ppm\s*/\s*(?:℃|°C|C|K)", re.IGNORECASE)
_FRAC_POWER_RE = re.compile(r"^\s*(\d+)\s*/\s*(\d+)\s*W\s*$", re.IGNORECASE)
_MAX_SQLITE_INT64 = (1 << 63) - 1

_RDSON_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*([mµμukK]?)\s*(?:Ω|ω|ohms?)(?:\s*@\s*([^;\n]+))?",
    re.IGNORECASE,
)
_RDSON_COND_V_RE = re.compile(
    r"(?:([A-Za-z_][A-Za-z0-9_()]*)\s*=\s*)?(\d+(?:\.\d+)?)\s*(m?V)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_VGSTH_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(m?V)(?:\s*~\s*(\d+(?:\.\d+)?)\s*(m?V))?",
    re.IGNORECASE,
)
_DIM_PAIR_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(mm|mils?|in)?\s*[xX\u00d7]\s*(\d+(?:\.\d+)?)\s*(mm|mils?|in)?",
    re.IGNORECASE,
)
_ESD_KV_RE = re.compile(r"[±+-]?\s*(\d+(?:\.\d+)?)\s*(kV|V)\b", re.IGNORECASE)
_FIRST_SCALAR_RE = re.compile(
    r"([+-]?\d+(?:\.\d+)?)\s*([pnuµμmkKMG]?)(Ω|ω|ohm|F|H|V|A|W|Hz|C|m|mm|mil)",
    re.IGNORECASE,
)

_DIEL_NORM: dict[str, str] = {
    "NP0": "C0G",
    "C0G": "C0G",
    "COG": "C0G",
    "X5R": "X5R",
    "X7R": "X7R",
    "X6S": "X6S",
    "X7S": "X7S",
    "X7T": "X7T",
    "X8R": "X8R",
    "X8L": "X8L",
    "Y5V": "Y5V",
    "Z5U": "Z5U",
    "U2J": "U2J",
    "CH": "CH",
    "SL": "SL",
}
_DIEL_DESC_RE = re.compile(
    r"\b(C0G|NP0|COG|X5R|X7R|X6S|X7S|X7T|X8R|X8L|Y5V|Z5U|U2J)\b",
    re.IGNORECASE,
)


class CatalogSyncError(UpstreamError):
    """Raised when syncing or validating an offline distributor catalog mirror fails."""

    def __init__(
        self,
        message: str,
        *,
        provider: str = JLCPCB_PROVIDER,
        status_code: int | None = None,
    ) -> None:
        super().__init__(provider=provider, message=message, status_code=status_code)


class CatalogSyncResult(EpfModel):
    """Structured outcome returned by ``JlcpcbCatalogSyncer.sync_catalog``."""

    provider: str = JLCPCB_PROVIDER
    catalog_path: str
    source_url: str | None = None
    source_file: str | None = None
    not_modified: bool = False
    etag: str | None = None
    source_format: str = CDFER_EXPECTED_FORMAT
    synced_at: datetime
    last_source_mtime: datetime | None = None
    total_rows: int = Field(default=0, ge=0)
    skipped_low_stock: int = Field(default=0, ge=0)
    basic_count: int = Field(default=0, ge=0)
    preferred_count: int = Field(default=0, ge=0)
    extended_count: int = Field(default=0, ge=0)
    family_counts: dict[str, int] = Field(default_factory=dict)
    size_bytes: int = Field(default=0, ge=0)
    warnings: list[str] = Field(default_factory=list)


class CatalogStatus(EpfModel):
    """Read-only health and freshness snapshot for the offline JLCPCB catalog."""

    provider: str = JLCPCB_PROVIDER
    catalog_path: str
    exists: bool
    size_bytes: int = Field(default=0, ge=0)
    source_url: str | None = None
    source_format: str | None = None
    etag: str | None = None
    synced_at: datetime | None = None
    last_source_mtime: datetime | None = None
    age_days: float | None = None
    is_stale: bool = False
    total_rows: int = Field(default=0, ge=0)
    basic_count: int = Field(default=0, ge=0)
    preferred_count: int = Field(default=0, ge=0)
    extended_count: int = Field(default=0, ge=0)
    family_counts: dict[str, int] = Field(default_factory=dict)
    min_row_fetched_at: datetime | None = None
    max_row_fetched_at: datetime | None = None
    warnings: list[str] = Field(default_factory=list)


def resolve_jlcpcb_catalog_path(environ: Mapping[str, str] | None = None) -> Path:
    """Return canonical path ``<epf_home>/catalogs/jlcpcb.sqlite``."""
    return resolve_catalogs_dir(environ) / JLCPCB_CATALOG_FILENAME


def requires_jlcpcb_datasheet_headers(url: str | None) -> bool:
    """Return True if ``url`` points to JLCPCB's file-system API requiring custom headers."""
    if not url:
        return False
    cleaned = url.strip()
    if not cleaned:
        return False
    parsed = urlparse(cleaned)
    hostname = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    return (
        hostname == "jlcpcb.com" or hostname.endswith(".jlcpcb.com")
    ) and "/api/file/downloadbyfilesystemaccessid/" in path


def format_lcsc_code(raw_lcsc: int | str) -> str:
    """Normalize an LCSC integer or string identifier into canonical ``C<digits>`` form."""
    text = str(raw_lcsc).strip().upper()
    digits = text[1:].strip() if text.startswith("C") else text
    if not digits.isdigit():
        raise ValueError(f"Invalid LCSC identifier: {raw_lcsc!r}")
    return f"C{int(digits)}"


def clean_jlcpcb_manufacturer(raw: str | None) -> tuple[str, str]:
    """Normalize JLCPCB's raw manufacturer field into ``(manufacturer_norm, display)``.

    Handles FU-005 quirks:
    - Blank/missing manufacturer (32.92% of rows) -> ``("unknown", "")`` without inventing brands.
    - Parenthetical & punctuation-heavy vendor names like ``"UNI-ROYAL(Uniroyal Elec)"``
      or ``"YAGEO(国巨)"`` are cleaned before calling ``canonicalize_manufacturer``.
    """
    display = (raw or "").strip()
    if not display:
        return ("unknown", "")

    # Try full string with parenthetical punctuation turned into spaces first so aliases like
    # "UNI-ROYAL(Uniroyal Elec)" -> "UNI ROYAL Uniroyal Elec" -> "uniroyal" match cleanly.
    ascii_only = _NON_ASCII_RE.sub(" ", display)
    spaced = " ".join(_VENDOR_PUNCT_RE.sub(" ", ascii_only).split())
    for pat, repl in _JLC_VENDOR_NORMALIZE_REPLACEMENTS:
        spaced = pat.sub(repl, spaced)

    no_parens_raw = _NON_ASCII_RE.sub(" ", _PARENS_STRIP_RE.sub(" ", display))
    no_parens = " ".join(_VENDOR_PUNCT_RE.sub(" ", no_parens_raw).split())
    for pat, repl in _JLC_VENDOR_NORMALIZE_REPLACEMENTS:
        no_parens = pat.sub(repl, no_parens)

    norm_spaced = canonicalize_manufacturer(spaced) if spaced else "unknown"
    norm_no_parens = canonicalize_manufacturer(no_parens) if no_parens else "unknown"

    # Prefer the parenthetical-stripped form when the full spaced string didn't collapse to a
    # shorter canonical alias (e.g., "Texas Instruments(TI)" -> "texas_instruments" instead of
    # "texas_instruments_ti"), while keeping "FH(Guangdong Fenghua Advanced Tech)" -> "fenghua".
    if (
        norm_no_parens != "unknown"
        and norm_spaced != norm_no_parens
        and norm_spaced.startswith(f"{norm_no_parens}_")
        and len(norm_no_parens) >= 3
    ):
        return (norm_no_parens, display)

    if norm_spaced != "unknown":
        return (norm_spaced, display)
    return (norm_no_parens, display)


def _normalize_category_text(text: str | None) -> str:
    if not text:
        return ""
    # Normalize duplicate punctuation variants: " / ", "/", "&", ",", "-", extra spaces.
    cleaned = text.strip().lower()
    cleaned = re.sub(r"\s*[/,&|]+\s*", " / ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned


def normalize_jlcpcb_category(
    category: str | None,
    subcategory: str | None,
) -> tuple[str | None, str | None]:
    """Map raw JLCPCB category/subcategory strings into ``(epf_category, si_family_table)``.

    Returns ``(None, None)`` when both inputs are blank or unmapped so uncategorized rows are
    still preserved in ``jlc_parts`` + FTS5 without fabricating a category.
    """
    cat_n = _normalize_category_text(category)
    sub_n = _normalize_category_text(subcategory)
    combined = f"{cat_n} / {sub_n}".strip(" /")
    if not combined:
        return (None, None)

    # MOSFETs (including Triode/MOS Tube/Transistor and SiC MOSFETs)
    if (
        "mosfet" in sub_n
        or "mosfet" in cat_n
        or "field effect transistor" in sub_n
        or ("mos tube" in combined and "mosfet" in combined)
    ):
        return ("mosfets_bjts", "si_mosfets")

    # MLCCs & Capacitors
    if "capacitor" in combined or "mlcc" in combined:
        is_mlcc = (
            "multilayer ceramic" in combined
            or "mlcc" in combined
            or "ceramic capacitor" in combined
        )
        return ("capacitors", "si_capacitors" if is_mlcc else None)

    # Resistors (chip resistors, current sense / shunt, networks)
    if "resistor" in combined or "shunt" in sub_n:
        is_si_res = (
            "chip resistor" in combined
            or "current sense" in combined
            or "shunt" in combined
            or "thick film" in combined
            or "thin film" in combined
            or "surface mount" in combined
            or sub_n == ""
            or cat_n == "resistors"
        )
        return ("resistors", "si_resistors" if is_si_res else None)

    # Inductors / Ferrite Beads / Chokes
    if any(tok in combined for tok in ("inductor", "ferrite", "choke", "common mode filter")):
        return ("inductors", "si_inductors")

    # Diodes / TVS / ESD / Rectifiers
    if any(tok in combined for tok in ("diode", "tvs", "esd", "zener", "schottky", "rectifier")):
        return ("diodes_tvs", "si_diodes_tvs")

    # Power ICs (LDO, Buck, Boost, PMIC, Voltage Regulators, DC-DC)
    if any(
        tok in combined
        for tok in (
            "power management",
            "pmic",
            "voltage regulator",
            "linear regulator",
            "ldo",
            "dc-dc",
            "dc / dc",
            "buck",
            "boost",
            "switching regulator",
            "battery management",
            "power ic",
            "ac-dc",
        )
    ):
        return ("power_ics", "si_power_ics")

    # Other BJTs / Transistors (non-MOSFET)
    if any(tok in combined for tok in ("transistor", "triode", "thyristor", "igbt", "bjt", "jfet")):
        return ("mosfets_bjts", None)

    # Remaining canonical epf Layer-2 families (stored in jlc_parts + FTS5)
    if any(tok in combined for tok in ("amplifier", "comparator", "op amp", "op-amp")):
        return ("opamps_comparators", None)
    if any(tok in combined for tok in ("crystal", "oscillator", "resonator", "clock")):
        return ("crystals_oscillators", None)
    if any(
        tok in combined
        for tok in (
            "microcontroller",
            "embedded processor",
            "mcu",
            "fpga",
            "cpld",
            "memory",
            "flash",
            "eeprom",
            "sram",
            "dram",
        )
    ):
        return ("mcus_socs_memory", None)
    if any(tok in combined for tok in ("rf ", "radio", "antenna", "balun", "wireless")):
        return ("rf_frontend", None)
    if any(tok in combined for tok in ("sensor", "mems", "camera", "display", "oled", "lcd")):
        return ("sensors_cameras_displays", None)
    if any(tok in combined for tok in ("connector", "header", "terminal block", "socket", "usb")):
        return ("connectors", None)

    return (None, None)


def normalize_jlcpcb_package(pkg: str | None) -> str:
    """Normalize package strings (e.g. ``'0402_x'`` -> ``'0402'`` while preserving ``'SOT-23'``)."""
    if not pkg:
        return ""
    cleaned = pkg.strip()
    match = _PKG_PREFIX_RE.match(cleaned)
    if match:
        return match.group(1)
    return cleaned


def canonical_pcba_tier(library_type: str | None, basic: int | None, preferred: int | None) -> str:
    """Map upstream ``library_type`` / ``basic`` / ``preferred`` to canonical ``PcbaTier``."""
    lib = (library_type or "").strip().lower()
    if basic == 1 or lib == "base":
        return PcbaTier.BASIC.value
    if preferred == 1:
        return PcbaTier.PREFERRED.value
    if lib == "expand" or lib == "":
        return PcbaTier.EXTENDED.value
    return PcbaTier.EXTENDED.value


def parse_price_csv(raw: str | None) -> list[PriceBreak]:
    """Parse JLCPCB compact price CSV into exact ``Decimal`` ``PriceBreak`` list sorted by qty."""
    if not raw:
        return []
    cleaned = raw.strip()
    if not cleaned or cleaned == "[]":
        return []
    by_qty: dict[int, Decimal] = {}
    for token in cleaned.split(","):
        item = token.strip()
        if not item:
            continue
        match = _PRICE_BREAK_RE.match(item)
        if not match:
            continue
        qty = int(match.group(1))
        if qty < 1:
            continue
        try:
            price = Decimal(match.group(3))
        except InvalidOperation:
            continue
        if not price.is_finite() or price < 0:
            continue
        existing = by_qty.get(qty)
        if existing is None or price < existing:
            by_qty[qty] = price
    return [PriceBreak(qty=qty, unit_price=by_qty[qty], currency="USD") for qty in sorted(by_qty)]


def parse_attrition_json(raw: str | None) -> dict[str, int]:
    """Parse JLCPCB ``attrition`` JSON safely, returning known integer keys only."""
    if not raw:
        return {}
    cleaned = raw.strip()
    if not cleaned:
        return {}
    try:
        parsed = orjson.loads(cleaned)
    except orjson.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, int] = {}
    for key in ("minPurchaseNum", "leastNumber", "leastPatchNumber", "lossNumber"):
        val = parsed.get(key)
        if isinstance(val, bool) or val is None:
            continue
        if isinstance(val, int) and val >= 0:
            out[key] = val
        elif isinstance(val, str) and val.strip().isdigit():
            out[key] = int(val.strip())
    return out


def parse_row_timestamp(raw: Any, *, fallback: datetime) -> datetime:
    """Parse upstream per-row ``fetched_at`` / ``last_update`` (epoch seconds/ms or ISO-8601)."""
    if raw is None or isinstance(raw, bool):
        return fallback
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val) or val <= 0:
            return fallback
        if val > 1e12:
            val /= 1000.0
        try:
            return datetime.fromtimestamp(val, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return fallback
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return fallback
        if text.isdigit():
            return parse_row_timestamp(int(text), fallback=fallback)
        try:
            dt_val = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return fallback
        return dt_val if dt_val.tzinfo is not None else dt_val.replace(tzinfo=UTC)
    return fallback


# ---------------------------------------------------------------------------
# SI attribute extractors for the 6 materialized families
# ---------------------------------------------------------------------------


def _first_attr(attrs: Mapping[str, Any], *keys: str) -> str | None:
    for key in keys:
        val = attrs.get(key)
        if val is not None:
            text = str(val).strip()
            if text and text not in ("-", "N/A", "null", "None"):
                return text
    # Case-insensitive fallback
    lowered = {k.strip().lower(): v for k, v in attrs.items()}
    for key in keys:
        val = lowered.get(key.strip().lower())
        if val is not None:
            text = str(val).strip()
            if text and text not in ("-", "N/A", "null", "None"):
                return text
    return None


def _strip_at_condition(text: str) -> str:
    return text.split("@", 1)[0].strip()


def _parse_si_scalar(
    text: str | None,
    *,
    expected_dim: str,
    allow_negative: bool = False,
) -> float | None:
    if not text:
        return None
    cleaned = (
        _strip_at_condition(text)
        .strip()
        .replace("Vdc", "V")
        .replace("VDC", "V")
        .replace("Vac", "V")
        .replace("VAC", "V")
    )
    cleaned = cleaned.lstrip("±").strip()
    if "~" in cleaned:
        return None
    try:
        qty = parse_quantity(cleaned)
    except UnitParseError:
        match = _FIRST_SCALAR_RE.search(cleaned)
        if not match:
            return None
        try:
            qty = parse_quantity(f"{match.group(1)}{match.group(2)}{match.group(3)}")
        except UnitParseError:
            return None
    if qty.dimension != expected_dim:
        return None
    if not allow_negative and qty.value < 0:
        return None
    return qty.value


def _parse_si_range_or_scalar(
    text: str | None,
    *,
    expected_dim: str,
) -> tuple[float | None, float | None]:
    if not text:
        return (None, None)
    cleaned = _strip_at_condition(text).strip()
    cleaned = cleaned.replace("Vdc", "V").replace("VDC", "V")
    if any(sep in cleaned for sep in ("~", "..", " to ", "\u2013", "\u2014")):
        try:
            rng = parse_range(cleaned)
        except UnitParseError:
            pass
        else:
            if rng.dimension == expected_dim:
                return (rng.min_value, rng.max_value)
    scalar = _parse_si_scalar(cleaned, expected_dim=expected_dim, allow_negative=True)
    if scalar is not None:
        return (scalar, scalar)
    return (None, None)


def _parse_power_w(text: str | None) -> float | None:
    if not text:
        return None
    cleaned = _strip_at_condition(text).strip()
    fm = _FRAC_POWER_RE.match(cleaned)
    if fm:
        num = float(fm.group(1))
        den = float(fm.group(2))
        return num / den if den > 0 else None
    return _parse_si_scalar(cleaned, expected_dim="power")


def _parse_tolerance_pct(text: str | None) -> float | None:
    if not text:
        return None
    match = _TOL_PCT_RE.search(text)
    return float(match.group(1)) if match else None


def _parse_tcr_ppm_c(text: str | None) -> float | None:
    if not text:
        return None
    match = _TCR_RE.search(text)
    return float(match.group(1)) if match else None


def _parse_dielectric(val: str | None, desc: str | None = None) -> str | None:
    if val:
        upper = val.strip().upper()
        if upper in _DIEL_NORM:
            return _DIEL_NORM[upper]
        match = _DIEL_DESC_RE.search(val)
        if match:
            return _DIEL_NORM[match.group(1).upper()]
    if desc:
        match = _DIEL_DESC_RE.search(desc)
        if match:
            return _DIEL_NORM[match.group(1).upper()]
    return None


def _parse_rdson(text: str | None) -> tuple[float | None, float | None]:
    """Parse MOSFET Rds(on) in Ohms and Vgs magnitude in Volts (e.g. ``@-10V`` -> ``10.0``)."""
    if not text:
        return (None, None)
    match = _RDSON_RE.search(text)
    if not match:
        return (None, None)
    rds_raw = f"{match.group(1)}{match.group(2)}Ω"
    try:
        rds_qty = parse_quantity(rds_raw)
    except UnitParseError:
        return (None, None)
    vgs: float | None = None
    cond_text = match.group(3)
    if cond_text:
        for vm in _RDSON_COND_V_RE.finditer(cond_text):
            label = vm.group(1)
            if label is not None and re.sub(r"[\s_]+", "", label).lower() != "vgs":
                continue
            val = float(vm.group(2))
            vgs = val * 1e-3 if vm.group(3).lower() == "mv" else val
            break
    return (rds_qty.value, vgs)


def _parse_vgsth(text: str | None) -> float | None:
    if not text:
        return None
    match = _VGSTH_RE.search(text.replace(" ", ""))
    if not match:
        return None
    if match.group(3):
        val = float(match.group(3))
        unit = match.group(4)
    else:
        val = float(match.group(1))
        unit = match.group(2)
    return val * 1e-3 if unit.lower() == "mv" else val


def _parse_channel_type(*values: str | None) -> str | None:
    for raw in values:
        if not raw:
            continue
        low = raw.strip().lower()
        has_n = "n-ch" in low or "n ch" in low or low in ("n", "nmos")
        has_p = "p-ch" in low or "p ch" in low or low in ("p", "pmos")
        if has_n and has_p:
            return "NP"
        if has_n:
            return "N"
        if has_p:
            return "P"
    return None


def _parse_dimensions_m(
    attrs: Mapping[str, Any],
) -> tuple[float | None, float | None, float | None]:
    length_m = _parse_si_scalar(_first_attr(attrs, "Length"), expected_dim="length")
    width_m = _parse_si_scalar(_first_attr(attrs, "Width"), expected_dim="length")
    max_height_m = _parse_si_scalar(
        _first_attr(
            attrs,
            "Height - Seated (Max)",
            "Thickness(Max)",
            "Height(Max)",
            "Height",
            "Thickness",
        ),
        expected_dim="length",
    )
    if length_m is None or width_m is None:
        size_raw = _first_attr(attrs, "Size / Dimension", "Size(mm)", "Size", "Dimensions")
        if size_raw:
            match = _DIM_PAIR_RE.search(size_raw)
            if match:
                u1 = match.group(2) or match.group(4) or "mm"
                u2 = match.group(4) or match.group(2) or "mm"
                l_parsed = _parse_si_scalar(f"{match.group(1)}{u1}", expected_dim="length")
                w_parsed = _parse_si_scalar(f"{match.group(3)}{u2}", expected_dim="length")
                if length_m is None:
                    length_m = l_parsed
                if width_m is None:
                    width_m = w_parsed
    return (length_m, width_m, max_height_m)


def _parse_esd_kv(text: str | None) -> float | None:
    if not text:
        return None
    matches = _ESD_KV_RE.findall(text)
    if not matches:
        return None
    vals_kv: list[float] = []
    for num_s, unit in matches:
        num = float(num_s)
        vals_kv.append(num if unit.lower() == "kv" else num / 1000.0)
    return max(vals_kv) if vals_kv else None


def _parse_shielded(attrs: Mapping[str, Any], desc: str) -> int | None:
    raw = _first_attr(attrs, "Shielding", "Shielded", "Magnetic Shielding")
    target = (raw or desc or "").lower()
    if "unshielded" in target or "non-shielded" in target or "no shield" in target:
        return 0
    if "shielded" in target:
        return 1
    if raw and raw.strip().lower() in ("yes", "true", "1"):
        return 1
    if raw and raw.strip().lower() in ("no", "false", "0"):
        return 0
    return None


def _parse_power_topology(attrs: Mapping[str, Any], subcat: str, desc: str) -> str | None:
    raw = _first_attr(attrs, "Topology", "Function", "Type", "Regulator Topology")
    combined = f"{raw or ''} {subcat} {desc}".lower()
    if "buck-boost" in combined or "buck/boost" in combined or "sepic" in combined:
        return "buck_boost"
    if "buck" in combined or "step-down" in combined or "step down" in combined:
        return "buck"
    if "boost" in combined or "step-up" in combined or "step up" in combined:
        return "boost"
    if "ldo" in combined or "low dropout" in combined or "linear voltage regulator" in combined:
        return "ldo"
    if "charge pump" in combined:
        return "charge_pump"
    if "flyback" in combined:
        return "flyback"
    if "pmic" in combined:
        return "pmic"
    if raw:
        slug = re.sub(r"[^a-z0-9]+", "_", raw.strip().lower()).strip("_")
        return slug or None
    return None


def _extract_capacitor_si(attrs: Mapping[str, Any], desc: str) -> dict[str, Any]:
    cap_f = _parse_si_scalar(_first_attr(attrs, "Capacitance"), expected_dim="capacitance")
    if cap_f is None:
        m = _CAP_DESC_RE.search(desc)
        if m:
            cap_f = _parse_si_scalar(f"{m.group(1)}{m.group(2)}F", expected_dim="capacitance")

    volt_v = _parse_si_scalar(
        _first_attr(attrs, "Voltage Rating", "Voltage - Rated", "Rated Voltage"),
        expected_dim="voltage",
    )
    if volt_v is None:
        mv = _VOLT_DESC_RE.search(desc)
        if mv:
            volt_v = _parse_si_scalar(f"{mv.group(1)}{mv.group(2)}V", expected_dim="voltage")

    dielectric = _parse_dielectric(
        _first_attr(attrs, "Temperature Coefficient", "Dielectric"),
        desc,
    )
    tol_pct = _parse_tolerance_pct(_first_attr(attrs, "Tolerance"))
    if tol_pct is None:
        tol_pct = _parse_tolerance_pct(desc)
    length_m, width_m, max_height_m = _parse_dimensions_m(attrs)
    return {
        "capacitance_f": cap_f,
        "voltage_rating_v": volt_v,
        "dielectric": dielectric,
        "tolerance_pct": tol_pct,
        "max_height_m": max_height_m,
        "length_m": length_m,
        "width_m": width_m,
    }


def _extract_resistor_si(attrs: Mapping[str, Any], desc: str) -> dict[str, Any]:
    res_ohm = _parse_si_scalar(_first_attr(attrs, "Resistance"), expected_dim="resistance")
    if res_ohm is None:
        mr = _RES_DESC_RE.search(desc)
        if mr:
            res_ohm = _parse_si_scalar(f"{mr.group(1)}{mr.group(2)}Ω", expected_dim="resistance")

    power_w = _parse_power_w(
        _first_attr(attrs, "Power(Watts)", "Power (Watts)", "Power", "Rated Power")
    )
    tol_pct = _parse_tolerance_pct(_first_attr(attrs, "Tolerance"))
    if tol_pct is None:
        tol_pct = _parse_tolerance_pct(desc)
    tcr = _parse_tcr_ppm_c(_first_attr(attrs, "Temperature Coefficient"))
    volt_v = _parse_si_scalar(
        _first_attr(
            attrs,
            "Voltage-Supply(Max)",
            "Working Voltage",
            "Max Working Voltage",
            "Voltage Rating",
            "Overload Voltage (Max)",
        ),
        expected_dim="voltage",
    )
    return {
        "resistance_ohm": res_ohm,
        "power_rating_w": power_w,
        "tolerance_pct": tol_pct,
        "temp_coeff_ppm_c": tcr,
        "voltage_rating_v": volt_v,
    }


def _extract_mosfet_si(attrs: Mapping[str, Any], desc: str) -> dict[str, Any]:
    vds_v = _parse_si_scalar(
        _first_attr(attrs, "Drain to Source Voltage", "Drain to Source Voltage (Vdss)", "Vds"),
        expected_dim="voltage",
    )
    id_a = _parse_si_scalar(
        _first_attr(
            attrs,
            "Current - Continuous Drain(Id)",
            "Current - Continuous Drain (Id)",
            "Drain Current (Id)",
            "Continuous Drain Current",
        ),
        expected_dim="current",
    )
    rds_ohm, rds_vgs = _parse_rdson(
        _first_attr(attrs, "RDS(on)", "Rds On (Max) @ Id, Vgs", "On-State Resistance")
    )
    vgs_th = _parse_vgsth(
        _first_attr(attrs, "Gate Threshold Voltage (Vgs(th))", "Vgs(th)", "Gate Threshold Voltage")
    )
    qg_c = _parse_si_scalar(
        _first_attr(attrs, "Gate Charge(Qg)", "Gate Charge (Qg)", "Qg"),
        expected_dim="charge",
    )
    channel = _parse_channel_type(
        _first_attr(attrs, "Type", "FET Type"),
        _first_attr(attrs, "Number"),
        desc,
    )
    return {
        "vds_max_v": vds_v,
        "id_max_a": id_a,
        "rds_on_ohm": rds_ohm,
        "rds_on_vgs_v": rds_vgs,
        "vgs_th_v": vgs_th,
        "qg_c": qg_c,
        "channel_type": channel,
    }


def _extract_inductor_si(attrs: Mapping[str, Any], desc: str) -> dict[str, Any]:
    ind_h = _parse_si_scalar(_first_attr(attrs, "Inductance"), expected_dim="inductance")
    if ind_h is None:
        mi = _IND_DESC_RE.search(desc)
        if mi:
            ind_h = _parse_si_scalar(f"{mi.group(1)}{mi.group(2)}H", expected_dim="inductance")

    curr_a = _parse_si_scalar(
        _first_attr(
            attrs,
            "Current Rating",
            "Current Rating (Amps)",
            "Rated Current",
            "RMS Current",
            "Idc",
        ),
        expected_dim="current",
    )
    dcr_ohm = _parse_si_scalar(
        _first_attr(attrs, "DC Resistance (DCR)", "DC Resistance(DCR)", "DCR", "Resistance"),
        expected_dim="resistance",
    )
    isat_a = _parse_si_scalar(
        _first_attr(
            attrs,
            "Current - Saturation",
            "Current - Saturation (Isat)",
            "Saturation Current",
            "Isat",
        ),
        expected_dim="current",
    )
    shielded = _parse_shielded(attrs, desc)
    return {
        "inductance_h": ind_h,
        "current_rating_a": curr_a,
        "dcr_ohm": dcr_ohm,
        "saturation_current_a": isat_a,
        "shielded": shielded,
    }


def _extract_diode_tvs_si(attrs: Mapping[str, Any], desc: str) -> dict[str, Any]:
    vrrm_v = _parse_si_scalar(
        _first_attr(
            attrs,
            "Voltage - DC Reverse (Vr)",
            "Reverse Voltage (Vr)",
            "Reverse Repetitive Peak Voltage (Vrrm)",
            "Vrrm",
            "Reverse Voltage",
        ),
        expected_dim="voltage",
    )
    vrwm_v = _parse_si_scalar(
        _first_attr(
            attrs,
            "Voltage - Reverse Standoff (Typ)",
            "Reverse Standoff Voltage (Vrwm)",
            "Working Peak Reverse Voltage",
            "Vrwm",
            "Standoff Voltage",
        ),
        expected_dim="voltage",
    )
    vf_v = _parse_si_scalar(
        _first_attr(
            attrs,
            "Voltage - Forward (Vf@If)",
            "Forward Voltage (Vf@If)",
            "Forward Voltage",
            "Vf",
        ),
        expected_dim="voltage",
    )
    if_a = _parse_si_scalar(
        _first_attr(
            attrs,
            "Current - Average Rectified (Io)",
            "Average Rectified Current (Io)",
            "Forward Current",
            "If",
        ),
        expected_dim="current",
    )
    cj_f = _parse_si_scalar(
        _first_attr(attrs, "Capacitance @ Frequency", "Junction Capacitance", "Capacitance", "Cj"),
        expected_dim="capacitance",
    )
    esd_kv = _parse_esd_kv(
        _first_attr(attrs, "ESD Protection", "ESD Rating", "ESD Air", "ESD Contact")
    )
    if esd_kv is None and "esd" in desc.lower():
        kv_match = re.search(r"[±+-]?\s*(\d+(?:\.\d+)?)\s*kV\b", desc, re.IGNORECASE)
        if kv_match is not None:
            try:
                esd_kv = float(kv_match.group(1))
            except ValueError:
                esd_kv = None
    vbr_v = _parse_si_scalar(
        _first_attr(
            attrs,
            "Voltage - Breakdown (Min)",
            "Breakdown Voltage (Vbr)",
            "Breakdown Voltage",
            "Vbr",
            "Zener Voltage",
        ),
        expected_dim="voltage",
    )
    return {
        "vrrm_v": vrrm_v,
        "vrwm_v": vrwm_v,
        "vf_v": vf_v,
        "if_avg_a": if_a,
        "cj_f": cj_f,
        "esd_kv": esd_kv,
        "breakdown_v": vbr_v,
    }


def _extract_power_ic_si(attrs: Mapping[str, Any], subcat: str, desc: str) -> dict[str, Any]:
    vin_min = _parse_si_scalar(
        _first_attr(attrs, "Voltage - Input (Min)", "Input Voltage (Min)", "Vin Min"),
        expected_dim="voltage",
        allow_negative=True,
    )
    vin_max = _parse_si_scalar(
        _first_attr(attrs, "Voltage - Input (Max)", "Input Voltage (Max)", "Vin Max"),
        expected_dim="voltage",
        allow_negative=True,
    )
    if vin_min is None or vin_max is None:
        r_min, r_max = _parse_si_range_or_scalar(
            _first_attr(attrs, "Input Voltage", "Voltage - Input", "Voltage - Supply"),
            expected_dim="voltage",
        )
        if vin_min is None:
            vin_min = r_min
        if vin_max is None:
            vin_max = r_max

    vout_min = _parse_si_scalar(
        _first_attr(
            attrs,
            "Voltage - Output (Min/Fixed)",
            "Voltage - Output (Min)",
            "Output Voltage (Min)",
            "Vout Min",
        ),
        expected_dim="voltage",
        allow_negative=True,
    )
    vout_max = _parse_si_scalar(
        _first_attr(attrs, "Voltage - Output (Max)", "Output Voltage (Max)", "Vout Max"),
        expected_dim="voltage",
        allow_negative=True,
    )
    if vout_min is None or vout_max is None:
        ro_min, ro_max = _parse_si_range_or_scalar(
            _first_attr(attrs, "Output Voltage", "Voltage - Output"),
            expected_dim="voltage",
        )
        if vout_min is None:
            vout_min = ro_min
        if vout_max is None:
            vout_max = ro_max

    iout_a = _parse_si_scalar(
        _first_attr(attrs, "Current - Output", "Output Current", "Maximum Output Current", "Iout"),
        expected_dim="current",
    )
    iq_a = _parse_si_scalar(
        _first_attr(attrs, "Current - Quiescent (Iq)", "Quiescent Current", "Iq", "Supply Current"),
        expected_dim="current",
    )
    fsw_hz = _parse_si_scalar(
        _first_attr(attrs, "Frequency - Switching", "Switching Frequency", "Operating Frequency"),
        expected_dim="frequency",
    )
    topology = _parse_power_topology(attrs, subcat, desc)
    return {
        "vin_min_v": vin_min,
        "vin_max_v": vin_max,
        "vout_min_v": vout_min,
        "vout_max_v": vout_max,
        "iout_max_a": iout_a,
        "iq_a": iq_a,
        "fsw_hz": fsw_hz,
        "topology": topology,
    }


# ---------------------------------------------------------------------------
# Catalog SQLite DDL & Syncer
# ---------------------------------------------------------------------------

_CATALOG_DDL_SQL = """
CREATE TABLE catalog_meta (
    key TEXT PRIMARY KEY NOT NULL,
    value TEXT NOT NULL
);

CREATE TABLE jlc_parts (
    rowid INTEGER PRIMARY KEY,
    lcsc_num INTEGER NOT NULL UNIQUE,
    lcsc_code TEXT NOT NULL UNIQUE,
    manufacturer_norm TEXT NOT NULL,
    manufacturer_display TEXT NOT NULL,
    mpn_norm TEXT NOT NULL,
    mpn_display TEXT NOT NULL,
    base_electrical_key TEXT NOT NULL,
    category TEXT,
    raw_category TEXT NOT NULL,
    raw_subcategory TEXT NOT NULL,
    package_code TEXT NOT NULL,
    pcba_tier TEXT NOT NULL,
    stock_qty INTEGER NOT NULL,
    moq INTEGER NOT NULL,
    order_multiple INTEGER NOT NULL,
    unit_price_qty1 REAL,
    price_csv TEXT NOT NULL,
    price_breaks_json TEXT NOT NULL,
    attrition_json TEXT NOT NULL,
    rohs_status TEXT,
    assembly_process TEXT,
    datasheet_url TEXT,
    datasheet_needs_jlc_headers INTEGER NOT NULL DEFAULT 0,
    description TEXT NOT NULL,
    extra_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);

CREATE VIRTUAL TABLE jlc_parts_fts USING fts5(
    lcsc_code,
    mpn_norm,
    mpn_display,
    manufacturer_norm,
    manufacturer_display,
    category,
    package_code,
    description,
    content='jlc_parts',
    content_rowid='rowid'
);

CREATE TABLE si_capacitors (
    lcsc_code TEXT PRIMARY KEY REFERENCES jlc_parts(lcsc_code),
    package_code TEXT NOT NULL,
    pcba_tier TEXT NOT NULL,
    stock_qty INTEGER NOT NULL,
    unit_price_qty1 REAL,
    capacitance_f REAL,
    voltage_rating_v REAL,
    dielectric TEXT,
    tolerance_pct REAL,
    max_height_m REAL,
    length_m REAL,
    width_m REAL
);

CREATE TABLE si_resistors (
    lcsc_code TEXT PRIMARY KEY REFERENCES jlc_parts(lcsc_code),
    package_code TEXT NOT NULL,
    pcba_tier TEXT NOT NULL,
    stock_qty INTEGER NOT NULL,
    unit_price_qty1 REAL,
    resistance_ohm REAL,
    power_rating_w REAL,
    tolerance_pct REAL,
    temp_coeff_ppm_c REAL,
    voltage_rating_v REAL
);

CREATE TABLE si_mosfets (
    lcsc_code TEXT PRIMARY KEY REFERENCES jlc_parts(lcsc_code),
    package_code TEXT NOT NULL,
    pcba_tier TEXT NOT NULL,
    stock_qty INTEGER NOT NULL,
    unit_price_qty1 REAL,
    vds_max_v REAL,
    id_max_a REAL,
    rds_on_ohm REAL,
    rds_on_vgs_v REAL,
    vgs_th_v REAL,
    qg_c REAL,
    channel_type TEXT
);

CREATE TABLE si_inductors (
    lcsc_code TEXT PRIMARY KEY REFERENCES jlc_parts(lcsc_code),
    package_code TEXT NOT NULL,
    pcba_tier TEXT NOT NULL,
    stock_qty INTEGER NOT NULL,
    unit_price_qty1 REAL,
    inductance_h REAL,
    current_rating_a REAL,
    dcr_ohm REAL,
    saturation_current_a REAL,
    shielded INTEGER
);

CREATE TABLE si_diodes_tvs (
    lcsc_code TEXT PRIMARY KEY REFERENCES jlc_parts(lcsc_code),
    package_code TEXT NOT NULL,
    pcba_tier TEXT NOT NULL,
    stock_qty INTEGER NOT NULL,
    unit_price_qty1 REAL,
    vrrm_v REAL,
    vrwm_v REAL,
    vf_v REAL,
    if_avg_a REAL,
    cj_f REAL,
    esd_kv REAL,
    breakdown_v REAL
);

CREATE TABLE si_power_ics (
    lcsc_code TEXT PRIMARY KEY REFERENCES jlc_parts(lcsc_code),
    package_code TEXT NOT NULL,
    pcba_tier TEXT NOT NULL,
    stock_qty INTEGER NOT NULL,
    unit_price_qty1 REAL,
    vin_min_v REAL,
    vin_max_v REAL,
    vout_min_v REAL,
    vout_max_v REAL,
    iout_max_a REAL,
    iq_a REAL,
    fsw_hz REAL,
    topology TEXT
);
"""

_CATALOG_INDEXES_SQL = """
CREATE INDEX idx_jlc_parts_mpn ON jlc_parts(mpn_norm, manufacturer_norm);
CREATE INDEX idx_jlc_parts_category_tier ON jlc_parts(category, pcba_tier, stock_qty);
CREATE INDEX idx_jlc_parts_tier_stock ON jlc_parts(pcba_tier, stock_qty);
CREATE INDEX idx_jlc_parts_base_key ON jlc_parts(base_electrical_key);

CREATE INDEX idx_si_cap_main
    ON si_capacitors(
        capacitance_f, voltage_rating_v, dielectric, package_code, pcba_tier, stock_qty
    )
    WHERE stock_qty >= 5 AND capacitance_f IS NOT NULL;
CREATE INDEX idx_si_cap_pkg
    ON si_capacitors(package_code, capacitance_f, voltage_rating_v, dielectric, stock_qty)
    WHERE stock_qty >= 5 AND capacitance_f IS NOT NULL;
CREATE INDEX idx_si_cap_bp
    ON si_capacitors(capacitance_f, voltage_rating_v, dielectric, package_code, stock_qty)
    WHERE pcba_tier IN ('basic', 'preferred') AND stock_qty >= 5;

CREATE INDEX idx_si_res_main
    ON si_resistors(
        resistance_ohm, tolerance_pct, power_rating_w, package_code, pcba_tier, stock_qty
    )
    WHERE stock_qty >= 5 AND resistance_ohm IS NOT NULL;
CREATE INDEX idx_si_res_pkg
    ON si_resistors(package_code, resistance_ohm, tolerance_pct, power_rating_w, stock_qty)
    WHERE stock_qty >= 5 AND resistance_ohm IS NOT NULL;
CREATE INDEX idx_si_res_bp
    ON si_resistors(resistance_ohm, tolerance_pct, power_rating_w, package_code, stock_qty)
    WHERE pcba_tier IN ('basic', 'preferred') AND stock_qty >= 5;

CREATE INDEX idx_si_mos_main
    ON si_mosfets(channel_type, rds_on_ohm, rds_on_vgs_v, vds_max_v, vgs_th_v, id_max_a, stock_qty)
    WHERE stock_qty >= 5;
CREATE INDEX idx_si_mos_vds
    ON si_mosfets(vds_max_v, id_max_a, rds_on_ohm, rds_on_vgs_v, stock_qty)
    WHERE stock_qty >= 5 AND vds_max_v IS NOT NULL;
CREATE INDEX idx_si_mos_bp
    ON si_mosfets(channel_type, rds_on_ohm, rds_on_vgs_v, vds_max_v, stock_qty)
    WHERE pcba_tier IN ('basic', 'preferred') AND stock_qty >= 5;

CREATE INDEX idx_si_ind_main
    ON si_inductors(
        inductance_h, current_rating_a, saturation_current_a, dcr_ohm, shielded, stock_qty
    )
    WHERE stock_qty >= 5 AND inductance_h IS NOT NULL;
CREATE INDEX idx_si_ind_bp
    ON si_inductors(inductance_h, current_rating_a, dcr_ohm, package_code, stock_qty)
    WHERE pcba_tier IN ('basic', 'preferred') AND stock_qty >= 5;

CREATE INDEX idx_si_dio_tvs
    ON si_diodes_tvs(vrwm_v, breakdown_v, cj_f, esd_kv, stock_qty)
    WHERE stock_qty >= 5;
CREATE INDEX idx_si_dio_rect
    ON si_diodes_tvs(vrrm_v, if_avg_a, vf_v, stock_qty)
    WHERE stock_qty >= 5;
CREATE INDEX idx_si_dio_bp
    ON si_diodes_tvs(vrwm_v, vrrm_v, vf_v, if_avg_a, stock_qty)
    WHERE pcba_tier IN ('basic', 'preferred') AND stock_qty >= 5;

CREATE INDEX idx_si_pwr_main
    ON si_power_ics(topology, vin_max_v, vout_min_v, vout_max_v, iout_max_a, iq_a, stock_qty)
    WHERE stock_qty >= 5;
CREATE INDEX idx_si_pwr_bp
    ON si_power_ics(topology, vin_max_v, iout_max_a, stock_qty)
    WHERE pcba_tier IN ('basic', 'preferred') AND stock_qty >= 5;

INSERT INTO jlc_parts_fts(jlc_parts_fts) VALUES('rebuild');
ANALYZE;
"""


def _validate_upstream_sqlite(src_conn: sqlite3.Connection) -> tuple[str, str, set[str]]:
    """Verify upstream CDFER SQLite matches ``source-db-v2`` schema; return table & columns."""
    try:
        tables = {
            str(r[0])
            for r in src_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    except sqlite3.DatabaseError as exc:
        raise CatalogSyncError(f"Invalid upstream SQLite file: {exc}") from exc

    if "meta" not in tables:
        raise CatalogSyncError("Upstream SQLite schema drift: missing 'meta' table.")

    try:
        meta_rows = {
            str(r[0]): str(r[1]) for r in src_conn.execute("SELECT key, value FROM meta").fetchall()
        }
    except sqlite3.DatabaseError as exc:
        raise CatalogSyncError(f"Upstream SQLite schema drift reading 'meta': {exc}") from exc

    source_format = meta_rows.get("format", "")
    if source_format != CDFER_EXPECTED_FORMAT:
        raise CatalogSyncError(
            f"Upstream SQLite schema drift: expected meta.format == {CDFER_EXPECTED_FORMAT!r}, "
            f"got {source_format!r}."
        )

    if "jlc_components" in tables:
        comp_table = "jlc_components"
    elif "components" in tables:
        comp_table = "components"
    else:
        raise CatalogSyncError("Upstream SQLite schema drift: missing 'jlc_components' table.")

    cols = {str(r[1]) for r in src_conn.execute(f"PRAGMA table_info({comp_table})").fetchall()}
    missing = sorted(_REQUIRED_UPSTREAM_COLUMNS - cols)
    if missing:
        raise CatalogSyncError(
            f"Upstream SQLite schema drift: table '{comp_table}' missing columns: "
            + ", ".join(missing)
        )
    if "fetched_at" not in cols and "last_update" not in cols:
        raise CatalogSyncError(
            f"Upstream SQLite schema drift: table '{comp_table}' missing "
            "'fetched_at' / 'last_update' timestamp column."
        )
    return (source_format, comp_table, cols)


def _dump_price_breaks_json(breaks: list[PriceBreak]) -> str:
    payload = [
        {"qty": pb.qty, "unit_price": str(pb.unit_price), "currency": pb.currency} for pb in breaks
    ]
    return orjson.dumps(payload, option=orjson.OPT_SORT_KEYS).decode("utf-8")


def _load_price_breaks_json(raw: str) -> list[PriceBreak]:
    if not raw:
        return []
    try:
        items = orjson.loads(raw)
    except orjson.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []
    out: list[PriceBreak] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            out.append(
                PriceBreak(
                    qty=int(item["qty"]),
                    unit_price=Decimal(str(item["unit_price"])),
                    currency=str(item.get("currency", "USD")),
                )
            )
        except (KeyError, ValueError, InvalidOperation):
            continue
    return out


def _readonly_sqlite_uri(path: Path) -> str:
    resolved = path.resolve()
    has_wal_sidecar = Path(f"{resolved}-wal").exists() or Path(f"{resolved}-shm").exists()
    query = "mode=ro" if has_wal_sidecar else "mode=ro&immutable=1"
    return f"file:{quote(str(resolved))}?{query}"


def _read_existing_meta(catalog_path: Path) -> dict[str, str]:
    if not catalog_path.is_file():
        return {}
    uri = _readonly_sqlite_uri(catalog_path)
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True)
        return {
            str(r[0]): str(r[1])
            for r in conn.execute("SELECT key, value FROM catalog_meta").fetchall()
        }
    except sqlite3.DatabaseError:
        return {}
    finally:
        if conn is not None:
            conn.close()


def _parse_http_last_modified(header_val: str | None) -> datetime | None:
    if not header_val:
        return None
    try:
        dt_val = parsedate_to_datetime(header_val)
    except (TypeError, ValueError):
        return None
    return dt_val.astimezone(UTC) if dt_val.tzinfo is not None else dt_val.replace(tzinfo=UTC)


def _compute_staleness(
    *,
    synced_at: datetime | None,
    last_source_mtime: datetime | None,
    now: datetime,
) -> tuple[float | None, bool, list[str]]:
    candidates = [dt_v for dt_v in (synced_at, last_source_mtime) if dt_v is not None]
    if not candidates:
        return (None, False, [])
    oldest_ref = min(candidates)
    ref_utc = oldest_ref if oldest_ref.tzinfo is not None else oldest_ref.replace(tzinfo=UTC)
    now_utc = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    age_seconds = max(0.0, (now_utc - ref_utc).total_seconds())
    age_days = round(age_seconds / 86400.0, 3)
    is_stale = age_seconds > STALE_CATALOG_DAYS * 86400.0
    warnings = [WARN_STALE_CATALOG_MIRROR] if is_stale else []
    return (age_days, is_stale, warnings)


class JlcpcbCatalogSyncer:
    """Downloads/reads CDFER ``source-db-v2`` SQLite and atomically builds ``jlcpcb.sqlite``."""

    def __init__(
        self,
        *,
        catalog_path: Path | None = None,
        source_url: str = CDFER_DEFAULT_URL,
        transport: httpx.BaseTransport | None = None,
        timeout_seconds: float = 180.0,
    ) -> None:
        self.catalog_path = (
            catalog_path if catalog_path is not None else resolve_jlcpcb_catalog_path()
        )
        self.source_url = source_url
        self.transport = transport
        self.timeout_seconds = timeout_seconds

    def sync_catalog(
        self,
        *,
        source_file: Path | None = None,
        source_url: str | None = None,
        catalog_path: Path | None = None,
        transport: httpx.BaseTransport | None = None,
        now: datetime | None = None,
    ) -> CatalogSyncResult:
        """Sync offline JLCPCB mirror from a local file or HTTP with ETag/304 & atomic swap."""
        target_path = catalog_path if catalog_path is not None else self.catalog_path
        url = source_url if source_url is not None else self.source_url
        http_transport = transport if transport is not None else self.transport
        sync_ts = now if now is not None else utc_now()
        if sync_ts.tzinfo is None:
            sync_ts = sync_ts.replace(tzinfo=UTC)

        if source_file is not None:
            if not source_file.is_file():
                raise CatalogSyncError(f"Source CDFER SQLite file not found: {source_file}")
            stat = source_file.stat()
            source_mtime = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
            return self._build_catalog_atomic(
                upstream_path=source_file,
                target_path=target_path,
                source_url=None,
                source_file=str(source_file),
                etag=None,
                synced_at=sync_ts,
                last_source_mtime=source_mtime,
            )

        existing_meta = _read_existing_meta(target_path)
        existing_etag = existing_meta.get("etag") or None
        headers: dict[str, str] = {
            "Accept-Encoding": "gzip",
            "User-Agent": "epf-catalog-sync/1.0",
        }
        if existing_etag:
            headers["If-None-Match"] = existing_etag

        target_path.parent.mkdir(parents=True, exist_ok=True)
        download_tmp = target_path.parent / f".jlcpcb-download-{uuid4().hex}.sqlite.tmp"
        try:
            with (
                httpx.Client(
                    transport=http_transport,
                    timeout=self.timeout_seconds,
                    follow_redirects=True,
                ) as client,
                client.stream("GET", url, headers=headers) as resp,
            ):
                if resp.status_code == 304:
                    if not existing_meta or not target_path.is_file():
                        raise CatalogSyncError(
                            "Received HTTP 304 Not Modified with no existing local catalog."
                        )
                    return self._build_not_modified_result(
                        target_path=target_path,
                        source_url=url,
                        existing_meta=existing_meta,
                        now=sync_ts,
                    )
                if resp.status_code != 200:
                    raise CatalogSyncError(
                        f"HTTP {resp.status_code} downloading JLCPCB catalog from {url}",
                        status_code=resp.status_code,
                    )
                resp_etag = resp.headers.get("etag")
                resp_last_mod = _parse_http_last_modified(resp.headers.get("last-modified"))
                with download_tmp.open("wb") as fh:
                    for chunk in resp.iter_bytes(chunk_size=1 << 16):
                        fh.write(chunk)
        except CatalogSyncError:
            download_tmp.unlink(missing_ok=True)
            raise
        except (httpx.HTTPError, OSError) as exc:
            download_tmp.unlink(missing_ok=True)
            raise CatalogSyncError(
                f"Download error fetching JLCPCB catalog from {url}: {exc}"
            ) from exc

        try:
            return self._build_catalog_atomic(
                upstream_path=download_tmp,
                target_path=target_path,
                source_url=url,
                source_file=None,
                etag=resp_etag,
                synced_at=sync_ts,
                last_source_mtime=resp_last_mod,
            )
        finally:
            download_tmp.unlink(missing_ok=True)

    def _build_not_modified_result(
        self,
        *,
        target_path: Path,
        source_url: str,
        existing_meta: Mapping[str, str],
        now: datetime,
    ) -> CatalogSyncResult:
        synced_at = _parse_iso_opt(existing_meta.get("synced_at")) or now
        last_mtime = _parse_iso_opt(existing_meta.get("last_source_mtime"))
        family_counts: dict[str, int] = {}
        raw_fc = existing_meta.get("family_counts_json")
        if raw_fc:
            try:
                loaded = orjson.loads(raw_fc)
                if isinstance(loaded, dict):
                    family_counts = {str(k): int(v) for k, v in loaded.items()}
            except (orjson.JSONDecodeError, ValueError, TypeError):
                pass
        _, _, warnings = _compute_staleness(
            synced_at=synced_at,
            last_source_mtime=last_mtime,
            now=now,
        )
        size_bytes = target_path.stat().st_size if target_path.is_file() else 0
        return CatalogSyncResult(
            provider=JLCPCB_PROVIDER,
            catalog_path=str(target_path),
            source_url=source_url,
            not_modified=True,
            etag=existing_meta.get("etag") or None,
            source_format=existing_meta.get("source_format") or CDFER_EXPECTED_FORMAT,
            synced_at=synced_at,
            last_source_mtime=last_mtime,
            total_rows=int(existing_meta.get("total_rows", "0") or 0),
            basic_count=int(existing_meta.get("basic_count", "0") or 0),
            preferred_count=int(existing_meta.get("preferred_count", "0") or 0),
            extended_count=int(existing_meta.get("extended_count", "0") or 0),
            family_counts=family_counts,
            size_bytes=size_bytes,
            warnings=warnings,
        )

    def _build_catalog_atomic(
        self,
        *,
        upstream_path: Path,
        target_path: Path,
        source_url: str | None,
        source_file: str | None,
        etag: str | None,
        synced_at: datetime,
        last_source_mtime: datetime | None,
    ) -> CatalogSyncResult:
        src_uri = _readonly_sqlite_uri(upstream_path)
        src_conn: sqlite3.Connection | None = None
        dst_conn: sqlite3.Connection | None = None
        target_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target_path.parent / f".{target_path.name}.{uuid4().hex}.tmp"

        try:
            try:
                src_conn = sqlite3.connect(src_uri, uri=True)
            except sqlite3.DatabaseError as exc:
                raise CatalogSyncError(f"Cannot open upstream SQLite file: {exc}") from exc

            source_format, comp_table, cols = _validate_upstream_sqlite(src_conn)

            dst_conn = sqlite3.connect(str(tmp_path))
            dst_conn.execute("PRAGMA journal_mode = OFF;")
            dst_conn.execute("PRAGMA synchronous = OFF;")
            dst_conn.execute("PRAGMA temp_store = MEMORY;")
            dst_conn.execute("PRAGMA page_size = 4096;")
            dst_conn.executescript(_CATALOG_DDL_SQL)

            ts_col = "fetched_at" if "fetched_at" in cols else "last_update"
            basic_expr = "basic" if "basic" in cols else "0"
            rohs_expr = "rohs" if "rohs" in cols else "NULL"
            asm_expr = "assembly_process" if "assembly_process" in cols else "NULL"

            select_sql = (
                f"SELECT lcsc, {ts_col}, category, subcategory, mfr, package, manufacturer, "
                f"library_type, preferred, {basic_expr}, stock, price, attrition, {rohs_expr}, "
                f"{asm_expr}, datasheet, description, attributes "
                f"FROM {comp_table}"
            )

            total_rows = 0
            skipped_low_stock = 0
            basic_count = 0
            preferred_count = 0
            extended_count = 0
            family_counts: dict[str, int] = dict.fromkeys(_FAMILY_TABLES, 0)
            min_row_ts: datetime | None = None
            max_row_ts: datetime | None = None

            parts_batch: list[tuple[Any, ...]] = []
            cap_batch: list[tuple[Any, ...]] = []
            res_batch: list[tuple[Any, ...]] = []
            mos_batch: list[tuple[Any, ...]] = []
            ind_batch: list[tuple[Any, ...]] = []
            dio_batch: list[tuple[Any, ...]] = []
            pwr_batch: list[tuple[Any, ...]] = []

            def _flush() -> None:
                assert dst_conn is not None
                if parts_batch:
                    dst_conn.executemany(
                        """
                        INSERT INTO jlc_parts (
                            lcsc_num, lcsc_code, manufacturer_norm, manufacturer_display,
                            mpn_norm, mpn_display, base_electrical_key, category,
                            raw_category, raw_subcategory, package_code, pcba_tier,
                            stock_qty, moq, order_multiple, unit_price_qty1,
                            price_csv, price_breaks_json, attrition_json,
                            rohs_status, assembly_process, datasheet_url,
                            datasheet_needs_jlc_headers, description, extra_json, fetched_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        parts_batch,
                    )
                    parts_batch.clear()
                if cap_batch:
                    dst_conn.executemany(
                        "INSERT INTO si_capacitors VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        cap_batch,
                    )
                    cap_batch.clear()
                if res_batch:
                    dst_conn.executemany(
                        "INSERT INTO si_resistors VALUES (?,?,?,?,?,?,?,?,?,?)",
                        res_batch,
                    )
                    res_batch.clear()
                if mos_batch:
                    dst_conn.executemany(
                        "INSERT INTO si_mosfets VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        mos_batch,
                    )
                    mos_batch.clear()
                if ind_batch:
                    dst_conn.executemany(
                        "INSERT INTO si_inductors VALUES (?,?,?,?,?,?,?,?,?,?)",
                        ind_batch,
                    )
                    ind_batch.clear()
                if dio_batch:
                    dst_conn.executemany(
                        "INSERT INTO si_diodes_tvs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        dio_batch,
                    )
                    dio_batch.clear()
                if pwr_batch:
                    dst_conn.executemany(
                        "INSERT INTO si_power_ics VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        pwr_batch,
                    )
                    pwr_batch.clear()

            for row in src_conn.execute(select_sql):
                (
                    raw_lcsc,
                    raw_ts,
                    raw_cat,
                    raw_subcat,
                    raw_mfr,
                    raw_pkg,
                    raw_mfg,
                    raw_lib,
                    raw_pref,
                    raw_basic,
                    raw_stock,
                    raw_price,
                    raw_attrition,
                    raw_rohs,
                    raw_asm,
                    raw_ds,
                    raw_desc,
                    raw_attrs,
                ) = row

                stock_qty = int(raw_stock or 0)
                if stock_qty < JLCPCB_MIN_STOCK:
                    skipped_low_stock += 1
                    continue

                lcsc_code = format_lcsc_code(raw_lcsc)
                lcsc_num = int(lcsc_code[1:])
                mfg_norm, mfg_disp = clean_jlcpcb_manufacturer(raw_mfg)
                mpn_disp = str(raw_mfr or "").strip()
                mpn_norm = normalize_mpn(mpn_disp)
                cat_norm, family_table = normalize_jlcpcb_category(raw_cat, raw_subcat)
                base_key = derive_base_electrical_key(mfg_norm, mpn_norm, cat_norm)
                pkg_norm = normalize_jlcpcb_package(raw_pkg)
                tier = canonical_pcba_tier(raw_lib, raw_basic, raw_pref)

                if tier == PcbaTier.BASIC.value:
                    basic_count += 1
                elif tier == PcbaTier.PREFERRED.value:
                    preferred_count += 1
                else:
                    extended_count += 1

                price_csv = str(raw_price or "").strip()
                price_breaks = parse_price_csv(price_csv)
                price_breaks_json = _dump_price_breaks_json(price_breaks)
                unit_price_qty1 = float(price_breaks[0].unit_price) if price_breaks else None
                attrition = parse_attrition_json(raw_attrition)
                attrition_json = orjson.dumps(attrition, option=orjson.OPT_SORT_KEYS).decode(
                    "utf-8"
                )
                moq = max(
                    1,
                    attrition.get("minPurchaseNum") or (price_breaks[0].qty if price_breaks else 1),
                )
                order_multiple = 1

                ds_url = str(raw_ds or "").strip() or None
                needs_jlc_hdrs = int(requires_jlcpcb_datasheet_headers(ds_url))
                rohs_status = "compliant" if raw_rohs == 1 else None
                desc = str(raw_desc or "").strip()
                row_ts = parse_row_timestamp(raw_ts, fallback=synced_at)
                if min_row_ts is None or row_ts < min_row_ts:
                    min_row_ts = row_ts
                if max_row_ts is None or row_ts > max_row_ts:
                    max_row_ts = row_ts

                attrs_dict: dict[str, Any] = {}
                if raw_attrs:
                    try:
                        parsed_attrs = orjson.loads(raw_attrs)
                        if isinstance(parsed_attrs, dict):
                            attrs_dict = parsed_attrs
                    except orjson.JSONDecodeError:
                        attrs_dict = {}

                extra_payload: dict[str, Any] = {
                    "datasheet_needs_jlc_headers": bool(needs_jlc_hdrs),
                }
                if family_table is None and attrs_dict:
                    # Keep compact attributes for unmaterialized families so queries can inspect.
                    extra_payload["attributes"] = attrs_dict
                extra_json = orjson.dumps(extra_payload, option=orjson.OPT_SORT_KEYS).decode(
                    "utf-8"
                )

                parts_batch.append(
                    (
                        lcsc_num,
                        lcsc_code,
                        mfg_norm,
                        mfg_disp,
                        mpn_norm,
                        mpn_disp,
                        base_key,
                        cat_norm,
                        str(raw_cat or ""),
                        str(raw_subcat or ""),
                        pkg_norm,
                        tier,
                        stock_qty,
                        moq,
                        order_multiple,
                        unit_price_qty1,
                        price_csv,
                        price_breaks_json,
                        attrition_json,
                        rohs_status,
                        str(raw_asm) if raw_asm is not None else None,
                        ds_url,
                        needs_jlc_hdrs,
                        desc,
                        extra_json,
                        row_ts.isoformat(),
                    )
                )

                if family_table == "si_capacitors":
                    si = _extract_capacitor_si(attrs_dict, desc)
                    cap_batch.append(
                        (
                            lcsc_code,
                            pkg_norm,
                            tier,
                            stock_qty,
                            unit_price_qty1,
                            si["capacitance_f"],
                            si["voltage_rating_v"],
                            si["dielectric"],
                            si["tolerance_pct"],
                            si["max_height_m"],
                            si["length_m"],
                            si["width_m"],
                        )
                    )
                    family_counts["si_capacitors"] += 1
                elif family_table == "si_resistors":
                    si = _extract_resistor_si(attrs_dict, desc)
                    res_batch.append(
                        (
                            lcsc_code,
                            pkg_norm,
                            tier,
                            stock_qty,
                            unit_price_qty1,
                            si["resistance_ohm"],
                            si["power_rating_w"],
                            si["tolerance_pct"],
                            si["temp_coeff_ppm_c"],
                            si["voltage_rating_v"],
                        )
                    )
                    family_counts["si_resistors"] += 1
                elif family_table == "si_mosfets":
                    si = _extract_mosfet_si(attrs_dict, desc)
                    mos_batch.append(
                        (
                            lcsc_code,
                            pkg_norm,
                            tier,
                            stock_qty,
                            unit_price_qty1,
                            si["vds_max_v"],
                            si["id_max_a"],
                            si["rds_on_ohm"],
                            si["rds_on_vgs_v"],
                            si["vgs_th_v"],
                            si["qg_c"],
                            si["channel_type"],
                        )
                    )
                    family_counts["si_mosfets"] += 1
                elif family_table == "si_inductors":
                    si = _extract_inductor_si(attrs_dict, desc)
                    ind_batch.append(
                        (
                            lcsc_code,
                            pkg_norm,
                            tier,
                            stock_qty,
                            unit_price_qty1,
                            si["inductance_h"],
                            si["current_rating_a"],
                            si["dcr_ohm"],
                            si["saturation_current_a"],
                            si["shielded"],
                        )
                    )
                    family_counts["si_inductors"] += 1
                elif family_table == "si_diodes_tvs":
                    si = _extract_diode_tvs_si(attrs_dict, desc)
                    dio_batch.append(
                        (
                            lcsc_code,
                            pkg_norm,
                            tier,
                            stock_qty,
                            unit_price_qty1,
                            si["vrrm_v"],
                            si["vrwm_v"],
                            si["vf_v"],
                            si["if_avg_a"],
                            si["cj_f"],
                            si["esd_kv"],
                            si["breakdown_v"],
                        )
                    )
                    family_counts["si_diodes_tvs"] += 1
                elif family_table == "si_power_ics":
                    si = _extract_power_ic_si(attrs_dict, str(raw_subcat or ""), desc)
                    pwr_batch.append(
                        (
                            lcsc_code,
                            pkg_norm,
                            tier,
                            stock_qty,
                            unit_price_qty1,
                            si["vin_min_v"],
                            si["vin_max_v"],
                            si["vout_min_v"],
                            si["vout_max_v"],
                            si["iout_max_a"],
                            si["iq_a"],
                            si["fsw_hz"],
                            si["topology"],
                        )
                    )
                    family_counts["si_power_ics"] += 1

                total_rows += 1
                if len(parts_batch) >= 10000:
                    _flush()

            _flush()

            meta_entries = [
                ("snapshot_version", CATALOG_SCHEMA_VERSION),
                ("provider", JLCPCB_PROVIDER),
                ("source_url", source_url or ""),
                ("source_file", source_file or ""),
                ("etag", etag or ""),
                ("synced_at", synced_at.isoformat()),
                ("source_format", source_format),
                ("total_rows", str(total_rows)),
                ("basic_count", str(basic_count)),
                ("preferred_count", str(preferred_count)),
                ("extended_count", str(extended_count)),
                (
                    "family_counts_json",
                    orjson.dumps(family_counts, option=orjson.OPT_SORT_KEYS).decode("utf-8"),
                ),
                (
                    "last_source_mtime",
                    last_source_mtime.isoformat() if last_source_mtime is not None else "",
                ),
                ("min_row_fetched_at", min_row_ts.isoformat() if min_row_ts is not None else ""),
                ("max_row_fetched_at", max_row_ts.isoformat() if max_row_ts is not None else ""),
            ]
            dst_conn.executemany(
                "INSERT INTO catalog_meta (key, value) VALUES (?, ?)",
                meta_entries,
            )
            dst_conn.executescript(_CATALOG_INDEXES_SQL)
            dst_conn.commit()
            dst_conn.execute("PRAGMA journal_mode = DELETE;")
            dst_conn.close()
            dst_conn = None
            src_conn.close()
            src_conn = None

            os.replace(tmp_path, target_path)
            size_bytes = target_path.stat().st_size
            _, _, warnings = _compute_staleness(
                synced_at=synced_at,
                last_source_mtime=last_source_mtime,
                now=synced_at,
            )
            return CatalogSyncResult(
                provider=JLCPCB_PROVIDER,
                catalog_path=str(target_path),
                source_url=source_url,
                source_file=source_file,
                not_modified=False,
                etag=etag,
                source_format=source_format,
                synced_at=synced_at,
                last_source_mtime=last_source_mtime,
                total_rows=total_rows,
                skipped_low_stock=skipped_low_stock,
                basic_count=basic_count,
                preferred_count=preferred_count,
                extended_count=extended_count,
                family_counts=family_counts,
                size_bytes=size_bytes,
                warnings=warnings,
            )
        except CatalogSyncError:
            raise
        except (sqlite3.DatabaseError, OSError, ValueError) as exc:
            raise CatalogSyncError(f"Failed building JLCPCB offline catalog: {exc}") from exc
        finally:
            if dst_conn is not None:
                dst_conn.close()
            if src_conn is not None:
                src_conn.close()
            tmp_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Read-only SI & FTS5 Query Engine
# ---------------------------------------------------------------------------


def _parse_iso_opt(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    try:
        dt_val = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt_val if dt_val.tzinfo is not None else dt_val.replace(tzinfo=UTC)


def _escape_fts5(query: str) -> str:
    cleaned = query.replace("\x00", " ")
    tokens = [tok.strip() for tok in cleaned.split() if tok.strip()]
    if not tokens:
        return '""'
    return " ".join('"' + tok.replace('"', '""') + '"' for tok in tokens)


# Mapping from constraint attr_key -> (family_table, sql_column, kind)
# kind: 'float' | 'str_upper' | 'str_lower' | 'bool_int' | 'esd_kv'
_SI_ATTR_MAP: dict[str, dict[str, tuple[str, str]]] = {
    "si_capacitors": {
        "capacitance_f": ("capacitance_f", "float"),
        "voltage_rating_v": ("voltage_rating_v", "float"),
        "voltage_rated_v": ("voltage_rating_v", "float"),
        "dielectric": ("dielectric", "str_upper"),
        "tolerance_pct": ("tolerance_pct", "float"),
        "max_height_m": ("max_height_m", "float"),
        "length_m": ("length_m", "float"),
        "width_m": ("width_m", "float"),
    },
    "si_resistors": {
        "resistance_ohm": ("resistance_ohm", "float"),
        "power_rating_w": ("power_rating_w", "float"),
        "power_w": ("power_rating_w", "float"),
        "tolerance_pct": ("tolerance_pct", "float"),
        "temp_coeff_ppm_c": ("temp_coeff_ppm_c", "float"),
        "tcr_ppm_per_c": ("temp_coeff_ppm_c", "float"),
        "voltage_rating_v": ("voltage_rating_v", "float"),
        "max_working_v": ("voltage_rating_v", "float"),
    },
    "si_mosfets": {
        "vds_max_v": ("vds_max_v", "float"),
        "v_ds_max_v": ("vds_max_v", "float"),
        "id_max_a": ("id_max_a", "float"),
        "i_d_cont_a": ("id_max_a", "float"),
        "rds_on_ohm": ("rds_on_ohm", "float"),
        "rds_on_vgs_v": ("rds_on_vgs_v", "float"),
        "vgs_th_v": ("vgs_th_v", "float"),
        "v_gs_th_v": ("vgs_th_v", "float"),
        "vgs_th_max_v": ("vgs_th_v", "float"),
        "qg_c": ("qg_c", "float"),
        "q_g_c": ("qg_c", "float"),
        "channel_type": ("channel_type", "str_upper"),
        "polarity": ("channel_type", "str_upper"),
    },
    "si_inductors": {
        "inductance_h": ("inductance_h", "float"),
        "current_rating_a": ("current_rating_a", "float"),
        "i_rms_a": ("current_rating_a", "float"),
        "dcr_ohm": ("dcr_ohm", "float"),
        "saturation_current_a": ("saturation_current_a", "float"),
        "i_sat_a": ("saturation_current_a", "float"),
        "shielded": ("shielded", "bool_int"),
        "shielded_bool": ("shielded", "bool_int"),
    },
    "si_diodes_tvs": {
        "vrrm_v": ("vrrm_v", "float"),
        "v_rrm_v": ("vrrm_v", "float"),
        "vrwm_v": ("vrwm_v", "float"),
        "v_rwm_v": ("vrwm_v", "float"),
        "vf_v": ("vf_v", "float"),
        "v_f_v": ("vf_v", "float"),
        "if_avg_a": ("if_avg_a", "float"),
        "i_f_max_a": ("if_avg_a", "float"),
        "cj_f": ("cj_f", "float"),
        "capacitance_j_f": ("cj_f", "float"),
        "esd_kv": ("esd_kv", "esd_kv"),
        "esd_air_kv": ("esd_kv", "esd_kv"),
        "breakdown_v": ("breakdown_v", "float"),
        "v_br_v": ("breakdown_v", "float"),
    },
    "si_power_ics": {
        "vin_min_v": ("vin_min_v", "float"),
        "v_in_min_v": ("vin_min_v", "float"),
        "vin_max_v": ("vin_max_v", "float"),
        "v_in_max_v": ("vin_max_v", "float"),
        "vout_min_v": ("vout_min_v", "float"),
        "v_out_min_v": ("vout_min_v", "float"),
        "vout_max_v": ("vout_max_v", "float"),
        "v_out_max_v": ("vout_max_v", "float"),
        "iout_max_a": ("iout_max_a", "float"),
        "i_out_max_a": ("iout_max_a", "float"),
        "iq_a": ("iq_a", "float"),
        "i_q_a": ("iq_a", "float"),
        "fsw_hz": ("fsw_hz", "float"),
        "f_sw_hz": ("fsw_hz", "float"),
        "topology": ("topology", "str_lower"),
    },
}

_ATTR_UNIQUE_FAMILY: dict[str, str] = {}
_attr_hits: dict[str, list[str]] = {}
for _ftbl, _fmap in _SI_ATTR_MAP.items():
    for _ak in _fmap:
        _attr_hits.setdefault(_ak, []).append(_ftbl)
for _ak, _ftbls in _attr_hits.items():
    if len(_ftbls) == 1:
        _ATTR_UNIQUE_FAMILY[_ak] = _ftbls[0]


def _append_sql_comparison(
    clauses: list[str],
    params: list[Any],
    col_sql: str,
    kind: str,
    constraint: ParsedConstraint,
) -> None:
    op = constraint.operator
    if kind == "float" or kind == "esd_kv":
        if constraint.target_num is None:
            raise ValueError(
                f"Constraint {constraint.raw!r} requires a numeric target for {col_sql}."
            )
        target = float(constraint.target_num)
        if kind == "esd_kv" and constraint.target_unit == "V":
            target = target / 1000.0
        if op == "==":
            tol = max(1e-18, abs(target) * 1e-6)
            clauses.append(f"{col_sql} BETWEEN ? AND ?")
            params.extend([target - tol, target + tol])
        elif op == "!=":
            tol = max(1e-18, abs(target) * 1e-6)
            clauses.append(f"({col_sql} < ? OR {col_sql} > ?)")
            params.extend([target - tol, target + tol])
        else:
            clauses.append(f"{col_sql} {op} ?")
            params.append(target)
    elif kind == "bool_int":
        if constraint.target_bool is None:
            raise ValueError(
                f"Constraint {constraint.raw!r} requires a boolean target for {col_sql}."
            )
        val_int = 1 if constraint.target_bool else 0
        sql_op = "=" if op == "==" else "!="
        clauses.append(f"{col_sql} {sql_op} ?")
        params.append(val_int)
    elif kind in ("str_upper", "str_lower"):
        raw_str = constraint.target_str
        if raw_str is None:
            raise ValueError(
                f"Constraint {constraint.raw!r} requires a string target for {col_sql}."
            )
        val_str = raw_str.strip().upper() if kind == "str_upper" else raw_str.strip().lower()
        if col_sql.endswith("dielectric") and val_str in _DIEL_NORM:
            val_str = _DIEL_NORM[val_str]
        if col_sql.endswith("channel_type"):
            parsed_ch = _parse_channel_type(val_str)
            if parsed_ch is not None:
                val_str = parsed_ch
        sql_op = "=" if op == "==" else "!="
        clauses.append(f"{col_sql} {sql_op} ?")
        params.append(val_str)


class JlcpcbCatalog:
    """Strictly read-only query interface over ``<epf_home>/catalogs/jlcpcb.sqlite``."""

    def __init__(self, catalog_path: Path | None = None) -> None:
        self.catalog_path = (
            catalog_path if catalog_path is not None else resolve_jlcpcb_catalog_path()
        )
        self._conn: sqlite3.Connection | None = None
        self._ro_tmpdir: tempfile.TemporaryDirectory[str] | None = None

    def _open_readonly(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        if not self.catalog_path.is_file():
            raise FileNotFoundError(
                f"Offline JLCPCB catalog not found at {self.catalog_path}; "
                "run `epf catalog sync --provider jlcpcb`."
            )
        conn, tmpdir = open_readonly_sqlite_connection(self.catalog_path)
        conn.execute("PRAGMA mmap_size = 536870912;")
        conn.execute("PRAGMA cache_size = -65536;")
        self._conn = conn
        self._ro_tmpdir = tmpdir
        return conn

    def close(self) -> None:
        try:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
        finally:
            if self._ro_tmpdir is not None:
                self._ro_tmpdir.cleanup()
                self._ro_tmpdir = None

    def __enter__(self) -> JlcpcbCatalog:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @property
    def exists(self) -> bool:
        return self.catalog_path.is_file()

    def status(self, *, now: datetime | None = None) -> CatalogStatus:
        """Return read-only catalog health, counts, and staleness warnings (no file creation)."""
        ref_now = now if now is not None else utc_now()
        if not self.catalog_path.is_file():
            return CatalogStatus(
                provider=JLCPCB_PROVIDER,
                catalog_path=str(self.catalog_path),
                exists=False,
                warnings=[
                    f"Offline JLCPCB catalog not found at {self.catalog_path}; "
                    "run `epf catalog sync --provider jlcpcb`."
                ],
            )

        conn = self._open_readonly()
        meta = {
            str(r["key"]): str(r["value"])
            for r in conn.execute("SELECT key, value FROM catalog_meta").fetchall()
        }
        synced_at = _parse_iso_opt(meta.get("synced_at"))
        last_mtime = _parse_iso_opt(meta.get("last_source_mtime"))
        age_days, is_stale, warnings = _compute_staleness(
            synced_at=synced_at,
            last_source_mtime=last_mtime,
            now=ref_now,
        )
        family_counts: dict[str, int] = {}
        raw_fc = meta.get("family_counts_json")
        if raw_fc:
            try:
                loaded = orjson.loads(raw_fc)
                if isinstance(loaded, dict):
                    family_counts = {str(k): int(v) for k, v in loaded.items()}
            except (orjson.JSONDecodeError, ValueError, TypeError):
                pass
        return CatalogStatus(
            provider=JLCPCB_PROVIDER,
            catalog_path=str(self.catalog_path),
            exists=True,
            size_bytes=self.catalog_path.stat().st_size,
            source_url=meta.get("source_url") or None,
            source_format=meta.get("source_format") or None,
            etag=meta.get("etag") or None,
            synced_at=synced_at,
            last_source_mtime=last_mtime,
            age_days=age_days,
            is_stale=is_stale,
            total_rows=int(meta.get("total_rows", "0") or 0),
            basic_count=int(meta.get("basic_count", "0") or 0),
            preferred_count=int(meta.get("preferred_count", "0") or 0),
            extended_count=int(meta.get("extended_count", "0") or 0),
            family_counts=family_counts,
            min_row_fetched_at=_parse_iso_opt(meta.get("min_row_fetched_at")),
            max_row_fetched_at=_parse_iso_opt(meta.get("max_row_fetched_at")),
            warnings=warnings,
        )

    def _hydrate_candidate(
        self,
        conn: sqlite3.Connection,
        part_row: sqlite3.Row,
        *,
        si_table: str | None = None,
        si_row: Mapping[str, Any] | None = None,
    ) -> PartCandidate:
        lcsc_code = str(part_row["lcsc_code"])
        mfg_norm = str(part_row["manufacturer_norm"])
        mfg_disp = str(part_row["manufacturer_display"])
        mpn_norm = str(part_row["mpn_norm"])
        mpn_disp = str(part_row["mpn_display"])
        base_key = str(part_row["base_electrical_key"])
        category = part_row["category"]
        pkg_code = str(part_row["package_code"]) or None
        row_fetched_at = _parse_iso_opt(str(part_row["fetched_at"])) or utc_now()

        if si_row is None and category in _CATEGORY_TO_FAMILY_TABLE:
            target_tbl = _CATEGORY_TO_FAMILY_TABLE[str(category)]
            fetched_si = conn.execute(
                f"SELECT * FROM {target_tbl} WHERE lcsc_code = ?",
                (lcsc_code,),
            ).fetchone()
            if fetched_si is not None:
                si_table = target_tbl
                si_row = dict(fetched_si)

        length_m = si_row.get("length_m") if si_row and si_table == "si_capacitors" else None
        width_m = si_row.get("width_m") if si_row and si_table == "si_capacitors" else None
        max_height_m = (
            si_row.get("max_height_m") if si_row and si_table == "si_capacitors" else None
        )

        part = CanonicalPart(
            part_id=f"{JLCPCB_PROVIDER}:{lcsc_code}",
            manufacturer_norm=mfg_norm,
            manufacturer_display=mfg_disp,
            mpn_norm=mpn_norm,
            mpn_display=mpn_disp,
            base_electrical_key=base_key,
            category=str(category) if category is not None else None,
            rohs_status=part_row["rohs_status"],
            package_code=pkg_code,
            length_m=float(length_m) if length_m is not None else None,
            width_m=float(width_m) if width_m is not None else None,
            max_height_m=float(max_height_m) if max_height_m is not None else None,
            primary_datasheet_url=part_row["datasheet_url"],
            description=part_row["description"] or None,
            created_at=row_fetched_at,
            updated_at=row_fetched_at,
        )

        price_breaks = _load_price_breaks_json(str(part_row["price_breaks_json"]))
        offer = DistributorOffer(
            provider=JLCPCB_PROVIDER,
            distributor_sku=lcsc_code,
            part_id=part.part_id,
            packaging_type=PackagingType.UNKNOWN,
            moq=max(1, int(part_row["moq"])),
            order_multiple=max(1, int(part_row["order_multiple"])),
            stock_qty=int(part_row["stock_qty"]),
            price_breaks=price_breaks,
            pcba_tier=PcbaTier(str(part_row["pcba_tier"])),
            product_url=f"https://www.lcsc.com/product-detail/{lcsc_code}.html",
            fetched_at=row_fetched_at,
            ttl_seconds=STALE_CATALOG_DAYS * 86400,
        )

        claims = self._build_claims(
            part=part,
            si_table=si_table,
            si_row=si_row,
            row_fetched_at=row_fetched_at,
        )

        attrition: dict[str, Any] = {}
        try:
            loaded_att = orjson.loads(str(part_row["attrition_json"]))
            if isinstance(loaded_att, dict):
                attrition = loaded_att
        except orjson.JSONDecodeError:
            pass

        extra_meta: dict[str, Any] = {}
        try:
            loaded_extra = orjson.loads(str(part_row["extra_json"]))
            if isinstance(loaded_extra, dict):
                extra_meta = loaded_extra
        except orjson.JSONDecodeError:
            pass

        raw_payload: dict[str, Any] = {
            "lcsc_code": lcsc_code,
            "raw_category": str(part_row["raw_category"]),
            "raw_subcategory": str(part_row["raw_subcategory"]),
            "attrition": attrition,
            "datasheet_needs_jlc_headers": bool(part_row["datasheet_needs_jlc_headers"]),
            "assembly_process": part_row["assembly_process"],
        }
        if "attributes" in extra_meta:
            raw_payload["attributes"] = extra_meta["attributes"]

        return PartCandidate(
            part=part,
            offers=[offer],
            claims=claims,
            raw_payload=raw_payload,
        )

    @staticmethod
    def _build_claims(
        *,
        part: CanonicalPart,
        si_table: str | None,
        si_row: Mapping[str, Any] | None,
        row_fetched_at: datetime,
    ) -> list[SpecClaim]:
        if si_table is None or si_row is None:
            return []
        source_ref = SourceRef(provider=JLCPCB_PROVIDER, fetched_at=row_fetched_at)
        claims: list[SpecClaim] = []

        def _add_scalar(
            attr_key: str,
            val: Any,
            unit: str,
            *,
            conditions: dict[str, Any] | None = None,
        ) -> None:
            if val is None:
                return
            fval = float(val)
            if not math.isfinite(fval):
                return
            claims.append(
                SpecClaim(
                    subject_key=part.base_electrical_key,
                    package_code=part.package_code,
                    attr_key=attr_key,
                    value_type=ValueType.SCALAR,
                    value_json={"value": fval, "unit": unit},
                    conditions_json=conditions or {},
                    source_tier=SourceTier.DISTRIBUTOR_API,
                    source_ref=source_ref,
                    extractor_id=JLCPCB_EXTRACTOR_ID,
                    created_at=row_fetched_at,
                )
            )

        def _add_enum(attr_key: str, val: Any) -> None:
            if val is None or not str(val).strip():
                return
            claims.append(
                SpecClaim(
                    subject_key=part.base_electrical_key,
                    package_code=part.package_code,
                    attr_key=attr_key,
                    value_type=ValueType.ENUM,
                    value_json={"value": str(val).strip()},
                    conditions_json={},
                    source_tier=SourceTier.DISTRIBUTOR_API,
                    source_ref=source_ref,
                    extractor_id=JLCPCB_EXTRACTOR_ID,
                    created_at=row_fetched_at,
                )
            )

        def _add_bool(attr_key: str, val: Any) -> None:
            if val is None:
                return
            claims.append(
                SpecClaim(
                    subject_key=part.base_electrical_key,
                    package_code=part.package_code,
                    attr_key=attr_key,
                    value_type=ValueType.BOOL,
                    value_json={"value": bool(val)},
                    conditions_json={},
                    source_tier=SourceTier.DISTRIBUTOR_API,
                    source_ref=source_ref,
                    extractor_id=JLCPCB_EXTRACTOR_ID,
                    created_at=row_fetched_at,
                )
            )

        if si_table == "si_capacitors":
            _add_scalar("capacitance_f", si_row.get("capacitance_f"), "F")
            _add_scalar("voltage_rated_v", si_row.get("voltage_rating_v"), "V")
            _add_enum("dielectric", si_row.get("dielectric"))
            _add_scalar("tolerance_pct", si_row.get("tolerance_pct"), "pct")
        elif si_table == "si_resistors":
            _add_scalar("resistance_ohm", si_row.get("resistance_ohm"), "ohm")
            _add_scalar("power_w", si_row.get("power_rating_w"), "W")
            _add_scalar("tolerance_pct", si_row.get("tolerance_pct"), "pct")
            _add_scalar("tcr_ppm_per_c", si_row.get("temp_coeff_ppm_c"), "ppm_per_C")
            _add_scalar("max_working_v", si_row.get("voltage_rating_v"), "V")
        elif si_table == "si_mosfets":
            _add_enum("polarity", si_row.get("channel_type"))
            _add_scalar("v_ds_max_v", si_row.get("vds_max_v"), "V")
            _add_scalar("i_d_cont_a", si_row.get("id_max_a"), "A")
            rds_cond: dict[str, Any] = {}
            if si_row.get("rds_on_vgs_v") is not None:
                rds_cond["vgs_v"] = float(si_row["rds_on_vgs_v"])
            _add_scalar("rds_on_ohm", si_row.get("rds_on_ohm"), "ohm", conditions=rds_cond)
            _add_scalar("v_gs_th_v", si_row.get("vgs_th_v"), "V")
            _add_scalar("q_g_c", si_row.get("qg_c"), "C")
        elif si_table == "si_inductors":
            _add_scalar("inductance_h", si_row.get("inductance_h"), "H")
            _add_scalar("i_rms_a", si_row.get("current_rating_a"), "A")
            _add_scalar("dcr_ohm", si_row.get("dcr_ohm"), "ohm")
            _add_scalar("i_sat_a", si_row.get("saturation_current_a"), "A")
            _add_bool("shielded_bool", si_row.get("shielded"))
        elif si_table == "si_diodes_tvs":
            _add_scalar("v_rrm_v", si_row.get("vrrm_v"), "V")
            _add_scalar("v_rwm_v", si_row.get("vrwm_v"), "V")
            _add_scalar("v_f_v", si_row.get("vf_v"), "V")
            _add_scalar("i_f_max_a", si_row.get("if_avg_a"), "A")
            _add_scalar("capacitance_j_f", si_row.get("cj_f"), "F")
            if si_row.get("esd_kv") is not None:
                _add_scalar("esd_air_kv", float(si_row["esd_kv"]) * 1000.0, "V")
            _add_scalar("v_br_v", si_row.get("breakdown_v"), "V")
        elif si_table == "si_power_ics":
            _add_enum("topology", si_row.get("topology"))
            _add_scalar("v_in_min_v", si_row.get("vin_min_v"), "V")
            _add_scalar("v_in_max_v", si_row.get("vin_max_v"), "V")
            _add_scalar("v_out_min_v", si_row.get("vout_min_v"), "V")
            _add_scalar("v_out_max_v", si_row.get("vout_max_v"), "V")
            _add_scalar("i_out_max_a", si_row.get("iout_max_a"), "A")
            _add_scalar("i_q_a", si_row.get("iq_a"), "A")
            _add_scalar("f_sw_hz", si_row.get("fsw_hz"), "Hz")

        return claims

    def get_by_lcsc(self, lcsc_code: str) -> PartCandidate | None:
        """Fetch a single component by LCSC code (e.g. ``'C15525'`` or ``'15525'``)."""
        if not self.catalog_path.is_file():
            return None
        try:
            norm = format_lcsc_code(lcsc_code)
        except ValueError:
            return None
        conn = self._open_readonly()
        row = conn.execute(
            "SELECT * FROM jlc_parts WHERE lcsc_code = ?",
            (norm,),
        ).fetchone()
        if row is None:
            return None
        return self._hydrate_candidate(conn, row)

    def lookup_by_mpn(
        self,
        mpn_norm: str,
        manufacturer_norm: str | None = None,
    ) -> list[PartCandidate]:
        """Look up components by normalized MPN (and optional canonical manufacturer)."""
        if not self.catalog_path.is_file():
            return []
        target_mpn = normalize_mpn(mpn_norm)
        if not target_mpn:
            return []
        conn = self._open_readonly()
        if manufacturer_norm is not None:
            target_mfg = canonicalize_manufacturer(manufacturer_norm)
            rows = conn.execute(
                """
                SELECT * FROM jlc_parts
                WHERE mpn_norm = ? AND manufacturer_norm = ?
                ORDER BY pcba_tier = 'basic' DESC, pcba_tier = 'preferred' DESC, stock_qty DESC
                """,
                (target_mpn, target_mfg),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM jlc_parts
                WHERE mpn_norm = ?
                ORDER BY pcba_tier = 'basic' DESC, pcba_tier = 'preferred' DESC, stock_qty DESC
                """,
                (target_mpn,),
            ).fetchall()
        return [self._hydrate_candidate(conn, r) for r in rows]

    def search(
        self,
        query: str = "",
        *,
        category: str | None = None,
        constraints: Sequence[ParsedConstraint | str] | None = None,
        pcba_tier: PcbaTier | str | None = None,
        basic_or_preferred_only: bool = False,
        in_stock_only: bool = True,
        min_stock: int | None = None,
        package_code: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[PartCandidate]:
        """Execute offline FTS5 and/or typed SI-indexed parametric queries."""
        if not self.catalog_path.is_file() or limit < 1:
            return []
        effective_offset = max(0, offset)

        parsed_constraints: list[ParsedConstraint] = []
        for item in constraints or ():
            if isinstance(item, ParsedConstraint):
                parsed_constraints.append(item)
            else:
                parsed_constraints.append(parse_constraint(item))

        canonical_cat: str | None = None
        if category:
            cat_key = category.strip().lower()
            canonical_cat = _CATEGORY_ALIASES.get(cat_key, cat_key)

        family_table: str | None = (
            _CATEGORY_TO_FAMILY_TABLE.get(canonical_cat) if canonical_cat else None
        )
        if family_table is None and parsed_constraints:
            for c in parsed_constraints:
                inferred = _ATTR_UNIQUE_FAMILY.get(c.attr_key)
                if inferred is not None:
                    family_table = inferred
                    break

        tier_filter: str | None = None
        if pcba_tier is not None:
            tier_filter = (
                pcba_tier.value
                if isinstance(pcba_tier, PcbaTier)
                else str(pcba_tier).strip().lower()
            )

        effective_min_stock = (
            min_stock if min_stock is not None else (JLCPCB_MIN_STOCK if in_stock_only else 0)
        )
        pkg_filter = normalize_jlcpcb_package(package_code) if package_code else None
        cleaned_query = query.strip()

        conn = self._open_readonly()

        use_si_family = family_table is not None and any(
            c.attr_key in _SI_ATTR_MAP.get(family_table, {}) for c in parsed_constraints
        )
        if use_si_family and family_table is not None:
            return self._search_si_family(
                conn=conn,
                family_table=family_table,
                query=cleaned_query,
                constraints=parsed_constraints,
                tier_filter=tier_filter,
                basic_or_preferred_only=basic_or_preferred_only,
                min_stock=effective_min_stock,
                pkg_filter=pkg_filter,
                limit=limit,
                offset=effective_offset,
            )

        return self._search_base_or_fts(
            conn=conn,
            query=cleaned_query,
            canonical_cat=canonical_cat,
            constraints=parsed_constraints,
            tier_filter=tier_filter,
            basic_or_preferred_only=basic_or_preferred_only,
            min_stock=effective_min_stock,
            pkg_filter=pkg_filter,
            limit=limit,
            offset=effective_offset,
        )

    def _search_si_family(
        self,
        *,
        conn: sqlite3.Connection,
        family_table: str,
        query: str,
        constraints: Sequence[ParsedConstraint],
        tier_filter: str | None,
        basic_or_preferred_only: bool,
        min_stock: int,
        pkg_filter: str | None,
        limit: int,
        offset: int = 0,
    ) -> list[PartCandidate]:
        attr_map = _SI_ATTR_MAP[family_table]
        clauses: list[str] = []
        params: list[Any] = []
        needs_base_join = bool(query)

        if min_stock > 0:
            clauses.append("s.stock_qty >= ?")
            params.append(min_stock)
        if basic_or_preferred_only:
            clauses.append("s.pcba_tier IN ('basic', 'preferred')")
        elif tier_filter:
            clauses.append("s.pcba_tier = ?")
            params.append(tier_filter)
        if pkg_filter:
            clauses.append("s.package_code = ?")
            params.append(pkg_filter)

        for c in constraints:
            if c.attr_key == "package_code" and c.target_str is not None:
                sql_op = "=" if c.operator == "==" else "!="
                clauses.append(f"s.package_code {sql_op} ?")
                params.append(normalize_jlcpcb_package(c.target_str))
            elif c.attr_key == "pcba_tier" and c.target_str is not None:
                sql_op = "=" if c.operator == "==" else "!="
                clauses.append(f"s.pcba_tier {sql_op} ?")
                params.append(c.target_str.strip().lower())
            elif c.attr_key == "stock_qty" and c.target_num is not None:
                _append_sql_comparison(clauses, params, "s.stock_qty", "float", c)
            elif c.attr_key == "manufacturer_norm" and c.target_str is not None:
                needs_base_join = True
                sql_op = "=" if c.operator == "==" else "!="
                clauses.append(f"p.manufacturer_norm {sql_op} ?")
                params.append(canonicalize_manufacturer(c.target_str))
            elif c.attr_key in attr_map:
                col_name, kind = attr_map[c.attr_key]
                _append_sql_comparison(clauses, params, f"s.{col_name}", kind, c)
                # Enforce exact test Vgs condition on MOSFET rds_on_ohm queries!
                if (
                    family_table == "si_mosfets"
                    and col_name == "rds_on_ohm"
                    and "vgs_v" in c.conditions
                ):
                    target_vgs = abs(float(c.conditions["vgs_v"]))
                    tol_vgs = max(0.05, target_vgs * 0.02)
                    clauses.append("s.rds_on_vgs_v BETWEEN ? AND ?")
                    params.extend([target_vgs - tol_vgs, target_vgs + tol_vgs])
            else:
                # Unknown attribute for this family -> return empty cleanly (never false match)
                return []

        where_sql = " AND ".join(clauses) if clauses else "1 = 1"
        safe_offset = min(_MAX_SQLITE_INT64, max(0, offset))

        if needs_base_join:
            from_sql = f"{family_table} s JOIN jlc_parts p ON p.lcsc_code = s.lcsc_code"
            if query:
                from_sql += " JOIN jlc_parts_fts f ON p.rowid = f.rowid"
                where_sql += " AND jlc_parts_fts MATCH ?"
                params.append(_escape_fts5(query))
            sql = (
                f"SELECT s.lcsc_code FROM {from_sql} "
                f"WHERE {where_sql} "
                "ORDER BY s.pcba_tier = 'basic' DESC, s.pcba_tier = 'preferred' DESC, "
                "s.unit_price_qty1 IS NULL ASC, s.unit_price_qty1 ASC, "
                "s.stock_qty DESC, s.lcsc_code ASC "
                "LIMIT ? OFFSET ?"
            )
            params.extend([limit, safe_offset])
            matched_codes = [str(r[0]) for r in conn.execute(sql, params).fetchall()]
        else:
            # Pure covering index / single-table SI query first, then hydrate top-N rows by PK.
            sql = (
                f"SELECT s.* FROM {family_table} s "
                f"WHERE {where_sql} "
                "ORDER BY s.pcba_tier = 'basic' DESC, s.pcba_tier = 'preferred' DESC, "
                "s.unit_price_qty1 IS NULL ASC, s.unit_price_qty1 ASC, "
                "s.stock_qty DESC, s.lcsc_code ASC "
                "LIMIT ? OFFSET ?"
            )
            params.extend([limit, safe_offset])
            si_rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
            if not si_rows:
                return []
            placeholders = ",".join("?" for _ in si_rows)
            codes = [str(r["lcsc_code"]) for r in si_rows]
            part_rows_by_code = {
                str(pr["lcsc_code"]): pr
                for pr in conn.execute(
                    f"SELECT * FROM jlc_parts WHERE lcsc_code IN ({placeholders})",
                    codes,
                ).fetchall()
            }
            return [
                self._hydrate_candidate(
                    conn,
                    part_rows_by_code[str(sr["lcsc_code"])],
                    si_table=family_table,
                    si_row=sr,
                )
                for sr in si_rows
                if str(sr["lcsc_code"]) in part_rows_by_code
            ]

        if not matched_codes:
            return []
        placeholders = ",".join("?" for _ in matched_codes)
        part_rows_by_code = {
            str(pr["lcsc_code"]): pr
            for pr in conn.execute(
                f"SELECT * FROM jlc_parts WHERE lcsc_code IN ({placeholders})",
                matched_codes,
            ).fetchall()
        }
        si_rows_by_code = {
            str(sr["lcsc_code"]): dict(sr)
            for sr in conn.execute(
                f"SELECT * FROM {family_table} WHERE lcsc_code IN ({placeholders})",
                matched_codes,
            ).fetchall()
        }
        return [
            self._hydrate_candidate(
                conn,
                part_rows_by_code[code],
                si_table=family_table,
                si_row=si_rows_by_code.get(code),
            )
            for code in matched_codes
            if code in part_rows_by_code
        ]

    def _search_base_or_fts(
        self,
        *,
        conn: sqlite3.Connection,
        query: str,
        canonical_cat: str | None,
        constraints: Sequence[ParsedConstraint],
        tier_filter: str | None,
        basic_or_preferred_only: bool,
        min_stock: int,
        pkg_filter: str | None,
        limit: int,
        offset: int = 0,
    ) -> list[PartCandidate]:
        clauses: list[str] = []
        params: list[Any] = []

        if min_stock > 0:
            clauses.append("p.stock_qty >= ?")
            params.append(min_stock)
        if canonical_cat:
            clauses.append("p.category = ?")
            params.append(canonical_cat)
        if basic_or_preferred_only:
            clauses.append("p.pcba_tier IN ('basic', 'preferred')")
        elif tier_filter:
            clauses.append("p.pcba_tier = ?")
            params.append(tier_filter)
        if pkg_filter:
            clauses.append("p.package_code = ?")
            params.append(pkg_filter)

        for c in constraints:
            if c.attr_key == "package_code" and c.target_str is not None:
                sql_op = "=" if c.operator == "==" else "!="
                clauses.append(f"p.package_code {sql_op} ?")
                params.append(normalize_jlcpcb_package(c.target_str))
            elif c.attr_key == "pcba_tier" and c.target_str is not None:
                sql_op = "=" if c.operator == "==" else "!="
                clauses.append(f"p.pcba_tier {sql_op} ?")
                params.append(c.target_str.strip().lower())
            elif c.attr_key == "stock_qty" and c.target_num is not None:
                _append_sql_comparison(clauses, params, "p.stock_qty", "float", c)
            elif c.attr_key == "manufacturer_norm" and c.target_str is not None:
                sql_op = "=" if c.operator == "==" else "!="
                clauses.append(f"p.manufacturer_norm {sql_op} ?")
                params.append(canonicalize_manufacturer(c.target_str))
            else:
                return []

        effective_offset = min(_MAX_SQLITE_INT64, max(0, offset))
        if effective_offset > _MAX_SQLITE_INT64 - max(0, limit):
            return []
        target_end = effective_offset + limit

        if query:
            rows_found: list[sqlite3.Row] = []
            seen_codes: set[str] = set()

            if len(query.split()) == 1:
                mpn_prefix = normalize_mpn(query.replace("\x00", ""))
                if (
                    len(mpn_prefix) >= 3
                    and mpn_prefix.isascii()
                    and all(ch.isalnum() or ch in "-_./" for ch in mpn_prefix)
                ):
                    upper_bound = mpn_prefix[:-1] + chr(ord(mpn_prefix[-1]) + 1)
                    prefix_clauses = [*clauses, "p.mpn_norm >= ?", "p.mpn_norm < ?"]
                    prefix_sql = (
                        "SELECT p.* FROM jlc_parts p "
                        f"WHERE {' AND '.join(prefix_clauses)} "
                        "ORDER BY CASE WHEN p.mpn_norm = ? THEN 0 ELSE 1 END, "
                        "p.pcba_tier = 'basic' DESC, p.stock_qty DESC, p.lcsc_code ASC "
                        "LIMIT ?"
                    )
                    prefix_params = [*params, mpn_prefix, upper_bound, mpn_prefix, target_end]
                    for row in conn.execute(prefix_sql, prefix_params).fetchall():
                        code = str(row["lcsc_code"])
                        if code not in seen_codes:
                            seen_codes.add(code)
                            rows_found.append(row)

            remaining = target_end - len(rows_found)
            if remaining > 0:
                fts_clauses = [*clauses, "jlc_parts_fts MATCH ?"]
                fts_sql = (
                    "SELECT p.* FROM jlc_parts p "
                    "JOIN jlc_parts_fts f ON p.rowid = f.rowid "
                    f"WHERE {' AND '.join(fts_clauses)} "
                    "ORDER BY rank, p.lcsc_code ASC "
                    "LIMIT ?"
                )
                fts_params = [*params, _escape_fts5(query), target_end]
                for row in conn.execute(fts_sql, fts_params).fetchall():
                    code = str(row["lcsc_code"])
                    if code not in seen_codes:
                        seen_codes.add(code)
                        rows_found.append(row)
                        if len(rows_found) >= target_end:
                            break
            rows = rows_found[effective_offset:target_end]
        else:
            where_sql = " AND ".join(clauses) if clauses else "1 = 1"
            sql = (
                f"SELECT p.* FROM jlc_parts p "
                f"WHERE {where_sql} "
                "ORDER BY p.pcba_tier = 'basic' DESC, p.pcba_tier = 'preferred' DESC, "
                "p.stock_qty DESC, p.lcsc_code ASC "
                "LIMIT ? OFFSET ?"
            )
            params.extend([limit, effective_offset])
            rows = conn.execute(sql, params).fetchall()
        return [self._hydrate_candidate(conn, r) for r in rows]


class JlcpcbProviderAdapter:
    """Thin offline ``ProviderAdapter`` wrapper around ``JlcpcbCatalog`` (zero API calls)."""

    def __init__(self, catalog: JlcpcbCatalog | None = None) -> None:
        self._catalog = catalog if catalog is not None else JlcpcbCatalog()

    @property
    def provider_name(self) -> str:
        return JLCPCB_PROVIDER

    def search(self, request: SearchRequest) -> SearchResult:
        status = self._catalog.status()
        if not status.exists:
            return SearchResult(
                provider=JLCPCB_PROVIDER,
                candidates=[],
                total_count=0,
                warnings=status.warnings,
            )
        warnings = list(status.warnings)
        resolved_category = request.category
        if not resolved_category and request.category_id is not None:
            warnings.append(
                "UNSUPPORTED_CATEGORY_ID: offline JLCPCB mirror cannot resolve numeric "
                f"category_id={request.category_id}; pass string category instead."
            )
            return SearchResult(
                provider=JLCPCB_PROVIDER,
                candidates=[],
                total_count=0,
                warnings=warnings,
            )
        if request.parameter_filters:
            param_ids = sorted({pf.parameter_id for pf in request.parameter_filters})
            warnings.append(
                "UNSUPPORTED_PARAMETER_FILTERS: offline JLCPCB mirror does not support opaque "
                f"numeric parameter_filters (parameter_ids={param_ids}); pass typed SI "
                "constraints via JlcpcbCatalog.search(constraints=...) instead."
            )
            return SearchResult(
                provider=JLCPCB_PROVIDER,
                candidates=[],
                total_count=0,
                warnings=warnings,
                applied_filters=[],
            )
        effective_offset = max(0, request.offset)
        if request.cursor:
            raw_cur = request.cursor.strip()
            if raw_cur.isascii() and raw_cur.isdecimal():
                effective_offset = min(_MAX_SQLITE_INT64, int(raw_cur))
            else:
                warnings.append(
                    f"INVALID_CURSOR: ignoring non-numeric cursor {request.cursor!r}; "
                    f"falling back to offset={effective_offset}."
                )
        effective_offset = min(_MAX_SQLITE_INT64, effective_offset)
        candidates = self._catalog.search(
            request.query,
            category=resolved_category,
            in_stock_only=request.in_stock_only,
            limit=request.limit,
            offset=effective_offset,
        )
        return SearchResult(
            provider=JLCPCB_PROVIDER,
            candidates=candidates,
            total_count=len(candidates),
            warnings=warnings,
        )

    def get_part(self, mpn_or_sku: str, *, raw: bool = False) -> PartDetailsResult:
        status = self._catalog.status()
        if not status.exists:
            raise PartNotFoundError(
                JLCPCB_PROVIDER,
                mpn_or_sku,
                detail="Offline JLCPCB catalog is not synced.",
                hint="Run `epf catalog sync --provider jlcpcb`.",
            )
        cand = self._catalog.get_by_lcsc(mpn_or_sku)
        if cand is None:
            matches = self._catalog.lookup_by_mpn(mpn_or_sku)
            cand = matches[0] if matches else None
        if cand is None:
            raise PartNotFoundError(JLCPCB_PROVIDER, mpn_or_sku)
        return PartDetailsResult(
            provider=JLCPCB_PROVIDER,
            part=cand.part,
            offers=cand.offers,
            claims=cand.claims,
            warnings=status.warnings,
            raw_payload=cand.raw_payload if raw else None,
        )

    def get_pricing_stock(self, skus: Sequence[str]) -> PricingStockResult:
        status = self._catalog.status()
        offers: list[DistributorOffer] = []
        missing: list[str] = []
        for sku in skus:
            cand = self._catalog.get_by_lcsc(sku)
            if cand is None or not cand.offers:
                missing.append(sku)
            else:
                offers.extend(cand.offers)
        return PricingStockResult(
            provider=JLCPCB_PROVIDER,
            offers=offers,
            missing_skus=missing,
            warnings=status.warnings,
        )

    def get_substitutions(self, mpn_or_sku: str) -> SubstitutionResult:
        return SubstitutionResult(
            provider=JLCPCB_PROVIDER,
            queried_identifier=mpn_or_sku,
            substitutes=[],
            total_raw_count=0,
            warnings=["Offline JLCPCB mirror does not provide distributor substitution lists."],
        )

    def rate_limit_status(self) -> QuotaEntry:
        """Offline catalog makes zero live API calls; returns an empty QuotaEntry."""
        return QuotaEntry()


def sync_jlcpcb_catalog(
    *,
    source_file: Path | None = None,
    source_url: str = CDFER_DEFAULT_URL,
    catalog_path: Path | None = None,
    transport: httpx.BaseTransport | None = None,
    now: datetime | None = None,
) -> CatalogSyncResult:
    """Convenience entry point to sync the offline JLCPCB SQLite mirror."""
    syncer = JlcpcbCatalogSyncer(
        catalog_path=catalog_path,
        source_url=source_url,
        transport=transport,
    )
    return syncer.sync_catalog(source_file=source_file, now=now)


def is_stale_mirror(synced_at: datetime, *, now: datetime | None = None) -> bool:
    """Return True if a mirror snapshot timestamp exceeds ``STALE_CATALOG_DAYS``."""
    ref = now if now is not None else utc_now()
    ref_utc = ref if ref.tzinfo is not None else ref.replace(tzinfo=UTC)
    s_utc = synced_at if synced_at.tzinfo is not None else synced_at.replace(tzinfo=UTC)
    return ref_utc > s_utc + timedelta(days=STALE_CATALOG_DAYS)
