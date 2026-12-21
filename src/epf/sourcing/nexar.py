"""Nexar / Octopart GraphQL API ProviderAdapter with OAuth2 and eval-cap warning."""

from __future__ import annotations

import os
import re
import stat
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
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
from epf.sourcing.arrow import (
    redact_http_logs,
    scrub_provider_payload,
    scrub_provider_text,
    suppress_http_logs,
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
    RateLimitBudgeter,
    next_utc_midnight,
    parse_retry_after,
)

NEXAR_PROVIDER = "nexar"
NEXAR_DEFAULT_BASE_URL = "https://api.nexar.com/graphql"
NEXAR_DEFAULT_TOKEN_URL = "https://identity.nexar.com/connect/token"
NEXAR_EXTRACTOR_ID = "nexar-graphql-v1"
NEXAR_EVAL_LIFETIME_PART_CAP = 100
WARN_NEXAR_EVAL_LIMIT = (
    f"NEXAR_EVAL_PART_CAP: Nexar evaluation tier enforces a lifetime cap of "
    f"{NEXAR_EVAL_LIFETIME_PART_CAP} parts."
)

_NEXAR_QUOTA_ERROR_CODES: frozenset[str] = frozenset(
    {
        "RATE_LIMITED",
        "RATE_LIMIT_EXCEEDED",
        "TOO_MANY_REQUESTS",
        "QUOTA_EXCEEDED",
        "LIMIT_EXCEEDED",
        "PART_LIMIT_EXCEEDED",
        "MONTHLY_QUOTA_EXCEEDED",
        "DAILY_LIMIT_EXCEEDED",
        "THROTTLED",
    }
)
_NEXAR_QUOTA_MESSAGE_RE = re.compile(
    r"(?:"
    r"\brate[\s_-]*limit(?:ed|s|ing)?\b"
    r"|\btoo\s+many\s+requests\b"
    r"|\bquota\b"
    r"|\b(?:part|lifetime|monthly|daily|api|request|usage|evaluation)\s+limit(?:s)?\b"
    r"|\blimit\s+(?:exceeded|reached|exhausted)\b"
    r"|\bexceeded\b.*\blimit\b"
    r"|\bthrottl(?:ed|ing)\b"
    r")",
    re.IGNORECASE,
)


def _is_graphql_quota_error(errors: Sequence[Any]) -> bool:
    """Return True only when GraphQL errors explicitly signal rate limiting or quota exhaustion."""
    for err in errors:
        if not isinstance(err, Mapping):
            continue
        raw_codes: list[Any] = [err.get("code")]
        ext = err.get("extensions")
        if isinstance(ext, Mapping):
            raw_codes.append(ext.get("code"))
        for raw_code in raw_codes:
            if isinstance(raw_code, str) and raw_code.strip().upper() in _NEXAR_QUOTA_ERROR_CODES:
                return True
        msg = err.get("message")
        if isinstance(msg, str) and _NEXAR_QUOTA_MESSAGE_RE.search(msg):
            return True
    return False


_SUP_SEARCH_QUERY = """
query SupSearchMpn($q: String!, $limit: Int!, $start: Int!) {
  supSearchMpn(q: $q, limit: $limit, start: $start) {
    hits
    results {
      part {
        mpn
        shortDescription
        manufacturer { name }
        category { name }
        bestDatasheet { url }
        specs {
          attribute { name shortname }
          displayValue
        }
        sellers {
          company { name }
          offers {
            sku
            inventoryLevel
            moq
            orderMultiple
            factoryLeadDays
            packaging
            clickUrl
            prices { quantity price currency }
          }
        }
      }
    }
  }
}
"""

_SUP_MULTI_MATCH_QUERY = """
query SupMultiMatch($queries: [SupPartMatchQuery!]!) {
  supMultiMatch(queries: $queries) {
    hits
    parts {
      mpn
      shortDescription
      manufacturer { name }
      category { name }
      bestDatasheet { url }
      specs {
        attribute { name shortname }
        displayValue
      }
      similarParts {
        mpn
        shortDescription
        manufacturer { name }
      }
      sellers {
        company { name }
        offers {
          sku
          inventoryLevel
          moq
          orderMultiple
          factoryLeadDays
          packaging
          clickUrl
          prices { quantity price currency }
        }
      }
    }
  }
}
"""


@dataclass(slots=True)
class _CachedToken:
    access_token: SecretValue
    expires_at: datetime


def _sanitize_text(text: str, secrets: Sequence[str]) -> str:
    return scrub_provider_text(text, secrets, min_secret_len=1)


def _sanitize_payload(payload: Any, secrets: Sequence[str]) -> Any:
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


def _parse_nexar_identifier(ident: str) -> tuple[str | None, str]:
    """Parse ``Seller:SKU`` into ``(seller, sku)`` or return ``(None, ident)``."""
    cleaned = ident.strip()
    if ":" in cleaned:
        seller, sku = cleaned.split(":", 1)
        if seller.strip() and sku.strip():
            return seller.strip(), sku.strip()
    return None, cleaned


