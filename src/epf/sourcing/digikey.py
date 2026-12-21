"""DigiKey API v4 ProviderAdapter grounded in Spike S1 findings & FU-001 hardening."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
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
    normalize_mpn,
    parse_quantity,
    parse_range,
)
from epf.core.units import (
    derive_base_electrical_key as derive_base_electrical_key,
)
from epf.sourcing.base import (
    MissingCredentialsError,
    ParameterFilter,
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

DIGIKEY_DEFAULT_BASE_URL = "https://api.digikey.com"
DIGIKEY_TOKEN_PATH = "/v1/oauth2/token"
DIGIKEY_CATEGORIES_PATH = "/products/v4/search/categories"
DIGIKEY_KEYWORD_PATH = "/products/v4/search/keyword"
DIGIKEY_PRODUCT_DETAILS_PATH = "/products/v4/search/{product_number}/productdetails"
DIGIKEY_SUBSTITUTIONS_PATH = "/products/v4/search/{product_number}/substitutions"

DIGIKEY_PROVIDER = "digikey"
DIGIKEY_EXTRACTOR_ID = "digikey-v4"
CATEGORIES_CACHE_KEY = "categories_v4"

# Fields that MUST be stripped from DigiKey payloads immediately (FU-001 / S1 §7 #11).
_SENSITIVE_RESPONSE_KEYS: frozenset[str] = frozenset(
    {"AccountIdUsed", "CustomerIdUsed", "MyPricing"}
)

# Canonical epf category -> default DigiKey leaf category IDs verified in Spike S1.
EPF_TO_DIGIKEY_CATEGORY_ID: dict[str, int] = {
    "capacitors": 60,  # Ceramic Capacitors
    "mosfets_bjts": 278,  # Single FETs, MOSFETs
    "power_ics": 739,  # Voltage Regulators - DC DC Switching Regulators
    "resistors": 52,  # Chip Resistor - Surface Mount
    "inductors": 71,  # Fixed Inductors
}

# DigiKey leaf or branch category IDs -> canonical epf category IDs.
DIGIKEY_TO_EPF_CATEGORY: dict[int, str] = {
    3: "capacitors",
    57: "capacitors",
    58: "capacitors",
    60: "capacitors",
    61: "capacitors",
    62: "capacitors",
    64: "capacitors",
    67: "capacitors",
    68: "capacitors",
    69: "capacitors",
    70: "capacitors",
    2: "resistors",
    52: "resistors",
    53: "resistors",
    54: "resistors",
    4: "inductors",
    71: "inductors",
    278: "mosfets_bjts",
    285: "mosfets_bjts",
    289: "mosfets_bjts",
    2088: "mosfets_bjts",
    699: "power_ics",
    713: "power_ics",
    715: "power_ics",
    739: "power_ics",
    776: "power_ics",
    781: "power_ics",
    2025: "power_ics",
    9: "diodes_tvs",
    12: "crystals_oscillators",
    20: "connectors",
    25: "sensors_cameras_displays",
    37: "rf_frontend",
}

# Conservative DigiKey ParameterId mapping for FU-009 --where pushdown.
_EPF_ATTR_TO_DIGIKEY_PARAM_ID: dict[str, tuple[int, str]] = {
    "capacitance_f": (2049, "numeric"),
    "voltage_rating_v": (14, "numeric"),
    "voltage_rated_v": (14, "numeric"),
    "dielectric": (17, "enum"),
    "package_code": (16, "package"),
    "resistance_ohm": (2085, "numeric"),
    "tolerance_pct": (3, "numeric"),
    "vds_max_v": (2068, "numeric"),
    "inductance_h": (2087, "numeric"),
}
_MAX_PUSHDOWN_FILTER_VALUES = 20
_METRIC_PARENS_MM_RE = re.compile(r"\((?P<val>[0-9]+(?:\.[0-9]+)?)\s*mm\)", re.IGNORECASE)
_METRIC_SIZE_MM_RE = re.compile(
    r"\((?P<l>[0-9]+(?:\.[0-9]+)?)\s*mm\s*[xX\u00d7]\s*(?P<w>[0-9]+(?:\.[0-9]+)?)\s*mm\)",
    re.IGNORECASE,
)
_PASSIVE_PKG_METRIC_RE = re.compile(
    r"^(?P<imp>\d{4})\s*\((?P<met>\d{4})\s*Metric\)$", re.IGNORECASE
)
_TRAILING_PAREN_TAG_RE = re.compile(r"\s*\([A-Za-z0-9_/\-\s]+\)\s*$")
_DUAL_CURRENT_TA_RE = re.compile(
    r"(?P<val>[+-]?(?:\d+(?:\.\d+)?|\.\d+)\s*[pnuµμmkM]?[AW])\s*\((?P<tag>Ta|Tc|TJ)\)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class DigiKeyCategoryNode:
    """Flattened node from ``GET /products/v4/search/categories``."""

    category_id: int
    parent_id: int | None
    name: str
    path: str
    product_count: int
    is_leaf: bool


@dataclass(slots=True)
class _CachedToken:
    access_token: SecretValue
    expires_at: datetime


def sanitize_digikey_payload(payload: Any) -> Any:
    """Recursively strip AccountIdUsed, CustomerIdUsed, and MyPricing from DigiKey JSON."""
    if isinstance(payload, dict):
        return {
            k: sanitize_digikey_payload(v)
            for k, v in payload.items()
            if k not in _SENSITIVE_RESPONSE_KEYS
        }
    if isinstance(payload, list):
        return [sanitize_digikey_payload(item) for item in payload]
    return payload


def normalize_packaging_type(package_type: Mapping[str, Any] | None) -> PackagingType:
    """Map DigiKey ``ProductVariations[].PackageType`` to ``PackagingType``."""
    if not package_type:
        return PackagingType.UNKNOWN
    pkg_id = package_type.get("Id")
    name = str(package_type.get("Name") or "").strip().lower()

    if pkg_id == 1 or "tape & reel" in name or "(tr)" in name:
        return PackagingType.TR
    if pkg_id == 2 or "cut tape" in name or "(ct)" in name:
        return PackagingType.CT
    if pkg_id == 243 or "digi-reel" in name or "dkr" in name:
        return PackagingType.DKR
    if "tube" in name:
        return PackagingType.TUBE
    if "tray" in name:
        return PackagingType.TRAY
    if pkg_id == 3 or "bulk" in name or "bag" in name:
        return PackagingType.BULK
    return PackagingType.UNKNOWN


def normalize_lifecycle_status(product: Mapping[str, Any]) -> LifecycleStatus:
    """Map DigiKey ``ProductStatus`` and lifecycle booleans to ``LifecycleStatus``."""
    status_obj = product.get("ProductStatus")
    status_text = (
        str(status_obj.get("Status") or "").strip().lower()
        if isinstance(status_obj, Mapping)
        else ""
    )

    if "obsolete" in status_text:
        return LifecycleStatus.OBSOLETE
    if "not for new" in status_text or "nrnd" in status_text:
        return LifecycleStatus.NRND
    if "last time buy" in status_text or "ltb" in status_text:
        return LifecycleStatus.LTB
    if "discontinued" in status_text or "end of life" in status_text:
        return LifecycleStatus.EOL
    if "preliminary" in status_text or "preview" in status_text:
        return LifecycleStatus.PREVIEW
    if status_text == "active":
        return LifecycleStatus.ACTIVE

    if bool(product.get("EndOfLife")):
        return LifecycleStatus.EOL
    if bool(product.get("Discontinued")):
        return LifecycleStatus.OBSOLETE
    return LifecycleStatus.UNKNOWN


def normalize_package_code(raw: str | None) -> str | None:
    """Canonicalize DigiKey Package/Case strings (e.g. '0402 (1005 Metric)' -> '0402_1005M')."""
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned or cleaned == "-":
        return None
    passive = _PASSIVE_PKG_METRIC_RE.match(cleaned)
    if passive:
        return f"{passive.group('imp')}_{passive.group('met')}M"
    return cleaned


def _extract_leaf_category_ids(cat_obj: Mapping[str, Any] | None) -> list[int]:
    """Return path of CategoryIds from root to leaf on a DigiKey ``Product.Category``."""
    if not isinstance(cat_obj, Mapping):
        return []
    ids: list[int] = []
    cid = cat_obj.get("CategoryId")
    if isinstance(cid, int):
        ids.append(cid)
    children = cat_obj.get("ChildCategories")
    if isinstance(children, list) and children:
        for child in children:
            if isinstance(child, Mapping):
                ids.extend(_extract_leaf_category_ids(child))
    return ids


def infer_epf_category(product: Mapping[str, Any]) -> str | None:
    """Infer canonical epf Layer-2 category from DigiKey ``Product.Category`` tree."""
    cat_obj = product.get("Category")
    if not isinstance(cat_obj, Mapping):
        return None
    ids = _extract_leaf_category_ids(cat_obj)
    for cid in reversed(ids):
        if cid in DIGIKEY_TO_EPF_CATEGORY:
            return DIGIKEY_TO_EPF_CATEGORY[cid]
    # Name-based fallback for other categories
    names: list[str] = []
    cur: Mapping[str, Any] | None = cat_obj
    while isinstance(cur, Mapping):
        if cur.get("Name"):
            names.append(str(cur["Name"]).lower())
        children = cur.get("ChildCategories")
        cur = children[0] if isinstance(children, list) and children else None
    joined = " ".join(names)
    if "capacitor" in joined:
        return "capacitors"
    if "resistor" in joined:
        return "resistors"
    if "inductor" in joined or "ferrite" in joined:
        return "inductors"
    if "mosfet" in joined or "fet" in joined or "transistor" in joined:
        return "mosfets_bjts"
    if "regulator" in joined or "pmic" in joined or "power management" in joined:
        return "power_ics"
    if "diode" in joined or "tvs" in joined or "esd" in joined:
        return "diodes_tvs"
    if "amplifier" in joined or "comparator" in joined:
        return "opamps_comparators"
    if "crystal" in joined or "oscillator" in joined:
        return "crystals_oscillators"
    if "microcontroller" in joined or "processor" in joined or "memory" in joined:
        return "mcus_socs_memory"
    if "rf" in joined or "antenna" in joined:
        return "rf_frontend"
    if "sensor" in joined or "camera" in joined or "display" in joined:
        return "sensors_cameras_displays"
    if "connector" in joined:
        return "connectors"
    return None


def _parse_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text or text == "-":
        return None
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return None
    return dec if dec.is_finite() and dec >= Decimal("0") else None


def _parse_metric_mm_to_m(text: str) -> float | None:
    """Extract millimeter measurement from DigiKey string like '0.028\" (0.70mm)'."""
    match = _METRIC_PARENS_MM_RE.search(text)
    if match:
        return parse_quantity(f"{match.group('val')} mm").value
    try:
        qty = parse_quantity(text)
        if qty.dimension == "length":
            return qty.value
    except UnitParseError:
        pass
    return None


def _normalize_digikey_ohm(text: str) -> str:
    """Normalize DigiKey mixed-case 'Ohm'/'Ohms' suffix while preserving m/M/k/G prefix case."""
    return re.sub(r"([uµμmkKMGR]?)Ohms?\b", r"\1ohm", text)


def _parse_rds_on_param(
    value_text: str,
) -> tuple[float, dict[str, float]] | None:
    """Defensively parse DigiKey Rds(on) strings like '34mOhm @ 5A, 10V'.

    Degrades gracefully (returns None) on malformed strings such as '11mOhm @ 35A, 10'
    (missing trailing 'V', Spike S1 §7 #2) rather than guessing or raising.
    """
    if "@" not in value_text:
        return None
    lhs_raw, rhs_raw = value_text.split("@", 1)
    try:
        r_qty = parse_quantity(_normalize_digikey_ohm(lhs_raw.strip()))
    except UnitParseError:
        return None
    if r_qty.dimension != "resistance":
        return None

    conditions: dict[str, float] = {}
    tokens = [tok.strip() for tok in rhs_raw.split(",") if tok.strip()]
    if not tokens:
        return None
    for tok in tokens:
        try:
            c_qty = parse_quantity(tok)
        except UnitParseError:
            return None
        if c_qty.dimension == "current":
            conditions["id_a"] = c_qty.value
        elif c_qty.dimension == "voltage":
            conditions["vgs_v"] = c_qty.value
        else:
            # Missing unit (e.g. bare '10' in '11mOhm @ 35A, 10') -> malformed!
            return None

    if "vgs_v" not in conditions:
        return None
    return r_qty.value, conditions


def _parse_coupled_param(
    value_text: str,
    *,
    expected_dim: str,
    cond_key: str,
    cond_dim: str,
) -> tuple[float, dict[str, float]] | None:
    """Parse CoupledUnitOfMeasure or '@ condition' parameter strings."""
    if "@" not in value_text:
        try:
            qty = parse_quantity(value_text)
        except UnitParseError:
            return None
        return (qty.value, {}) if qty.dimension == expected_dim else None

    lhs_raw, rhs_raw = value_text.split("@", 1)
    try:
        lhs = parse_quantity(lhs_raw.strip())
        rhs = parse_quantity(rhs_raw.strip())
    except UnitParseError:
        return None
    if lhs.dimension != expected_dim or rhs.dimension != cond_dim:
        return None
    return lhs.value, {cond_key: rhs.value}


def _parse_dual_rating(value_text: str, expected_dim: str) -> list[tuple[float, dict[str, Any]]]:
    """Parse single or dual ratings such as '27.2A (Ta), 127A (Tc)' or '5.2A (Ta)' or '2.8A'."""
    matches = list(_DUAL_CURRENT_TA_RE.finditer(value_text))
    if matches:
        results: list[tuple[float, dict[str, Any]]] = []
        for match in matches:
            try:
                qty = parse_quantity(match.group("val"))
            except UnitParseError:
                continue
            if qty.dimension == expected_dim:
                tag = match.group("tag").lower()
                results.append((qty.value, {"temp_ref": tag}))
        return results
    stripped = _TRAILING_PAREN_TAG_RE.sub("", value_text).strip()
    try:
        qty = parse_quantity(stripped)
    except UnitParseError:
        return []
    if qty.dimension == expected_dim:
        return [(qty.value, {})]
    return []


def _flatten_category_tree(
    nodes: Sequence[Mapping[str, Any]],
    *,
    parent_id: int | None = None,
    parent_path: str = "",
) -> dict[int, DigiKeyCategoryNode]:
    """Flatten nested DigiKey ``Categories`` tree into a category_id lookup map."""
    out: dict[int, DigiKeyCategoryNode] = {}
    for node in nodes:
        cid_raw = node.get("CategoryId")
        if not isinstance(cid_raw, int):
            continue
        name = str(node.get("Name") or "").strip()
        path = f"{parent_path} > {name}" if parent_path else name
        children = node.get("Children") or node.get("ChildCategories") or []
        child_list = (
            [c for c in children if isinstance(c, Mapping)]
            if isinstance(children, list)
            else []
        )
        product_count = int(node.get("ProductCount") or 0)
        is_leaf = len(child_list) == 0
        out[cid_raw] = DigiKeyCategoryNode(
            category_id=cid_raw,
            parent_id=parent_id,
            name=name,
            path=path,
            product_count=product_count,
            is_leaf=is_leaf,
        )
        if child_list:
            out.update(
                _flatten_category_tree(child_list, parent_id=cid_raw, parent_path=path)
            )
    return out


class DigiKeyAdapter:
    """DigiKey API v4 adapter implementing ``ProviderAdapter`` (SPEC.md §11 & Spike S1)."""

    def __init__(
        self,
        db: Database,
        *,
        budgeter: RateLimitBudgeter | None = None,
        config: EpfConfig | None = None,
        client_id: SecretValue | str | None = None,
        client_secret: SecretValue | str | None = None,
        account_id: SecretValue | str | None = None,
        locale_site: str | None = None,
        locale_language: str | None = None,
        locale_currency: str | None = None,
        base_url: str = DIGIKEY_DEFAULT_BASE_URL,
        token_cache_path: Path | None = None,
        token_refresh_margin_s: int = 60,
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

        dk_cfg = (config.providers.get("digikey", {}) if config is not None else {}) or {}
        self.locale_site = locale_site or str(dk_cfg.get("locale_site") or "US")
        self.locale_language = locale_language or str(dk_cfg.get("locale_language") or "en")
        self.locale_currency = locale_currency or str(dk_cfg.get("locale_currency") or "USD")

        self._client_id_override = (
            client_id if isinstance(client_id, SecretValue) else (
                SecretValue(client_id) if client_id else None
            )
        )
        self._client_secret_override = (
            client_secret if isinstance(client_secret, SecretValue) else (
                SecretValue(client_secret) if client_secret else None
            )
        )
        self._account_id_override = (
            account_id if isinstance(account_id, SecretValue) else (
                SecretValue(account_id) if account_id else None
            )
        )

        self._cached_token: _CachedToken | None = None
        self._http = httpx.Client(
            base_url=self.base_url,
            transport=transport,
            timeout=timeout_s,
        )

    @property
    def provider_name(self) -> str:
        return DIGIKEY_PROVIDER

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> DigiKeyAdapter:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _now(self) -> datetime:
        now = self._clock()
        return now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)

    def _resolve_credentials(self) -> tuple[SecretValue, SecretValue, SecretValue | None]:
        """Resolve client ID, client secret, and optional account ID via epf.core.secrets."""
        hooks = self.config.secrets if self.config is not None else {}

        def _get(name: str, override: SecretValue | None) -> SecretValue | None:
            if override is not None:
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
                    DIGIKEY_PROVIDER,
                    f"Failed to resolve DigiKey credential '{name}': {exc}",
                ) from None

        cid = _get("digikey_client_id", self._client_id_override)
        csec = _get("digikey_client_secret", self._client_secret_override)
        acct = _get("digikey_account_id", self._account_id_override)

        if cid is None or csec is None:
            raise MissingCredentialsError(
                DIGIKEY_PROVIDER,
                "Missing DigiKey API credentials. Configure EPF_DIGIKEY_CLIENT_ID and "
                "EPF_DIGIKEY_CLIENT_SECRET (or [secrets.digikey_client_id] / "
                "[secrets.digikey_client_secret] hooks in config.toml).",
            )
        return cid, csec, acct

    def _load_token_from_file(self) -> _CachedToken | None:
        if self.token_cache_path is None or not self.token_cache_path.is_file():
            return None
        try:
            raw = self.token_cache_path.read_bytes()
            data = orjson.loads(raw)
            if not isinstance(data, dict):
                return None
            token_str = str(data.get("access_token") or "")
            exp_raw = str(data.get("expires_at") or "")
            if not token_str or not exp_raw:
                return None
            exp = datetime.fromisoformat(exp_raw)
            exp_utc = exp.astimezone(UTC) if exp.tzinfo else exp.replace(tzinfo=UTC)
            return _CachedToken(access_token=SecretValue(token_str), expires_at=exp_utc)
        except (OSError, ValueError, TypeError):
            return None

    def _save_token_to_file(self, cached: _CachedToken) -> None:
        if self.token_cache_path is None:
            return
        self.token_cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload = orjson.dumps(
            {
                "access_token": cached.access_token.reveal(),
                "expires_at": cached.expires_at.isoformat(),
            }
        )
        # Write strictly with 0600 permissions; never store in SQLite!
        tmp_path = self.token_cache_path.with_suffix(".tmp")
        fd = os.open(
            str(tmp_path),
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            0o600,
        )
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, payload)
        finally:
            os.close(fd)
        os.replace(tmp_path, self.token_cache_path)
        os.chmod(self.token_cache_path, 0o600)

    def _is_token_fresh(self, cached: _CachedToken | None) -> bool:
        if cached is None:
            return False
        refresh_at = cached.expires_at - timedelta(seconds=self.token_refresh_margin_s)
        return self._now() < refresh_at

    def _get_access_token(
        self,
        client_id: SecretValue,
        client_secret: SecretValue,
        *,
        force_refresh: bool = False,
    ) -> SecretValue:
        """Obtain or proactively refresh 2-legged OAuth2 bearer token (never stored in SQLite)."""
        if not force_refresh:
            if self._is_token_fresh(self._cached_token):
                assert self._cached_token is not None
                return self._cached_token.access_token
            file_tok = self._load_token_from_file()
            if self._is_token_fresh(file_tok):
                self._cached_token = file_tok
                assert file_tok is not None
                return file_tok.access_token

        try:
            resp = self._http.post(
                DIGIKEY_TOKEN_PATH,
                data={
                    "grant_type": "client_credentials",
                    "client_id": client_id.reveal(),
                    "client_secret": client_secret.reveal(),
                },
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )
        except httpx.HTTPError as exc:
            raise UpstreamError(
                DIGIKEY_PROVIDER,
                f"DigiKey OAuth2 token request failed: {exc.__class__.__name__}",
            ) from None

        if resp.status_code in (401, 403):
            raise MissingCredentialsError(
                DIGIKEY_PROVIDER,
                f"DigiKey OAuth2 authentication failed (HTTP {resp.status_code}).",
            )
        if resp.status_code >= 400:
            raise UpstreamError(
                DIGIKEY_PROVIDER,
                f"DigiKey OAuth2 token endpoint returned HTTP {resp.status_code}.",
                status_code=resp.status_code,
            )

        body = self._decode_json(resp, context="OAuth2 token")

        access_token = str(body.get("access_token") or "")
        if not access_token:
            raise UpstreamError(
                DIGIKEY_PROVIDER,
                "DigiKey OAuth2 response omitted access_token.",
                status_code=resp.status_code,
            )

        expires_in = int(body.get("expires_in") or 599)
        cached = _CachedToken(
            access_token=SecretValue(access_token),
            expires_at=self._now() + timedelta(seconds=expires_in),
        )
        self._cached_token = cached
        self._save_token_to_file(cached)
        return cached.access_token

    def _build_api_headers(
        self,
        token: SecretValue,
        client_id: SecretValue,
        account_id: SecretValue | None,
    ) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {token.reveal()}",
            "X-DIGIKEY-Client-Id": client_id.reveal(),
            "X-DIGIKEY-Locale-Site": self.locale_site,
            "X-DIGIKEY-Locale-Language": self.locale_language,
            "X-DIGIKEY-Locale-Currency": self.locale_currency,
            "Accept": "application/json",
        }
        if account_id is not None and account_id.reveal():
            headers["X-DIGIKEY-Account-Id"] = account_id.reveal()
        return headers

    def _api_request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> tuple[httpx.Response, QuotaEntry, list[str]]:
        """Execute a quota-checked, OAuth2-authenticated DigiKey v4 API call."""
        pre_warnings = self.budgeter.check_before_request(DIGIKEY_PROVIDER)
        client_id, client_secret, account_id = self._resolve_credentials()
        token = self._get_access_token(client_id, client_secret)
        headers = self._build_api_headers(token, client_id, account_id)

        try:
            resp = self._http.request(method, path, headers=headers, json=json_body)
        except httpx.HTTPError as exc:
            raise UpstreamError(
                DIGIKEY_PROVIDER,
                f"DigiKey network error on {method} {path}: {exc.__class__.__name__}",
            ) from None

        # Retry once on 401 in case cached token expired early server-side.
        if resp.status_code == 401:
            token = self._get_access_token(client_id, client_secret, force_refresh=True)
            headers = self._build_api_headers(token, client_id, account_id)
            try:
                resp = self._http.request(method, path, headers=headers, json=json_body)
            except httpx.HTTPError as exc:
                raise UpstreamError(
                    DIGIKEY_PROVIDER,
                    f"DigiKey network error on retry {method} {path}: {exc.__class__.__name__}",
                ) from None

        quota, post_warnings, retry_after_s = self.budgeter.record_response(
            DIGIKEY_PROVIDER,
            resp.status_code,
            resp.headers,
        )
        warnings = list(dict.fromkeys([*pre_warnings, *post_warnings]))

        if resp.status_code == 429:
            raise QuotaExhaustedError(
                DIGIKEY_PROVIDER,
                quota=quota,
                retry_after_seconds=retry_after_s,
                reason=WARN_RATE_LIMIT_EXHAUSTED,
                message="DigiKey API returned HTTP 429 Too Many Requests.",
            )
        if resp.status_code in (401, 403):
            raise MissingCredentialsError(
                DIGIKEY_PROVIDER,
                f"DigiKey API rejected credentials (HTTP {resp.status_code}).",
            )
        return resp, quota, warnings

    def rate_limit_status(self) -> QuotaEntry:
        """Return persistent quota status from ``RateLimitBudgeter``."""
        return self.budgeter.get_status(DIGIKEY_PROVIDER)

    def get_categories(self, *, force_refresh: bool = False) -> dict[int, DigiKeyCategoryNode]:
        """Fetch and 7-day-cache the DigiKey category tree (ignores root ProductCount)."""
        if not force_refresh:
            cached, _stale = self.budgeter.get_taxonomy_cache(
                DIGIKEY_PROVIDER, CATEGORIES_CACHE_KEY
            )
            if isinstance(cached, dict) and isinstance(cached.get("nodes"), list):
                return {
                    int(item["category_id"]): DigiKeyCategoryNode(
                        category_id=int(item["category_id"]),
                        parent_id=(
                            int(item["parent_id"]) if item.get("parent_id") is not None else None
                        ),
                        name=str(item["name"]),
                        path=str(item["path"]),
                        product_count=int(item["product_count"]),
                        is_leaf=bool(item["is_leaf"]),
                    )
                    for item in cached["nodes"]
                }

        resp, _quota, _warnings = self._api_request("GET", DIGIKEY_CATEGORIES_PATH)
        if resp.status_code >= 400:
            raise UpstreamError(
                DIGIKEY_PROVIDER,
                f"DigiKey categories endpoint returned HTTP {resp.status_code}.",
                status_code=resp.status_code,
            )
        raw = sanitize_digikey_payload(self._decode_json(resp, context="categories"))
        # Ignore misleading top-level ProductCount: 50 (counts root categories, not SKUs).
        categories_list = raw.get("Categories")
        nodes = (
            _flatten_category_tree(categories_list)
            if isinstance(categories_list, list)
            else {}
        )
        serialized = {
            "nodes": [
                {
                    "category_id": n.category_id,
                    "parent_id": n.parent_id,
                    "name": n.name,
                    "path": n.path,
                    "product_count": n.product_count,
                    "is_leaf": n.is_leaf,
                }
                for n in nodes.values()
            ]
        }
        self.budgeter.set_taxonomy_cache(DIGIKEY_PROVIDER, CATEGORIES_CACHE_KEY, serialized)
        return nodes

    def resolve_category_id(self, category: str | int | None) -> int | None:
        """Resolve an epf category name, numeric ID, or DigiKey leaf name to a CategoryId."""
        if category is None:
            return None
        if isinstance(category, int):
            return category
        cleaned = category.strip()
        if not cleaned:
            return None
        if cleaned.isdigit():
            return int(cleaned)
        low = cleaned.lower()
        if low in EPF_TO_DIGIKEY_CATEGORY_ID:
            return EPF_TO_DIGIKEY_CATEGORY_ID[low]

        cached, _stale = self.budgeter.get_taxonomy_cache(
            DIGIKEY_PROVIDER, CATEGORIES_CACHE_KEY, allow_stale=True
        )
        if isinstance(cached, dict) and isinstance(cached.get("nodes"), list):
            # Prefer exact leaf name match, then substring leaf match.
            for item in cached["nodes"]:
                if item.get("is_leaf") and str(item.get("name", "")).lower() == low:
                    return int(item["category_id"])
            for item in cached["nodes"]:
                if item.get("is_leaf") and low in str(item.get("name", "")).lower():
                    return int(item["category_id"])
        return None

    def _normalize_offers(
        self,
        product: Mapping[str, Any],
        part_id: str,
        *,
        currency: str,
        fetched_at: datetime,
    ) -> list[DistributorOffer]:
        variations = product.get("ProductVariations")
        if not isinstance(variations, list):
            return []

        lead_weeks_raw = product.get("ManufacturerLeadWeeks")
        lead_weeks: float | None = None
        if lead_weeks_raw is not None:
            try:
                parsed_lw = float(str(lead_weeks_raw).strip())
                if parsed_lw >= 0:
                    lead_weeks = parsed_lw
            except ValueError:
                lead_weeks = None

        product_url = str(product.get("ProductUrl") or "") or None
        offers: list[DistributorOffer] = []

        for var in variations:
            if not isinstance(var, Mapping):
                continue
            sku = str(var.get("DigiKeyProductNumber") or "").strip()
            if not sku:
                continue
            pkg_type = normalize_packaging_type(
                var.get("PackageType") if isinstance(var.get("PackageType"), Mapping) else None
            )
            moq = max(1, int(var.get("MinimumOrderQuantity") or 1))
            std_pkg = var.get("StandardPackage")
            if isinstance(std_pkg, int) and std_pkg >= 1:
                order_multiple = std_pkg
            elif pkg_type == PackagingType.TR:
                order_multiple = moq
            else:
                order_multiple = 1

            raw_stock = var.get("QuantityAvailableforPackageType")
            if raw_stock is None:
                raw_stock = var.get("QuantityAvailable")
            stock_qty = max(0, int(raw_stock)) if isinstance(raw_stock, (int, float)) else 0

            price_breaks: list[PriceBreak] = []
            std_pricing = var.get("StandardPricing")
            if isinstance(std_pricing, list):
                for pb in std_pricing:
                    if not isinstance(pb, Mapping):
                        continue
                    qty_raw = pb.get("BreakQuantity")
                    unit_dec = _parse_decimal(pb.get("UnitPrice"))
                    if isinstance(qty_raw, int) and qty_raw >= 1 and unit_dec is not None:
                        price_breaks.append(
                            PriceBreak(qty=qty_raw, unit_price=unit_dec, currency=currency)
                        )
            price_breaks.sort(key=lambda b: b.qty)

            raw_reel_fee = _parse_decimal(var.get("DigiReelFee"))
            reel_fee = raw_reel_fee if (raw_reel_fee is not None and raw_reel_fee > 0) else None

            offers.append(
                DistributorOffer(
                    provider=DIGIKEY_PROVIDER,
                    distributor_sku=sku,
                    part_id=part_id,
                    packaging_type=pkg_type,
                    moq=moq,
                    order_multiple=order_multiple,
                    stock_qty=stock_qty,
                    lead_time_weeks=lead_weeks,
                    price_breaks=price_breaks,
                    reel_fee=reel_fee,
                    pcba_tier=PcbaTier.NONE,
                    product_url=product_url,
                    fetched_at=fetched_at,
                    ttl_seconds=self.offer_ttl_seconds,
                )
            )
        return offers

    def _normalize_product(
        self,
        product: Mapping[str, Any],
        *,
        currency: str,
        fetched_at: datetime,
        raw: bool = False,
    ) -> PartCandidate:
        mfr_obj = product.get("Manufacturer")
        mfr_display = (
            str(mfr_obj.get("Name") or "Unknown").strip()
            if isinstance(mfr_obj, Mapping)
            else "Unknown"
        )
        mfr_norm = canonicalize_manufacturer(mfr_display)
        mpn_display = str(product.get("ManufacturerProductNumber") or "").strip()
        mpn_norm = normalize_mpn(mpn_display)
        category = infer_epf_category(product)
        base_key = derive_base_electrical_key(mfr_norm, mpn_norm, category)

        desc_obj = product.get("Description")
        description: str | None = None
        if isinstance(desc_obj, Mapping):
            description = (
                str(desc_obj.get("DetailedDescription") or desc_obj.get("ProductDescription") or "")
                .strip()
                or None
            )
        elif isinstance(desc_obj, str):
            description = desc_obj.strip() or None

        raw_cls = product.get("Classifications")
        classifications: Mapping[str, Any] = raw_cls if isinstance(raw_cls, Mapping) else {}
        rohs_status = str(classifications.get("RohsStatus") or "").strip() or None
        reach_status = str(classifications.get("ReachStatus") or "").strip() or None
        msl_level = str(classifications.get("MoistureSensitivityLevel") or "").strip() or None

        datasheet_url = str(product.get("DatasheetUrl") or "").strip() or None
        lifecycle = normalize_lifecycle_status(product)

        package_code: str | None = None
        supplier_pkg: str | None = None
        length_m: float | None = None
        width_m: float | None = None
        height_seated_m: float | None = None
        thickness_max_m: float | None = None
        temp_min_c: float | None = None
        temp_max_c: float | None = None
        aec_q_grade: str | None = None

        warnings: list[str] = []
        claims: list[SpecClaim] = []
        source_ref = SourceRef(provider=DIGIKEY_PROVIDER, fetched_at=fetched_at)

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
                    extractor_id=DIGIKEY_EXTRACTOR_ID,
                    verification_status=VerificationStatus.UNVERIFIED,
                    confidence=0.75,
                    created_at=fetched_at,
                )
            )

        raw_params = product.get("Parameters")
        params_list = raw_params if isinstance(raw_params, list) else []

        # First pass: extract package/dimensions/temperature so package_code is ready for claims.
        for param in params_list:
            if not isinstance(param, Mapping):
                continue
            val_id = str(param.get("ValueId") or "").strip()
            val_text = str(param.get("ValueText") or "").strip()
            # ValueId == "1" universally means "-" / blank in DigiKey v4 (S1 §6).
            if val_id == "1" or val_text in ("", "-", "N/A"):
                continue
            pid = param.get("ParameterId")
            if pid == 16:
                package_code = normalize_package_code(val_text)
            elif pid == 1291:
                supplier_pkg = val_text
            elif pid == 46:
                size_match = _METRIC_SIZE_MM_RE.search(val_text)
                if size_match:
                    length_m = parse_quantity(f"{size_match.group('l')} mm").value
                    width_m = parse_quantity(f"{size_match.group('w')} mm").value
            elif pid == 1500:
                parsed_h = _parse_metric_mm_to_m(val_text)
                if parsed_h is not None:
                    height_seated_m = parsed_h
            elif pid == 1501:
                parsed_t = _parse_metric_mm_to_m(val_text)
                if parsed_t is not None:
                    thickness_max_m = parsed_t
            elif pid == 252:
                cleaned_temp = _TRAILING_PAREN_TAG_RE.sub("", val_text).strip()
                try:
                    t_range = parse_range(cleaned_temp)
                    if t_range.dimension == "temperature":
                        temp_min_c = t_range.min_value
                        temp_max_c = t_range.max_value
                except UnitParseError:
                    warnings.append(
                        f"MALFORMED_PARAMETER_VALUE: Operating Temperature {val_text!r}"
                    )
            elif pid in (707, 2700) and "aec-q" in val_text.lower():
                aec_q_grade = val_text

        if package_code is None and supplier_pkg is not None:
            package_code = normalize_package_code(supplier_pkg)

        # FU-001 MLCC Z-height fallback: use Thickness (Max) (1501) when Seated Height (1500) is "-"
        max_height_m = height_seated_m if height_seated_m is not None else thickness_max_m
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
        for param in params_list:
            if not isinstance(param, Mapping):
                continue
            val_id = str(param.get("ValueId") or "").strip()
            val_text = str(param.get("ValueText") or "").strip()
            if val_id == "1" or val_text in ("", "-", "N/A"):
                continue
            pid = param.get("ParameterId")

            try:
                if pid == 2049:  # Capacitance
                    qty = parse_quantity(val_text)
                    _add_claim("capacitance_f", ValueType.SCALAR, {"value": qty.value, "unit": "F"})
                elif pid == 3:  # Tolerance
                    stripped = val_text.lstrip("±+-").strip()
                    if stripped.endswith("%"):
                        qty = parse_quantity(stripped)
                        _add_claim(
                            "tolerance_pct", ValueType.SCALAR, {"value": qty.value, "unit": "pct"}
                        )
                elif pid == 14:  # Voltage - Rated
                    qty = parse_quantity(val_text)
                    _add_claim(
                        "voltage_rated_v", ValueType.SCALAR, {"value": qty.value, "unit": "V"}
                    )
                elif pid == 17:  # Temperature Coefficient / Dielectric
                    _add_claim("dielectric", ValueType.ENUM, {"value": val_text})
                elif pid == 606:  # FET Type
                    low = val_text.lower()
                    pol = "N" if "n-channel" in low else ("P" if "p-channel" in low else val_text)
                    _add_claim("polarity", ValueType.ENUM, {"value": pol})
                elif pid == 2068:  # Drain to Source Voltage (Vdss)
                    qty = parse_quantity(val_text)
                    _add_claim("v_ds_max_v", ValueType.SCALAR, {"value": qty.value, "unit": "V"})
                elif pid == 608:  # Current - Continuous Drain (Id) @ 25°C
                    ratings = _parse_dual_rating(val_text, "current")
                    if ratings:
                        for rating_val, cond in ratings:
                            _add_claim(
                                "i_d_cont_a",
                                ValueType.SCALAR,
                                {"value": rating_val, "unit": "A"},
                                conditions_json=cond,
                            )
                    else:
                        warnings.append(f"MALFORMED_PARAMETER_VALUE: Id {val_text!r}")
                elif pid == 612:  # Rds On (Max) @ Id, Vgs
                    parsed_rds = _parse_rds_on_param(val_text)
                    if parsed_rds is not None:
                        rds_val, cond = parsed_rds
                        _add_claim(
                            "rds_on_ohm",
                            ValueType.SCALAR,
                            {"value": rds_val, "unit": "ohm"},
                            conditions_json=cond,
                        )
                    else:
                        warnings.append(
                            f"MALFORMED_PARAMETER_VALUE: Rds On (Max) {val_text!r}"
                        )
                elif pid == 1236:  # Vgs(th) (Max) @ Id
                    parsed_vth = _parse_coupled_param(
                        val_text, expected_dim="voltage", cond_key="id_a", cond_dim="current"
                    )
                    if parsed_vth is not None:
                        vth_val, cond = parsed_vth
                        _add_claim(
                            "v_gs_th_v",
                            ValueType.SCALAR,
                            {"value": vth_val, "unit": "V"},
                            conditions_json=cond,
                        )
                    else:
                        warnings.append(f"MALFORMED_PARAMETER_VALUE: Vgs(th) {val_text!r}")
                elif pid == 2262:  # Gate Charge (Qg) (Max) @ Vgs
                    parsed_qg = _parse_coupled_param(
                        val_text, expected_dim="charge", cond_key="vgs_v", cond_dim="voltage"
                    )
                    if parsed_qg is not None:
                        qg_val, cond = parsed_qg
                        _add_claim(
                            "q_g_c",
                            ValueType.SCALAR,
                            {"value": qg_val, "unit": "C"},
                            conditions_json=cond,
                        )
                    else:
                        warnings.append(f"MALFORMED_PARAMETER_VALUE: Qg {val_text!r}")
                elif pid == 1994:  # Vgs (Max)
                    cleaned_vgs = val_text.lstrip("±+-").strip()
                    qty = parse_quantity(cleaned_vgs)
                    _add_claim("v_gs_max_v", ValueType.SCALAR, {"value": qty.value, "unit": "V"})
                elif pid == 2263:  # Input Capacitance (Ciss) (Max) @ Vds
                    parsed_ciss = _parse_coupled_param(
                        val_text,
                        expected_dim="capacitance",
                        cond_key="vds_v",
                        cond_dim="voltage",
                    )
                    if parsed_ciss is not None:
                        ciss_val, cond = parsed_ciss
                        _add_claim(
                            "c_iss_f",
                            ValueType.SCALAR,
                            {"value": ciss_val, "unit": "F"},
                            conditions_json=cond,
                        )
                    else:
                        warnings.append(f"MALFORMED_PARAMETER_VALUE: Ciss {val_text!r}")
                elif pid == 1174:  # Power Dissipation (Max)
                    ratings = _parse_dual_rating(val_text, "power")
                    for rating_val, cond in ratings:
                        _add_claim(
                            "power_w",
                            ValueType.SCALAR,
                            {"value": rating_val, "unit": "W"},
                            conditions_json=cond,
                        )
                elif pid == 1098:  # Topology
                    _add_claim("topology", ValueType.ENUM, {"value": val_text.lower()})
                elif pid == 87:  # Number of Outputs
                    if val_text.isdigit():
                        _add_claim(
                            "rail_count", ValueType.SCALAR, {"value": int(val_text), "unit": ""}
                        )
                elif pid == 1471:  # Voltage - Input (Min)
                    qty = parse_quantity(val_text)
                    _add_claim("v_in_min_v", ValueType.SCALAR, {"value": qty.value, "unit": "V"})
                elif pid == 573:  # Voltage - Input (Max)
                    qty = parse_quantity(val_text)
                    _add_claim("v_in_max_v", ValueType.SCALAR, {"value": qty.value, "unit": "V"})
                elif pid == 1779:  # Voltage - Output (Min/Fixed)
                    qty = parse_quantity(val_text)
                    _add_claim("v_out_min_v", ValueType.SCALAR, {"value": qty.value, "unit": "V"})
                elif pid == 1429:  # Voltage - Output (Max)
                    qty = parse_quantity(val_text)
                    _add_claim("v_out_max_v", ValueType.SCALAR, {"value": qty.value, "unit": "V"})
                elif pid == 129:  # Current - Output
                    qty = parse_quantity(val_text)
                    _add_claim("i_out_max_a", ValueType.SCALAR, {"value": qty.value, "unit": "A"})
                elif pid == 384:  # Frequency - Switching
                    qty = parse_quantity(val_text)
                    _add_claim("f_sw_hz", ValueType.SCALAR, {"value": qty.value, "unit": "Hz"})
            except UnitParseError:
                pname = str(param.get("ParameterText") or pid)
                warnings.append(f"MALFORMED_PARAMETER_VALUE: {pname} {val_text!r}")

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
            reach_status=reach_status,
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

        # Persist to local KB without clobbering existing higher-trust claims.
        persisted_part = self.db.upsert_part(part)
        offers = self._normalize_offers(
            product, persisted_part.part_id, currency=currency, fetched_at=fetched_at
        )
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
            raw_payload=sanitize_digikey_payload(dict(product)) if raw else None,
        )

    def _persist_claim_idempotent(self, claim: SpecClaim) -> SpecClaim:
        """Insert a distributor SpecClaim while avoiding duplicate identical rows.

        Never overwrites higher-trust claims; any disagreement with an existing claim
        (e.g. DATASHEET_VERIFIED) is preserved and flagged via ``Database.insert_claim``.
        """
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

    def _parse_filter_options(self, raw_filter_options: Any) -> dict[str, Any] | None:
        """Parse FilterOptions.ParametricFilters using ValueName and exact ValueId."""
        if not isinstance(raw_filter_options, Mapping):
            return None
        raw_pfs = raw_filter_options.get("ParametricFilters")
        if not isinstance(raw_pfs, list):
            return None
        parsed_pfs: list[dict[str, Any]] = []
        for pf in raw_pfs:
            if not isinstance(pf, Mapping):
                continue
            raw_values = pf.get("FilterValues") or pf.get("SampleValues") or []
            values: list[dict[str, Any]] = []
            if isinstance(raw_values, list):
                for v in raw_values:
                    if not isinstance(v, Mapping):
                        continue
                    vid = str(v.get("ValueId") or "")
                    vname = str(v.get("ValueName") or "")
                    if vid == "1" or vname == "-":
                        continue
                    values.append(
                        {
                            "value_id": vid,
                            "value_name": vname,
                            "product_count": int(v.get("ProductCount") or 0),
                        }
                    )
            parsed_pfs.append(
                {
                    "parameter_id": pf.get("ParameterId"),
                    "parameter_name": pf.get("ParameterName"),
                    "parameter_type": pf.get("ParameterType"),
                    "values": values,
                }
            )
        return {"parametric_filters": parsed_pfs}

    def search(self, request: SearchRequest) -> SearchResult:
        """Execute ``POST /products/v4/search/keyword`` with FilterOptionsRequest support."""
        cat_id = request.category_id or self.resolve_category_id(request.category)
        filter_opts: dict[str, Any] = {
            "MarketPlaceFilter": (
                "ExcludeMarketPlace" if request.exclude_marketplace else "NoFilter"
            ),
        }
        if request.in_stock_only:
            filter_opts["MinimumQuantityAvailable"] = 1

        if request.parameter_filters:
            if cat_id is None:
                raise UpstreamError(
                    DIGIKEY_PROVIDER,
                    "ParameterFilterRequest requires a resolved DigiKey category_id.",
                )
            filter_opts["ParameterFilterRequest"] = {
                "CategoryFilter": {"Id": str(cat_id)},
                "ParameterFilters": [
                    {
                        "ParameterId": pf.parameter_id,
                        # Preserve literal Unicode µ in UnitOfMeasure ValueIds (S1 §7 #12)!
                        "FilterValues": [{"Id": val} for val in pf.filter_values],
                    }
                    for pf in request.parameter_filters
                ],
            }
        elif cat_id is not None:
            filter_opts["CategoryFilter"] = [{"Id": str(cat_id)}]

        offset = (
            int(request.cursor)
            if (request.cursor and request.cursor.isdigit())
            else request.offset
        )
        body: dict[str, Any] = {
            "Keywords": request.query,
            "Limit": request.limit,
            "Offset": offset,
            "FilterOptionsRequest": filter_opts,
        }

        resp, quota, warnings = self._api_request("POST", DIGIKEY_KEYWORD_PATH, json_body=body)
        if resp.status_code >= 400:
            raise UpstreamError(
                DIGIKEY_PROVIDER,
                f"DigiKey keyword search returned HTTP {resp.status_code}.",
                status_code=resp.status_code,
            )

        payload = sanitize_digikey_payload(self._decode_json(resp, context="keyword search"))
        locale_used = payload.get("SearchLocaleUsed")
        currency = (
            str(locale_used.get("Currency") or self.locale_currency)
            if isinstance(locale_used, Mapping)
            else self.locale_currency
        )
        fetched_at = self._now()

        # ExactMatches may be omitted entirely in v4 responses (S1 §7 #8).
        exact_matches = payload.get("ExactMatches") or []
        products = payload.get("Products") or []
        combined: list[Mapping[str, Any]] = [
            p for p in [*exact_matches, *products] if isinstance(p, Mapping)
        ]

        seen_keys: set[tuple[str, str]] = set()
        candidates: list[PartCandidate] = []
        for prod in combined:
            cand = self._normalize_product(
                prod, currency=currency, fetched_at=fetched_at, raw=request.raw
            )
            dedup_key = (cand.part.manufacturer_norm, cand.part.mpn_norm)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            candidates.append(cand)
            warnings.extend(cand.warnings)

        total_count = int(payload.get("ProductsCount") or len(candidates))
        next_offset = offset + len(products)
        next_cursor = str(next_offset) if (products and next_offset < total_count) else None

        parsed_filter_options = self._parse_filter_options(payload.get("FilterOptions"))
        is_unfiltered_category_query = (
            not request.query.strip()
            and not request.parameter_filters
            and not request.in_stock_only
        )
        if (
            parsed_filter_options is not None
            and cat_id is not None
            and is_unfiltered_category_query
        ):
            self.budgeter.set_taxonomy_cache(
                DIGIKEY_PROVIDER,
                f"filter_options:{cat_id}",
                parsed_filter_options,
            )

        return SearchResult(
            provider=DIGIKEY_PROVIDER,
            candidates=candidates,
            total_count=total_count,
            next_cursor=next_cursor,
            quota=quota,
            warnings=list(dict.fromkeys(warnings)),
            # Track applied filters client-side (AppliedParametricFiltersDto is often [], S1 §7 #7).
            applied_filters=list(request.parameter_filters),
            filter_options=parsed_filter_options,
            raw_payload=payload if request.raw else None,
        )

    def build_parameter_filters(
        self,
        category: str | None,
        constraints: Sequence[Any],
    ) -> list[ParameterFilter]:
        """Map unconditional ``--where`` constraints to cached DigiKey ``ParameterFilter``s.

        Reads cached ``filter_options:{cat_id}`` with 0 live API calls, preserves exact
        literal Unicode ``µ`` ``value_id`` strings, caps matching IDs at 20 per parameter,
        and skips unmapped or conditional constraints for client-side 3-valued evaluation.
        """
        cat_id = self.resolve_category_id(category)
        if cat_id is None or not constraints:
            return []
        cached, _stale = self.budgeter.get_taxonomy_cache(
            DIGIKEY_PROVIDER, f"filter_options:{cat_id}"
        )
        if not isinstance(cached, Mapping):
            return []
        pfs = cached.get("parametric_filters")
        if not isinstance(pfs, list):
            return []

        values_by_pid: dict[int, list[Mapping[str, Any]]] = {}
        for pf in pfs:
            if not isinstance(pf, Mapping):
                continue
            pid_raw = pf.get("parameter_id")
            raw_vals = pf.get("values")
            if isinstance(pid_raw, int) and isinstance(raw_vals, list):
                values_by_pid[pid_raw] = [v for v in raw_vals if isinstance(v, Mapping)]

        matched_by_pid: dict[int, list[str]] = {}
        for constraint in constraints:
            attr_key = str(getattr(constraint, "attr_key", "")).strip().lower()
            conds = getattr(constraint, "conditions", None)
            if conds:
                continue
            mapping = _EPF_ATTR_TO_DIGIKEY_PARAM_ID.get(attr_key)
            if mapping is None:
                continue
            pid, kind = mapping
            options = values_by_pid.get(pid)
            if not options:
                continue

            op = str(getattr(constraint, "operator", ""))
            target_num = getattr(constraint, "target_num", None)
            target_str = getattr(constraint, "target_str", None)
            selected: list[str] = []

            for opt in options:
                vid = str(opt.get("value_id") or "")
                vname = str(opt.get("value_name") or "").strip()
                if not vid or vid == "1" or not vname or vname == "-":
                    continue
                is_match = False
                if kind == "numeric" and target_num is not None:
                    raw_num = vname
                    if attr_key == "tolerance_pct":
                        raw_num = raw_num.lstrip("±+- ").rstrip("%").strip()
                    try:
                        opt_qty = parse_quantity(raw_num)
                    except UnitParseError:
                        continue
                    tol = max(1e-15, 1e-9 * max(abs(opt_qty.value), abs(float(target_num))))
                    if op == "<=":
                        is_match = opt_qty.value <= float(target_num) + tol
                    elif op == ">=":
                        is_match = opt_qty.value >= float(target_num) - tol
                    elif op == "<":
                        is_match = opt_qty.value < float(target_num) - tol
                    elif op == ">":
                        is_match = opt_qty.value > float(target_num) + tol
                    elif op == "==":
                        is_match = abs(opt_qty.value - float(target_num)) <= tol
                    elif op == "!=":
                        is_match = abs(opt_qty.value - float(target_num)) > tol
                elif kind == "enum" and target_str is not None:
                    val_low = vname.lower()
                    tgt_low = str(target_str).strip().lower()
                    if op == "==":
                        is_match = val_low == tgt_low
                    elif op == "!=":
                        is_match = val_low != tgt_low
                elif kind == "package" and target_str is not None:
                    tgt_norm = str(target_str).strip().lower().replace("_", " ")
                    val_norm = vname.lower()
                    token = tgt_norm.split()[0] if tgt_norm else ""
                    present = bool(token) and (tgt_norm in val_norm or token in val_norm)
                    if op == "==":
                        is_match = present
                    elif op == "!=":
                        is_match = not present
                if is_match and vid not in selected:
                    selected.append(vid)

            if not selected or len(selected) > _MAX_PUSHDOWN_FILTER_VALUES:
                continue
            existing = matched_by_pid.get(pid)
            if existing is None:
                matched_by_pid[pid] = selected
            else:
                intersected = [v for v in existing if v in set(selected)]
                if intersected:
                    matched_by_pid[pid] = intersected

        return [
            ParameterFilter(parameter_id=pid, filter_values=vals)
            for pid, vals in sorted(matched_by_pid.items())
        ]

    def get_part(self, mpn_or_sku: str, *, raw: bool = False) -> PartDetailsResult:
        """Fetch ``GET /products/v4/search/{productNumber}/productdetails``."""
        ident = mpn_or_sku.strip()
        if not ident:
            raise PartNotFoundError(DIGIKEY_PROVIDER, ident, detail="Empty identifier.")
        neg_key = f"part:{normalize_mpn(ident)}"
        cached_miss = self.budgeter.is_negative_cached(DIGIKEY_PROVIDER, neg_key)
        if cached_miss is not None:
            raise PartNotFoundError(
                DIGIKEY_PROVIDER,
                ident,
                detail=f"Cached miss ({cached_miss})",
                hint="Provide an exact orderable MPN or DigiKey Product Number (DKPN).",
                from_negative_cache=True,
            )

        path = DIGIKEY_PRODUCT_DETAILS_PATH.format(product_number=quote(ident, safe=""))
        resp, quota, warnings = self._api_request("GET", path)

        if resp.status_code == 404:
            detail = self._extract_error_detail(resp)
            self.budgeter.record_negative_cache(DIGIKEY_PROVIDER, neg_key, detail or "404")
            raise PartNotFoundError(
                DIGIKEY_PROVIDER,
                ident,
                detail=detail,
                hint="Provide an exact orderable MPN or DigiKey Product Number (DKPN).",
            )
        if resp.status_code >= 400:
            raise UpstreamError(
                DIGIKEY_PROVIDER,
                f"DigiKey productdetails returned HTTP {resp.status_code}.",
                status_code=resp.status_code,
            )

        # FU-001: immediately strip AccountIdUsed, CustomerIdUsed, and MyPricing!
        sanitized = sanitize_digikey_payload(self._decode_json(resp, context="productdetails"))
        product = sanitized.get("Product")
        if not isinstance(product, Mapping):
            raise UpstreamError(
                DIGIKEY_PROVIDER,
                "DigiKey productdetails response missing Product payload.",
                status_code=resp.status_code,
            )

        locale_used = sanitized.get("SearchLocaleUsed")
        currency = (
            str(locale_used.get("Currency") or self.locale_currency)
            if isinstance(locale_used, Mapping)
            else self.locale_currency
        )
        candidate = self._normalize_product(
            product, currency=currency, fetched_at=self._now(), raw=raw
        )

        return PartDetailsResult(
            provider=DIGIKEY_PROVIDER,
            part=candidate.part,
            offers=candidate.offers,
            claims=candidate.claims,
            quota=quota,
            warnings=list(dict.fromkeys([*warnings, *candidate.warnings])),
            raw_payload=sanitized if raw else None,
        )

    def get_pricing_stock(self, skus: Sequence[str]) -> PricingStockResult:
        """Refresh commercial offers for one or more DigiKey SKUs / MPNs."""
        offers: list[DistributorOffer] = []
        missing: list[str] = []
        warnings: list[str] = []
        latest_quota: QuotaEntry | None = None
        seen_skus: set[str] = set()

        for sku in skus:
            cleaned = sku.strip()
            if not cleaned or cleaned in seen_skus:
                continue
            seen_skus.add(cleaned)
            try:
                details = self.get_part(cleaned)
            except PartNotFoundError:
                missing.append(cleaned)
                continue
            latest_quota = details.quota
            warnings.extend(details.warnings)
            offers.extend(details.offers)

        return PricingStockResult(
            provider=DIGIKEY_PROVIDER,
            offers=offers,
            missing_skus=missing,
            quota=latest_quota or self.rate_limit_status(),
            warnings=list(dict.fromkeys(warnings)),
        )

    def get_substitutions(self, mpn_or_sku: str) -> SubstitutionResult:
        """Fetch GET /products/v4/search/{productNumber}/substitutions with dedup & 404 cache."""
        ident = mpn_or_sku.strip()
        if not ident:
            raise PartNotFoundError(DIGIKEY_PROVIDER, ident, detail="Empty identifier.")
        neg_key = f"sub:{normalize_mpn(ident)}"
        cached_miss = self.budgeter.is_negative_cached(DIGIKEY_PROVIDER, neg_key)
        if cached_miss is not None:
            raise PartNotFoundError(
                DIGIKEY_PROVIDER,
                ident,
                detail=f"Cached substitution miss ({cached_miss})",
                hint=(
                    "DigiKey /substitutions rejects base or ambiguous MPNs; "
                    "pass an exact orderable MPN or DigiKey Product Number (DKPN)."
                ),
                from_negative_cache=True,
            )

        path = DIGIKEY_SUBSTITUTIONS_PATH.format(product_number=quote(ident, safe=""))
        resp, quota, warnings = self._api_request("GET", path)

        if resp.status_code == 404:
            detail = self._extract_error_detail(resp)
            self.budgeter.record_negative_cache(DIGIKEY_PROVIDER, neg_key, detail or "404")
            raise PartNotFoundError(
                DIGIKEY_PROVIDER,
                ident,
                detail=detail,
                hint=(
                    "DigiKey /substitutions rejects base or ambiguous MPNs; "
                    "pass an exact orderable MPN or DigiKey Product Number (DKPN)."
                ),
            )
        if resp.status_code >= 400:
            raise UpstreamError(
                DIGIKEY_PROVIDER,
                f"DigiKey substitutions returned HTTP {resp.status_code}.",
                status_code=resp.status_code,
            )

        payload = sanitize_digikey_payload(self._decode_json(resp, context="substitutions"))
        locale_used = payload.get("SearchLocaleUsed")
        currency = (
            str(locale_used.get("Currency") or self.locale_currency)
            if isinstance(locale_used, Mapping)
            else self.locale_currency
        )
        raw_subs = payload.get("ProductSubstitutes") or []
        total_raw = int(payload.get("ProductSubstitutesCount") or len(raw_subs))

        deduped: dict[tuple[str, str], SubstituteCandidate] = {}
        for item in raw_subs:
            if not isinstance(item, Mapping):
                continue
            mfr_obj = item.get("Manufacturer")
            mfr_display = (
                str(mfr_obj.get("Name") or "Unknown").strip()
                if isinstance(mfr_obj, Mapping)
                else "Unknown"
            )
            mfr_norm = canonicalize_manufacturer(mfr_display)
            mpn_display = str(item.get("ManufacturerProductNumber") or "").strip()
            if not mpn_display:
                continue
            mpn_norm = normalize_mpn(mpn_display)
            dkpn = str(item.get("DigiKeyProductNumber") or "").strip()

            # UnitPrice in /substitutions is a string ("1.17") — parse via Decimal (S1 §5).
            unit_price = _parse_decimal(item.get("UnitPrice"))

            # QuantityAvailable is omitted on TR/DKR rows (S1 §7 #5).
            qty_raw = item.get("QuantityAvailable")
            qty_avail = int(qty_raw) if isinstance(qty_raw, (int, float)) and qty_raw >= 0 else None

            raw_url = str(item.get("ProductUrl") or "").strip()
            if raw_url.startswith("/"):
                product_url: str | None = f"https://www.digikey.com{raw_url}"
            else:
                product_url = raw_url or None

            key = (mfr_norm, mpn_norm)
            existing = deduped.get(key)
            if existing is None:
                deduped[key] = SubstituteCandidate(
                    manufacturer_norm=mfr_norm,
                    manufacturer_display=mfr_display,
                    mpn_norm=mpn_norm,
                    mpn_display=mpn_display,
                    substitute_type=str(item.get("SubstituteType") or "").strip() or None,
                    description=str(item.get("Description") or "").strip() or None,
                    unit_price=unit_price,
                    currency=currency,
                    quantity_available=qty_avail,
                    distributor_skus=[dkpn] if dkpn else [],
                    product_url=product_url,
                )
            else:
                skus = list(existing.distributor_skus)
                if dkpn and dkpn not in skus:
                    skus.append(dkpn)
                best_qty = existing.quantity_available
                if qty_avail is not None and (best_qty is None or qty_avail > best_qty):
                    best_qty = qty_avail
                best_price = existing.unit_price
                if unit_price is not None and (best_price is None or unit_price < best_price):
                    best_price = unit_price
                deduped[key] = existing.model_copy(
                    update={
                        "distributor_skus": skus,
                        "quantity_available": best_qty,
                        "unit_price": best_price,
                    }
                )

        return SubstitutionResult(
            provider=DIGIKEY_PROVIDER,
            queried_identifier=ident,
            substitutes=list(deduped.values()),
            total_raw_count=total_raw,
            quota=quota,
            warnings=warnings,
        )

    @staticmethod
    def _decode_json(resp: httpx.Response, *, context: str) -> Any:
        try:
            return resp.json()
        except (ValueError, orjson.JSONDecodeError):
            raise UpstreamError(
                DIGIKEY_PROVIDER,
                f"Malformed JSON in DigiKey {context} response.",
                status_code=resp.status_code,
            ) from None

    @staticmethod
    def _extract_error_detail(resp: httpx.Response) -> str | None:
        try:
            data = DigiKeyAdapter._decode_json(resp, context="error")
            if isinstance(data, Mapping):
                detail = data.get("detail") or data.get("title") or data.get("message")
                if detail:
                    return str(detail)
        except UpstreamError:
            pass
        return None
