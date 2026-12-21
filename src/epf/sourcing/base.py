"""ProviderAdapter protocol and typed sourcing request/response contracts (SPEC.md §11.1)."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

from pydantic import Field

from epf.core.models import (
    CanonicalPart,
    DistributorOffer,
    EpfModel,
    QuotaEntry,
    SpecClaim,
)


class SourcingError(RuntimeError):
    """Base error for provider sourcing, quota, and upstream failures."""


class MissingCredentialsError(SourcingError):
    """Raised when required provider API credentials are missing or invalid."""

    def __init__(self, provider: str, message: str | None = None) -> None:
        self.provider = provider
        super().__init__(
            message or f"Missing credentials for provider '{provider}'."
        )


class QuotaExhaustedError(SourcingError):
    """Raised when a provider reaches hard-stop quota threshold (95%) or HTTP 429."""

    def __init__(
        self,
        provider: str,
        *,
        quota: QuotaEntry | None = None,
        retry_after_seconds: int | None = None,
        reason: str = "RATE_LIMIT_EXHAUSTED",
        message: str | None = None,
    ) -> None:
        self.provider = provider
        self.quota = quota
        self.retry_after_seconds = retry_after_seconds
        self.reason = reason
        super().__init__(
            message or f"Quota exhausted for provider '{provider}' ({reason})."
        )


class UpstreamError(SourcingError):
    """Raised on non-404/non-429 upstream HTTP or network failures."""

    def __init__(
        self,
        provider: str,
        message: str,
        *,
        status_code: int | None = None,
    ) -> None:
        self.provider = provider
        self.status_code = status_code
        super().__init__(message)


class PartNotFoundError(SourcingError):
    """Raised when a distributor lookup returns 404 or hits the negative cache."""

    def __init__(
        self,
        provider: str,
        identifier: str,
        *,
        detail: str | None = None,
        hint: str | None = None,
        from_negative_cache: bool = False,
    ) -> None:
        self.provider = provider
        self.identifier = identifier
        self.detail = detail
        self.hint = hint
        self.from_negative_cache = from_negative_cache
        parts = [f"Part '{identifier}' not found on provider '{provider}'"]
        if detail:
            parts.append(detail)
        if hint:
            parts.append(hint)
        super().__init__("; ".join(parts))


class ParameterFilter(EpfModel):
    """Provider parametric filter preserving exact opaque ValueIds (including Unicode µ)."""

    parameter_id: int
    filter_values: list[str] = Field(min_length=1)


class SearchRequest(EpfModel):
    """Normalized provider search request."""

    query: str = ""
    category: str | None = None
    category_id: int | None = None
    parameter_filters: list[ParameterFilter] = Field(default_factory=list)
    in_stock_only: bool = False
    exclude_marketplace: bool = True
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0)
    cursor: str | None = None
    raw: bool = False


class PartCandidate(EpfModel):
    """Normalized part candidate with commercial offers and distributor SpecClaims."""

    part: CanonicalPart
    offers: list[DistributorOffer] = Field(default_factory=list)
    claims: list[SpecClaim] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    raw_payload: dict[str, Any] | None = None


class SearchResult(EpfModel):
    """Typed search result from a single distributor provider."""

    provider: str
    candidates: list[PartCandidate] = Field(default_factory=list)
    total_count: int = Field(default=0, ge=0)
    next_cursor: str | None = None
    quota: QuotaEntry | None = None
    warnings: list[str] = Field(default_factory=list)
    applied_filters: list[ParameterFilter] = Field(default_factory=list)
    filter_options: dict[str, Any] | None = None
    raw_payload: dict[str, Any] | None = None


class PartDetailsResult(EpfModel):
    """Typed single-part lookup result from a distributor provider."""

    provider: str
    part: CanonicalPart
    offers: list[DistributorOffer] = Field(default_factory=list)
    claims: list[SpecClaim] = Field(default_factory=list)
    quota: QuotaEntry | None = None
    warnings: list[str] = Field(default_factory=list)
    raw_payload: dict[str, Any] | None = None


class PricingStockResult(EpfModel):
    """Typed pricing & stock refresh result for one or more distributor SKUs."""

    provider: str
    offers: list[DistributorOffer] = Field(default_factory=list)
    missing_skus: list[str] = Field(default_factory=list)
    quota: QuotaEntry | None = None
    warnings: list[str] = Field(default_factory=list)


class SubstituteCandidate(EpfModel):
    """Deduplicated substitute MPN across distributor packaging SKUs."""

    manufacturer_norm: str
    manufacturer_display: str
    mpn_norm: str
    mpn_display: str
    substitute_type: str | None = None
    description: str | None = None
    unit_price: Decimal | None = Field(default=None, ge=Decimal("0"))
    currency: str = "USD"
    quantity_available: int | None = Field(default=None, ge=0)
    distributor_skus: list[str] = Field(default_factory=list)
    product_url: str | None = None


class SubstitutionResult(EpfModel):
    """Typed substitution lookup result with deduplicated candidates."""

    provider: str
    queried_identifier: str
    substitutes: list[SubstituteCandidate] = Field(default_factory=list)
    total_raw_count: int = Field(default=0, ge=0)
    quota: QuotaEntry | None = None
    warnings: list[str] = Field(default_factory=list)


@runtime_checkable
class ProviderAdapter(Protocol):
    """Uniform distributor provider protocol (SPEC.md §11.1)."""

    @property
    def provider_name(self) -> str:
        """Canonical lowercase provider identifier (e.g. 'digikey', 'mouser')."""
        ...

    def search(self, request: SearchRequest) -> SearchResult:
        """Execute a keyword/parametric search and return normalized candidates."""
        ...

    def get_part(self, mpn_or_sku: str, *, raw: bool = False) -> PartDetailsResult:
        """Fetch canonical part patch, offers, and distributor SpecClaims."""
        ...

    def get_pricing_stock(self, skus: Sequence[str]) -> PricingStockResult:
        """Refresh commercial offers for one or more distributor SKUs."""
        ...

    def get_substitutions(self, mpn_or_sku: str) -> SubstitutionResult:
        """Fetch deduplicated substitute MPN candidates for an exact MPN or SKU."""
        ...

    def rate_limit_status(self) -> QuotaEntry:
        """Return the persistent rate-limit snapshot for this provider."""
        ...
