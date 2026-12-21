"""Mouser Search API v1 ProviderAdapter with strict quota, batching, and secret redaction."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote

import httpx
import orjson

from epf.core.config import EpfConfig
from epf.core.db import Database
from epf.core.models import (
    CanonicalPart,
    DistributorOffer,
    LifecycleStatus,
    PackagingType,
    PcbaTier,
    PriceBreak,
    QuotaEntry,
    Scope,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
    VerificationStatus,
    utc_now,
)
from epf.core.secrets import SecretResolutionError, SecretValue, resolve_secret
from epf.core.units import (
    UnitParseError,
    canonical_conditions_json,
    canonicalize_manufacturer,
    derive_base_electrical_key,
    normalize_mpn,
    parse_quantity,
    parse_range,
)
from epf.sourcing.base import (
    MissingCredentialsError,
    PartCandidate,
    PartDetailsResult,
    PartNotFoundError,
    PricingStockResult,
    QuotaExhaustedError,
    SearchRequest,
    SearchResult,
    SubstituteCandidate,
    SubstitutionResult,
    UpstreamError,
)
from epf.sourcing.quota import (
    WARN_RATE_LIMIT_EXHAUSTED,
    WARN_RATE_LIMIT_WARNING,
    RateLimitBudgeter,
    next_utc_midnight,
    parse_reset_header,
    parse_retry_after,
)

MOUSER_PROVIDER = "mouser"
MOUSER_DEFAULT_BASE_URL = "https://api.mouser.com/api/v1"
MOUSER_EXTRACTOR_ID = "mouser-v1"
MOUSER_KEYWORD_PATH = "/search/keyword"
MOUSER_PARTNUMBER_PATH = "/search/partnumber"

MOUSER_RATE_LIMIT_MINUTE = 30
MOUSER_RATE_LIMIT_DAY = 1000
MOUSER_MAX_RESULTS_PER_CALL = 50
MOUSER_MAX_PARTNUMBERS_PER_CALL = 10

_API_KEY_QUERY_RE = re.compile(r"(apikey=)[^&\s'\"\)\]]+", re.IGNORECASE)
_IN_STOCK_RE = re.compile(r"([0-9][0-9,]*)\s*in\s*stock", re.IGNORECASE)
_PURE_INT_RE = re.compile(r"^[0-9][0-9,]*$")
_LEAD_TIME_RE = re.compile(
    r"^\s*(?P<lo>\d+(?:\.\d+)?)\s*(?:-\s*(?P<hi>\d+(?:\.\d+)?)\s*)?"
    r"(?P<unit>weeks?|wks?|wk|days?|d)\b",
    re.IGNORECASE,
)
_MOUSER_SKU_PREFIX_RE = re.compile(r"^\d{2,4}-[A-Za-z0-9]")
_PASSIVE_PKG_METRIC_RE = re.compile(
    r"^(?P<imp>\d{4})\s*\((?P<met>\d{4})\s*Metric\)$", re.IGNORECASE
)
_TRAILING_PAREN_TAG_RE = re.compile(r"\s*\([A-Za-z0-9_/\-\s]+\)\s*$")
_CURRENCY_CODE_RE = re.compile(r"\b(USD|EUR|GBP|JPY|CAD|AUD|CHF|CNY)\b", re.IGNORECASE)

_RATE_LIMIT_ERROR_CODES: frozenset[str] = frozenset(
    {
        "toomanyrequests",
        "requestlimitexceeded",
        "ratelimitexceeded",
        "maxcalllimitexceeded",
        "dailylimitexceeded",
    }
)
_AUTH_ERROR_CODES: frozenset[str] = frozenset(
    {
        "invaliduniqueidentifier",
        "invalidapikey",
        "unauthorizedaccess",
        "invalidcredentials",
        "invalidkey",
    }
)


class _MouserApiKeyRedactionFilter(logging.Filter):
    """Ensure httpx/httpcore INFO/DEBUG logs never expose Mouser ``?apiKey=...`` queries."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and "apikey=" in record.msg.lower():
            record.msg = sanitize_mouser_text(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                new_args: list[Any] = []
                changed = False
                for arg in record.args:
                    arg_text = str(arg)
                    if "apikey=" in arg_text.lower():
                        new_args.append(sanitize_mouser_text(arg_text))
                        changed = True
                    else:
                        new_args.append(arg)
                if changed:
                    record.args = tuple(new_args)
            elif isinstance(record.args, dict):
                new_dict: dict[str, Any] = {}
                changed = False
                for key, val in record.args.items():
                    val_text = str(val)
                    if "apikey=" in val_text.lower():
                        new_dict[key] = sanitize_mouser_text(val_text)
                        changed = True
                    else:
                        new_dict[key] = val
                if changed:
                    record.args = new_dict
        return True


def _install_http_log_redaction() -> None:
    """Attach idempotent API-key redaction filter to httpx/httpcore loggers."""
    for logger_name in ("httpx", "httpcore"):
        log = logging.getLogger(logger_name)
        if not any(isinstance(f, _MouserApiKeyRedactionFilter) for f in log.filters):
            log.addFilter(_MouserApiKeyRedactionFilter())


_install_http_log_redaction()


def sanitize_mouser_text(text: str, secret: str | None = None) -> str:
    """Redact any Mouser ``apiKey=...`` query parameter or literal secret material."""
    cleaned = _API_KEY_QUERY_RE.sub(r"\1[REDACTED]", text)
    if secret:
        cleaned = cleaned.replace(secret, "[REDACTED]")
        encoded = quote(secret, safe="")
        if encoded and encoded != secret:
            cleaned = cleaned.replace(encoded, "[REDACTED]")
    return cleaned


def _sanitize_payload(payload: Any, secret: str | None = None) -> Any:
    """Recursively strip/redact any accidental apiKey strings in raw payloads."""
    if isinstance(payload, dict):
        return {
            k: _sanitize_payload(v, secret)
            for k, v in payload.items()
            if str(k).lower() != "apikey"
        }
    if isinstance(payload, list):
        return [_sanitize_payload(item, secret) for item in payload]
    if isinstance(payload, str):
        if "apikey=" in payload.lower() or (secret and secret in payload):
            return sanitize_mouser_text(payload, secret)
        return payload
    return payload


def _ensure_utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def _parse_int_header(headers_lower: Mapping[str, str], *names: str) -> int | None:
    for name in names:
        raw = headers_lower.get(name)
        if raw is None:
            continue
        cleaned = raw.strip()
        if not cleaned:
            continue
        try:
            return int(cleaned)
        except ValueError:
            try:
                return int(float(cleaned))
            except ValueError:
                continue
    return None


def _parse_positive_int(raw: Any, *, default: int = 1) -> int:
    if raw is None or isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        return raw if raw >= 1 else default
    text = str(raw).strip().replace(",", "")
    if not text:
        return default
    try:
        val = int(text)
    except ValueError:
        return default
    return val if val >= 1 else default


def parse_mouser_availability(raw: Any, *, fallback_in_stock: Any = None) -> int:
    """Parse Mouser ``Availability`` strings safely into non-negative integer stock quantity.

    Handles ``"1,234 In Stock"``, ``"0"``, ``"None"``, ``"Factory Special Order"``,
    ``"On Order"``, ``"500 On Order"``, integers, and blank strings.
    """
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return max(0, raw)
    if isinstance(raw, float):
        return max(0, int(raw))

    text = str(raw or "").strip()
    if text:
        low = text.lower()
        if any(
            marker in low
            for marker in ("factory special", "on order", "none", "non-stocked", "not available")
        ):
            # Explicitly not in stock even if preceded by a number like "500 On Order".
            in_stock_match = _IN_STOCK_RE.search(text)
            if in_stock_match:
                return int(in_stock_match.group(1).replace(",", ""))
            return 0
        in_stock_match = _IN_STOCK_RE.search(text)
        if in_stock_match:
            return int(in_stock_match.group(1).replace(",", ""))
        if _PURE_INT_RE.match(text):
            return int(text.replace(",", ""))
        return 0

    if fallback_in_stock is not None and not isinstance(fallback_in_stock, bool):
        fb_text = str(fallback_in_stock).strip()
        if _PURE_INT_RE.match(fb_text):
            return int(fb_text.replace(",", ""))
    return 0


def parse_mouser_price(
    raw_price: Any,
    raw_currency: Any = None,
) -> tuple[Decimal | None, str]:
    """Parse Mouser localized price strings into ``(Decimal | None, currency_code)``.

    Supports US (``"$0.1234"``, ``"$1,234.56"``) and European (``"€1,23"``, ``"1.234,56"``)
    number formats while preserving exact ``Decimal`` precision.
    """
    currency = ""
    if raw_currency is not None:
        currency = str(raw_currency).strip().upper()

    if raw_price is None or isinstance(raw_price, bool):
        return None, currency or "USD"

    if isinstance(raw_price, (int, Decimal)):
        dec = Decimal(raw_price)
        if dec.is_finite() and dec >= Decimal("0"):
            return dec, currency or "USD"
        return None, currency or "USD"

    if isinstance(raw_price, float):
        try:
            dec = Decimal(str(raw_price))
        except InvalidOperation:
            return None, currency or "USD"
        if dec.is_finite() and dec >= Decimal("0"):
            return dec, currency or "USD"
        return None, currency or "USD"

    text = str(raw_price).strip()
    if not text:
        return None, currency or "USD"

    symbol_is_euro = "€" in text
    if not currency:
        if "€" in text:
            currency = "EUR"
        elif "£" in text:
            currency = "GBP"
        elif "¥" in text:
            currency = "JPY"
        elif "ca$" in text.lower():
            currency = "CAD"
        elif "a$" in text.lower():
            currency = "AUD"
        elif "$" in text:
            currency = "USD"
        else:
            code_match = _CURRENCY_CODE_RE.search(text)
            currency = code_match.group(1).upper() if code_match else "USD"

    # Reject explicit negative prices (including intervening currency symbols like "-$1.00").
    if text.lstrip().startswith("-") or (
        "-" in text
        and not text.strip().endswith("-")
        and re.search(r"-\s*[$€£¥]?\s*\d", text)
    ):
        return None, currency

    # Reject scientific-notation strings (would otherwise flatten "1e5" -> "15").
    if re.search(r"\d\s*[eE][+-]?\d", text):
        return None, currency

    # Strip currency symbols, letters, spaces, and non-breaking spaces.
    num_only = re.sub(r"[^0-9.,]", "", text)
    if not num_only or not any(ch.isdigit() for ch in num_only):
        return None, currency

    if "." in num_only and "," in num_only:
        if num_only.rfind(",") > num_only.rfind("."):
            # European format: 1.234,56 -> 1234.56
            normalized = num_only.replace(".", "").replace(",", ".")
        else:
            # US format: 1,234.56 -> 1234.56
            normalized = num_only.replace(",", "")
    elif "," in num_only:
        if num_only.count(",") > 1:
            # Multiple commas -> thousands separators (e.g. 1,234,567)
            normalized = num_only.replace(",", "")
        else:
            whole, frac = num_only.split(",", 1)
            if len(frac) != 3 or whole == "0" or symbol_is_euro or currency == "EUR":
                # Decimal comma (e.g. "€1,23", "0,125", "1,5", "€1,250")
                normalized = f"{whole}.{frac}"
            else:
                # US thousands comma (e.g. "$1,200")
                normalized = f"{whole}{frac}"
    else:
        # Multiple dots -> European thousands separators (e.g. 1.234.567)
        normalized = num_only.replace(".", "") if num_only.count(".") > 1 else num_only

    try:
        dec = Decimal(normalized)
    except InvalidOperation:
        return None, currency
    if not dec.is_finite() or dec < Decimal("0"):
        return None, currency
    return dec, currency


def parse_mouser_lead_time(raw: Any) -> float | None:
    """Parse Mouser ``LeadTime`` strings (``"12 Weeks"``, ``"84 Days"``, ``"10 Days"``) to weeks."""
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text:
        return None
    match = _LEAD_TIME_RE.match(text)
    if not match:
        return None
    val_str = match.group("hi") or match.group("lo")
    try:
        val = float(val_str)
    except ValueError:
        return None
    if val < 0:
        return None
    unit = match.group("unit").lower()
    if unit.startswith("w"):
        return val
    return val / 7.0


def normalize_mouser_lifecycle(
    raw_status: Any,
    *,
    is_discontinued: Any = None,
) -> LifecycleStatus:
    """Map Mouser ``LifecycleStatus`` strings to canonical ``LifecycleStatus``."""
    text = str(raw_status or "").strip().lower()
    if text:
        if "obsolete" in text or "discontinued" in text:
            return LifecycleStatus.OBSOLETE
        if "not recommended" in text or "nrnd" in text or "not for new" in text:
            return LifecycleStatus.NRND
        if "last time buy" in text or "ltb" in text:
            return LifecycleStatus.LTB
        if "end of life" in text or "eol" in text or "scheduled for obsolescence" in text:
            return LifecycleStatus.EOL
        if "preliminary" in text or "preview" in text or "coming soon" in text:
            return LifecycleStatus.PREVIEW
        if (
            "new product" in text
            or "new at mouser" in text
            or re.search(r"\bactive\b", text) is not None
        ):
            return LifecycleStatus.ACTIVE

    if isinstance(is_discontinued, bool) and is_discontinued:
        return LifecycleStatus.OBSOLETE
    if isinstance(is_discontinued, str) and is_discontinued.strip().lower() == "true":
        return LifecycleStatus.OBSOLETE
    return LifecycleStatus.UNKNOWN


def normalize_mouser_packaging(part: Mapping[str, Any]) -> PackagingType:
    """Infer ``PackagingType`` from Mouser ``ProductAttributes`` and ``Reeling`` flag."""
    attrs = part.get("ProductAttributes")
    pkg_text = ""
    if isinstance(attrs, list):
        for attr in attrs:
            if not isinstance(attr, Mapping):
                continue
            name = str(attr.get("AttributeName") or "").strip().lower()
            if name in ("packaging", "package / packaging"):
                pkg_text = str(attr.get("AttributeValue") or "").strip().lower()
                break

    if pkg_text:
        if "cut tape" in pkg_text:
            return PackagingType.CT
        if "tape" in pkg_text or "reel" in pkg_text:
            return PackagingType.TR
        if "tube" in pkg_text:
            return PackagingType.TUBE
        if "tray" in pkg_text:
            return PackagingType.TRAY
        if "bulk" in pkg_text or "bag" in pkg_text or "ammo" in pkg_text:
            return PackagingType.BULK

    if part.get("Reeling") is True:
        return PackagingType.TR
    return PackagingType.UNKNOWN


def _infer_mouser_category_from_text(text: str) -> str | None:
    if (
        "voltage regulator" in text
        or "switching regulator" in text
        or "ldo" in text
        or "pmic" in text
        or "power management" in text
        or "dc-dc" in text
        or "dc/dc" in text
    ):
        return "power_ics"
    if "capacitor" in text or "mlcc" in text:
        return "capacitors"
    if "resistor" in text:
        return "resistors"
    if "inductor" in text or "ferrite" in text or "choke" in text:
        return "inductors"
    if re.search(r"\b(?:mosfet|mosfets|fet|fets|transistor|transistors|bjt|bjts)\b", text):
        return "mosfets_bjts"
    if re.search(r"\b(?:diode|diodes|tvs|esd|rectifier|rectifiers)\b", text):
        return "diodes_tvs"
    if "amplifier" in text or "op amp" in text or "comparator" in text:
        return "opamps_comparators"
    if "crystal" in text or "oscillator" in text or "resonator" in text:
        return "crystals_oscillators"
    if (
        "microcontroller" in text
        or "mcu" in text
        or "processor" in text
        or "memory" in text
        or "flash" in text
        or "sram" in text
    ):
        return "mcus_socs_memory"
    if re.search(r"\b(?:rf|antenna|balun|transceiver)\b", text):
        return "rf_frontend"
    if "sensor" in text or "camera" in text or "display" in text:
        return "sensors_cameras_displays"
    if "connector" in text or "header" in text or "receptacle" in text:
        return "connectors"
    return None


def infer_mouser_category(
    category_raw: str | None,
    description: str | None = None,
) -> str | None:
    """Infer canonical epf Layer-2 category from Mouser ``Category`` then ``Description``."""
    cat_text = (category_raw or "").strip().lower()
    if cat_text:
        matched = _infer_mouser_category_from_text(cat_text)
        if matched is not None:
            return matched
    desc_text = (description or "").strip().lower()
    if desc_text:
        return _infer_mouser_category_from_text(desc_text)
    return None


def _normalize_package_code(
    pkg_raw: str | None,
    *,
    case_in: str | None = None,
    case_mm: str | None = None,
) -> str | None:
    if case_in and case_mm and case_in.isdigit() and case_mm.isdigit():
        return f"{case_in}_{case_mm}M"
    if not pkg_raw:
        if case_in and case_in.strip() not in ("", "-"):
            return case_in.strip()
        return None
    cleaned = pkg_raw.strip()
    if not cleaned or cleaned == "-":
        return None
    passive = _PASSIVE_PKG_METRIC_RE.match(cleaned)
    if passive:
        return f"{passive.group('imp')}_{passive.group('met')}M"
    return cleaned


def _parse_mouser_ohm_text(text: str) -> str:
    return re.sub(r"([uµμmkKMGR]?)Ohms?\b", r"\1ohm", text)


def _extract_attr_map(part: Mapping[str, Any]) -> list[tuple[str, str]]:
    raw_attrs = part.get("ProductAttributes")
    if not isinstance(raw_attrs, list):
        return []
    pairs: list[tuple[str, str]] = []
    for item in raw_attrs:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("AttributeName") or "").strip()
        value = str(item.get("AttributeValue") or "").strip()
        if not name or not value or value in ("-", "N/A", "None"):
            continue
        pairs.append((name, value))
    return pairs


