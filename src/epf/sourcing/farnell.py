"""Farnell / element14 / Newark Product Search API ProviderAdapter."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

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
from epf.sourcing.arrow import scrub_provider_payload, scrub_provider_text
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

FARNELL_PROVIDER = "farnell"
FARNELL_DEFAULT_BASE_URL = "https://api.element14.com/catalog/products"
FARNELL_DEFAULT_STORE = "uk.farnell.com"
FARNELL_EXTRACTOR_ID = "farnell-v1"

_STORE_CURRENCY: dict[str, str] = {
    "uk.farnell.com": "GBP",
    "www.newark.com": "USD",
    "de.farnell.com": "EUR",
    "fr.farnell.com": "EUR",
    "nl.farnell.com": "EUR",
    "it.farnell.com": "EUR",
    "es.farnell.com": "EUR",
    "au.element14.com": "AUD",
    "sg.element14.com": "SGD",
}

_API_KEY_QUERY_RE = re.compile(r"(callInfo\.apiKey=|apiKey=)[^&\s'\"\)\]]+", re.IGNORECASE)


class _FarnellApiKeyRedactionFilter(logging.Filter):
    """Ensure httpx/httpcore logs never expose Farnell ``callInfo.apiKey=...`` queries."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and "apikey=" in record.msg.lower():
            record.msg = sanitize_farnell_text(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                changed = False
                new_args: list[Any] = []
                for arg in record.args:
                    text = str(arg)
                    if "apikey=" in text.lower():
                        new_args.append(sanitize_farnell_text(text))
                        changed = True
                    else:
                        new_args.append(arg)
                if changed:
                    record.args = tuple(new_args)
            elif isinstance(record.args, dict):
                changed = False
                new_dict: dict[str, Any] = {}
                for k, val in record.args.items():
                    text = str(val)
                    if "apikey=" in text.lower():
                        new_dict[k] = sanitize_farnell_text(text)
                        changed = True
                    else:
                        new_dict[k] = val
                if changed:
                    record.args = new_dict
        return True


def _install_http_log_redaction() -> None:
    for logger_name in ("httpx", "httpcore"):
        log = logging.getLogger(logger_name)
        if not any(isinstance(f, _FarnellApiKeyRedactionFilter) for f in log.filters):
            log.addFilter(_FarnellApiKeyRedactionFilter())


_install_http_log_redaction()


def sanitize_farnell_text(text: str, secret: str | None = None) -> str:
    """Redact Farnell ``callInfo.apiKey`` parameters and literal/encoded secret values."""
    secrets = [secret] if secret else []
    cleaned = _API_KEY_QUERY_RE.sub(r"\1[REDACTED]", text)
    return scrub_provider_text(cleaned, secrets, min_secret_len=1)


def _sanitize_payload(payload: Any, secret: str | None = None) -> Any:
    return scrub_provider_payload(payload, [secret] if secret else ())


def _parse_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip().replace(",", "")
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


def normalize_farnell_packaging(raw: Any) -> PackagingType:
    """Map Farnell/element14/Newark packaging strings to canonical ``PackagingType``."""
    text = str(raw or "").strip().lower()
    if not text:
        return PackagingType.UNKNOWN
    if "cut tape" in text or text == "ct":
        return PackagingType.CT
    if "tape" in text or "reel" in text or text in ("tr", "re-reel"):
        return PackagingType.TR
    if "tube" in text:
        return PackagingType.TUBE
    if "tray" in text:
        return PackagingType.TRAY
    if "bulk" in text or "bag" in text or "each" in text:
        return PackagingType.BULK
    return PackagingType.UNKNOWN


def normalize_farnell_lifecycle(raw: Any) -> LifecycleStatus:
    """Map Farnell ``productStatus`` strings to canonical ``LifecycleStatus``."""
    text = str(raw or "").strip().lower()
    if not text:
        return LifecycleStatus.UNKNOWN
    if "no longer manufactured" in text or "obsolete" in text or "discontinued" in text:
        return LifecycleStatus.OBSOLETE
    if "not recommended" in text or "nrnd" in text:
        return LifecycleStatus.NRND
    if "last time buy" in text or "ltb" in text:
        return LifecycleStatus.LTB
    if "end of life" in text or "eol" in text:
        return LifecycleStatus.EOL
    if "coming soon" in text or "preview" in text or "preliminary" in text:
        return LifecycleStatus.PREVIEW
    if "stock" in text or "new" in text or "active" in text or "normal" in text:
        return LifecycleStatus.ACTIVE
    return LifecycleStatus.UNKNOWN


class FarnellAdapter:
    """Farnell / element14 / Newark Product Search API adapter implementing ``ProviderAdapter``."""

    def __init__(
        self,
        db: Database,
        *,
        budgeter: RateLimitBudgeter | None = None,
        config: EpfConfig | None = None,
        api_key: SecretValue | str | None = None,
        store_id: str | None = None,
        base_url: str = FARNELL_DEFAULT_BASE_URL,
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
        f_cfg = (config.providers.get("farnell", {}) if config is not None else {}) or {}
        self.store_id = (store_id or str(f_cfg.get("store_id") or FARNELL_DEFAULT_STORE)).strip()
        self.default_currency = _STORE_CURRENCY.get(self.store_id.lower(), "USD")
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
        if client is not None:
            self._http = client
            self._owns_client = False
        else:
            self._http = httpx.Client(transport=transport, timeout=timeout_s)
            self._owns_client = True

    @property
    def provider_name(self) -> str:
        return FARNELL_PROVIDER

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    def __enter__(self) -> FarnellAdapter:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _now(self) -> datetime:
        now = self._clock()
        return now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)

    def _resolve_api_key(self) -> SecretValue:
        if self._api_key_override is not None and self._api_key_override.reveal():
            return self._api_key_override
        hooks = self.config.secrets if self.config is not None else {}
        hook = hooks.get("farnell_api_key")
        try:
            resolved = resolve_secret(
                "farnell_api_key",
                command=hook.command if hook is not None else None,
                environ=self._environ,
            )
        except SecretResolutionError as exc:
            raise MissingCredentialsError(
                FARNELL_PROVIDER,
                f"Failed to resolve Farnell API key: {exc}",
            ) from None
        if resolved is None or not resolved.reveal():
            raise MissingCredentialsError(
                FARNELL_PROVIDER,
                "Missing Farnell API key. Configure EPF_FARNELL_API_KEY or "
                "[secrets.farnell_api_key] hook in config.toml.",
            )
        return resolved

    def rate_limit_status(self) -> QuotaEntry:
        """Return persistent Farnell rate-limit snapshot."""
        return self.budgeter.get_status(FARNELL_PROVIDER)

    def _api_get(
        self,
        term: str,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[dict[str, Any], QuotaEntry, list[str], str]:
        pre_warnings = self.budgeter.check_before_request(FARNELL_PROVIDER)
        api_key = self._resolve_api_key()
        secret_raw = api_key.reveal()

        params: dict[str, str | int] = {
            "term": term,
            "storeInfo.id": self.store_id,
            "resultsSettings.offset": offset,
            "resultsSettings.numberOfResults": min(max(limit, 1), 50),
            "resultsSettings.responseGroup": "large",
            "callInfo.omitXmlSchema": "false",
            "callInfo.apiKey": secret_raw,
            "callInfo.responseDataFormat": "JSON",
        }
        try:
            resp = self._http.get(
                self.base_url,
                params=params,
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise UpstreamError(
                FARNELL_PROVIDER,
                sanitize_farnell_text(
                    f"Farnell network error: {exc.__class__.__name__}", secret_raw
                ),
            ) from None

        quota, post_warnings, retry_after_s = self.budgeter.record_response(
            FARNELL_PROVIDER, resp.status_code, resp.headers
        )
        warnings = list(dict.fromkeys([*pre_warnings, *post_warnings]))

        if resp.status_code == 429:
            raise QuotaExhaustedError(
                FARNELL_PROVIDER,
                quota=quota,
                retry_after_seconds=retry_after_s,
                reason=WARN_RATE_LIMIT_EXHAUSTED,
                message="Farnell API returned HTTP 429 Too Many Requests.",
            )
        if resp.status_code in (401, 403):
            raise MissingCredentialsError(
                FARNELL_PROVIDER,
                f"Farnell API rejected credentials (HTTP {resp.status_code}).",
            )
        if resp.status_code >= 400:
            raise UpstreamError(
                FARNELL_PROVIDER,
                sanitize_farnell_text(f"Farnell API returned HTTP {resp.status_code}.", secret_raw),
                status_code=resp.status_code,
            )

        try:
            body = orjson.loads(resp.content)
        except orjson.JSONDecodeError:
            raise UpstreamError(
                FARNELL_PROVIDER,
                "Farnell API returned malformed JSON.",
                status_code=resp.status_code,
            ) from None
        if not isinstance(body, dict):
            raise UpstreamError(
                FARNELL_PROVIDER,
                "Farnell API returned unexpected non-object response.",
                status_code=resp.status_code,
            )
        sanitized_body = scrub_provider_payload(body, [secret_raw])
        assert isinstance(sanitized_body, dict)
        return sanitized_body, quota, warnings, secret_raw

    @staticmethod
    def _extract_products(body: Mapping[str, Any]) -> tuple[list[dict[str, Any]], int]:
        for key in (
            "keywordSearchReturn",
            "manufacturerPartNumberSearchReturn",
            "premierFarnellPartNumberReturn",
        ):
            node = body.get(key)
            if isinstance(node, Mapping):
                products = node.get("products")
                if isinstance(products, list):
                    valid = [p for p in products if isinstance(p, dict)]
                    total = int(node.get("numberOfResults") or len(valid))
                    return valid, max(0, total)
        return [], 0

    def _parse_product(
        self,
        raw: Mapping[str, Any],
        *,
        include_raw: bool = False,
        secret: str | None = None,
    ) -> PartCandidate:
        now = self._now()
        sku = str(raw.get("sku") or "").strip()
        mpn_display = str(
            raw.get("translatedManufacturerPartNumber") or raw.get("manufacturerPartNumber") or sku
        ).strip()
        mpn_norm = normalize_mpn(mpn_display)
        mfr_display = str(raw.get("vendorName") or raw.get("brandName") or "unknown").strip()
        mfr_norm = canonicalize_manufacturer(mfr_display)
        desc = str(raw.get("displayName") or "").strip() or None
        rohs_status = str(raw.get("rohsStatusCode") or "").strip() or None
        lifecycle = normalize_farnell_lifecycle(raw.get("productStatus"))

        package_code: str | None = None
        attrs = raw.get("attributes")
        if isinstance(attrs, list):
            for attr in attrs:
                if not isinstance(attr, Mapping):
                    continue
                label = str(attr.get("attributeLabel") or "").strip().lower()
                if "case style" in label or "package" in label:
                    val = str(attr.get("attributeValue") or "").strip()
                    if val:
                        package_code = val
                        break

        ds_url: str | None = None
        datasheets = raw.get("datasheets")
        if isinstance(datasheets, list):
            for ds in datasheets:
                if isinstance(ds, Mapping) and ds.get("url"):
                    ds_url = str(ds["url"]).strip()
                    break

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
            primary_datasheet_url=ds_url,
            description=desc,
            created_at=now,
            updated_at=now,
        )

        stock_obj = raw.get("stock")
        stock_qty = 0
        lead_weeks: float | None = None
        if isinstance(stock_obj, Mapping):
            stock_qty = _parse_nonneg_int(stock_obj.get("level"))
            lead_days = stock_obj.get("leastLeadTime")
            if isinstance(lead_days, (int, float)) and lead_days >= 0:
                lead_weeks = float(lead_days) / 7.0

        price_breaks: list[PriceBreak] = []
        prices = raw.get("prices")
        if isinstance(prices, list):
            for pb in prices:
                if not isinstance(pb, Mapping):
                    continue
                dec = _parse_decimal(pb.get("cost"))
                if dec is None:
                    continue
                cur = str(pb.get("currency") or self.default_currency).strip().upper()
                price_breaks.append(
                    PriceBreak(
                        qty=_parse_positive_int(pb.get("from"), default=1),
                        unit_price=dec,
                        currency=cur,
                    )
                )
        price_breaks.sort(key=lambda b: b.qty)

        moq = _parse_positive_int(raw.get("translatedMinimumOrderQuality"), default=1)
        order_mult = _parse_positive_int(raw.get("orderMultiples"), default=1)
        pack_type = normalize_farnell_packaging(
            raw.get("packType") or raw.get("unitOfMeasure") or raw.get("packSize")
        )
        prod_url = str(raw.get("productUrl") or "").strip() or None

        offers: list[DistributorOffer] = []
        if sku:
            offers.append(
                DistributorOffer(
                    provider=FARNELL_PROVIDER,
                    distributor_sku=sku,
                    part_id=part.part_id,
                    packaging_type=pack_type,
                    moq=moq,
                    order_multiple=order_mult,
                    stock_qty=stock_qty,
                    lead_time_weeks=lead_weeks,
                    price_breaks=price_breaks,
                    pcba_tier=PcbaTier.NONE,
                    product_url=prod_url,
                    fetched_at=now,
                    ttl_seconds=self.offer_ttl_seconds,
                )
            )

        claims: list[SpecClaim] = []
        source_ref = SourceRef(provider=FARNELL_PROVIDER, fetched_at=now)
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
                    extractor_id=FARNELL_EXTRACTOR_ID,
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
                    extractor_id=FARNELL_EXTRACTOR_ID,
                    verification_status=VerificationStatus.UNVERIFIED,
                    created_at=now,
                )
            )

        sanitized_raw = _sanitize_payload(dict(raw), secret) if include_raw else None
        return PartCandidate(
            part=part,
            offers=offers,
            claims=claims,
            raw_payload=sanitized_raw if isinstance(sanitized_raw, dict) else None,
        )

    def search(self, request: SearchRequest) -> SearchResult:
        """Execute a keyword search on Farnell/element14/Newark."""
        query = request.query.strip()
        if not query:
            return SearchResult(provider=FARNELL_PROVIDER, quota=self.rate_limit_status())

        body, quota, warnings, secret = self._api_get(
            f"any:{query}",
            limit=request.limit,
            offset=request.offset,
        )
        products, total = self._extract_products(body)
        candidates = [
            self._parse_product(p, include_raw=request.raw, secret=secret) for p in products
        ]
        if request.in_stock_only:
            candidates = [c for c in candidates if any(o.stock_qty > 0 for o in c.offers)]

        return SearchResult(
            provider=FARNELL_PROVIDER,
            candidates=candidates,
            total_count=total,
            quota=quota,
            warnings=warnings,
            raw_payload=_sanitize_payload(body, secret) if request.raw else None,
        )

    def _select_exact_product(
        self,
        ident: str,
        products: Sequence[dict[str, Any]],
        *,
        include_raw: bool,
        secret: str | None,
    ) -> PartCandidate:
        ident_norm = normalize_mpn(ident)
        ident_upper = ident.strip().upper()
        sku_matches: list[PartCandidate] = []
        mpn_matches: list[PartCandidate] = []

        for rec in products:
            cand = self._parse_product(rec, include_raw=include_raw, secret=secret)
            sku_raw = str(rec.get("sku") or "").strip().upper()
            has_sku = sku_raw == ident_upper or any(
                o.distributor_sku.strip().upper() == ident_upper for o in cand.offers
            )
            if has_sku:
                sku_matches.append(cand)
            elif cand.part.mpn_norm == ident_norm:
                mpn_matches.append(cand)

        if sku_matches:
            mfrs = {c.part.manufacturer_norm for c in sku_matches}
            if len(mfrs) > 1:
                raise PartNotFoundError(
                    FARNELL_PROVIDER,
                    ident,
                    detail=f"Ambiguous multi-manufacturer SKU match on Farnell for {ident!r}.",
                )
            return sku_matches[0]

        if mpn_matches:
            mfrs = {c.part.manufacturer_norm for c in mpn_matches}
            if len(mfrs) > 1:
                raise PartNotFoundError(
                    FARNELL_PROVIDER,
                    ident,
                    detail=(
                        f"Ambiguous multi-manufacturer MPN match on Farnell for {ident!r} "
                        f"({', '.join(sorted(mfrs))})."
                    ),
                )
            return mpn_matches[0]

        self.budgeter.record_negative_cache(
            FARNELL_PROVIDER, f"part:{ident.upper()}", "no_farnell_exact_match"
        )
        raise PartNotFoundError(
            FARNELL_PROVIDER,
            ident,
            detail=f"No exact MPN or SKU match on Farnell for {ident!r}.",
        )

    def get_part(self, mpn_or_sku: str, *, raw: bool = False) -> PartDetailsResult:
        """Fetch canonical part details for an exact MPN or Farnell/Newark SKU."""
        ident = mpn_or_sku.strip()
        if not ident:
            raise PartNotFoundError(FARNELL_PROVIDER, mpn_or_sku, detail="Empty identifier.")

        cached_miss = self.budgeter.is_negative_cached(FARNELL_PROVIDER, f"part:{ident.upper()}")
        if cached_miss is not None:
            raise PartNotFoundError(
                FARNELL_PROVIDER,
                ident,
                detail=f"Cached miss ({cached_miss}).",
                from_negative_cache=True,
            )

        term = f"id:{ident}" if ident.isdigit() else f"manuPartNum:{ident}"
        body, quota, warnings, secret = self._api_get(term, limit=5, offset=0)
        products, _total = self._extract_products(body)
        if not products:
            self.budgeter.record_negative_cache(
                FARNELL_PROVIDER, f"part:{ident.upper()}", "no_farnell_match"
            )
            raise PartNotFoundError(FARNELL_PROVIDER, ident, detail="No matching part on Farnell.")

        cand = self._select_exact_product(ident, products, include_raw=raw, secret=secret)
        return PartDetailsResult(
            provider=FARNELL_PROVIDER,
            part=cand.part,
            offers=cand.offers,
            claims=cand.claims,
            quota=quota,
            warnings=warnings,
            raw_payload=cand.raw_payload,
        )

    def get_pricing_stock(self, skus: Sequence[str]) -> PricingStockResult:
        """Refresh pricing & stock for one or more Farnell/Newark SKUs or MPNs."""
        cleaned = list(dict.fromkeys(s.strip() for s in skus if s and s.strip()))
        if not cleaned:
            return PricingStockResult(provider=FARNELL_PROVIDER, quota=self.rate_limit_status())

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
            offers.extend(details.offers)
            if details.quota is not None:
                last_quota = details.quota
            warnings.extend(details.warnings)

        return PricingStockResult(
            provider=FARNELL_PROVIDER,
            offers=offers,
            missing_skus=missing,
            quota=last_quota or self.rate_limit_status(),
            warnings=list(dict.fromkeys(warnings)),
        )

    def get_substitutions(self, mpn_or_sku: str) -> SubstitutionResult:
        """Extract deduplicated related/alternative products from a Farnell lookup."""
        ident = mpn_or_sku.strip()
        if not ident:
            raise PartNotFoundError(FARNELL_PROVIDER, mpn_or_sku, detail="Empty identifier.")

        details = self.get_part(ident, raw=True)
        raw = details.raw_payload or {}
        raw_subs: list[Mapping[str, Any]] = []
        for field_name in ("relatedProducts", "alternativeProducts", "substitutes"):
            items = raw.get(field_name)
            if isinstance(items, list):
                raw_subs.extend(item for item in items if isinstance(item, Mapping))

        dedup: dict[tuple[str, str], SubstituteCandidate] = {}
        for item in raw_subs:
            sub_mpn = str(
                item.get("translatedManufacturerPartNumber")
                or item.get("manufacturerPartNumber")
                or item.get("mpn")
                or ""
            ).strip()
            if not sub_mpn:
                continue
            sub_mfr = str(item.get("vendorName") or item.get("brandName") or "unknown").strip()
            mfr_norm = canonicalize_manufacturer(sub_mfr)
            mpn_norm = normalize_mpn(sub_mpn)
            key = (mfr_norm, mpn_norm)
            sku = str(item.get("sku") or "").strip()
            if key in dedup:
                existing = dedup[key]
                skus_list = list(existing.distributor_skus)
                if sku and sku not in skus_list:
                    skus_list.append(sku)
                dedup[key] = existing.model_copy(update={"distributor_skus": skus_list})
                continue
            dedup[key] = SubstituteCandidate(
                manufacturer_norm=mfr_norm,
                manufacturer_display=sub_mfr,
                mpn_norm=mpn_norm,
                mpn_display=sub_mpn,
                substitute_type="alternative_product",
                description=str(item.get("displayName") or "").strip() or None,
                distributor_skus=[sku] if sku else [],
                product_url=str(item.get("productUrl") or "").strip() or None,
            )

        return SubstitutionResult(
            provider=FARNELL_PROVIDER,
            queried_identifier=ident,
            substitutes=list(dedup.values()),
            total_raw_count=len(raw_subs),
            quota=details.quota,
            warnings=details.warnings,
        )


__all__ = [
    "FARNELL_DEFAULT_BASE_URL",
    "FARNELL_DEFAULT_STORE",
    "FARNELL_EXTRACTOR_ID",
    "FARNELL_PROVIDER",
    "FarnellAdapter",
    "normalize_farnell_lifecycle",
    "normalize_farnell_packaging",
    "sanitize_farnell_text",
]