def _build_nexar_match_query(ident: str, *, limit: int = 5) -> dict[str, Any]:
    seller, value = _parse_nexar_identifier(ident)
    if seller is not None:
        return {"sku": value, "seller": seller, "limit": limit}
    return {"mpn": value, "limit": limit}


def _parse_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        dec = Decimal(str(raw).strip())
    except InvalidOperation:
        return None
    return dec if dec.is_finite() and dec >= Decimal("0") else None


def _parse_positive_int(raw: Any, *, default: int = 1) -> int:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = int(float(str(raw).strip()))
    except ValueError:
        return default
    return val if val >= 1 else default


def _parse_nonneg_int(raw: Any) -> int:
    if raw is None or isinstance(raw, bool):
        return 0
    try:
        val = int(float(str(raw).strip()))
    except ValueError:
        return 0
    return max(0, val)


def normalize_nexar_packaging(raw: Any) -> PackagingType:
    """Map Nexar offer packaging string to canonical ``PackagingType``."""
    text = str(raw or "").strip().lower()
    if not text:
        return PackagingType.UNKNOWN
    if "cut tape" in text or text == "ct":
        return PackagingType.CT
    if "tape" in text or "reel" in text or text == "tr":
        return PackagingType.TR
    if "tube" in text:
        return PackagingType.TUBE
    if "tray" in text:
        return PackagingType.TRAY
    if "bulk" in text or "bag" in text:
        return PackagingType.BULK
    return PackagingType.UNKNOWN


def _infer_lifecycle(specs: Sequence[Mapping[str, Any]]) -> LifecycleStatus:
    for spec in specs:
        attr = spec.get("attribute")
        name = (
            str(attr.get("shortname") or attr.get("name") or "").strip().lower()
            if isinstance(attr, Mapping)
            else ""
        )
        if name not in ("lifecyclestatus", "lifecycle_status", "lifecycle status"):
            continue
        val = str(spec.get("displayValue") or "").strip().lower()
        if "obsolete" in val or "discontinued" in val:
            return LifecycleStatus.OBSOLETE
        if "nrnd" in val or "not recommended" in val:
            return LifecycleStatus.NRND
        if "ltb" in val or "last time buy" in val:
            return LifecycleStatus.LTB
        if "eol" in val or "end of life" in val:
            return LifecycleStatus.EOL
        if "preview" in val or "preliminary" in val:
            return LifecycleStatus.PREVIEW
        if "production" in val or "active" in val:
            return LifecycleStatus.ACTIVE
    return LifecycleStatus.UNKNOWN


def _extract_package_code(specs: Sequence[Mapping[str, Any]]) -> str | None:
    for spec in specs:
        attr = spec.get("attribute")
        name = (
            str(attr.get("shortname") or attr.get("name") or "").strip().lower()
            if isinstance(attr, Mapping)
            else ""
        )
        if name in ("case_package", "package", "case/package"):
            val = str(spec.get("displayValue") or "").strip()
            if val:
                return val
    return None