def _extract_errors(payload: Mapping[str, Any]) -> list[dict[str, str]]:
    raw_errors = payload.get("Errors")
    if not isinstance(raw_errors, list):
        return []
    out: list[dict[str, str]] = []
    for err in raw_errors:
        if not isinstance(err, Mapping):
            continue
        code = str(err.get("Code") or err.get("ResourceKey") or "").strip()
        message = str(err.get("Message") or "").strip()
        if code or message:
            out.append({"code": code, "message": message})
    return out


def _is_rate_limit_error(errors: Sequence[Mapping[str, str]]) -> bool:
    for err in errors:
        code = err.get("code", "").strip().lower()
        msg = err.get("message", "").strip().lower()
        if code in _RATE_LIMIT_ERROR_CODES:
            return True
        if any(
            phrase in msg
            for phrase in (
                "too many requests",
                "rate limit",
                "calls per minute",
                "calls per day",
                "request limit",
            )
        ):
            return True
    return False


def _is_daily_limit_error(errors: Sequence[Mapping[str, str]]) -> bool:
    for err in errors:
        code = err.get("code", "").strip().lower()
        msg = err.get("message", "").strip().lower()
        if code == "dailylimitexceeded":
            return True
        if ("calls per day" in msg or "daily limit" in msg) and "minute" not in msg:
            return True
    return False


