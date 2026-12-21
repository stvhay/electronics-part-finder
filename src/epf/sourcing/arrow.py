"""Arrow Electronics REST API v4 ProviderAdapter with quota, caching, and redaction."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote, quote_plus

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
    canonicalize_manufacturer,
    derive_base_electrical_key,
    normalize_mpn,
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
from epf.sourcing.quota import WARN_RATE_LIMIT_EXHAUSTED, RateLimitBudgeter

ARROW_PROVIDER = "arrow"
ARROW_DEFAULT_BASE_URL = "https://api.arrow.com/itemservice/v4/en"
ARROW_EXTRACTOR_ID = "arrow-v4"
ARROW_SEARCH_LIST_PATH = "/search/list"
ARROW_SEARCH_TOKEN_PATH = "/search/token"

_CRED_QUERY_RE = re.compile(
    r"((?<![A-Za-z0-9_])(?:apikey|api_key|callinfo\.apikey|login|client_secret|access_token|token)=)"
    r"[^&\s'\"\)\]]+",
    re.IGNORECASE,
)
_BEARER_TOKEN_RE = re.compile(r"(Bearer\s+)[^\s'\"\)\],;]+", re.IGNORECASE)
_SENSITIVE_KEY_NAMES: frozenset[str] = frozenset(
    {"apikey", "api_key", "callinfo.apikey", "login", "client_secret", "access_token"}
)
_LEAD_TIME_RE = re.compile(
    r"(?P<lo>\d+(?:\.\d+)?)\s*(?:-\s*(?P<hi>\d+(?:\.\d+)?)\s*)?"
    r"(?P<unit>weeks?|wks?|wk|days?|d)\b",
    re.IGNORECASE,
)


_ACTIVE_HTTP_SECRETS: ContextVar[tuple[str, ...]] = ContextVar(
    "epf_active_http_secrets",
    default=(),
)
_SUPPRESS_HTTP_LOGS: ContextVar[bool] = ContextVar(
    "_epf_suppress_http_logs",
    default=False,
)
_HTTP_LOG_LOGGER_NAMES: tuple[str, ...] = (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
)


def _expand_secret_variants(secrets: Sequence[str], *, min_len: int = 1) -> list[str]:
    """Expand credentials into raw, quote, and quote_plus variants (longest first)."""
    variants: list[str] = []
    seen: set[str] = set()
    for secret in secrets:
        if not secret or len(secret) < min_len:
            continue
        for candidate in (secret, quote(secret, safe=""), quote_plus(secret)):
            if candidate and len(candidate) >= min_len and candidate not in seen:
                seen.add(candidate)
                variants.append(candidate)
    variants.sort(key=len, reverse=True)
    return variants


def scrub_provider_text(
    text: str,
    secrets: Sequence[str] = (),
    *,
    min_secret_len: int = 1,
) -> str:
    """Redact query/bearer tokens and literal/URL-encoded credential strings from text."""
    cleaned = _CRED_QUERY_RE.sub(r"\1[REDACTED]", text)
    cleaned = _BEARER_TOKEN_RE.sub(r"\1[REDACTED]", cleaned)
    for variant in _expand_secret_variants(secrets, min_len=min_secret_len):
        if variant in cleaned:
            cleaned = cleaned.replace(variant, "[REDACTED]")
    return cleaned


def scrub_provider_payload(
    payload: Any,
    secrets: Sequence[str] = (),
    *,
    drop_sensitive_keys: bool = True,
    min_secret_len: int = 1,
) -> Any:
    """Recursively scrub credentials across dict keys and string values for outward raw payloads."""
    variants = _expand_secret_variants(secrets, min_len=min_secret_len)

    def _scrub_str(val: str) -> str:
        cleaned = _CRED_QUERY_RE.sub(r"\1[REDACTED]", val)
        cleaned = _BEARER_TOKEN_RE.sub(r"\1[REDACTED]", cleaned)
        for variant in variants:
            if variant in cleaned:
                cleaned = cleaned.replace(variant, "[REDACTED]")
        return cleaned

    def _walk(node: Any) -> Any:
        if isinstance(node, dict):
            out: dict[Any, Any] = {}
            for k, v in node.items():
                if isinstance(k, str):
                    if drop_sensitive_keys and k.strip().lower() in _SENSITIVE_KEY_NAMES:
                        continue
                    clean_k: Any = _scrub_str(k)
                else:
                    clean_k = k
                out[clean_k] = _walk(v)
            return out
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if isinstance(node, tuple):
            return tuple(_walk(item) for item in node)
        if isinstance(node, str):
            return _scrub_str(node)
        return node

    return _walk(payload)


class _ArrowSecretRedactionFilter(logging.Filter):
    """Ensure httpx/httpcore logs never expose provider API keys, logins, or bearer tokens."""

    @staticmethod
    def _scrub_arg(arg: Any, active_secrets: tuple[str, ...]) -> tuple[Any, bool]:
        if arg is None or isinstance(arg, (int, float, bool)):
            return arg, False
        text = (
            arg.decode("utf-8", errors="replace")
            if isinstance(arg, (bytes, bytearray))
            else str(arg)
        )
        scrubbed = scrub_provider_text(text, active_secrets, min_secret_len=1)
        if scrubbed != text:
            return scrubbed, True
        return arg, False

    def filter(self, record: logging.LogRecord) -> bool:
        if _SUPPRESS_HTTP_LOGS.get():
            return False

        active_secrets = _ACTIVE_HTTP_SECRETS.get()

        if record.args:
            if isinstance(record.args, tuple):
                changed = False
                new_args: list[Any] = []
                for arg in record.args:
                    scrubbed_arg, did_change = self._scrub_arg(arg, active_secrets)
                    new_args.append(scrubbed_arg)
                    changed = changed or did_change
                if changed:
                    record.args = tuple(new_args)
            elif isinstance(record.args, dict):
                changed = False
                new_dict: dict[str, Any] = {}
                for k, val in record.args.items():
                    scrubbed_val, did_change = self._scrub_arg(val, active_secrets)
                    new_dict[k] = scrubbed_val
                    changed = changed or did_change
                if changed:
                    record.args = new_dict

            try:
                rendered = record.getMessage()
            except Exception:
                if isinstance(record.msg, str):
                    record.msg = scrub_provider_text(record.msg, active_secrets, min_secret_len=1)
            else:
                scrubbed_rendered = scrub_provider_text(rendered, active_secrets, min_secret_len=1)
                if scrubbed_rendered != rendered:
                    record.msg = scrubbed_rendered
                    record.args = None
        elif isinstance(record.msg, str):
            scrubbed_msg = scrub_provider_text(record.msg, active_secrets, min_secret_len=1)
            if scrubbed_msg != record.msg:
                record.msg = scrubbed_msg
        elif record.msg is not None:
            text = str(record.msg)
            scrubbed_msg = scrub_provider_text(text, active_secrets, min_secret_len=1)
            if scrubbed_msg != text:
                record.msg = scrubbed_msg
        return True


def _install_http_log_redaction() -> None:
    names = set(_HTTP_LOG_LOGGER_NAMES)
    for existing_name in list(logging.Logger.manager.loggerDict):
        if existing_name.startswith(("httpx.", "httpcore.")):
            names.add(existing_name)
    for logger_name in names:
        log = logging.getLogger(logger_name)
        if not any(isinstance(f, _ArrowSecretRedactionFilter) for f in log.filters):
            log.addFilter(_ArrowSecretRedactionFilter())


@contextmanager
def suppress_http_logs() -> Iterator[None]:
    """Suppress httpx/httpcore log records during sensitive token-issuance exchanges."""
    _install_http_log_redaction()
    token = _SUPPRESS_HTTP_LOGS.set(True)
    try:
        yield
    finally:
        _SUPPRESS_HTTP_LOGS.reset(token)


@contextmanager
def redact_http_logs(secrets: Sequence[str]) -> Iterator[None]:
    """Bind active request secrets for httpx/httpcore log redaction within this context."""
    _install_http_log_redaction()
    existing = _ACTIVE_HTTP_SECRETS.get()
    merged = tuple(dict.fromkeys([*existing, *(s for s in secrets if s)]))
    token = _ACTIVE_HTTP_SECRETS.set(merged)
    try:
        yield
    finally:
        _ACTIVE_HTTP_SECRETS.reset(token)


_install_http_log_redaction()


def sanitize_arrow_text(text: str, secrets: Sequence[str] = ()) -> str:
    """Redact Arrow query parameters and literal credential strings from text."""
    return scrub_provider_text(text, secrets, min_secret_len=1)


def _sanitize_payload(payload: Any, secrets: Sequence[str] = ()) -> Any:
    return scrub_provider_payload(payload, secrets, drop_sensitive_keys=True, min_secret_len=1)


def _scrub_free_text(raw: Any, secrets: Sequence[str]) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    cleaned = scrub_provider_text(text, secrets, min_secret_len=1).strip()
    return cleaned or None


def _scrub_identity_text(raw: Any, secrets: Sequence[str]) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    return scrub_provider_text(text, secrets, min_secret_len=4).strip()


def _parse_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip().replace("$", "").replace(",", "")
    if not text:
        return None
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return None
    return dec if dec.is_finite() and dec >= Decimal("0") else None


def _parse_positive_int(raw: Any, *, default: int = 1) -> int:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = int(float(str(raw).strip().replace(",", "")))
    except ValueError:
        return default
    return val if val >= 1 else default


def _parse_nonneg_int(raw: Any) -> int:
    if raw is None or isinstance(raw, bool):
        return 0
    try:
        val = int(float(str(raw).strip().replace(",", "")))
    except ValueError:
        return 0
    return max(0, val)


def _parse_lead_time_weeks(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if val >= 0 else None
    text = str(raw).strip()
    if not text:
        return None
    match = _LEAD_TIME_RE.search(text)
    if match:
        val = float(match.group("hi") or match.group("lo"))
        unit = match.group("unit").lower()
        return val if unit.startswith("w") else val / 7.0
    try:
        val = float(text)
    except ValueError:
        return None
    return val if val >= 0 else None


def normalize_arrow_packaging(raw: Any) -> PackagingType:
    """Map Arrow packaging strings to canonical ``PackagingType``."""
    text = str(raw or "").strip().lower()
    if not text:
        return PackagingType.UNKNOWN
    if "cut tape" in text or text in ("ct", "cut"):
        return PackagingType.CT
    if "tape" in text or "reel" in text or text in ("tr", "t&r"):
        return PackagingType.TR
    if "tube" in text:
        return PackagingType.TUBE
    if "tray" in text:
        return PackagingType.TRAY
    if "bulk" in text or "bag" in text or "box" in text:
        return PackagingType.BULK
    return PackagingType.UNKNOWN


def normalize_arrow_lifecycle(raw: Any) -> LifecycleStatus:
    """Map Arrow ``lifeCycleStatus`` strings to canonical ``LifecycleStatus``."""
    text = str(raw or "").strip().lower()
    if not text:
        return LifecycleStatus.UNKNOWN
    if "obsolete" in text or "discontinued" in text:
        return LifecycleStatus.OBSOLETE
    if "nrnd" in text or "not recommended" in text:
        return LifecycleStatus.NRND
    if "ltb" in text or "last time buy" in text:
        return LifecycleStatus.LTB
    if "eol" in text or "end of life" in text:
        return LifecycleStatus.EOL
    if "preview" in text or "preliminary" in text:
        return LifecycleStatus.PREVIEW
    if "active" in text or "new" in text:
        return LifecycleStatus.ACTIVE
    return LifecycleStatus.UNKNOWN


class ArrowAdapter:
    """Arrow Electronics REST API v4 adapter implementing ``ProviderAdapter``."""

    def __init__(
        self,
        db: Database,
        *,
        budgeter: RateLimitBudgeter | None = None,
        config: EpfConfig | None = None,
        api_login: SecretValue | str | None = None,
        api_key: SecretValue | str | None = None,
        base_url: str = ARROW_DEFAULT_BASE_URL,
        offer_ttl_seconds: int | None = None,
        client: httpx.Client | None = None,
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
        self._api_login_override = (
            api_login
            if isinstance(api_login, SecretValue)
            else (SecretValue(api_login) if api_login else None)
        )
        self._api_key_override = (
            api_key
            if isinstance(api_key, SecretValue)
            else (SecretValue(api_key) if api_key else None)
        )
        if client is not None:
            self._http = client
            self._owns_client = False
        else:
            self._http = httpx.Client(
                base_url=self.base_url,
                transport=transport,
                timeout=timeout_s,
            )
            self._owns_client = True

    @property
    def provider_name(self) -> str:
        return ARROW_PROVIDER

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    def __enter__(self) -> ArrowAdapter:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _now(self) -> datetime:
        now = self._clock()
        return now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)

    def _resolve_credentials(self) -> tuple[SecretValue, SecretValue]:
        hooks = self.config.secrets if self.config is not None else {}

        def _get(name: str, override: SecretValue | None) -> SecretValue | None:
            if override is not None and override.reveal():
                return override
            hook = hooks.get(name)
            try:
                return resolve_secret(
                    name,
                    command=hook.command if hook is not None else None,
                    environ=self._environ,
                )
            except SecretResolutionError as exc:
                raise MissingCredentialsError(
                    ARROW_PROVIDER,
                    f"Failed to resolve Arrow credential '{name}': {exc}",
                ) from None

        login = _get("arrow_api_login", self._api_login_override)
        key = _get("arrow_api_key", self._api_key_override)
        if login is None or not login.reveal() or key is None or not key.reveal():
            raise MissingCredentialsError(
                ARROW_PROVIDER,
                "Missing Arrow API credentials. Configure EPF_ARROW_API_LOGIN and "
                "EPF_ARROW_API_KEY (or [secrets.arrow_api_login] / [secrets.arrow_api_key] "
                "hooks in config.toml).",
            )
        return login, key

    def rate_limit_status(self) -> QuotaEntry:
        """Return persistent Arrow rate-limit snapshot."""
        return self.budgeter.get_status(ARROW_PROVIDER)

    def _api_get(
        self,
        path: str,
        params: Mapping[str, str | int],
    ) -> tuple[dict[str, Any], QuotaEntry, list[str], list[str]]:
        pre_warnings = self.budgeter.check_before_request(ARROW_PROVIDER)
        login, api_key = self._resolve_credentials()
        raw_secrets = [login.reveal(), api_key.reveal()]

        query_params: dict[str, str | int] = {
            "login": login.reveal(),
            "apikey": api_key.reveal(),
            **params,
        }
        try:
            with redact_http_logs(raw_secrets):
                resp = self._http.get(
                    f"{self.base_url}{path}",
                    params=query_params,
                    headers={"Accept": "application/json"},
                )
        except httpx.HTTPError as exc:
            raise UpstreamError(
                ARROW_PROVIDER,
                sanitize_arrow_text(
                    f"Arrow network error on GET {path}: {exc.__class__.__name__}",
                    raw_secrets,
                ),
            ) from None

        quota, post_warnings, retry_after_s = self.budgeter.record_response(
            ARROW_PROVIDER,
            resp.status_code,
            resp.headers,
        )
        warnings = [
            sanitize_arrow_text(w, raw_secrets)
            for w in dict.fromkeys([*pre_warnings, *post_warnings])
        ]

        if resp.status_code == 429:
            raise QuotaExhaustedError(
                ARROW_PROVIDER,
                quota=quota,
                retry_after_seconds=retry_after_s,
                reason=WARN_RATE_LIMIT_EXHAUSTED,
                message="Arrow API returned HTTP 429 Too Many Requests.",
            )
        if resp.status_code in (401, 403):
            raise MissingCredentialsError(
                ARROW_PROVIDER,
                f"Arrow API rejected credentials (HTTP {resp.status_code}).",
            )
        if resp.status_code >= 400:
            raise UpstreamError(
                ARROW_PROVIDER,
                sanitize_arrow_text(
                    f"Arrow API returned HTTP {resp.status_code} on {path}.",
                    raw_secrets,
                ),
                status_code=resp.status_code,
            )

        try:
            body = orjson.loads(resp.content)
        except orjson.JSONDecodeError:
            raise UpstreamError(
                ARROW_PROVIDER,
                "Arrow API returned malformed JSON.",
                status_code=resp.status_code,
            ) from None
        if not isinstance(body, dict):
            raise UpstreamError(
                ARROW_PROVIDER,
                "Arrow API returned unexpected non-object JSON payload.",
                status_code=resp.status_code,
            )
        return body, quota, warnings, raw_secrets

    def _extract_part_records(self, body: Mapping[str, Any]) -> list[dict[str, Any]]:
        isr = body.get("itemserviceresult")
        if not isinstance(isr, Mapping):
            return []
        data_items = isr.get("data")
        if isinstance(data_items, list):
            parts: list[dict[str, Any]] = []
            for entry in data_items:
                if not isinstance(entry, Mapping):
                    continue
                plist = entry.get("PartList")
                if isinstance(plist, list):
                    parts.extend(p for p in plist if isinstance(p, dict))
                elif "partNum" in entry:
                    parts.append(dict(entry))
            return parts
        result_items = isr.get("result")
        if isinstance(result_items, list):
            parts = []
            for entry in result_items:
                if not isinstance(entry, Mapping):
                    continue
                plist = entry.get("PartList")
                if isinstance(plist, list):
                    parts.extend(p for p in plist if isinstance(p, dict))
                elif "partNum" in entry:
                    parts.append(dict(entry))
            return parts
        return []

    def _parse_part_record(
        self,
        raw_part: Mapping[str, Any],
        *,
        include_raw: bool = False,
        secrets: Sequence[str] = (),
    ) -> PartCandidate:
        now = self._now()
        mpn_display = _scrub_identity_text(
            raw_part.get("partNum") or raw_part.get("itemId"), secrets
        )
        mpn_norm = normalize_mpn(mpn_display)
        mfr_obj = raw_part.get("manufacturer")
        if isinstance(mfr_obj, Mapping):
            mfr_display = _scrub_identity_text(mfr_obj.get("mfrName"), secrets) or "unknown"
        else:
            mfr_display = _scrub_identity_text(mfr_obj, secrets) or "unknown"
        mfr_norm = canonicalize_manufacturer(mfr_display)
        desc = _scrub_free_text(raw_part.get("desc"), secrets)
        pkg_raw = raw_part.get("packageType") or raw_part.get("casePackage")
        package_code = _scrub_identity_text(pkg_raw, secrets) or None if pkg_raw else None
        lifecycle = normalize_arrow_lifecycle(raw_part.get("lifeCycleStatus"))
        rohs_raw = raw_part.get("rohs")
        rohs_status = (
            _scrub_identity_text(rohs_raw, secrets) or None if rohs_raw is not None else None
        )
        datasheet_url = _scrub_free_text(raw_part.get("dataSheetUrl"), secrets)

        base_key = derive_base_electrical_key(mfr_norm, mpn_norm, None)
        part = CanonicalPart(
            manufacturer_norm=mfr_norm,
            manufacturer_display=mfr_display,
            mpn_norm=mpn_norm,
            mpn_display=mpn_display,
            base_electrical_key=base_key,
            scope=Scope.GLOBAL,
            lifecycle_status=lifecycle,
            rohs_status=rohs_status,
            package_code=package_code,
            primary_datasheet_url=datasheet_url,
            description=desc,
            created_at=now,
            updated_at=now,
        )

        offers: list[DistributorOffer] = []
        inv_org = raw_part.get("InvOrg")
        websites = inv_org.get("webSites") if isinstance(inv_org, Mapping) else None
        if isinstance(websites, list):
            for ws in websites:
                if not isinstance(ws, Mapping):
                    continue
                sources = ws.get("sources")
                if not isinstance(sources, list):
                    continue
                for src in sources:
                    if not isinstance(src, Mapping):
                        continue
                    currency = (_scrub_identity_text(src.get("currency"), secrets) or "USD").upper()
                    source_parts = src.get("sourceParts")
                    if not isinstance(source_parts, list):
                        continue
                    for sp in source_parts:
                        if not isinstance(sp, Mapping):
                            continue
                        sku = (
                            _scrub_identity_text(
                                sp.get("sourcePartId") or sp.get("partNumber"), secrets
                            )
                            or mpn_display
                        )
                        if not sku:
                            continue
                        avail_list = sp.get("Availability")
                        stock_qty = 0
                        if isinstance(avail_list, list):
                            for av in avail_list:
                                if isinstance(av, Mapping):
                                    stock_qty += _parse_nonneg_int(av.get("fohQty"))
                        elif isinstance(sp.get("inStock"), (int, str)):
                            stock_qty = _parse_nonneg_int(sp.get("inStock"))

                        price_breaks: list[PriceBreak] = []
                        prices_obj = sp.get("Prices")
                        resale_list = (
                            prices_obj.get("resaleList")
                            if isinstance(prices_obj, Mapping)
                            else None
                        )
                        if isinstance(resale_list, list):
                            for pb in resale_list:
                                if not isinstance(pb, Mapping):
                                    continue
                                unit_price = _parse_decimal(pb.get("price"))
                                if unit_price is None:
                                    continue
                                qty = _parse_positive_int(pb.get("minQty"), default=1)
                                pb_cur = (
                                    _scrub_identity_text(pb.get("currency"), secrets) or currency
                                ).upper()
                                price_breaks.append(
                                    PriceBreak(qty=qty, unit_price=unit_price, currency=pb_cur)
                                )
                        price_breaks.sort(key=lambda b: b.qty)

                        moq = _parse_positive_int(sp.get("minOrderQuantity"), default=1)
                        order_mult = _parse_positive_int(sp.get("multQty"), default=1)
                        lead_weeks = _parse_lead_time_weeks(sp.get("leadTime"))
                        pack_type = normalize_arrow_packaging(
                            sp.get("packType") or sp.get("packSize") or package_code
                        )
                        buy_url = _scrub_free_text(sp.get("buyUrl"), secrets)
                        offers.append(
                            DistributorOffer(
                                provider=ARROW_PROVIDER,
                                distributor_sku=sku,
                                part_id=part.part_id,
                                packaging_type=pack_type,
                                moq=moq,
                                order_multiple=order_mult,
                                stock_qty=stock_qty,
                                lead_time_weeks=lead_weeks,
                                price_breaks=price_breaks,
                                pcba_tier=PcbaTier.NONE,
                                product_url=buy_url,
                                fetched_at=now,
                                ttl_seconds=self.offer_ttl_seconds,
                            )
                        )

        claims: list[SpecClaim] = []
        source_ref = SourceRef(provider=ARROW_PROVIDER, fetched_at=now)
        if package_code:
            claims.append(
                SpecClaim(
                    scope=Scope.GLOBAL,
                    subject_key=base_key,
                    package_code=package_code,
                    attr_key="package_code",
                    value_type=ValueType.ENUM,
                    value_json={"value": package_code},
                    source_tier=SourceTier.DISTRIBUTOR_API,
                    source_ref=source_ref,
                    extractor_id=ARROW_EXTRACTOR_ID,
                    verification_status=VerificationStatus.UNVERIFIED,
                    created_at=now,
                )
            )
        if rohs_status:
            claims.append(
                SpecClaim(
                    scope=Scope.GLOBAL,
                    subject_key=base_key,
                    package_code=package_code,
                    attr_key="rohs_status",
                    value_type=ValueType.ENUM,
                    value_json={"value": rohs_status},
                    source_tier=SourceTier.DISTRIBUTOR_API,
                    source_ref=source_ref,
                    extractor_id=ARROW_EXTRACTOR_ID,
                    verification_status=VerificationStatus.UNVERIFIED,
                    created_at=now,
                )
            )

        sanitized_raw = _sanitize_payload(dict(raw_part), secrets) if include_raw else None
        return PartCandidate(
            part=part,
            offers=offers,
            claims=claims,
            raw_payload=sanitized_raw if isinstance(sanitized_raw, dict) else None,
        )

    def search(self, request: SearchRequest) -> SearchResult:
        """Execute a keyword search via Arrow ``/search/list``."""
        query = request.query.strip()
        if not query:
            return SearchResult(provider=ARROW_PROVIDER, quota=self.rate_limit_status())

        rows_limit = min(request.limit, 100)
        body, quota, warnings, secrets = self._api_get(
            ARROW_SEARCH_LIST_PATH,
            {
                "search_token": query,
                "rows": rows_limit,
                "start": request.offset,
            },
        )
        raw_parts = self._extract_part_records(body)
        candidates = [
            self._parse_part_record(p, include_raw=request.raw, secrets=secrets) for p in raw_parts
        ]
        if request.in_stock_only:
            candidates = [c for c in candidates if any(o.stock_qty > 0 for o in c.offers)]

        isr = body.get("itemserviceresult")
        total_count = len(candidates)
        if isinstance(isr, Mapping) and isinstance(isr.get("metadata"), Mapping):
            meta_total = isr["metadata"].get("totalResults")
            if isinstance(meta_total, int) and meta_total >= 0:
                total_count = meta_total

        return SearchResult(
            provider=ARROW_PROVIDER,
            candidates=candidates,
            total_count=total_count,
            quota=quota,
            warnings=warnings,
            raw_payload=_sanitize_payload(body, secrets) if request.raw else None,
        )

    def _select_exact_candidate(
        self,
        ident: str,
        raw_parts: Sequence[dict[str, Any]],
        *,
        include_raw: bool,
        secrets: Sequence[str],
    ) -> tuple[PartCandidate, list[DistributorOffer], dict[str, Any]]:
        ident_norm = normalize_mpn(ident)
        ident_upper = ident.strip().upper()
        sku_matches: list[tuple[PartCandidate, list[DistributorOffer], dict[str, Any]]] = []
        mpn_matches: list[tuple[PartCandidate, dict[str, Any]]] = []

        for rec in raw_parts:
            cand = self._parse_part_record(rec, include_raw=include_raw, secrets=secrets)
            matching_offers = [
                o for o in cand.offers if o.distributor_sku.strip().upper() == ident_upper
            ]
            item_id_match = str(rec.get("itemId") or "").strip().upper() == ident_upper
            if matching_offers or item_id_match:
                sku_matches.append((cand, matching_offers or list(cand.offers), rec))
            elif cand.part.mpn_norm == ident_norm:
                mpn_matches.append((cand, rec))

        all_mfrs = {c.part.manufacturer_norm for c, _, _ in sku_matches} | {
            c.part.manufacturer_norm for c, _ in mpn_matches
        }
        if len(all_mfrs) > 1:
            raise PartNotFoundError(
                ARROW_PROVIDER,
                ident,
                detail=(
                    f"Ambiguous multi-manufacturer match on Arrow for {ident!r} "
                    f"({', '.join(sorted(all_mfrs))})."
                ),
            )

        if sku_matches:
            return sku_matches[0]

        if mpn_matches:
            cand0, rec0 = mpn_matches[0]
            return cand0, list(cand0.offers), rec0

        self.budgeter.record_negative_cache(
            ARROW_PROVIDER, f"part:{ident.upper()}", "no_arrow_exact_match"
        )
        raise PartNotFoundError(
            ARROW_PROVIDER,
            ident,
            detail=f"No exact MPN or SKU match on Arrow for {ident!r}.",
        )

    def _get_part_with_raw(
        self,
        mpn_or_sku: str,
        *,
        raw: bool = False,
    ) -> tuple[PartDetailsResult, dict[str, Any], list[str]]:
        ident = mpn_or_sku.strip()
        if not ident:
            raise PartNotFoundError(ARROW_PROVIDER, mpn_or_sku, detail="Empty identifier.")

        cached_miss = self.budgeter.is_negative_cached(ARROW_PROVIDER, f"part:{ident.upper()}")
        if cached_miss is not None:
            raise PartNotFoundError(
                ARROW_PROVIDER,
                ident,
                detail=f"Cached miss ({cached_miss}).",
                from_negative_cache=True,
            )

        body, quota, warnings, secrets = self._api_get(
            ARROW_SEARCH_TOKEN_PATH,
            {"search_token": ident, "rows": 10},
        )
        raw_parts = self._extract_part_records(body)
        if not raw_parts:
            self.budgeter.record_negative_cache(
                ARROW_PROVIDER, f"part:{ident.upper()}", "no_arrow_match"
            )
            raise PartNotFoundError(ARROW_PROVIDER, ident, detail="No matching part on Arrow.")

        cand, _matched_offers, matched_rec = self._select_exact_candidate(
            ident, raw_parts, include_raw=raw, secrets=secrets
        )
        return (
            PartDetailsResult(
                provider=ARROW_PROVIDER,
                part=cand.part,
                offers=cand.offers,
                claims=cand.claims,
                quota=quota,
                warnings=warnings,
                raw_payload=cand.raw_payload,
            ),
            matched_rec,
            secrets,
        )

    def get_part(self, mpn_or_sku: str, *, raw: bool = False) -> PartDetailsResult:
        """Fetch canonical part details for an exact MPN or Arrow SKU with 24h negative cache."""
        details, _matched_rec, _secrets = self._get_part_with_raw(mpn_or_sku, raw=raw)
        return details

    def get_pricing_stock(self, skus: Sequence[str]) -> PricingStockResult:
        """Refresh commercial offers for one or more Arrow SKUs / MPNs."""
        cleaned = list(dict.fromkeys(s.strip() for s in skus if s and s.strip()))
        if not cleaned:
            return PricingStockResult(provider=ARROW_PROVIDER, quota=self.rate_limit_status())

        offers: list[DistributorOffer] = []
        missing: list[str] = []
        warnings: list[str] = []
        last_quota: QuotaEntry | None = None

        for sku in cleaned:
            try:
                details = self.get_part(sku)
            except PartNotFoundError:
                missing.append(sku)
                continue
            sku_upper = sku.upper()
            exact_sku_offers = [
                o for o in details.offers if o.distributor_sku.strip().upper() == sku_upper
            ]
            offers.extend(exact_sku_offers if exact_sku_offers else details.offers)
            if details.quota is not None:
                last_quota = details.quota
            warnings.extend(details.warnings)

        return PricingStockResult(
            provider=ARROW_PROVIDER,
            offers=offers,
            missing_skus=missing,
            quota=last_quota or self.rate_limit_status(),
            warnings=list(dict.fromkeys(warnings)),
        )

    def get_substitutions(self, mpn_or_sku: str) -> SubstitutionResult:
        """Extract deduplicated cross-references/alternates from an Arrow part lookup."""
        ident = mpn_or_sku.strip()
        if not ident:
            raise PartNotFoundError(ARROW_PROVIDER, mpn_or_sku, detail="Empty identifier.")

        details, raw, secrets = self._get_part_with_raw(ident, raw=False)
        raw_subs: list[Mapping[str, Any]] = []
        for field_name in ("crossReferences", "alternateParts", "substitutes"):
            items = raw.get(field_name)
            if isinstance(items, list):
                raw_subs.extend(item for item in items if isinstance(item, Mapping))

        dedup: dict[tuple[str, str], SubstituteCandidate] = {}
        for item in raw_subs:
            sub_mpn = _scrub_identity_text(item.get("partNum") or item.get("mpn"), secrets)
            if not sub_mpn:
                continue
            sub_mfr = (
                _scrub_identity_text(item.get("manufacturer") or item.get("mfrName"), secrets)
                or "unknown"
            )
            mfr_norm = canonicalize_manufacturer(sub_mfr)
            mpn_norm = normalize_mpn(sub_mpn)
            key = (mfr_norm, mpn_norm)
            sku = _scrub_identity_text(item.get("sourcePartId"), secrets)
            if key in dedup:
                existing = dedup[key]
                skus_list = list(existing.distributor_skus)
                if sku and sku not in skus_list:
                    skus_list.append(sku)
                dedup[key] = existing.model_copy(update={"distributor_skus": skus_list})
                continue
            sub_type = _scrub_identity_text(item.get("type"), secrets) or "cross_reference"
            dedup[key] = SubstituteCandidate(
                manufacturer_norm=mfr_norm,
                manufacturer_display=sub_mfr,
                mpn_norm=mpn_norm,
                mpn_display=sub_mpn,
                substitute_type=sub_type,
                description=_scrub_free_text(item.get("desc"), secrets),
                unit_price=_parse_decimal(item.get("unitPrice")),
                quantity_available=_parse_nonneg_int(item.get("inStock"))
                if item.get("inStock") is not None
                else None,
                distributor_skus=[sku] if sku else [],
                product_url=_scrub_free_text(item.get("buyUrl"), secrets),
            )

        return SubstitutionResult(
            provider=ARROW_PROVIDER,
            queried_identifier=ident,
            substitutes=list(dedup.values()),
            total_raw_count=len(raw_subs),
            quota=details.quota,
            warnings=details.warnings,
        )


__all__ = [
    "ARROW_DEFAULT_BASE_URL",
    "ARROW_EXTRACTOR_ID",
    "ARROW_PROVIDER",
    "ArrowAdapter",
    "normalize_arrow_lifecycle",
    "normalize_arrow_packaging",
    "redact_http_logs",
    "sanitize_arrow_text",
    "scrub_provider_payload",
    "scrub_provider_text",
    "suppress_http_logs",
]