class NexarAdapter:
    """Nexar/Octopart GraphQL API adapter implementing ``ProviderAdapter``."""

    def __init__(
        self,
        db: Database,
        *,
        budgeter: RateLimitBudgeter | None = None,
        config: EpfConfig | None = None,
        client_id: SecretValue | str | None = None,
        client_secret: SecretValue | str | None = None,
        base_url: str = NEXAR_DEFAULT_BASE_URL,
        token_url: str = NEXAR_DEFAULT_TOKEN_URL,
        token_cache_path: Path | None = None,
        token_refresh_margin_s: int = 60,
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
        self.token_url = token_url.rstrip("/")
        self.token_cache_path = token_cache_path
        self.token_refresh_margin_s = max(0, token_refresh_margin_s)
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
        self._client_id_override = (
            client_id
            if isinstance(client_id, SecretValue)
            else (SecretValue(client_id) if client_id else None)
        )
        self._client_secret_override = (
            client_secret
            if isinstance(client_secret, SecretValue)
            else (SecretValue(client_secret) if client_secret else None)
        )
        self._cached_token: _CachedToken | None = None
        self._seen_tokens: set[str] = set()
        if client is not None:
            self._http = client
            self._owns_client = False
        else:
            self._http = httpx.Client(transport=transport, timeout=timeout_s)
            self._owns_client = True

    @property
    def provider_name(self) -> str:
        return NEXAR_PROVIDER

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    def __enter__(self) -> NexarAdapter:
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
                    NEXAR_PROVIDER,
                    f"Failed to resolve Nexar credential '{name}': {exc}",
                ) from None

        cid = _get("nexar_client_id", self._client_id_override)
        csec = _get("nexar_client_secret", self._client_secret_override)
        if cid is None or not cid.reveal() or csec is None or not csec.reveal():
            raise MissingCredentialsError(
                NEXAR_PROVIDER,
                "Missing Nexar API credentials. Configure EPF_NEXAR_CLIENT_ID and "
                "EPF_NEXAR_CLIENT_SECRET (or [secrets.nexar_client_id] / "
                "[secrets.nexar_client_secret] hooks in config.toml).",
            )
        return cid, csec

    def _load_token_from_file(self) -> _CachedToken | None:
        if self.token_cache_path is None:
            return None
        try:
            lst = os.lstat(self.token_cache_path)
        except OSError:
            return None
        if not stat.S_ISREG(lst.st_mode):
            return None

        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(self.token_cache_path), flags)
        except OSError:
            return None

        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                return None
            if hasattr(os, "getuid") and fst.st_uid != os.getuid():
                return None
            if (fst.st_mode & 0o077) != 0:
                return None
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                raw = handle.read(65536)
        except OSError:
            return None
        finally:
            if fd >= 0:
                os.close(fd)

        try:
            data = orjson.loads(raw)
            if not isinstance(data, dict):
                return None
            tok = str(data.get("access_token") or "")
            exp_raw = str(data.get("expires_at") or "")
            if not tok or not exp_raw:
                return None
            exp = datetime.fromisoformat(exp_raw)
            exp_utc = exp.astimezone(UTC) if exp.tzinfo else exp.replace(tzinfo=UTC)
            return _CachedToken(access_token=SecretValue(tok), expires_at=exp_utc)
        except (ValueError, TypeError):
            return None

    def _save_token_to_file(self, cached: _CachedToken) -> None:
        if self.token_cache_path is None:
            return
        parent = self.token_cache_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        payload = orjson.dumps(
            {
                "access_token": cached.access_token.reveal(),
                "expires_at": cached.expires_at.isoformat(),
            }
        )
        fd, raw_tmp = tempfile.mkstemp(dir=parent, prefix=".nexar_token_", suffix=".tmp")
        tmp_path = Path(raw_tmp)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.token_cache_path)
            os.chmod(self.token_cache_path, 0o600)
        except BaseException:
            if fd >= 0:
                os.close(fd)
            tmp_path.unlink(missing_ok=True)
            raise

    def _is_token_fresh(self, cached: _CachedToken | None) -> bool:
        if cached is None:
            return False
        return self._now() < (cached.expires_at - timedelta(seconds=self.token_refresh_margin_s))

    def _get_access_token(
        self,
        client_id: SecretValue,
        client_secret: SecretValue,
        *,
        force_refresh: bool = False,
    ) -> SecretValue:
        if not force_refresh:
            if self._is_token_fresh(self._cached_token):
                assert self._cached_token is not None
                self._seen_tokens.add(self._cached_token.access_token.reveal())
                return self._cached_token.access_token
            file_tok = self._load_token_from_file()
            if self._is_token_fresh(file_tok):
                self._cached_token = file_tok
                assert file_tok is not None
                self._seen_tokens.add(file_tok.access_token.reveal())
                return file_tok.access_token

        oauth_secrets = [client_id.reveal(), client_secret.reveal(), *self._seen_tokens]
        try:
            with suppress_http_logs(), redact_http_logs(oauth_secrets):
                resp = self._http.post(
                    self.token_url,
                    data={
                        "grant_type": "client_credentials",
                        "client_id": client_id.reveal(),
                        "client_secret": client_secret.reveal(),
                        "scope": "supply.domain",
                    },
                    headers={
                        "Accept": "application/json",
                        "Content-Type": "application/x-www-form-urlencoded",
                    },
                )
        except httpx.HTTPError as exc:
            raise UpstreamError(
                NEXAR_PROVIDER,
                _sanitize_text(
                    f"Nexar OAuth2 token request failed: {exc.__class__.__name__}",
                    oauth_secrets,
                ),
            ) from None

        if resp.status_code == 429:
            quota, _post_warnings, retry_after_s = self._record_quota_exhaustion(
                resp.headers, status_code=429
            )
            raise QuotaExhaustedError(
                NEXAR_PROVIDER,
                quota=quota,
                retry_after_seconds=retry_after_s,
                reason=WARN_RATE_LIMIT_EXHAUSTED,
                message="Nexar OAuth2 token endpoint returned HTTP 429 Too Many Requests.",
            )
        if resp.status_code in (401, 403):
            raise MissingCredentialsError(
                NEXAR_PROVIDER,
                f"Nexar OAuth2 authentication failed (HTTP {resp.status_code}).",
            )
        if resp.status_code >= 400:
            raise UpstreamError(
                NEXAR_PROVIDER,
                f"Nexar OAuth2 token endpoint returned HTTP {resp.status_code}.",
                status_code=resp.status_code,
            )

        try:
            body = orjson.loads(resp.content)
        except orjson.JSONDecodeError:
            raise UpstreamError(
                NEXAR_PROVIDER,
                "Nexar OAuth2 endpoint returned malformed JSON.",
                status_code=resp.status_code,
            ) from None

        if not isinstance(body, dict):
            raise UpstreamError(
                NEXAR_PROVIDER,
                "Nexar OAuth2 endpoint returned unexpected non-object response.",
                status_code=resp.status_code,
            )

        raw_access_token = body.get("access_token")
        if not isinstance(raw_access_token, str) or not raw_access_token.strip():
            raise UpstreamError(
                NEXAR_PROVIDER,
                "Nexar OAuth2 response omitted or contained invalid access_token.",
                status_code=resp.status_code,
            )
        access_token = raw_access_token.strip()

        raw_expires_in = body.get("expires_in")
        if raw_expires_in is None:
            expires_in = 3600
        elif isinstance(raw_expires_in, bool) or not isinstance(raw_expires_in, (int, str)):
            raise UpstreamError(
                NEXAR_PROVIDER,
                "Nexar OAuth2 response contained invalid expires_in.",
                status_code=resp.status_code,
            )
        else:
            try:
                expires_in = int(raw_expires_in)
            except (TypeError, ValueError):
                raise UpstreamError(
                    NEXAR_PROVIDER,
                    "Nexar OAuth2 response contained invalid expires_in.",
                    status_code=resp.status_code,
                ) from None
            if expires_in <= 0:
                raise UpstreamError(
                    NEXAR_PROVIDER,
                    "Nexar OAuth2 response contained invalid expires_in.",
                    status_code=resp.status_code,
                )

        try:
            expires_at = self._now() + timedelta(seconds=expires_in)
        except OverflowError:
            raise UpstreamError(
                NEXAR_PROVIDER,
                "Nexar OAuth2 response contained invalid expires_in.",
                status_code=resp.status_code,
            ) from None

        cached = _CachedToken(
            access_token=SecretValue(access_token),
            expires_at=expires_at,
        )
        self._cached_token = cached
        self._seen_tokens.add(access_token)
        self._save_token_to_file(cached)
        return cached.access_token

    def rate_limit_status(self) -> QuotaEntry:
        """Return persistent Nexar rate-limit snapshot."""
        return self.budgeter.get_status(NEXAR_PROVIDER)

    def _record_quota_exhaustion(
        self,
        headers: Mapping[str, str],
        *,
        status_code: int = 429,
    ) -> tuple[QuotaEntry, list[str], int | None]:
        """Persist exhaustion across OAuth 429, GraphQL 429, and GraphQL 200 quota errors."""
        quota, post_warnings, retry_after_s = self.budgeter.record_response(
            NEXAR_PROVIDER, status_code, headers
        )
        headers_lower = {k.lower(): v for k, v in headers.items()}
        now = self.budgeter._now()
        _, retry_after_dt = parse_retry_after(headers_lower.get("retry-after"), now)

        already_blocked = (quota.remaining_day is not None and quota.remaining_day <= 0) or (
            quota.remaining_minute is not None and quota.remaining_minute <= 0
        )
        if not already_blocked:
            if retry_after_s is not None and 0 < retry_after_s < 3600:
                short_reset_at = retry_after_dt or (now + timedelta(seconds=retry_after_s))
                quota = self.budgeter.set_quota(
                    NEXAR_PROVIDER,
                    quota.model_copy(
                        update={
                            "remaining_minute": 0,
                            "reset_at": short_reset_at,
                        }
                    ),
                )
            else:
                day_reset_at = quota.reset_at
                if retry_after_dt is not None and (
                    day_reset_at is None or retry_after_dt > day_reset_at
                ):
                    day_reset_at = retry_after_dt
                elif day_reset_at is None:
                    day_reset_at = next_utc_midnight(now)
                quota = self.budgeter.set_quota(
                    NEXAR_PROVIDER,
                    quota.model_copy(
                        update={
                            "remaining_day": 0,
                            "reset_at": day_reset_at,
                        }
                    ),
                )
        elif retry_after_s is not None and 0 < retry_after_s < 3600:
            updates: dict[str, Any] = {}
            if quota.remaining_minute is None or quota.remaining_minute > 0:
                updates["remaining_minute"] = 0
            if quota.reset_at is None:
                updates["reset_at"] = retry_after_dt or (now + timedelta(seconds=retry_after_s))
            elif (
                retry_after_dt is not None
                and (quota.remaining_day is None or quota.remaining_day > 0)
                and quota.remaining_minute is not None
                and quota.remaining_minute <= 0
                and retry_after_dt < quota.reset_at
            ):
                updates["reset_at"] = retry_after_dt
            if updates:
                quota = self.budgeter.set_quota(
                    NEXAR_PROVIDER,
                    quota.model_copy(update=updates),
                )
        return quota, post_warnings, retry_after_s

    def _graphql_request(
        self,
        query: str,
        variables: dict[str, Any],
    ) -> tuple[dict[str, Any], QuotaEntry, list[str], list[str]]:
        pre_warnings = self.budgeter.check_before_request(NEXAR_PROVIDER)
        client_id, client_secret = self._resolve_credentials()
        token = self._get_access_token(client_id, client_secret)
        self._seen_tokens.add(token.reveal())
        secrets = [client_id.reveal(), client_secret.reveal(), *self._seen_tokens]

        def _post(tok: SecretValue, active_secrets: Sequence[str]) -> httpx.Response:
            with redact_http_logs(active_secrets):
                return self._http.post(
                    self.base_url,
                    json={"query": query, "variables": variables},
                    headers={
                        "Authorization": f"Bearer {tok.reveal()}",
                        "Accept": "application/json",
                        "Content-Type": "application/json",
                    },
                )

        try:
            resp = _post(token, secrets)
        except httpx.HTTPError as exc:
            raise UpstreamError(
                NEXAR_PROVIDER,
                _sanitize_text(f"Nexar GraphQL network error: {exc.__class__.__name__}", secrets),
            ) from None

        if resp.status_code == 401:
            token = self._get_access_token(client_id, client_secret, force_refresh=True)
            self._seen_tokens.add(token.reveal())
            secrets = [client_id.reveal(), client_secret.reveal(), *self._seen_tokens]
            try:
                resp = _post(token, secrets)
            except httpx.HTTPError as exc:
                raise UpstreamError(
                    NEXAR_PROVIDER,
                    _sanitize_text(
                        f"Nexar GraphQL network error on retry: {exc.__class__.__name__}", secrets
                    ),
                ) from None

        if resp.status_code == 429:
            quota, _post_warnings, retry_after_s = self._record_quota_exhaustion(
                resp.headers, status_code=429
            )
            raise QuotaExhaustedError(
                NEXAR_PROVIDER,
                quota=quota,
                retry_after_seconds=retry_after_s,
                reason=WARN_RATE_LIMIT_EXHAUSTED,
                message="Nexar GraphQL API returned HTTP 429 Too Many Requests.",
            )

        quota, post_warnings, _retry_after_s = self.budgeter.record_response(
            NEXAR_PROVIDER, resp.status_code, resp.headers
        )
        warnings = [
            _sanitize_text(w, secrets)
            for w in dict.fromkeys([WARN_NEXAR_EVAL_LIMIT, *pre_warnings, *post_warnings])
        ]
        if resp.status_code in (401, 403):
            raise MissingCredentialsError(
                NEXAR_PROVIDER,
                f"Nexar GraphQL API rejected credentials (HTTP {resp.status_code}).",
            )
        if resp.status_code >= 400:
            raise UpstreamError(
                NEXAR_PROVIDER,
                f"Nexar GraphQL API returned HTTP {resp.status_code}.",
                status_code=resp.status_code,
            )

        try:
            body = orjson.loads(resp.content)
        except orjson.JSONDecodeError:
            raise UpstreamError(
                NEXAR_PROVIDER,
                "Nexar GraphQL API returned malformed JSON.",
                status_code=resp.status_code,
            ) from None
        if not isinstance(body, dict):
            raise UpstreamError(
                NEXAR_PROVIDER,
                "Nexar GraphQL API returned unexpected non-object response.",
                status_code=resp.status_code,
            )

        errors = body.get("errors")
        if isinstance(errors, list) and errors:
            messages = " ".join(
                str(e.get("message") or "") for e in errors if isinstance(e, Mapping)
            )
            low = messages.lower()
            if _is_graphql_quota_error(errors):
                gql_quota, _gql_warnings, gql_retry_after = self._record_quota_exhaustion(
                    resp.headers, status_code=429
                )
                raise QuotaExhaustedError(
                    NEXAR_PROVIDER,
                    quota=gql_quota,
                    retry_after_seconds=gql_retry_after,
                    reason=WARN_RATE_LIMIT_EXHAUSTED,
                    message=_sanitize_text(f"Nexar quota/rate limit error: {messages}", secrets),
                )
            if any(k in low for k in ("unauthorized", "forbidden", "token")):
                raise MissingCredentialsError(
                    NEXAR_PROVIDER,
                    _sanitize_text(f"Nexar authentication error: {messages}", secrets),
                )
            raise UpstreamError(
                NEXAR_PROVIDER,
                _sanitize_text(f"Nexar GraphQL error: {messages}", secrets),
                status_code=resp.status_code,
            )

        data = body.get("data")
        if not isinstance(data, dict):
            raise UpstreamError(
                NEXAR_PROVIDER,
                "Nexar GraphQL response omitted 'data' object.",
                status_code=resp.status_code,
            )
        return data, quota, warnings, secrets

    def _parse_part(
        self,
        raw_part: Mapping[str, Any],
        *,
        include_raw: bool = False,
        secrets: Sequence[str] = (),
    ) -> PartCandidate:
        now = self._now()
        mpn_display = _scrub_identity_text(raw_part.get("mpn"), secrets)
        mpn_norm = normalize_mpn(mpn_display)
        mfr_obj = raw_part.get("manufacturer")
        mfr_display = (
            _scrub_identity_text(mfr_obj.get("name"), secrets)
            if isinstance(mfr_obj, Mapping)
            else ""
        ) or "unknown"
        mfr_norm = canonicalize_manufacturer(mfr_display)
        desc = _scrub_free_text(raw_part.get("shortDescription"), secrets)
        ds_obj = raw_part.get("bestDatasheet")
        ds_url = (
            _scrub_free_text(ds_obj.get("url"), secrets) if isinstance(ds_obj, Mapping) else None
        )
        specs_raw = raw_part.get("specs")
        specs = (
            [s for s in specs_raw if isinstance(s, Mapping)] if isinstance(specs_raw, list) else []
        )
        pkg_raw = _extract_package_code(specs)
        package_code = _scrub_identity_text(pkg_raw, secrets) or None if pkg_raw else None
        lifecycle = _infer_lifecycle(specs)

        base_key = derive_base_electrical_key(mfr_norm, mpn_norm, None)
        part = CanonicalPart(
            manufacturer_norm=mfr_norm,
            manufacturer_display=mfr_display,
            mpn_norm=mpn_norm,
            mpn_display=mpn_display,
            base_electrical_key=base_key,
            scope=Scope.GLOBAL,
            lifecycle_status=lifecycle,
            package_code=package_code,
            primary_datasheet_url=ds_url,
            description=desc,
            created_at=now,
            updated_at=now,
        )

        offers: list[DistributorOffer] = []
        sellers = raw_part.get("sellers")
        if isinstance(sellers, list):
            for seller in sellers:
                if not isinstance(seller, Mapping):
                    continue
                comp = seller.get("company")
                seller_name = (
                    _scrub_identity_text(comp.get("name"), secrets)
                    if isinstance(comp, Mapping)
                    else ""
                )
                seller_offers = seller.get("offers")
                if not isinstance(seller_offers, list):
                    continue
                for off in seller_offers:
                    if not isinstance(off, Mapping):
                        continue
                    sku_raw = _scrub_identity_text(off.get("sku"), secrets) or mpn_display
                    sku = f"{seller_name}:{sku_raw}" if seller_name else sku_raw
                    if not sku:
                        continue
                    price_breaks: list[PriceBreak] = []
                    prices = off.get("prices")
                    if isinstance(prices, list):
                        for pb in prices:
                            if not isinstance(pb, Mapping):
                                continue
                            dec = _parse_decimal(pb.get("price"))
                            if dec is None:
                                continue
                            price_breaks.append(
                                PriceBreak(
                                    qty=_parse_positive_int(pb.get("quantity"), default=1),
                                    unit_price=dec,
                                    currency=(
                                        _scrub_identity_text(pb.get("currency"), secrets) or "USD"
                                    ).upper(),
                                )
                            )
                    price_breaks.sort(key=lambda b: b.qty)
                    lead_days = off.get("factoryLeadDays")
                    lead_weeks = (
                        float(lead_days) / 7.0
                        if isinstance(lead_days, (int, float)) and lead_days >= 0
                        else None
                    )
                    offers.append(
                        DistributorOffer(
                            provider=NEXAR_PROVIDER,
                            distributor_sku=sku,
                            part_id=part.part_id,
                            packaging_type=normalize_nexar_packaging(off.get("packaging")),
                            moq=_parse_positive_int(off.get("moq"), default=1),
                            order_multiple=_parse_positive_int(off.get("orderMultiple"), default=1),
                            stock_qty=_parse_nonneg_int(off.get("inventoryLevel")),
                            lead_time_weeks=lead_weeks,
                            price_breaks=price_breaks,
                            pcba_tier=PcbaTier.NONE,
                            product_url=_scrub_free_text(off.get("clickUrl"), secrets),
                            fetched_at=now,
                            ttl_seconds=self.offer_ttl_seconds,
                        )
                    )

        claims: list[SpecClaim] = []
        source_ref = SourceRef(provider=NEXAR_PROVIDER, fetched_at=now)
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
                    extractor_id=NEXAR_EXTRACTOR_ID,
                    verification_status=VerificationStatus.UNVERIFIED,
                    created_at=now,
                )
            )

        sanitized_raw = _sanitize_payload(dict(raw_part), secrets) if include_raw else None
        return PartCandidate(
            part=part,
            offers=offers,
            claims=claims,
            warnings=[WARN_NEXAR_EVAL_LIMIT],
            raw_payload=sanitized_raw if isinstance(sanitized_raw, dict) else None,
        )

    def search(self, request: SearchRequest) -> SearchResult:
        """Execute a GraphQL ``supSearchMpn`` search on Nexar."""
        query = request.query.strip()
        if not query:
            return SearchResult(
                provider=NEXAR_PROVIDER,
                quota=self.rate_limit_status(),
                warnings=[WARN_NEXAR_EVAL_LIMIT],
            )

        data, quota, warnings, secrets = self._graphql_request(
            _SUP_SEARCH_QUERY,
            {"q": query, "limit": min(request.limit, 100), "start": request.offset},
        )
        sanitized_data = _sanitize_payload(data, secrets) if request.raw else None
        search_node = data.get("supSearchMpn")
        if not isinstance(search_node, Mapping):
            return SearchResult(
                provider=NEXAR_PROVIDER,
                quota=quota,
                warnings=warnings,
                raw_payload=sanitized_data if isinstance(sanitized_data, dict) else None,
            )

        results = search_node.get("results")
        candidates: list[PartCandidate] = []
        if isinstance(results, list):
            for entry in results:
                if not isinstance(entry, Mapping):
                    continue
                part_obj = entry.get("part")
                if isinstance(part_obj, Mapping):
                    candidates.append(
                        self._parse_part(part_obj, include_raw=request.raw, secrets=secrets)
                    )

        if request.in_stock_only:
            candidates = [c for c in candidates if any(o.stock_qty > 0 for o in c.offers)]

        hits = int(search_node.get("hits") or len(candidates))
        return SearchResult(
            provider=NEXAR_PROVIDER,
            candidates=candidates,
            total_count=max(0, hits),
            quota=quota,
            warnings=warnings,
            raw_payload=sanitized_data if isinstance(sanitized_data, dict) else None,
        )

    def _match_parts_exact(
        self,
        ident: str,
        raw_parts: Sequence[Mapping[str, Any]],
        *,
        include_raw: bool = False,
        secrets: Sequence[str] = (),
    ) -> tuple[
        PartCandidate | None, list[DistributorOffer], Mapping[str, Any] | None, str | None, bool
    ]:
        """Match ``ident`` strictly by seller-qualified SKU, exact SKU, or normalized MPN.

        Returns ``(candidate, matching_offers, matched_raw_part, error_detail, is_ambiguous)``.
        """
        req_seller, req_val = _parse_nexar_identifier(ident)
        req_val_upper = req_val.upper()
        req_mpn_norm = normalize_mpn(req_val)

        parsed = [
            (self._parse_part(p, include_raw=include_raw, secrets=secrets), p) for p in raw_parts
        ]
        if req_seller is not None:
            expected_qual = f"{req_seller}:{req_val}".upper()
            qual_matches: list[tuple[PartCandidate, list[DistributorOffer], Mapping[str, Any]]] = []
            for cand, raw_p in parsed:
                hits = [
                    o for o in cand.offers if o.distributor_sku.strip().upper() == expected_qual
                ]
                if hits:
                    qual_matches.append((cand, hits, raw_p))
            if not qual_matches:
                return (
                    None,
                    [],
                    None,
                    f"No exact seller-qualified SKU match on Nexar for {ident!r}.",
                    False,
                )
            if len({c.part.manufacturer_norm for c, _, _ in qual_matches}) > 1:
                return (
                    None,
                    [],
                    None,
                    f"Ambiguous multi-manufacturer SKU match on Nexar for {ident!r}.",
                    True,
                )
            cand0, offers0, raw0 = qual_matches[0]
            return cand0, offers0, raw0, None, False

        sku_matches: list[tuple[PartCandidate, list[DistributorOffer], Mapping[str, Any]]] = []
        mpn_matches: list[tuple[PartCandidate, Mapping[str, Any]]] = []
        for cand, raw_p in parsed:
            sku_hits = [
                o
                for o in cand.offers
                if o.distributor_sku.strip().upper() == req_val_upper
                or (
                    ":" in o.distributor_sku
                    and o.distributor_sku.split(":", 1)[1].strip().upper() == req_val_upper
                )
            ]
            if sku_hits:
                sku_matches.append((cand, sku_hits, raw_p))
            elif cand.part.mpn_norm == req_mpn_norm:
                mpn_matches.append((cand, raw_p))

        all_mfrs = {c.part.manufacturer_norm for c, _, _ in sku_matches} | {
            c.part.manufacturer_norm for c, _ in mpn_matches
        }
        if len(all_mfrs) > 1:
            return (
                None,
                [],
                None,
                (
                    f"Ambiguous multi-manufacturer match on Nexar for {ident!r} "
                    f"({', '.join(sorted(all_mfrs))})."
                ),
                True,
            )

        if sku_matches:
            cand0, offers0, raw0 = sku_matches[0]
            return cand0, offers0, raw0, None, False

        if mpn_matches:
            cand0, raw0 = mpn_matches[0]
            return cand0, list(cand0.offers), raw0, None, False

        return None, [], None, f"No exact MPN or SKU match on Nexar for {ident!r}.", False

    def _get_part_with_raw(
        self,
        mpn_or_sku: str,
        *,
        raw: bool = False,
    ) -> tuple[PartDetailsResult, Mapping[str, Any], list[str]]:
        ident = mpn_or_sku.strip()
        if not ident:
            raise PartNotFoundError(NEXAR_PROVIDER, mpn_or_sku, detail="Empty identifier.")

        cached_miss = self.budgeter.is_negative_cached(NEXAR_PROVIDER, f"part:{ident.upper()}")
        if cached_miss is not None:
            raise PartNotFoundError(
                NEXAR_PROVIDER,
                ident,
                detail=f"Cached miss ({cached_miss}).",
                from_negative_cache=True,
            )

        data, quota, warnings, secrets = self._graphql_request(
            _SUP_MULTI_MATCH_QUERY,
            {"queries": [_build_nexar_match_query(ident, limit=5)]},
        )
        matches = data.get("supMultiMatch")
        parts: list[Mapping[str, Any]] = []
        if isinstance(matches, list):
            for m in matches:
                if isinstance(m, Mapping) and isinstance(m.get("parts"), list):
                    parts.extend(p for p in m["parts"] if isinstance(p, Mapping))

        if not parts:
            self.budgeter.record_negative_cache(
                NEXAR_PROVIDER, f"part:{ident.upper()}", "no_nexar_match"
            )
            raise PartNotFoundError(NEXAR_PROVIDER, ident, detail="No matching part on Nexar.")

        cand, matched_offers, matched_raw, err_detail, is_ambiguous = self._match_parts_exact(
            ident, parts, include_raw=raw, secrets=secrets
        )
        if cand is None or matched_raw is None:
            if not is_ambiguous:
                self.budgeter.record_negative_cache(
                    NEXAR_PROVIDER, f"part:{ident.upper()}", "no_nexar_exact_match"
                )
            raise PartNotFoundError(
                NEXAR_PROVIDER, ident, detail=err_detail or "No matching part on Nexar."
            )

        req_seller, _ = _parse_nexar_identifier(ident)
        return (
            PartDetailsResult(
                provider=NEXAR_PROVIDER,
                part=cand.part,
                offers=matched_offers if req_seller is not None else cand.offers,
                claims=cand.claims,
                quota=quota,
                warnings=warnings,
                raw_payload=cand.raw_payload,
            ),
            matched_raw,
            secrets,
        )

    def get_part(self, mpn_or_sku: str, *, raw: bool = False) -> PartDetailsResult:
        """Fetch part details via GraphQL ``supMultiMatch`` with exact identity matching."""
        details, _matched_raw, _secrets = self._get_part_with_raw(mpn_or_sku, raw=raw)
        return details

    def get_pricing_stock(self, skus: Sequence[str]) -> PricingStockResult:
        """Refresh commercial offers for one or more MPNs/SKUs via ``supMultiMatch``."""
        cleaned = list(dict.fromkeys(s.strip() for s in skus if s and s.strip()))
        if not cleaned:
            return PricingStockResult(
                provider=NEXAR_PROVIDER,
                quota=self.rate_limit_status(),
                warnings=[WARN_NEXAR_EVAL_LIMIT],
            )

        data, quota, warnings, secrets = self._graphql_request(
            _SUP_MULTI_MATCH_QUERY,
            {"queries": [_build_nexar_match_query(sku, limit=5) for sku in cleaned]},
        )
        matches = data.get("supMultiMatch")
        offers: list[DistributorOffer] = []
        missing: list[str] = []
        if isinstance(matches, list):
            for idx, sku in enumerate(cleaned):
                if idx >= len(matches) or not isinstance(matches[idx], Mapping):
                    missing.append(sku)
                    continue
                node = matches[idx]
                node_parts = node.get("parts")
                if not isinstance(node_parts, list) or not node_parts:
                    missing.append(sku)
                    continue
                valid_parts = [p for p in node_parts if isinstance(p, Mapping)]
                cand, matched_offers, _matched_raw, _err, _amb = self._match_parts_exact(
                    sku, valid_parts, include_raw=False, secrets=secrets
                )
                if cand is None or not matched_offers:
                    missing.append(sku)
                    continue
                offers.extend(matched_offers)
        else:
            missing.extend(cleaned)

        return PricingStockResult(
            provider=NEXAR_PROVIDER,
            offers=offers,
            missing_skus=missing,
            quota=quota,
            warnings=warnings,
        )

    def get_substitutions(self, mpn_or_sku: str) -> SubstitutionResult:
        """Fetch deduplicated ``similarParts`` candidates from Nexar ``supMultiMatch``."""
        ident = mpn_or_sku.strip()
        if not ident:
            raise PartNotFoundError(NEXAR_PROVIDER, mpn_or_sku, detail="Empty identifier.")

        details, raw, secrets = self._get_part_with_raw(ident, raw=False)
        similar_raw = raw.get("similarParts")
        items = (
            [s for s in similar_raw if isinstance(s, Mapping)]
            if isinstance(similar_raw, list)
            else []
        )

        dedup: dict[tuple[str, str], SubstituteCandidate] = {}
        for item in items:
            sub_mpn = _scrub_identity_text(item.get("mpn"), secrets)
            if not sub_mpn:
                continue
            mfr_obj = item.get("manufacturer")
            sub_mfr = (
                _scrub_identity_text(mfr_obj.get("name"), secrets)
                if isinstance(mfr_obj, Mapping)
                else ""
            ) or "unknown"
            mfr_norm = canonicalize_manufacturer(sub_mfr)
            mpn_norm = normalize_mpn(sub_mpn)
            key = (mfr_norm, mpn_norm)
            if key in dedup:
                continue
            dedup[key] = SubstituteCandidate(
                manufacturer_norm=mfr_norm,
                manufacturer_display=sub_mfr,
                mpn_norm=mpn_norm,
                mpn_display=sub_mpn,
                substitute_type="similar_part",
                description=_scrub_free_text(item.get("shortDescription"), secrets),
            )

        return SubstitutionResult(
            provider=NEXAR_PROVIDER,
            queried_identifier=ident,
            substitutes=list(dedup.values()),
            total_raw_count=len(items),
            quota=details.quota,
            warnings=details.warnings,
        )


__all__ = [
    "NEXAR_DEFAULT_BASE_URL",
    "NEXAR_DEFAULT_TOKEN_URL",
    "NEXAR_EVAL_LIFETIME_PART_CAP",
    "NEXAR_EXTRACTOR_ID",
    "NEXAR_PROVIDER",
    "WARN_NEXAR_EVAL_LIMIT",
    "NexarAdapter",
    "normalize_nexar_packaging",
]