def _is_auth_error(errors: Sequence[Mapping[str, str]]) -> bool:
    for err in errors:
        code = err.get("code", "").strip().lower()
        msg = err.get("message", "").strip().lower()
        if code in _AUTH_ERROR_CODES:
            return True
        if "invalid api key" in msg or "invalid unique identifier" in msg:
            return True
    return False


class MouserAdapter:
    """Mouser Search API v1 adapter implementing ``ProviderAdapter``."""

    def __init__(
        self,
        db: Database,
        *,
        budgeter: RateLimitBudgeter | None = None,
        config: EpfConfig | None = None,
        api_key: SecretValue | str | None = None,
        base_url: str = MOUSER_DEFAULT_BASE_URL,
        offer_ttl_seconds: int | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout_s: float = 30.0,
        clock: Callable[[], datetime] = utc_now,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self.db = db
        self.config = config
        self._clock = clock
        self._environ = environ
        self.base_url = base_url.rstrip("/")
        self.offer_ttl_seconds = (
            offer_ttl_seconds
            if offer_ttl_seconds is not None
            else (config.offer_ttl_seconds if config is not None else 3600)
        )
        self.budgeter = budgeter or RateLimitBudgeter(
            db,
            negative_cache_ttl_seconds=(
                config.negative_cache_ttl_seconds if config is not None else 86400
            ),
            taxonomy_cache_ttl_seconds=(
                config.taxonomy_cache_ttl_seconds if config is not None else 604800
            ),
            clock=clock,
        )
        self._api_key_override = (
            api_key
            if isinstance(api_key, SecretValue)
            else (SecretValue(api_key) if api_key else None)
        )
        self._minute_window_started_at: datetime | None = None
        self._http = httpx.Client(
            base_url=self.base_url,
            transport=transport,
            timeout=timeout_s,
        )

    @property
    def provider_name(self) -> str:
        return MOUSER_PROVIDER

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> MouserAdapter:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _now(self) -> datetime:
        return _ensure_utc(self._clock())

    def _resolve_api_key(self) -> SecretValue:
        """Resolve Mouser API key via EPF_MOUSER_API_KEY or [secrets.mouser_api_key] hook."""
        if self._api_key_override is not None and self._api_key_override.reveal():
            return self._api_key_override

        hooks = self.config.secrets if self.config is not None else {}
        hook = hooks.get("mouser_api_key")
        try:
            resolved = resolve_secret(
                "mouser_api_key",
                command=hook.command if hook is not None else None,
                environ=self._environ,
            )
        except SecretResolutionError as exc:
            raise MissingCredentialsError(
                MOUSER_PROVIDER,
                f"Failed to resolve Mouser API key: {exc}",
            ) from None

        if resolved is None or not resolved.reveal():
            raise MissingCredentialsError(
                MOUSER_PROVIDER,
                "Missing Mouser API key. Configure EPF_MOUSER_API_KEY or "
                "[secrets.mouser_api_key] hook in config.toml.",
            )
        return resolved

    def _persisted_updated_at(self) -> datetime | None:
        row = self.db.connection.execute(
            "SELECT updated_at FROM rate_limits WHERE provider = ?",
            (MOUSER_PROVIDER,),
        ).fetchone()
        if row is None or not row["updated_at"]:
            return None
        return _ensure_utc(datetime.fromisoformat(str(row["updated_at"])))

    def _refresh_minute_window_if_elapsed(self, *, persist: bool = True) -> QuotaEntry:
        """Roll over the 60s minute window without wiping remaining daily quota."""
        now = self._now()
        entry = self.budgeter.get_status(MOUSER_PROVIDER)
        if entry.limit_day is None and entry.limit_minute is None:
            return entry

        updated_at = self._persisted_updated_at()
        window_ref = self._minute_window_started_at or updated_at

        # Always clear a stale in-memory minute anchor once 60s has elapsed, even if the
        # budgeter already quietly restored remaining_minute == limit_minute (prevents
        # an off-by-one 31st call after rollover).
        if (
            self._minute_window_started_at is not None
            and now >= self._minute_window_started_at + timedelta(seconds=60)
        ):
            self._minute_window_started_at = None

        # If a new UTC day started since window_ref, clear in-memory minute anchor.
        if window_ref is not None and now >= next_utc_midnight(window_ref):
            self._minute_window_started_at = None
            return entry

        # If 60s elapsed since minute window start, restore remaining_minute ONLY.
        if window_ref is not None and now >= window_ref + timedelta(seconds=60):
            self._minute_window_started_at = None
            if entry.limit_minute is not None and (
                entry.remaining_minute is None or entry.remaining_minute < entry.limit_minute
            ):
                eff_reset = entry.reset_at
                if (
                    eff_reset is None
                    or now >= _ensure_utc(eff_reset)
                    or (
                        entry.remaining_day is not None
                        and entry.remaining_day > 0
                        and not (
                            _ensure_utc(eff_reset).hour == 0
                            and _ensure_utc(eff_reset).minute == 0
                            and _ensure_utc(eff_reset).second == 0
                        )
                    )
                ):
                    eff_reset = next_utc_midnight(now)

                refreshed = QuotaEntry(
                    remaining_day=entry.remaining_day,
                    limit_day=entry.limit_day,
                    remaining_minute=entry.limit_minute,
                    limit_minute=entry.limit_minute,
                    reset_at=eff_reset,
                )
                if persist:
                    return self.budgeter.set_quota(MOUSER_PROVIDER, refreshed)
                return refreshed

        return entry

    def rate_limit_status(self) -> QuotaEntry:
        """Return persistent Mouser rate-limit snapshot with 60s minute rollover applied."""
        return self._refresh_minute_window_if_elapsed(persist=True)

    def _record_mouser_quota(
        self,
        *,
        status_code: int,
        headers: Mapping[str, str],
        is_rate_limited: bool,
        is_daily_limited: bool,
    ) -> tuple[QuotaEntry, list[str], int | None]:
        """Update SQLite quota using server headers when present, else client-side decrements.

        Preserves daily remaining quota across 60s minute rollovers.
        """
        now = self._now()
        prev = self._refresh_minute_window_if_elapsed(persist=False)
        headers_lower = {k.lower(): v for k, v in headers.items()}

        hdr_limit_day = _parse_int_header(
            headers_lower, "x-ratelimit-limit", "x-ratelimit-limit-day"
        )
        hdr_remaining_day = _parse_int_header(
            headers_lower, "x-ratelimit-remaining", "x-ratelimit-remaining-day"
        )
        hdr_limit_min = _parse_int_header(
            headers_lower, "x-burstlimit-limit", "x-ratelimit-limit-minute"
        )
        hdr_remaining_min = _parse_int_header(
            headers_lower, "x-burstlimit-remaining", "x-ratelimit-remaining-minute"
        )

        retry_after_s, retry_after_dt = parse_retry_after(
            headers_lower.get("retry-after"), now
        )
        reset_dt = parse_reset_header(headers_lower.get("x-ratelimit-reset"), now)

        eff_limit_day = (
            hdr_limit_day
            if hdr_limit_day is not None
            else (prev.limit_day if prev.limit_day is not None else MOUSER_RATE_LIMIT_DAY)
        )
        eff_limit_min = (
            hdr_limit_min
            if hdr_limit_min is not None
            else (
                prev.limit_minute
                if prev.limit_minute is not None
                else MOUSER_RATE_LIMIT_MINUTE
            )
        )

        base_rem_day = (
            prev.remaining_day if prev.remaining_day is not None else eff_limit_day
        )
        base_rem_min = (
            prev.remaining_minute if prev.remaining_minute is not None else eff_limit_min
        )

        if self._minute_window_started_at is None:
            self._minute_window_started_at = now

        eff_rem_day = (
            hdr_remaining_day if hdr_remaining_day is not None else max(0, base_rem_day - 1)
        )
        eff_rem_min = (
            hdr_remaining_min if hdr_remaining_min is not None else max(0, base_rem_min - 1)
        )

        midnight = next_utc_midnight(now)
        minute_end = min(self._minute_window_started_at + timedelta(seconds=60), midnight)
        if minute_end <= now:
            minute_end = min(now + timedelta(seconds=60), midnight)

        if status_code == 429 or is_rate_limited:
            daily_hit = (
                is_daily_limited
                or hdr_remaining_day == 0
                or eff_rem_day == 0
                or (retry_after_s is not None and retry_after_s >= 3600)
            )
            if daily_hit:
                eff_rem_day = 0
                eff_reset_at = reset_dt or retry_after_dt or midnight
            else:
                eff_rem_min = 0
                eff_reset_at = reset_dt or retry_after_dt or minute_end
                if retry_after_s is None:
                    retry_after_s = max(1, int((eff_reset_at - now).total_seconds()))
        else:
            if eff_rem_day <= 0:
                eff_reset_at = reset_dt or retry_after_dt or midnight
            elif eff_rem_min <= 0:
                # Short burst cooldown: RateLimitBudgeter preserves remaining_day on rollover!
                eff_reset_at = reset_dt or retry_after_dt or minute_end
            else:
                # Keep reset_at at UTC midnight when remaining_minute > 0 so RateLimitBudgeter
                # never prematurely wipes remaining_day on a short minute reset.
                if reset_dt is not None and (reset_dt - now) >= timedelta(hours=1):
                    eff_reset_at = reset_dt
                else:
                    eff_reset_at = midnight

        updated = self.budgeter.set_quota(
            MOUSER_PROVIDER,
            QuotaEntry(
                remaining_day=eff_rem_day,
                limit_day=eff_limit_day,
                remaining_minute=eff_rem_min,
                limit_minute=eff_limit_min,
                reset_at=eff_reset_at,
            ),
        )

        warnings: list[str] = []
        ratio = self.budgeter.usage_ratio(updated)
        if (
            status_code == 429
            or is_rate_limited
            or (updated.remaining_day is not None and updated.remaining_day <= 0)
            or (ratio is not None and ratio >= self.budgeter.hard_stop_threshold)
        ):
            warnings.append(WARN_RATE_LIMIT_EXHAUSTED)
        elif ratio is not None and ratio >= self.budgeter.warn_threshold:
            pct = round(ratio * 100.0, 1)
            warnings.append(
                f"{WARN_RATE_LIMIT_WARNING}: provider '{MOUSER_PROVIDER}' daily quota at "
                f"{pct}% ({updated.remaining_day}/{updated.limit_day} remaining)."
            )

        return updated, warnings, retry_after_s

    def _api_post(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        context: str,
    ) -> tuple[dict[str, Any], QuotaEntry, list[str]]:
        """Execute quota-checked Mouser API v1 POST with strict zero-leakage error wrapping."""
        self._refresh_minute_window_if_elapsed(persist=True)
        pre_warnings = self.budgeter.check_before_request(MOUSER_PROVIDER)
        api_key = self._resolve_api_key()
        secret_raw = api_key.reveal()

        resp: httpx.Response | None = None
        transport_err_name: str | None = None
        try:
            resp = self._http.post(
                path,
                params={"apiKey": secret_raw},
                json=payload,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
            )
        except httpx.HTTPError as exc:
            transport_err_name = exc.__class__.__name__

        # Raise outside the except block so __context__ and __cause__ are BOTH None!
        if transport_err_name is not None or resp is None:
            raise UpstreamError(
                MOUSER_PROVIDER,
                f"Mouser network error on POST {path}: {transport_err_name or 'HTTPError'}",
            )

        if resp.status_code == 429:
            quota, _post_warnings, retry_after_s = self._record_mouser_quota(
                status_code=429,
                headers=resp.headers,
                is_rate_limited=True,
                is_daily_limited=False,
            )
            raise QuotaExhaustedError(
                MOUSER_PROVIDER,
                quota=quota,
                retry_after_seconds=retry_after_s,
                reason=WARN_RATE_LIMIT_EXHAUSTED,
                message="Mouser API returned HTTP 429 Too Many Requests.",
            )

        if resp.status_code in (401, 403):
            self._record_mouser_quota(
                status_code=resp.status_code,
                headers=resp.headers,
                is_rate_limited=False,
                is_daily_limited=False,
            )
            raise MissingCredentialsError(
                MOUSER_PROVIDER,
                f"Mouser API rejected credentials (HTTP {resp.status_code}).",
            )

        if resp.status_code >= 500:
            self._record_mouser_quota(
                status_code=resp.status_code,
                headers=resp.headers,
                is_rate_limited=False,
                is_daily_limited=False,
            )
            raise UpstreamError(
                MOUSER_PROVIDER,
                f"Mouser {context} endpoint returned HTTP {resp.status_code}.",
                status_code=resp.status_code,
            )

        # Decode JSON safely (must be a JSON object/dict).
        decoded: Any = None
        decode_failed = False
        try:
            decoded = resp.json()
        except (ValueError, orjson.JSONDecodeError):
            decode_failed = True

        if decode_failed or not isinstance(decoded, Mapping):
            self._record_mouser_quota(
                status_code=resp.status_code,
                headers=resp.headers,
                is_rate_limited=False,
                is_daily_limited=False,
            )
            raise UpstreamError(
                MOUSER_PROVIDER,
                f"Malformed JSON in Mouser {context} response.",
                status_code=resp.status_code,
            )

        errors = _extract_errors(decoded)
        rate_limited = _is_rate_limit_error(errors)
        daily_limited = _is_daily_limit_error(errors)

        quota, post_warnings, retry_after_s = self._record_mouser_quota(
            status_code=resp.status_code,
            headers=resp.headers,
            is_rate_limited=rate_limited,
            is_daily_limited=daily_limited,
        )
        warnings = list(dict.fromkeys([*pre_warnings, *post_warnings]))

        if rate_limited:
            detail = "; ".join(
                sanitize_mouser_text(
                    f"{e['code']}: {e['message']}" if e["message"] else e["code"],
                    secret_raw,
                )
                for e in errors
            )
            raise QuotaExhaustedError(
                MOUSER_PROVIDER,
                quota=quota,
                retry_after_seconds=retry_after_s,
                reason=WARN_RATE_LIMIT_EXHAUSTED,
                message=f"Mouser API rate limit exceeded ({detail}).",
            )

        if _is_auth_error(errors):
            raise MissingCredentialsError(
                MOUSER_PROVIDER,
                "Mouser API rejected API key.",
            )

        if resp.status_code >= 400 or (errors and decoded.get("SearchResults") is None):
            detail = "; ".join(
                sanitize_mouser_text(
                    f"{e['code']}: {e['message']}" if e["message"] else e["code"],
                    secret_raw,
                )
                for e in errors
            )
            msg = (
                f"Mouser {context} returned error: {detail}"
                if detail
                else f"Mouser {context} returned HTTP {resp.status_code}."
            )
            raise UpstreamError(
                MOUSER_PROVIDER,
                msg,
                status_code=resp.status_code,
            )

        sanitized = _sanitize_payload(dict(decoded), secret_raw)
        return sanitized, quota, warnings

    def _persist_claim_idempotent(self, claim: SpecClaim) -> SpecClaim:
        """Insert distributor SpecClaim without duplicating rows or overwriting higher trust."""
        group = self.db.get_claim_group(
            claim.subject_key,
            claim.attr_key,
            scope=claim.scope,
            conditions_json=claim.conditions_json,
            package_code=claim.package_code,
        )
        norm_cond = canonical_conditions_json(claim.conditions_json)
        for existing in group.active_claims:
            if (
                existing.source_tier == claim.source_tier
                and existing.extractor_id == claim.extractor_id
                and existing.value_type == claim.value_type
                and existing.value_json == claim.value_json
                and canonical_conditions_json(existing.conditions_json) == norm_cond
            ):
                return existing
        return self.db.insert_claim(claim)

    def _normalize_offer(
        self,
        part_raw: Mapping[str, Any],
        part_id: str,
        *,
        fetched_at: datetime,
    ) -> list[DistributorOffer]:
        sku = str(part_raw.get("MouserPartNumber") or "").strip()
        if not sku:
            sku = str(part_raw.get("ManufacturerPartNumber") or "").strip()
        if not sku:
            return []

        stock_qty = parse_mouser_availability(
            part_raw.get("Availability"),
            fallback_in_stock=part_raw.get("AvailabilityInStock"),
        )
        moq = _parse_positive_int(part_raw.get("Min"), default=1)
        order_multiple = _parse_positive_int(part_raw.get("Mult"), default=1)
        lead_time_weeks = parse_mouser_lead_time(part_raw.get("LeadTime"))
        pkg_type = normalize_mouser_packaging(part_raw)
        product_url = str(part_raw.get("ProductDetailUrl") or "").strip() or None

        price_breaks: list[PriceBreak] = []
        raw_breaks = part_raw.get("PriceBreaks")
        if isinstance(raw_breaks, list):
            for pb in raw_breaks:
                if not isinstance(pb, Mapping):
                    continue
                qty = _parse_positive_int(pb.get("Quantity"), default=0)
                if qty < 1:
                    continue
                unit_dec, currency = parse_mouser_price(
                    pb.get("Price"),
                    pb.get("Currency"),
                )
                if unit_dec is None:
                    continue
                price_breaks.append(
                    PriceBreak(qty=qty, unit_price=unit_dec, currency=currency)
                )
        price_breaks.sort(key=lambda b: b.qty)

        return [
            DistributorOffer(
                provider=MOUSER_PROVIDER,
                distributor_sku=sku,
                part_id=part_id,
                packaging_type=pkg_type,
                moq=moq,
                order_multiple=order_multiple,
                stock_qty=stock_qty,
                lead_time_weeks=lead_time_weeks,
                price_breaks=price_breaks,
                reel_fee=None,
                pcba_tier=PcbaTier.NONE,
                product_url=product_url,
                fetched_at=fetched_at,
                ttl_seconds=self.offer_ttl_seconds,
            )
        ]

    def _normalize_part(
        self,
        part_raw: Mapping[str, Any],
        *,
        fetched_at: datetime,
        raw: bool = False,
    ) -> PartCandidate:
        mfr_display = str(part_raw.get("Manufacturer") or "Unknown").strip() or "Unknown"
        mfr_norm = canonicalize_manufacturer(mfr_display)
        mpn_display = str(part_raw.get("ManufacturerPartNumber") or "").strip()
        if not mpn_display:
            mpn_display = str(part_raw.get("MouserPartNumber") or "UNKNOWN").strip() or "UNKNOWN"
        mpn_norm = normalize_mpn(mpn_display)

        category_raw = str(part_raw.get("Category") or "").strip() or None
        description = str(part_raw.get("Description") or "").strip() or None
        category = infer_mouser_category(category_raw, description)
        base_key = derive_base_electrical_key(mfr_norm, mpn_norm, category)

        rohs_status = str(part_raw.get("ROHSStatus") or "").strip() or None
        datasheet_url = str(part_raw.get("DataSheetUrl") or "").strip() or None
        lifecycle = normalize_mouser_lifecycle(
            part_raw.get("LifecycleStatus"),
            is_discontinued=part_raw.get("IsDiscontinued"),
        )

        attrs = _extract_attr_map(part_raw)
        warnings: list[str] = []
        claims: list[SpecClaim] = []
        source_ref = SourceRef(provider=MOUSER_PROVIDER, fetched_at=fetched_at)

        def _add_claim(
            attr_key: str,
            value_type: ValueType,
            value_json: dict[str, Any],
            *,
            conditions_json: dict[str, Any] | None = None,
            pkg: str | None = None,
        ) -> None:
            claims.append(
                SpecClaim(
                    scope=Scope.GLOBAL,
                    subject_key=base_key,
                    package_code=pkg,
                    attr_key=attr_key,
                    value_type=value_type,
                    value_json=value_json,
                    conditions_json=conditions_json or {},
                    source_tier=SourceTier.DISTRIBUTOR_API,
                    source_ref=source_ref,
                    extractor_id=MOUSER_EXTRACTOR_ID,
                    verification_status=VerificationStatus.UNVERIFIED,
                    confidence=0.75,
                    created_at=fetched_at,
                )
            )

        pkg_raw: str | None = None
        case_in: str | None = None
        case_mm: str | None = None
        length_m: float | None = None
        width_m: float | None = None
        height_m: float | None = None
        thickness_m: float | None = None
        temp_min_c: float | None = None
        temp_max_c: float | None = None
        aec_q_grade: str | None = None
        msl_level: str | None = None

        # First pass: mechanical, package, compliance, and thermal attributes.
        for attr_name, attr_val in attrs:
            low = attr_name.lower()
            if low in ("package / case", "package/case"):
                pkg_raw = attr_val
            elif low == "case code - in":
                case_in = attr_val
            elif low == "case code - mm":
                case_mm = attr_val
            elif low == "length":
                try:
                    qty = parse_quantity(attr_val)
                    if qty.dimension == "length":
                        length_m = qty.value
                except UnitParseError:
                    warnings.append(f"MALFORMED_PARAMETER_VALUE: {attr_name} {attr_val!r}")
            elif low == "width":
                try:
                    qty = parse_quantity(attr_val)
                    if qty.dimension == "length":
                        width_m = qty.value
                except UnitParseError:
                    warnings.append(f"MALFORMED_PARAMETER_VALUE: {attr_name} {attr_val!r}")
            elif low == "height":
                try:
                    qty = parse_quantity(attr_val)
                    if qty.dimension == "length":
                        height_m = qty.value
                except UnitParseError:
                    warnings.append(f"MALFORMED_PARAMETER_VALUE: {attr_name} {attr_val!r}")
            elif low == "thickness":
                try:
                    qty = parse_quantity(attr_val)
                    if qty.dimension == "length":
                        thickness_m = qty.value
                except UnitParseError:
                    warnings.append(f"MALFORMED_PARAMETER_VALUE: {attr_name} {attr_val!r}")
            elif low == "minimum operating temperature":
                try:
                    qty = parse_quantity(attr_val)
                    if qty.dimension == "temperature":
                        temp_min_c = qty.value
                except UnitParseError:
                    warnings.append(f"MALFORMED_PARAMETER_VALUE: {attr_name} {attr_val!r}")
            elif low == "maximum operating temperature":
                try:
                    qty = parse_quantity(attr_val)
                    if qty.dimension == "temperature":
                        temp_max_c = qty.value
                except UnitParseError:
                    warnings.append(f"MALFORMED_PARAMETER_VALUE: {attr_name} {attr_val!r}")
            elif low in ("operating temperature range", "operating temperature"):
                cleaned_temp = _TRAILING_PAREN_TAG_RE.sub("", attr_val).strip()
                try:
                    t_range = parse_range(cleaned_temp)
                    if t_range.dimension == "temperature":
                        temp_min_c = t_range.min_value
                        temp_max_c = t_range.max_value
                except UnitParseError:
                    warnings.append(f"MALFORMED_PARAMETER_VALUE: {attr_name} {attr_val!r}")
            elif low == "qualification" and "aec-q" in attr_val.lower():
                aec_q_grade = attr_val
            elif low in ("moisture sensitive", "msl", "moisture sensitivity level"):
                msl_level = attr_val

        package_code = _normalize_package_code(pkg_raw, case_in=case_in, case_mm=case_mm)
        max_height_m = height_m if height_m is not None else thickness_m

        if temp_min_c is not None and temp_max_c is not None and temp_min_c >= temp_max_c:
            warnings.append(
                f"MALFORMED_PARAMETER_VALUE: inverted temperature range "
                f"({temp_min_c} >= {temp_max_c})"
            )
            temp_min_c = None
            temp_max_c = None

        if max_height_m is not None:
            _add_claim(
                "max_height_m",
                ValueType.SCALAR,
                {"value": max_height_m, "unit": "m"},
                pkg=package_code,
            )
        if temp_min_c is not None:
            _add_claim("temp_min_c", ValueType.SCALAR, {"value": temp_min_c, "unit": "C"})
        if temp_max_c is not None:
            _add_claim("temp_max_c", ValueType.SCALAR, {"value": temp_max_c, "unit": "C"})

        # Second pass: electrical parametric SpecClaims.
        for attr_name, attr_val in attrs:
            low = attr_name.lower()
            try:
                if low == "capacitance":
                    qty = parse_quantity(attr_val)
                    if qty.dimension == "capacitance":
                        _add_claim(
                            "capacitance_f", ValueType.SCALAR, {"value": qty.value, "unit": "F"}
                        )
                elif low == "tolerance":
                    stripped = attr_val.lstrip("±+- ").strip()
                    if stripped.endswith("%"):
                        qty = parse_quantity(stripped)
                        _add_claim(
                            "tolerance_pct",
                            ValueType.SCALAR,
                            {"value": qty.value, "unit": "pct"},
                        )
                elif low in ("voltage rating dc", "voltage rating"):
                    cleaned_v = re.sub(r"\s*VDC\b", " V", attr_val, flags=re.IGNORECASE)
                    qty = parse_quantity(cleaned_v)
                    if qty.dimension == "voltage":
                        _add_claim(
                            "voltage_rated_v", ValueType.SCALAR, {"value": qty.value, "unit": "V"}
                        )
                elif low in ("dielectric", "temperature coefficient"):
                    _add_claim("dielectric", ValueType.ENUM, {"value": attr_val})
                elif low == "resistance":
                    qty = parse_quantity(_parse_mouser_ohm_text(attr_val))
                    if qty.dimension == "resistance":
                        _add_claim(
                            "resistance_ohm", ValueType.SCALAR, {"value": qty.value, "unit": "ohm"}
                        )
                elif low in ("power rating", "pd - power dissipation"):
                    qty = parse_quantity(attr_val)
                    if qty.dimension == "power":
                        _add_claim("power_w", ValueType.SCALAR, {"value": qty.value, "unit": "W"})
                elif low == "inductance":
                    qty = parse_quantity(attr_val)
                    if qty.dimension == "inductance":
                        _add_claim(
                            "inductance_h", ValueType.SCALAR, {"value": qty.value, "unit": "H"}
                        )
                elif low in ("current rating", "maximum dc current"):
                    qty = parse_quantity(attr_val)
                    if qty.dimension == "current":
                        _add_claim(
                            "i_rated_a", ValueType.SCALAR, {"value": qty.value, "unit": "A"}
                        )
                elif low in ("maximum dc resistance", "dc resistance - max"):
                    qty = parse_quantity(_parse_mouser_ohm_text(attr_val))
                    if qty.dimension == "resistance":
                        _add_claim(
                            "dcr_ohm", ValueType.SCALAR, {"value": qty.value, "unit": "ohm"}
                        )
                elif low == "transistor polarity":
                    val_low = attr_val.lower()
                    pol = (
                        "N"
                        if "n-channel" in val_low or val_low == "n"
                        else ("P" if "p-channel" in val_low or val_low == "p" else attr_val)
                    )
                    _add_claim("polarity", ValueType.ENUM, {"value": pol})
                elif low in (
                    "vds - drain-source breakdown voltage",
                    "drain-source breakdown voltage",
                ):
                    qty = parse_quantity(attr_val)
                    if qty.dimension == "voltage":
                        _add_claim(
                            "v_ds_max_v", ValueType.SCALAR, {"value": qty.value, "unit": "V"}
                        )
                elif low in ("id - continuous drain current", "continuous drain current"):
                    qty = parse_quantity(attr_val)
                    if qty.dimension == "current":
                        _add_claim(
                            "i_d_cont_a", ValueType.SCALAR, {"value": qty.value, "unit": "A"}
                        )
                elif low in (
                    "rds on - drain-source resistance",
                    "drain-source on-resistance",
                ):
                    qty = parse_quantity(_parse_mouser_ohm_text(attr_val))
                    if qty.dimension == "resistance":
                        _add_claim(
                            "rds_on_ohm", ValueType.SCALAR, {"value": qty.value, "unit": "ohm"}
                        )
                elif low in (
                    "vgs th - gate-source threshold voltage",
                    "gate-source threshold voltage",
                ):
                    qty = parse_quantity(attr_val)
                    if qty.dimension == "voltage":
                        _add_claim(
                            "v_gs_th_v", ValueType.SCALAR, {"value": qty.value, "unit": "V"}
                        )
                elif low in ("vgs - gate-source voltage", "gate-source voltage"):
                    cleaned = attr_val.lstrip("±+- ").strip()
                    qty = parse_quantity(cleaned)
                    if qty.dimension == "voltage":
                        _add_claim(
                            "v_gs_max_v", ValueType.SCALAR, {"value": qty.value, "unit": "V"}
                        )
                elif low in ("qg - gate charge", "gate charge"):
                    qty = parse_quantity(attr_val)
                    if qty.dimension == "charge":
                        _add_claim("q_g_c", ValueType.SCALAR, {"value": qty.value, "unit": "C"})
                elif low == "output current":
                    qty = parse_quantity(attr_val)
                    if qty.dimension == "current":
                        _add_claim(
                            "i_out_max_a", ValueType.SCALAR, {"value": qty.value, "unit": "A"}
                        )
                elif low == "switching frequency":
                    qty = parse_quantity(attr_val)
                    if qty.dimension == "frequency":
                        _add_claim(
                            "f_sw_hz", ValueType.SCALAR, {"value": qty.value, "unit": "Hz"}
                        )
                elif low == "topology":
                    _add_claim("topology", ValueType.ENUM, {"value": attr_val.lower()})
                elif low == "input voltage":
                    try:
                        v_range = parse_range(attr_val)
                        if v_range.dimension == "voltage":
                            _add_claim(
                                "v_in_min_v",
                                ValueType.SCALAR,
                                {"value": v_range.min_value, "unit": "V"},
                            )
                            _add_claim(
                                "v_in_max_v",
                                ValueType.SCALAR,
                                {"value": v_range.max_value, "unit": "V"},
                            )
                    except UnitParseError:
                        qty = parse_quantity(attr_val)
                        if qty.dimension == "voltage":
                            _add_claim(
                                "v_in_max_v", ValueType.SCALAR, {"value": qty.value, "unit": "V"}
                            )
                elif low == "output voltage":
                    try:
                        v_range = parse_range(attr_val)
                        if v_range.dimension == "voltage":
                            _add_claim(
                                "v_out_min_v",
                                ValueType.SCALAR,
                                {"value": v_range.min_value, "unit": "V"},
                            )
                            _add_claim(
                                "v_out_max_v",
                                ValueType.SCALAR,
                                {"value": v_range.max_value, "unit": "V"},
                            )
                    except UnitParseError:
                        qty = parse_quantity(attr_val)
                        if qty.dimension == "voltage":
                            _add_claim(
                                "v_out_min_v", ValueType.SCALAR, {"value": qty.value, "unit": "V"}
                            )
            except UnitParseError:
                warnings.append(f"MALFORMED_PARAMETER_VALUE: {attr_name} {attr_val!r}")

        part = CanonicalPart(
            manufacturer_norm=mfr_norm,
            manufacturer_display=mfr_display,
            mpn_norm=mpn_norm,
            mpn_display=mpn_display,
            base_electrical_key=base_key,
            category=category,
            scope=Scope.GLOBAL,
            lifecycle_status=lifecycle,
            rohs_status=rohs_status,
            aec_q_grade=aec_q_grade,
            msl_level=msl_level,
            package_code=package_code,
            length_m=length_m,
            width_m=width_m,
            max_height_m=max_height_m,
            temp_min_c=temp_min_c,
            temp_max_c=temp_max_c,
            primary_datasheet_url=datasheet_url,
            description=description,
            created_at=fetched_at,
            updated_at=fetched_at,
        )

        persisted_part = self.db.upsert_part(part)
        offers = self._normalize_offer(part_raw, persisted_part.part_id, fetched_at=fetched_at)
        for offer in offers:
            self.db.upsert_offer(offer)

        persisted_claims: list[SpecClaim] = []
        for claim in claims:
            persisted_claims.append(self._persist_claim_idempotent(claim))

        return PartCandidate(
            part=persisted_part,
            offers=offers,
            claims=persisted_claims,
            warnings=warnings,
            raw_payload=dict(part_raw) if raw else None,
        )

    @staticmethod
    def _extract_parts_list(payload: Mapping[str, Any]) -> tuple[list[Mapping[str, Any]], int]:
        sr = payload.get("SearchResults")
        if not isinstance(sr, Mapping):
            return [], 0
        raw_parts = sr.get("Parts")
        parts = (
            [p for p in raw_parts if isinstance(p, Mapping)]
            if isinstance(raw_parts, list)
            else []
        )
        num_raw = sr.get("NumberOfResult")
        total = int(num_raw) if isinstance(num_raw, int) and num_raw >= 0 else len(parts)
        return parts, total

    @staticmethod
    def _select_best_part(
        parts: Sequence[Mapping[str, Any]],
        ident_norm: str,
    ) -> Mapping[str, Any]:
        for part in parts:
            sku_norm = normalize_mpn(str(part.get("MouserPartNumber") or ""))
            mpn_norm = normalize_mpn(str(part.get("ManufacturerPartNumber") or ""))
            if ident_norm in (sku_norm, mpn_norm):
                return part
        return parts[0]

    def search(self, request: SearchRequest) -> SearchResult:
        """Execute ``POST /search/keyword`` capped at 50 records per call."""
        keyword = request.query.strip() or (request.category.strip() if request.category else "")
        records = min(request.limit, MOUSER_MAX_RESULTS_PER_CALL)
        starting_record = (
            int(request.cursor)
            if (request.cursor and request.cursor.isdigit())
            else request.offset
        )
        search_options = "InStock" if request.in_stock_only else "None"

        body: dict[str, Any] = {
            "SearchByKeywordRequest": {
                "keyword": keyword,
                "records": records,
                "startingRecord": starting_record,
                "searchOptions": search_options,
            }
        }
        payload, quota, warnings = self._api_post(
            MOUSER_KEYWORD_PATH,
            body,
            context="keyword search",
        )
        parts, total_count = self._extract_parts_list(payload)
        fetched_at = self._now()

        seen_keys: set[tuple[str, str]] = set()
        candidates: list[PartCandidate] = []
        for part_raw in parts:
            cand = self._normalize_part(part_raw, fetched_at=fetched_at, raw=request.raw)
            dedup_key = (cand.part.manufacturer_norm, cand.part.mpn_norm)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            candidates.append(cand)
            warnings.extend(cand.warnings)

        next_offset = starting_record + len(parts)
        next_cursor = str(next_offset) if (parts and next_offset < total_count) else None

        return SearchResult(
            provider=MOUSER_PROVIDER,
            candidates=candidates,
            total_count=total_count,
            next_cursor=next_cursor,
            quota=quota,
            warnings=list(dict.fromkeys(warnings)),
            applied_filters=list(request.parameter_filters),
            raw_payload=payload if request.raw else None,
        )

    def _lookup_partnumber_raw(
        self,
        ident: str,
    ) -> tuple[list[Mapping[str, Any]], dict[str, Any], QuotaEntry, list[str]]:
        body: dict[str, Any] = {
            "SearchByPartRequest": {
                "mouserPartNumber": ident,
            }
        }
        payload, quota, warnings = self._api_post(
            MOUSER_PARTNUMBER_PATH,
            body,
            context="partnumber lookup",
        )
        parts, _total = self._extract_parts_list(payload)
        return parts, payload, quota, warnings

    def get_part(self, mpn_or_sku: str, *, raw: bool = False) -> PartDetailsResult:
        """Fetch part details via ``POST /search/partnumber`` with 24h negative cache."""
        ident = mpn_or_sku.strip()
        if not ident:
            raise PartNotFoundError(MOUSER_PROVIDER, ident, detail="Empty identifier.")

        ident_norm = normalize_mpn(ident)
        neg_key = f"part:{ident_norm}"
        cached_miss = self.budgeter.is_negative_cached(MOUSER_PROVIDER, neg_key)
        if cached_miss is not None:
            raise PartNotFoundError(
                MOUSER_PROVIDER,
                ident,
                detail=f"Cached miss ({cached_miss})",
                hint="Provide an exact manufacturer part number (MPN) or Mouser Part Number.",
                from_negative_cache=True,
            )

        parts, payload, quota, warnings = self._lookup_partnumber_raw(ident)
        if not parts:
            self.budgeter.record_negative_cache(MOUSER_PROVIDER, neg_key, reason="empty_parts")
            raise PartNotFoundError(
                MOUSER_PROVIDER,
                ident,
                detail="No matching part returned by Mouser.",
                hint="Provide an exact manufacturer part number (MPN) or Mouser Part Number.",
            )

        selected = self._select_best_part(parts, ident_norm)
        cand = self._normalize_part(selected, fetched_at=self._now(), raw=raw)

        return PartDetailsResult(
            provider=MOUSER_PROVIDER,
            part=cand.part,
            offers=cand.offers,
            claims=cand.claims,
            quota=quota,
            warnings=list(dict.fromkeys([*warnings, *cand.warnings])),
            raw_payload=payload if raw else None,
        )

    def get_pricing_stock(self, skus: Sequence[str]) -> PricingStockResult:
        """Refresh commercial offers in batches of up to 10 pipe-delimited SKUs per call."""
        deduped_skus: list[str] = []
        seen_norms: set[str] = set()
        for sku in skus:
            cleaned = sku.strip()
            if not cleaned:
                continue
            norm = normalize_mpn(cleaned)
            if norm in seen_norms:
                continue
            seen_norms.add(norm)
            deduped_skus.append(cleaned)

        if not deduped_skus:
            return PricingStockResult(
                provider=MOUSER_PROVIDER,
                offers=[],
                missing_skus=[],
                quota=self.rate_limit_status(),
                warnings=[],
            )

        missing_skus: list[str] = []
        to_fetch: list[str] = []
        for sku in deduped_skus:
            neg_key = f"part:{normalize_mpn(sku)}"
            if self.budgeter.is_negative_cached(MOUSER_PROVIDER, neg_key) is not None:
                missing_skus.append(sku)
            else:
                to_fetch.append(sku)

        offers: list[DistributorOffer] = []
        seen_offer_skus: set[str] = set()
        warnings: list[str] = []
        latest_quota: QuotaEntry | None = None

        for start in range(0, len(to_fetch), MOUSER_MAX_PARTNUMBERS_PER_CALL):
            chunk = to_fetch[start : start + MOUSER_MAX_PARTNUMBERS_PER_CALL]
            pipe_query = "|".join(chunk)
            parts, _payload, quota, batch_warnings = self._lookup_partnumber_raw(pipe_query)
            latest_quota = quota
            warnings.extend(batch_warnings)
            fetched_at = self._now()

            # Index normalized candidates by both MouserPartNumber and ManufacturerPartNumber.
            by_key: dict[str, PartCandidate] = {}
            all_candidates: list[PartCandidate] = []
            for part_raw in parts:
                cand = self._normalize_part(part_raw, fetched_at=fetched_at, raw=False)
                all_candidates.append(cand)
                warnings.extend(cand.warnings)
                sku_raw = str(part_raw.get("MouserPartNumber") or "").strip()
                if sku_raw:
                    by_key[normalize_mpn(sku_raw)] = cand
                if cand.part.mpn_norm:
                    by_key[cand.part.mpn_norm] = cand

            for requested in chunk:
                req_norm = normalize_mpn(requested)
                matched = by_key.get(req_norm)
                if matched is None:
                    missing_skus.append(requested)
                    self.budgeter.record_negative_cache(
                        MOUSER_PROVIDER, f"part:{req_norm}", reason="empty_parts"
                    )
                    continue
                for offer in matched.offers:
                    offer_key = normalize_mpn(offer.distributor_sku)
                    if offer_key not in seen_offer_skus:
                        seen_offer_skus.add(offer_key)
                        offers.append(offer)

        return PricingStockResult(
            provider=MOUSER_PROVIDER,
            offers=offers,
            missing_skus=missing_skus,
            quota=latest_quota or self.rate_limit_status(),
            warnings=list(dict.fromkeys(warnings)),
        )

    def get_substitutions(self, mpn_or_sku: str) -> SubstitutionResult:
        """Extract ``SuggestedReplacement`` entries from ``POST /search/partnumber``."""
        ident = mpn_or_sku.strip()
        if not ident:
            raise PartNotFoundError(MOUSER_PROVIDER, ident, detail="Empty identifier.")

        ident_norm = normalize_mpn(ident)
        neg_key = f"part:{ident_norm}"
        cached_miss = self.budgeter.is_negative_cached(MOUSER_PROVIDER, neg_key)
        if cached_miss is not None:
            raise PartNotFoundError(
                MOUSER_PROVIDER,
                ident,
                detail=f"Cached miss ({cached_miss})",
                hint="Provide an exact manufacturer part number (MPN) or Mouser Part Number.",
                from_negative_cache=True,
            )

        parts, _payload, quota, warnings = self._lookup_partnumber_raw(ident)
        if not parts:
            self.budgeter.record_negative_cache(MOUSER_PROVIDER, neg_key, reason="empty_parts")
            raise PartNotFoundError(
                MOUSER_PROVIDER,
                ident,
                detail="No matching part returned by Mouser.",
                hint="Provide an exact manufacturer part number (MPN) or Mouser Part Number.",
            )

        selected = self._select_best_part(parts, ident_norm)
        mfr_display = str(selected.get("Manufacturer") or "Unknown").strip() or "Unknown"
        mfr_norm = canonicalize_manufacturer(mfr_display)

        raw_repl = selected.get("SuggestedReplacement")
        raw_items: list[Any] = []
        if isinstance(raw_repl, str):
            for tok in re.split(r"[,;|]", raw_repl):
                cleaned = tok.strip()
                if cleaned and cleaned.lower() not in ("none", "-", "n/a"):
                    raw_items.append(cleaned)
        elif isinstance(raw_repl, list):
            raw_items.extend(raw_repl)
        elif isinstance(raw_repl, Mapping):
            raw_items.append(raw_repl)

        deduped: dict[tuple[str, str], SubstituteCandidate] = {}
        total_raw = 0
        for item in raw_items:
            if isinstance(item, str):
                repl_str = item.strip()
                if not repl_str:
                    continue
                total_raw += 1
                repl_norm = normalize_mpn(repl_str)
                key = (mfr_norm, repl_norm)
                if key in deduped:
                    continue
                skus = [repl_str] if _MOUSER_SKU_PREFIX_RE.match(repl_str) else []
                deduped[key] = SubstituteCandidate(
                    manufacturer_norm=mfr_norm,
                    manufacturer_display=mfr_display,
                    mpn_norm=repl_norm,
                    mpn_display=repl_str,
                    substitute_type="SuggestedReplacement",
                    distributor_skus=skus,
                )
            elif isinstance(item, Mapping):
                sub_mfr_display = (
                    str(item.get("Manufacturer") or mfr_display).strip() or mfr_display
                )
                sub_mfr_norm = canonicalize_manufacturer(sub_mfr_display)
                sub_mpn_display = str(
                    item.get("ManufacturerPartNumber")
                    or item.get("MouserPartNumber")
                    or ""
                ).strip()
                if not sub_mpn_display:
                    continue
                total_raw += 1
                sub_mpn_norm = normalize_mpn(sub_mpn_display)
                key = (sub_mfr_norm, sub_mpn_norm)
                if key in deduped:
                    continue
                sub_sku = str(item.get("MouserPartNumber") or "").strip()
                deduped[key] = SubstituteCandidate(
                    manufacturer_norm=sub_mfr_norm,
                    manufacturer_display=sub_mfr_display,
                    mpn_norm=sub_mpn_norm,
                    mpn_display=sub_mpn_display,
                    substitute_type="SuggestedReplacement",
                    description=str(item.get("Description") or "").strip() or None,
                    distributor_skus=[sub_sku] if sub_sku else [],
                    product_url=str(item.get("ProductDetailUrl") or "").strip() or None,
                )

        return SubstitutionResult(
            provider=MOUSER_PROVIDER,
            queried_identifier=ident,
            substitutes=list(deduped.values()),
            total_raw_count=total_raw,
            quota=quota,
            warnings=warnings,
        )
