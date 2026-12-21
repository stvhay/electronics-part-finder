"""Shared sourcing service helpers for CLI and MCP parity (M6)."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from epf.core.config import ConfigError, EpfConfig, expand_user_path, load_config
from epf.core.db import Database, resolve_epf_home, resolve_project_db_path
from epf.core.models import (
    DistributorOffer,
    EnvelopeMeta,
    ExitCode,
    QuotaEntry,
    SourceTier,
)
from epf.sourcing.arrow import ArrowAdapter
from epf.sourcing.base import (
    MissingCredentialsError,
    PartNotFoundError,
    ProviderAdapter,
    QuotaExhaustedError,
    UpstreamError,
)
from epf.sourcing.digikey import DigiKeyAdapter
from epf.sourcing.farnell import FarnellAdapter
from epf.sourcing.jlcpcb import JlcpcbCatalog
from epf.sourcing.mouser import MouserAdapter
from epf.sourcing.nexar import NexarAdapter
from epf.sourcing.query import (
    LIVE_PROVIDER_SOURCES,
    VALID_SOURCES,
    ConstraintCheckResult,
    ConstraintParseError,
    EvaluatedCandidate,
    OpennessChecker,
    constraint_needs_curves,
    evaluate_part,
    get_part_with_fallback,
    parse_constraint,
    search_parts,
)
from epf.sourcing.quota import WARN_RATE_LIMIT_EXHAUSTED, RateLimitBudgeter

_logger = logging.getLogger(__name__)


@dataclass
class SourcingServiceResult:
    """Structured result returned by sourcing service functions."""

    data: dict[str, Any]
    ok: bool = True
    warnings: list[str] = field(default_factory=list)
    meta: EnvelopeMeta = field(default_factory=EnvelopeMeta)
    exit_code: ExitCode = ExitCode.OK
    evaluated_candidates: list[EvaluatedCandidate] = field(default_factory=list)


def load_sourcing_runtime(
    *,
    project_root: Path | None = None,
) -> tuple[EpfConfig, Path, Path, Path]:
    """Load config and resolve ``(cfg, epf_home, global_db_path, project_db_path)``."""
    cfg = load_config()
    epf_home = expand_user_path(cfg.epf_home if cfg.epf_home is not None else resolve_epf_home())
    eff_root = expand_user_path(project_root).resolve() if project_root is not None else None
    global_db_path = epf_home / "kb.sqlite"
    project_db_path = resolve_project_db_path(eff_root)
    return cfg, epf_home, global_db_path, project_db_path


def project_dict(item: dict[str, Any], fields: Sequence[str] | None) -> dict[str, Any]:
    if not fields:
        return item
    return {k: item[k] for k in fields if k in item}


def summarize_offers(offers: Sequence[DistributorOffer]) -> dict[str, Any]:
    total_stock = sum(o.stock_qty for o in offers)
    best_price: Decimal | None = None
    currency = "USD"
    packaging: list[str] = []
    for offer in offers:
        if offer.packaging_type.value not in packaging:
            packaging.append(offer.packaging_type.value)
        for pb in offer.price_breaks:
            if best_price is None or pb.unit_price < best_price:
                best_price = pb.unit_price
                currency = pb.currency
    return {
        "offer_count": len(offers),
        "total_stock": total_stock,
        "lowest_unit_price": str(best_price) if best_price is not None else None,
        "currency": currency,
        "packaging": packaging,
    }


def _serialize_constraint_result(r: ConstraintCheckResult) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "expression": r.expression,
        "verdict": r.verdict.value,
        "actual_value": r.actual_value,
        "source_tier": r.source_tier.value if r.source_tier else None,
        "has_conflict": r.has_conflict,
    }
    if r.curve_id is not None:
        entry["curve_id"] = r.curve_id
    if r.curve_id is not None or r.extrapolated:
        entry["extrapolated"] = r.extrapolated
    if r.uncertainty_low is not None:
        entry["uncertainty_low"] = r.uncertainty_low
    if r.uncertainty_high is not None:
        entry["uncertainty_high"] = r.uncertainty_high
    return entry


def candidate_to_summary(
    ev: EvaluatedCandidate,
    *,
    fields: Sequence[str] | None = None,
    raw: bool = False,
) -> dict[str, Any]:
    offer_summary = summarize_offers(ev.offers)
    item: dict[str, Any] = {
        "mpn": ev.part.mpn_display,
        "mpn_norm": ev.part.mpn_norm,
        "manufacturer": ev.part.manufacturer_display,
        "manufacturer_norm": ev.part.manufacturer_norm,
        "base_electrical_key": ev.part.base_electrical_key,
        "category": ev.part.category,
        "package_code": ev.part.package_code,
        "lifecycle_status": ev.part.lifecycle_status.value,
        "max_height_m": ev.part.max_height_m,
        "verdict": ev.verdict.value,
        "has_conflict": ev.has_conflict,
        "missing_attrs": ev.missing_attrs,
        "enrich_hints": ev.enrich_hints,
        "stock_qty": offer_summary["total_stock"],
        "lowest_unit_price": offer_summary["lowest_unit_price"],
        "packaging": offer_summary["packaging"],
        "constraints": [_serialize_constraint_result(r) for r in ev.constraint_results],
    }
    if ev.openness_verdict is not None:
        item["openness_verdict"] = ev.openness_verdict.value
        item["openness_reasons"] = ev.openness_reasons
    if raw and ev.raw_payload is not None:
        item["raw_payload"] = ev.raw_payload
    return project_dict(item, fields)


def build_jlcpcb_catalog(epf_home: Path) -> JlcpcbCatalog | None:
    """Open the offline JLCPCB/LCSC catalog strictly read-only if present."""
    catalog_path = epf_home / "catalogs" / "jlcpcb.sqlite"
    if not catalog_path.is_file():
        return None
    return JlcpcbCatalog(catalog_path)


def _safe_close(prov: Any) -> None:
    close_fn = getattr(prov, "close", None)
    if not callable(close_fn):
        return
    try:
        close_fn()
    except Exception as exc:
        _logger.warning(
            "Error closing provider adapter %s: %s",
            type(prov).__name__,
            type(exc).__name__,
        )


def close_providers(providers: Sequence[ProviderAdapter]) -> None:
    for prov in providers:
        _safe_close(prov)


def build_live_providers(
    db: Database,
    cfg: EpfConfig,
    epf_home: Path,
    *,
    source: str,
) -> list[ProviderAdapter]:
    """Build configured live distributor adapters for the requested source."""
    src = source.strip().lower()
    if src in ("local", "jlcpcb", "lcsc"):
        return []

    token_cache = epf_home / ".digikey_token.json"
    nexar_token_cache = epf_home / ".nexar_token.json"
    providers: list[ProviderAdapter] = []

    def _try_digikey(*, required: bool) -> None:
        dk = DigiKeyAdapter(db, config=cfg, token_cache_path=token_cache)
        try:
            dk._resolve_credentials()
        except MissingCredentialsError:
            _safe_close(dk)
            if required:
                raise
            return
        except BaseException:
            _safe_close(dk)
            raise
        providers.append(dk)

    def _try_mouser(*, required: bool) -> None:
        mouser = MouserAdapter(db, config=cfg)
        try:
            mouser._resolve_api_key()
        except MissingCredentialsError:
            _safe_close(mouser)
            if required:
                raise
            return
        except BaseException:
            _safe_close(mouser)
            raise
        providers.append(mouser)

    def _try_arrow(*, required: bool) -> None:
        arrow = ArrowAdapter(db, config=cfg)
        try:
            arrow._resolve_credentials()
        except MissingCredentialsError:
            _safe_close(arrow)
            if required:
                raise
            return
        except BaseException:
            _safe_close(arrow)
            raise
        providers.append(arrow)

    def _try_nexar(*, required: bool) -> None:
        nexar = NexarAdapter(db, config=cfg, token_cache_path=nexar_token_cache)
        try:
            nexar._resolve_credentials()
        except MissingCredentialsError:
            _safe_close(nexar)
            if required:
                raise
            return
        except BaseException:
            _safe_close(nexar)
            raise
        providers.append(nexar)

    def _try_farnell(*, required: bool) -> None:
        farnell = FarnellAdapter(db, config=cfg)
        try:
            farnell._resolve_api_key()
        except MissingCredentialsError:
            _safe_close(farnell)
            if required:
                raise
            return
        except BaseException:
            _safe_close(farnell)
            raise
        providers.append(farnell)

    builders: list[tuple[str, Callable[..., None]]] = [
        ("digikey", _try_digikey),
        ("mouser", _try_mouser),
        ("arrow", _try_arrow),
        ("nexar", _try_nexar),
        ("farnell", _try_farnell),
    ]
    builder_map = dict(builders)

    try:
        if src in LIVE_PROVIDER_SOURCES:
            builder_map[src](required=True)
            for name, fn in builders:
                if name != src:
                    fn(required=False)
        else:
            for _name, fn in builders:
                fn(required=False)
    except BaseException:
        close_providers(providers)
        raise
    return providers


def run_quota_report(
    *,
    provider: str | None = None,
    project_root: Path | None = None,
) -> SourcingServiceResult:
    """Inspect persisted API rate-limit budgets strictly read-only."""
    try:
        _cfg, _epf_home, global_db_path, _project_db_path = load_sourcing_runtime(
            project_root=project_root
        )
    except (ConfigError, RuntimeError) as exc:
        msg = str(exc) if isinstance(exc, ConfigError) else "Unable to expand home directory path"
        return SourcingServiceResult(
            data={"error": msg},
            ok=False,
            warnings=[msg],
            exit_code=ExitCode.CONFIG_ERROR,
        )

    warnings: list[str] = []
    quota_entries: dict[str, QuotaEntry] = {}

    if global_db_path.is_file():
        try:
            with Database(global_db_path, read_only=True) as db:
                budgeter = RateLimitBudgeter(db)
                if provider is not None:
                    pkey = provider.strip().lower()
                    quota_entries[pkey] = budgeter.get_status(pkey)
                else:
                    quota_entries = budgeter.get_all_statuses()
        except sqlite3.DatabaseError as exc:
            msg = f"Database error reading {global_db_path}: {exc}"
            return SourcingServiceResult(
                data={"error": msg},
                ok=False,
                warnings=[msg],
                exit_code=ExitCode.CONFIG_ERROR,
            )
    else:
        warnings.append("Global KB not initialized; run `epf config init`.")

    providers_report: dict[str, dict[str, Any]] = {}
    for pname, entry in sorted(quota_entries.items()):
        ratio = RateLimitBudgeter.usage_ratio(entry)
        usage_pct = round(ratio * 100.0, 1) if ratio is not None else None
        if (entry.remaining_day is not None and entry.remaining_day <= 0) or (
            ratio is not None and ratio >= 0.95
        ):
            status = "exhausted"
            warnings.append(f"{WARN_RATE_LIMIT_EXHAUSTED}: {pname}")
        elif ratio is not None and ratio >= 0.80:
            status = "warning"
        else:
            status = "ok"
        providers_report[pname] = {
            "remaining_day": entry.remaining_day,
            "limit_day": entry.limit_day,
            "remaining_minute": entry.remaining_minute,
            "limit_minute": entry.limit_minute,
            "usage_pct": usage_pct,
            "reset_at": entry.reset_at.isoformat() if entry.reset_at else None,
            "status": status,
        }

    return SourcingServiceResult(
        data={
            "providers": providers_report,
            "warn_threshold_pct": 80.0,
            "hard_stop_threshold_pct": 95.0,
        },
        ok=True,
        warnings=list(dict.fromkeys(warnings)),
        meta=EnvelopeMeta(cache_hit=True, quota=quota_entries),
        exit_code=ExitCode.OK,
    )


LiveProvidersBuilder = Callable[[Database, EpfConfig, Path, str], list[ProviderAdapter]]


def run_search_service(
    *,
    query: str = "",
    category: str | None = None,
    where: Sequence[str] | None = None,
    strict: bool = False,
    include_unknown: bool = False,
    include_failed: bool = False,
    min_trust: SourceTier | None = None,
    openness_policy: str | None = None,
    openness_checker: OpennessChecker | None = None,
    source: str = "auto",
    in_stock: bool = False,
    pcba_basic: bool = False,
    sort: str | None = None,
    limit: int = 20,
    fields: Sequence[str] | None = None,
    raw: bool = False,
    project_root: Path | None = None,
    live_providers_builder: LiveProvidersBuilder | None = None,
) -> SourcingServiceResult:
    """Shared search workflow powering both ``epf search`` and MCP ``parts_search``."""
    src_norm = source.strip().lower()
    if src_norm not in VALID_SOURCES:
        msg = (
            f"Invalid --source {source!r}; expected one of: "
            "auto, local, jlcpcb, lcsc, digikey, mouser, arrow, nexar, farnell."
        )
        return SourcingServiceResult(
            data={"error": msg}, ok=False, warnings=[msg], exit_code=ExitCode.USAGE_ERROR
        )
    if not (1 <= limit <= 100):
        msg = f"Invalid limit {limit}; must be between 1 and 100."
        return SourcingServiceResult(
            data={"error": msg}, ok=False, warnings=[msg], exit_code=ExitCode.USAGE_ERROR
        )

    try:
        cfg, epf_home, global_db_path, project_db_path = load_sourcing_runtime(
            project_root=project_root
        )
    except (ConfigError, RuntimeError) as exc:
        msg = str(exc) if isinstance(exc, ConfigError) else "Unable to expand home directory path"
        return SourcingServiceResult(
            data={"error": msg}, ok=False, warnings=[msg], exit_code=ExitCode.CONFIG_ERROR
        )

    where_list = list(where) if where else []
    try:
        with Database(global_db_path) as global_db:
            global_db.migrate()
            project_db: Database | None = None
            providers: list[ProviderAdapter] = []
            jlcpcb_cat: JlcpcbCatalog | None = None
            try:
                if project_db_path.is_file():
                    project_db = Database(project_db_path, read_only=True)
                jlcpcb_cat = build_jlcpcb_catalog(epf_home)
                build_fn = live_providers_builder or (
                    lambda db, c, h, s: build_live_providers(db, c, h, source=s)
                )
                resp = search_parts(
                    global_db,
                    project_db=project_db,
                    providers=None,
                    provider_factory=lambda: build_fn(global_db, cfg, epf_home, src_norm),
                    jlcpcb_catalog=jlcpcb_cat,
                    query=query,
                    category=category,
                    where=where_list,
                    strict=strict,
                    include_unknown=include_unknown,
                    include_failed=include_failed,
                    min_trust=min_trust,
                    openness_policy=openness_policy,
                    openness_checker=openness_checker,
                    source=src_norm,
                    in_stock=in_stock,
                    pcba_basic=pcba_basic,
                    sort=sort,
                    limit=limit,
                    raw=raw,
                )
            finally:
                close_providers(providers)
                if jlcpcb_cat is not None:
                    jlcpcb_cat.close()
                if project_db is not None:
                    project_db.close()
    except ConstraintParseError as exc:
        return SourcingServiceResult(
            data={"error": str(exc)}, ok=False, warnings=[str(exc)], exit_code=ExitCode.USAGE_ERROR
        )
    except MissingCredentialsError as exc:
        return SourcingServiceResult(
            data={"error": str(exc)}, ok=False, warnings=[str(exc)], exit_code=ExitCode.CONFIG_ERROR
        )
    except QuotaExhaustedError as exc:
        quota_meta = {exc.provider: exc.quota} if exc.quota is not None else {}
        return SourcingServiceResult(
            data={"error": str(exc), "results": []},
            ok=False,
            warnings=[WARN_RATE_LIMIT_EXHAUSTED],
            meta=EnvelopeMeta(degraded=True, quota=quota_meta),
            exit_code=ExitCode.UPSTREAM_ERROR,
        )
    except UpstreamError as exc:
        return SourcingServiceResult(
            data={"error": str(exc), "results": []},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(degraded=True),
            exit_code=ExitCode.UPSTREAM_ERROR,
        )
    except sqlite3.DatabaseError as exc:
        msg = f"Database error: {exc}"
        return SourcingServiceResult(
            data={"error": msg}, ok=False, warnings=[msg], exit_code=ExitCode.CONFIG_ERROR
        )

    items = [candidate_to_summary(ev, fields=fields, raw=raw) for ev in resp.candidates]
    gate_failed = strict and resp.passed_count == 0
    exit_code = ExitCode.GATE_FAIL if gate_failed else ExitCode.OK
    warnings = list(resp.warnings)
    if gate_failed:
        warnings.append(
            f"STRICT_GATE_FAIL: 0 candidates passed ({resp.unknown_count} unknown, "
            f"{resp.failed_count} failed)."
        )

    return SourcingServiceResult(
        data={
            "query": query,
            "count": len(items),
            "total_evaluated": resp.total_evaluated,
            "passed_count": resp.passed_count,
            "unknown_count": resp.unknown_count,
            "failed_count": resp.failed_count,
            "results": items,
        },
        ok=not gate_failed,
        warnings=warnings,
        meta=EnvelopeMeta(
            cache_hit=resp.cache_hit,
            stale=resp.stale,
            degraded=resp.degraded,
            quota=resp.quota,
        ),
        exit_code=exit_code,
        evaluated_candidates=list(resp.candidates),
    )


def run_part_get_service(
    mpn: str,
    *,
    source: str = "auto",
    fields: Sequence[str] | None = None,
    raw: bool = False,
    project_root: Path | None = None,
    live_providers_builder: LiveProvidersBuilder | None = None,
) -> SourcingServiceResult:
    """Shared part lookup workflow powering ``epf part get`` and MCP ``part_get``."""
    src_norm = source.strip().lower()
    if src_norm not in VALID_SOURCES:
        msg = (
            f"Invalid --source {source!r}; expected one of: "
            "auto, local, jlcpcb, lcsc, digikey, mouser, arrow, nexar, farnell."
        )
        return SourcingServiceResult(
            data={"error": msg}, ok=False, warnings=[msg], exit_code=ExitCode.USAGE_ERROR
        )

    try:
        cfg, epf_home, global_db_path, project_db_path = load_sourcing_runtime(
            project_root=project_root
        )
    except (ConfigError, RuntimeError) as exc:
        msg = str(exc) if isinstance(exc, ConfigError) else "Unable to expand home directory path"
        return SourcingServiceResult(
            data={"error": msg}, ok=False, warnings=[msg], exit_code=ExitCode.CONFIG_ERROR
        )

    try:
        with Database(global_db_path) as global_db:
            global_db.migrate()
            project_db: Database | None = None
            providers: list[ProviderAdapter] = []
            jlcpcb_cat: JlcpcbCatalog | None = None
            try:
                if project_db_path.is_file():
                    project_db = Database(project_db_path, read_only=True)
                jlcpcb_cat = build_jlcpcb_catalog(epf_home)
                build_fn = live_providers_builder or (
                    lambda db, c, h, s: build_live_providers(db, c, h, source=s)
                )
                resp = get_part_with_fallback(
                    global_db,
                    mpn,
                    project_db=project_db,
                    providers=None,
                    provider_factory=lambda: build_fn(global_db, cfg, epf_home, src_norm),
                    jlcpcb_catalog=jlcpcb_cat,
                    source=src_norm,
                    raw=raw,
                )
            finally:
                close_providers(providers)
                if jlcpcb_cat is not None:
                    jlcpcb_cat.close()
                if project_db is not None:
                    project_db.close()
    except MissingCredentialsError as exc:
        return SourcingServiceResult(
            data={"error": str(exc)}, ok=False, warnings=[str(exc)], exit_code=ExitCode.CONFIG_ERROR
        )
    except QuotaExhaustedError as exc:
        quota_meta = {exc.provider: exc.quota} if exc.quota is not None else {}
        return SourcingServiceResult(
            data={"error": str(exc)},
            ok=False,
            warnings=[WARN_RATE_LIMIT_EXHAUSTED],
            meta=EnvelopeMeta(degraded=True, quota=quota_meta),
            exit_code=ExitCode.UPSTREAM_ERROR,
        )
    except PartNotFoundError as exc:
        return SourcingServiceResult(
            data={"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(degraded=False),
            exit_code=ExitCode.USAGE_ERROR,
        )
    except UpstreamError as exc:
        return SourcingServiceResult(
            data={"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(degraded=True),
            exit_code=ExitCode.UPSTREAM_ERROR,
        )
    except sqlite3.DatabaseError as exc:
        msg = f"Database error: {exc}"
        return SourcingServiceResult(
            data={"error": msg}, ok=False, warnings=[msg], exit_code=ExitCode.CONFIG_ERROR
        )

    data: dict[str, Any] = {
        "part": resp.part.model_dump(mode="json"),
        "offers": [o.model_dump(mode="json") for o in resp.offers],
        "claims": [
            {
                "claim_id": c.claim_id,
                "attr_key": c.attr_key,
                "value_type": c.value_type.value,
                "value": c.value_json,
                "conditions": c.conditions_json,
                "source_tier": c.source_tier.value,
                "verification_status": c.verification_status.value,
                "has_conflict": c.has_conflict,
            }
            for c in resp.claims
        ],
        "conflicts": resp.conflicts,
    }
    if raw and resp.raw_payload is not None:
        data["raw_payload"] = resp.raw_payload
    projected = project_dict(data, fields)

    return SourcingServiceResult(
        data=projected,
        ok=True,
        warnings=resp.warnings,
        meta=EnvelopeMeta(
            cache_hit=resp.cache_hit,
            stale=resp.stale,
            degraded=resp.degraded,
            quota=resp.quota,
        ),
        exit_code=ExitCode.OK,
    )


def run_part_compare_service(
    mpns: Sequence[str],
    *,
    where: Sequence[str] | None = None,
    min_trust: SourceTier | None = None,
    source: str = "auto",
    project_root: Path | None = None,
    live_providers_builder: LiveProvidersBuilder | None = None,
) -> SourcingServiceResult:
    """Shared side-by-side comparison workflow for ``epf part compare`` and MCP."""
    if len(mpns) < 2:
        msg = "part compare requires at least 2 MPNs."
        return SourcingServiceResult(
            data={"error": msg}, ok=False, warnings=[msg], exit_code=ExitCode.USAGE_ERROR
        )

    src_norm = source.strip().lower()
    if src_norm not in VALID_SOURCES:
        msg = (
            f"Invalid --source {source!r}; expected one of: "
            "auto, local, jlcpcb, lcsc, digikey, mouser, arrow, nexar, farnell."
        )
        return SourcingServiceResult(
            data={"error": msg}, ok=False, warnings=[msg], exit_code=ExitCode.USAGE_ERROR
        )

    try:
        parsed_constraints = [parse_constraint(expr) for expr in (where or [])]
    except ConstraintParseError as exc:
        return SourcingServiceResult(
            data={"error": str(exc)}, ok=False, warnings=[str(exc)], exit_code=ExitCode.USAGE_ERROR
        )

    try:
        cfg, epf_home, global_db_path, project_db_path = load_sourcing_runtime(
            project_root=project_root
        )
    except (ConfigError, RuntimeError) as exc:
        msg = str(exc) if isinstance(exc, ConfigError) else "Unable to expand home directory path"
        return SourcingServiceResult(
            data={"error": msg}, ok=False, warnings=[msg], exit_code=ExitCode.CONFIG_ERROR
        )

    compared_parts: list[dict[str, Any]] = []
    attr_matrix: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    cache_hit = True
    stale = False
    degraded = False
    quota_map: dict[str, QuotaEntry] = {}

    try:
        with Database(global_db_path) as global_db:
            global_db.migrate()
            project_db: Database | None = None
            providers: list[ProviderAdapter] = []
            jlcpcb_cat: JlcpcbCatalog | None = None
            try:
                if project_db_path.is_file():
                    project_db = Database(project_db_path, read_only=True)
                jlcpcb_cat = build_jlcpcb_catalog(epf_home)
                build_fn = live_providers_builder or (
                    lambda db, c, h, s: build_live_providers(db, c, h, source=s)
                )

                def _lazy_compare_providers() -> list[ProviderAdapter]:
                    if not providers:
                        providers.extend(build_fn(global_db, cfg, epf_home, src_norm))
                    return providers

                needs_curves = constraint_needs_curves(parsed_constraints)

                for mpn in mpns:
                    res = get_part_with_fallback(
                        global_db,
                        mpn,
                        project_db=project_db,
                        providers=None,
                        provider_factory=_lazy_compare_providers,
                        close_factory_providers=False,
                        jlcpcb_catalog=jlcpcb_cat,
                        source=src_norm,
                    )
                    cache_hit = cache_hit and res.cache_hit
                    stale = stale or res.stale
                    degraded = degraded or res.degraded
                    warnings.extend(res.warnings)
                    quota_map.update(res.quota)

                    part_curves: list[Any] = []
                    if needs_curves:
                        from epf.silicon_truth.curves import list_curves

                        part_curves = list_curves(
                            global_db,
                            res.part.base_electrical_key,
                            project_db=project_db,
                            package_code=res.part.package_code,
                        )
                    ev = evaluate_part(
                        res.part,
                        res.claims,
                        parsed_constraints,
                        offers=res.offers,
                        curves=part_curves,
                        min_trust=min_trust,
                    )
                    compared_parts.append(candidate_to_summary(ev))

                    best_by_attr: dict[str, Any] = {}
                    for claim in sorted(res.claims, key=lambda c: c.trust_sort_key()):
                        key = claim.attr_key
                        if key not in best_by_attr:
                            best_by_attr[key] = {
                                "value": claim.value_json.get("value", claim.value_json),
                                "unit": claim.value_json.get("unit", ""),
                                "conditions": claim.conditions_json,
                                "source_tier": claim.source_tier.value,
                                "has_conflict": claim.has_conflict,
                            }
                    for attr_key, entry in best_by_attr.items():
                        attr_matrix.setdefault(attr_key, {})[res.part.mpn_display] = entry
            finally:
                close_providers(providers)
                if jlcpcb_cat is not None:
                    jlcpcb_cat.close()
                if project_db is not None:
                    project_db.close()
    except MissingCredentialsError as exc:
        return SourcingServiceResult(
            data={"error": str(exc)}, ok=False, warnings=[str(exc)], exit_code=ExitCode.CONFIG_ERROR
        )
    except QuotaExhaustedError as exc:
        qmeta = {exc.provider: exc.quota} if exc.quota is not None else {}
        return SourcingServiceResult(
            data={"error": str(exc)},
            ok=False,
            warnings=[WARN_RATE_LIMIT_EXHAUSTED],
            meta=EnvelopeMeta(degraded=True, quota=qmeta),
            exit_code=ExitCode.UPSTREAM_ERROR,
        )
    except PartNotFoundError as exc:
        return SourcingServiceResult(
            data={"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(degraded=False),
            exit_code=ExitCode.USAGE_ERROR,
        )
    except UpstreamError as exc:
        return SourcingServiceResult(
            data={"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(degraded=True),
            exit_code=ExitCode.UPSTREAM_ERROR,
        )
    except sqlite3.DatabaseError as exc:
        msg = f"Database error: {exc}"
        return SourcingServiceResult(
            data={"error": msg}, ok=False, warnings=[msg], exit_code=ExitCode.CONFIG_ERROR
        )

    return SourcingServiceResult(
        data={
            "parts": compared_parts,
            "attributes": dict(sorted(attr_matrix.items())),
        },
        ok=True,
        warnings=list(dict.fromkeys(warnings)),
        meta=EnvelopeMeta(
            cache_hit=cache_hit,
            stale=stale,
            degraded=degraded,
            quota=quota_map,
        ),
        exit_code=ExitCode.OK,
    )
