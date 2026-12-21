"""CLI commands for component search, part inspection/comparison, and quota status (M1)."""

from __future__ import annotations

import sqlite3
import sys
import time
from collections.abc import Callable, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any

import typer

from epf.cli.output import emit_envelope, should_emit_json
from epf.core.config import ConfigError, EpfConfig, expand_user_path, load_config
from epf.core.db import Database, resolve_epf_home, resolve_project_db_path
from epf.core.models import (
    ConstraintVerdict,
    DistributorOffer,
    EnvelopeMeta,
    ExitCode,
    QuotaEntry,
    SourceTier,
)
from epf.sourcing.base import (
    MissingCredentialsError,
    PartNotFoundError,
    ProviderAdapter,
    QuotaExhaustedError,
    UpstreamError,
)
from epf.sourcing.digikey import DIGIKEY_PROVIDER, DigiKeyAdapter
from epf.sourcing.jlcpcb import JlcpcbCatalog
from epf.sourcing.mouser import MouserAdapter
from epf.sourcing.query import (
    VALID_SOURCES,
    ConstraintParseError,
    EvaluatedCandidate,
    OpennessChecker,
    evaluate_part,
    get_part_with_fallback,
    parse_constraint,
    search_parts,
)
from epf.sourcing.quota import (
    WARN_RATE_LIMIT_EXHAUSTED,
    RateLimitBudgeter,
)

part_app = typer.Typer(
    name="part",
    help="Inspect and compare canonical components and distributor offers.",
    no_args_is_help=True,
)

# Optional hooks registered by coordinator after merging epf.openness.gate.
_OPENNESS_CHECKER: OpennessChecker | None = None
_OPENNESS_POLICY_VALIDATOR: Callable[[str], Any] | None = None
_DEFAULT_OPENNESS_POLICIES = frozenset(
    {
        "open-phone-strict",
        "strict",
        "open-phone-pragmatic",
        "pragmatic",
        "embedded-zephyr",
        "zephyr",
    }
)


def set_openness_checker(checker: OpennessChecker | None) -> None:
    """Register an optional openness checker callback for ``epf search --openness``."""
    global _OPENNESS_CHECKER
    _OPENNESS_CHECKER = checker


def set_openness_policy_validator(validator: Callable[[str], Any] | None) -> None:
    """Register an optional policy validator for eager ``epf search --openness`` checks."""
    global _OPENNESS_POLICY_VALIDATOR
    _OPENNESS_POLICY_VALIDATOR = validator


def _resolve_json_output(*, json_flag: bool, fmt: str | None, started: float, title: str) -> bool:
    try:
        return should_emit_json(json_flag=json_flag, fmt=fmt)
    except ValueError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_flag or not sys.stdout.isatty(),
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        raise AssertionError("unreachable") from None


def _load_runtime_context(
    *,
    started: float,
    json_out: bool,
    title: str,
) -> tuple[EpfConfig, Path, Path, Path]:
    """Load config and resolve epf_home, global_db_path, and project_db_path."""
    try:
        cfg = load_config()
        epf_home = expand_user_path(
            cfg.epf_home if cfg.epf_home is not None else resolve_epf_home()
        )
    except (ConfigError, RuntimeError) as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        msg = str(exc) if isinstance(exc, ConfigError) else "Unable to expand home directory path"
        emit_envelope(
            {"error": msg},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
        raise AssertionError("unreachable") from None

    global_db_path = epf_home / "kb.sqlite"
    project_db_path = resolve_project_db_path()
    return cfg, epf_home, global_db_path, project_db_path


def _parse_min_trust(
    raw: str | None, *, started: float, json_out: bool, title: str
) -> SourceTier | None:
    if raw is None:
        return None
    try:
        return SourceTier(raw.strip().lower())
    except ValueError:
        valid = ", ".join(t.value for t in SourceTier)
        msg = f"Invalid --min-trust value {raw!r}; expected one of: {valid}."
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {"error": msg},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        raise AssertionError("unreachable") from None


def _parse_fields(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    fields = [f.strip() for f in raw.split(",") if f.strip()]
    return fields or None


def _project_dict(item: dict[str, Any], fields: list[str] | None) -> dict[str, Any]:
    if not fields:
        return item
    return {k: item[k] for k in fields if k in item}


def _summarize_offers(offers: Sequence[DistributorOffer]) -> dict[str, Any]:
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


def _candidate_to_summary(
    ev: EvaluatedCandidate,
    *,
    fields: list[str] | None = None,
    raw: bool = False,
) -> dict[str, Any]:
    offer_summary = _summarize_offers(ev.offers)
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
        "constraints": [
            {
                "expression": r.expression,
                "verdict": r.verdict.value,
                "actual_value": r.actual_value,
                "source_tier": r.source_tier.value if r.source_tier else None,
                "has_conflict": r.has_conflict,
            }
            for r in ev.constraint_results
        ],
    }
    if ev.openness_verdict is not None:
        item["openness_verdict"] = ev.openness_verdict.value
        item["openness_reasons"] = ev.openness_reasons
    if raw and ev.raw_payload is not None:
        item["raw_payload"] = ev.raw_payload
    return _project_dict(item, fields)


def _build_jlcpcb_catalog(epf_home: Path) -> JlcpcbCatalog | None:
    """Open the offline JLCPCB/LCSC catalog strictly read-only if present."""
    catalog_path = epf_home / "catalogs" / "jlcpcb.sqlite"
    if not catalog_path.is_file():
        return None
    return JlcpcbCatalog(catalog_path)


def _close_providers(providers: Sequence[ProviderAdapter]) -> None:
    for prov in providers:
        close_fn = getattr(prov, "close", None)
        if callable(close_fn):
            close_fn()


def _build_live_providers(
    db: Database,
    cfg: EpfConfig,
    epf_home: Path,
    *,
    source: str,
) -> list[ProviderAdapter]:
    """Build configured live Distributor adapters for the requested source."""
    src = source.strip().lower()
    if src in ("local", "jlcpcb", "lcsc"):
        return []

    token_cache = epf_home / ".digikey_token.json"
    providers: list[ProviderAdapter] = []

    def _try_digikey(*, required: bool) -> None:
        dk = DigiKeyAdapter(db, config=cfg, token_cache_path=token_cache)
        try:
            dk._resolve_credentials()
        except MissingCredentialsError:
            dk.close()
            if required:
                raise
            return
        providers.append(dk)

    def _try_mouser(*, required: bool) -> None:
        mouser = MouserAdapter(db, config=cfg)
        try:
            mouser._resolve_api_key()
        except MissingCredentialsError:
            mouser.close()
            if required:
                raise
            return
        providers.append(mouser)

    try:
        if src == "digikey":
            _try_digikey(required=True)
            _try_mouser(required=False)
        elif src == "mouser":
            _try_mouser(required=True)
            _try_digikey(required=False)
        else:
            _try_digikey(required=False)
            _try_mouser(required=False)
    except Exception:
        _close_providers(providers)
        raise
    return providers


def search_command(
    query: Annotated[
        str,
        typer.Argument(help="Free-text keyword or MPN search query."),
    ] = "",
    where: Annotated[
        list[str] | None,
        typer.Option(
            "--where",
            "-w",
            help="Typed SI constraint (repeatable), e.g. 'rds_on_ohm@vgs=1.8 <= 0.025'.",
        ),
    ] = None,
    category: Annotated[
        str | None,
        typer.Option("--category", "-c", help="Component category filter."),
    ] = None,
    strict: Annotated[
        bool,
        typer.Option("--strict", help="Require PASS on all constraints; exit 3 if none pass."),
    ] = False,
    include_unknown: Annotated[
        bool,
        typer.Option(
            "--include-unknown/--no-include-unknown",
            help="Include UNKNOWN_SPEC / UNKNOWN_OPENNESS candidates in non-strict mode.",
        ),
    ] = True,
    include_failed: Annotated[
        bool,
        typer.Option("--include-failed", help="Include FAIL candidates in non-strict output."),
    ] = False,
    min_trust: Annotated[
        str | None,
        typer.Option("--min-trust", help="Minimum SourceTier required to satisfy constraints."),
    ] = None,
    openness: Annotated[
        str | None,
        typer.Option("--openness", help="Openness policy preset (e.g. open-phone-strict)."),
    ] = None,
    source: Annotated[
        str,
        typer.Option(
            "--source",
            help="Search source: auto, local, jlcpcb, lcsc, digikey, or mouser.",
        ),
    ] = "auto",
    in_stock: Annotated[
        bool,
        typer.Option("--in-stock", help="Require total stock > 0."),
    ] = False,
    pcba_basic: Annotated[
        bool,
        typer.Option(
            "--pcba-basic",
            help="Require at least one JLCPCB basic or preferred PCBA offer.",
        ),
    ] = False,
    sort: Annotated[
        str | None,
        typer.Option("--sort", help="Sort order: verdict, price, stock, or mpn."),
    ] = None,
    limit: Annotated[
        int,
        typer.Option("--limit", help="Maximum number of results (1-100)."),
    ] = 20,
    fields: Annotated[
        str | None,
        typer.Option("--fields", help="Comma-separated projection of result fields."),
    ] = None,
    raw: Annotated[
        bool,
        typer.Option("--raw", help="Include sanitized raw distributor payloads."),
    ] = False,
    json_flag: Annotated[
        bool,
        typer.Option("--json", help="Emit structured JSON envelope."),
    ] = False,
    fmt: Annotated[
        str | None,
        typer.Option("--format", help="Output format: json or table."),
    ] = None,
) -> None:
    """Search components across local KB and live providers with 3-valued SI filtering."""
    started = time.perf_counter()
    title = "epf search"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    if not (1 <= limit <= 100):
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        msg = f"Invalid --limit {limit}; must be between 1 and 100."
        emit_envelope(
            {"error": msg},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return

    src_norm = source.strip().lower()
    if src_norm not in VALID_SOURCES:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        msg = (
            f"Invalid --source {source!r}; expected one of: "
            "auto, local, jlcpcb, lcsc, digikey, mouser."
        )
        emit_envelope(
            {"error": msg},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return

    if sort is not None and sort.strip().lower() not in ("verdict", "price", "stock", "mpn"):
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        msg = f"Invalid --sort {sort!r}; expected 'verdict', 'price', 'stock', or 'mpn'."
        emit_envelope(
            {"error": msg},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return

    min_trust_tier = _parse_min_trust(min_trust, started=started, json_out=json_out, title=title)
    where_list = where or []
    try:
        for expr in where_list:
            parse_constraint(expr)
    except ConstraintParseError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return

    if openness is not None:
        try:
            if _OPENNESS_POLICY_VALIDATOR is not None:
                _OPENNESS_POLICY_VALIDATOR(openness)
            elif openness.strip().lower() not in _DEFAULT_OPENNESS_POLICIES:
                valid = ", ".join(sorted(_DEFAULT_OPENNESS_POLICIES))
                raise ValueError(
                    f"Unknown openness policy {openness!r}; expected one of: {valid}"
                )
        except ValueError as exc:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            emit_envelope(
                {"error": str(exc)},
                ok=False,
                warnings=[str(exc)],
                meta=EnvelopeMeta(timing_ms=elapsed_ms),
                json_output=json_out,
                title=title,
                exit_code=ExitCode.USAGE_ERROR,
            )
            return

    cfg, epf_home, global_db_path, project_db_path = _load_runtime_context(
        started=started, json_out=json_out, title=title
    )
    field_list = _parse_fields(fields)

    try:
        with Database(global_db_path) as global_db:
            global_db.migrate()
            project_db: Database | None = None
            providers: list[ProviderAdapter] = []
            jlcpcb_cat: JlcpcbCatalog | None = None
            try:
                if project_db_path.is_file():
                    project_db = Database(project_db_path, read_only=True)
                jlcpcb_cat = _build_jlcpcb_catalog(epf_home)
                if src_norm != "auto":
                    providers = _build_live_providers(
                        global_db, cfg, epf_home, source=src_norm
                    )
                resp = search_parts(
                    global_db,
                    project_db=project_db,
                    providers=providers if providers else None,
                    provider_factory=(
                        (
                            lambda: _build_live_providers(
                                global_db, cfg, epf_home, source=src_norm
                            )
                        )
                        if src_norm == "auto"
                        else None
                    ),
                    jlcpcb_catalog=jlcpcb_cat,
                    query=query,
                    category=category,
                    where=where_list,
                    strict=strict,
                    include_unknown=include_unknown,
                    include_failed=include_failed,
                    min_trust=min_trust_tier,
                    openness_policy=openness,
                    openness_checker=_OPENNESS_CHECKER,
                    source=src_norm,
                    in_stock=in_stock,
                    pcba_basic=pcba_basic,
                    sort=sort,
                    limit=limit,
                    raw=raw,
                )
            finally:
                _close_providers(providers)
                if project_db is not None:
                    project_db.close()
    except MissingCredentialsError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
        return
    except QuotaExhaustedError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        quota_meta = {exc.provider: exc.quota} if exc.quota is not None else {}
        emit_envelope(
            {"error": str(exc), "results": []},
            ok=False,
            warnings=[WARN_RATE_LIMIT_EXHAUSTED],
            meta=EnvelopeMeta(
                degraded=True,
                quota=quota_meta,
                timing_ms=elapsed_ms,
            ),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.UPSTREAM_ERROR,
        )
        return
    except UpstreamError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {"error": str(exc), "results": []},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(degraded=True, timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.UPSTREAM_ERROR,
        )
        return
    except sqlite3.DatabaseError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {"error": f"Database error: {exc}"},
            ok=False,
            warnings=[f"Database error: {exc}"],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
        return

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    items = [_candidate_to_summary(ev, fields=field_list, raw=raw) for ev in resp.candidates]

    gate_failed = strict and resp.passed_count == 0
    exit_code = ExitCode.GATE_FAIL if gate_failed else ExitCode.OK
    warnings = list(resp.warnings)
    if gate_failed:
        warnings.append(
            f"STRICT_GATE_FAIL: 0 candidates passed ({resp.unknown_count} unknown, "
            f"{resp.failed_count} failed)."
        )

    rows = [
        (
            f"{ev.part.mpn_display} ({ev.part.manufacturer_display})",
            f"{ev.verdict.value} | stock={_summarize_offers(ev.offers)['total_stock']} "
            f"| pkg={ev.part.package_code or '-'}",
        )
        for ev in resp.candidates
    ]

    emit_envelope(
        {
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
            timing_ms=elapsed_ms,
        ),
        json_output=json_out,
        title=title,
        rows=rows if rows else [("results", "0 matching parts")],
        exit_code=exit_code,
    )


@part_app.command("get")
def part_get_command(
    mpn: Annotated[
        str,
        typer.Argument(help="Manufacturer Part Number (MPN) or distributor SKU."),
    ],
    source: Annotated[
        str,
        typer.Option(
            "--source",
            help="Lookup source: auto, local, jlcpcb, lcsc, digikey, or mouser.",
        ),
    ] = "auto",
    fields: Annotated[
        str | None,
        typer.Option("--fields", help="Comma-separated projection of top-level part fields."),
    ] = None,
    raw: Annotated[
        bool,
        typer.Option("--raw", help="Include sanitized raw distributor payload."),
    ] = False,
    json_flag: Annotated[
        bool,
        typer.Option("--json", help="Emit structured JSON envelope."),
    ] = False,
    fmt: Annotated[
        str | None,
        typer.Option("--format", help="Output format: json or table."),
    ] = None,
) -> None:
    """Inspect a canonical part, its commercial offers, and active SpecClaims."""
    started = time.perf_counter()
    title = f"epf part get {mpn}"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    src_norm = source.strip().lower()
    if src_norm not in VALID_SOURCES:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        msg = (
            f"Invalid --source {source!r}; expected one of: "
            "auto, local, jlcpcb, lcsc, digikey, mouser."
        )
        emit_envelope(
            {"error": msg},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return

    cfg, epf_home, global_db_path, project_db_path = _load_runtime_context(
        started=started, json_out=json_out, title=title
    )
    field_list = _parse_fields(fields)

    try:
        with Database(global_db_path) as global_db:
            global_db.migrate()
            project_db: Database | None = None
            providers: list[ProviderAdapter] = []
            jlcpcb_cat: JlcpcbCatalog | None = None
            try:
                if project_db_path.is_file():
                    project_db = Database(project_db_path, read_only=True)
                jlcpcb_cat = _build_jlcpcb_catalog(epf_home)
                if src_norm != "auto":
                    providers = _build_live_providers(
                        global_db, cfg, epf_home, source=src_norm
                    )
                resp = get_part_with_fallback(
                    global_db,
                    mpn,
                    project_db=project_db,
                    providers=providers if providers else None,
                    provider_factory=(
                        (
                            lambda: _build_live_providers(
                                global_db, cfg, epf_home, source=src_norm
                            )
                        )
                        if src_norm == "auto"
                        else None
                    ),
                    jlcpcb_catalog=jlcpcb_cat,
                    source=src_norm,
                    raw=raw,
                )
            finally:
                _close_providers(providers)
                if project_db is not None:
                    project_db.close()
    except MissingCredentialsError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
        return
    except QuotaExhaustedError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        quota_meta = {exc.provider: exc.quota} if exc.quota is not None else {}
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[WARN_RATE_LIMIT_EXHAUSTED],
            meta=EnvelopeMeta(degraded=True, quota=quota_meta, timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.UPSTREAM_ERROR,
        )
        return
    except PartNotFoundError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(degraded=False, timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return
    except UpstreamError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(degraded=True, timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.UPSTREAM_ERROR,
        )
        return
    except sqlite3.DatabaseError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {"error": f"Database error: {exc}"},
            ok=False,
            warnings=[f"Database error: {exc}"],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
        return

    elapsed_ms = int((time.perf_counter() - started) * 1000)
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
    projected = _project_dict(data, field_list)

    emit_envelope(
        projected,
        ok=True,
        warnings=resp.warnings,
        meta=EnvelopeMeta(
            cache_hit=resp.cache_hit,
            stale=resp.stale,
            degraded=resp.degraded,
            quota=resp.quota,
            timing_ms=elapsed_ms,
        ),
        json_output=json_out,
        title=title,
    )


@part_app.command("compare")
def part_compare_command(
    mpns: Annotated[
        list[str],
        typer.Argument(help="Two or more MPNs or SKUs to compare side-by-side."),
    ],
    where: Annotated[
        list[str] | None,
        typer.Option("--where", "-w", help="Optional SI constraints to evaluate across parts."),
    ] = None,
    min_trust: Annotated[
        str | None,
        typer.Option("--min-trust", help="Minimum SourceTier for constraint evaluation."),
    ] = None,
    source: Annotated[
        str,
        typer.Option(
            "--source",
            help="Lookup source: auto, local, jlcpcb, lcsc, digikey, or mouser.",
        ),
    ] = "auto",
    json_flag: Annotated[
        bool,
        typer.Option("--json", help="Emit structured JSON envelope."),
    ] = False,
    fmt: Annotated[
        str | None,
        typer.Option("--format", help="Output format: json or table."),
    ] = None,
) -> None:
    """Compare two or more parts side-by-side across specs, offers, and constraints."""
    started = time.perf_counter()
    title = "epf part compare"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    if len(mpns) < 2:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        msg = "part compare requires at least 2 MPNs."
        emit_envelope(
            {"error": msg},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return

    src_norm = source.strip().lower()
    if src_norm not in VALID_SOURCES:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        msg = (
            f"Invalid --source {source!r}; expected one of: "
            "auto, local, jlcpcb, lcsc, digikey, mouser."
        )
        emit_envelope(
            {"error": msg},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return

    min_trust_tier = _parse_min_trust(min_trust, started=started, json_out=json_out, title=title)
    try:
        parsed_constraints = [parse_constraint(expr) for expr in (where or [])]
    except ConstraintParseError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return

    cfg, epf_home, global_db_path, project_db_path = _load_runtime_context(
        started=started, json_out=json_out, title=title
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
                jlcpcb_cat = _build_jlcpcb_catalog(epf_home)
                if src_norm != "auto":
                    providers = _build_live_providers(
                        global_db, cfg, epf_home, source=src_norm
                    )

                def _lazy_compare_providers() -> list[ProviderAdapter]:
                    if not providers:
                        providers.extend(
                            _build_live_providers(
                                global_db, cfg, epf_home, source=src_norm
                            )
                        )
                    return providers

                for mpn in mpns:
                    res = get_part_with_fallback(
                        global_db,
                        mpn,
                        project_db=project_db,
                        providers=providers if providers else None,
                        provider_factory=(
                            _lazy_compare_providers if src_norm == "auto" else None
                        ),
                        jlcpcb_catalog=jlcpcb_cat,
                        source=src_norm,
                    )
                    cache_hit = cache_hit and res.cache_hit
                    stale = stale or res.stale
                    degraded = degraded or res.degraded
                    warnings.extend(res.warnings)
                    quota_map.update(res.quota)

                    ev = evaluate_part(
                        res.part,
                        res.claims,
                        parsed_constraints,
                        offers=res.offers,
                        min_trust=min_trust_tier,
                    )
                    compared_parts.append(_candidate_to_summary(ev))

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
                _close_providers(providers)
                if project_db is not None:
                    project_db.close()
    except MissingCredentialsError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
        return
    except QuotaExhaustedError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        qmeta = {exc.provider: exc.quota} if exc.quota is not None else {}
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[WARN_RATE_LIMIT_EXHAUSTED],
            meta=EnvelopeMeta(degraded=True, quota=qmeta, timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.UPSTREAM_ERROR,
        )
        return
    except PartNotFoundError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(degraded=False, timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return
    except UpstreamError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(degraded=True, timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.UPSTREAM_ERROR,
        )
        return

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        {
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
            timing_ms=elapsed_ms,
        ),
        json_output=json_out,
        title=title,
    )


def quota_command(
    provider: Annotated[
        str | None,
        typer.Option("--provider", "-p", help="Filter quota status to one provider."),
    ] = None,
    json_flag: Annotated[
        bool,
        typer.Option("--json", help="Emit structured JSON envelope."),
    ] = False,
    fmt: Annotated[
        str | None,
        typer.Option("--format", help="Output format: json or table."),
    ] = None,
) -> None:
    """Show persisted API rate-limit budgets and usage thresholds."""
    started = time.perf_counter()
    title = "epf config quota"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    _cfg, _epf_home, global_db_path, _project_db_path = _load_runtime_context(
        started=started, json_out=json_out, title=title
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
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            emit_envelope(
                {"error": f"Database error reading {global_db_path}: {exc}"},
                ok=False,
                warnings=[f"Database error reading {global_db_path}: {exc}"],
                meta=EnvelopeMeta(timing_ms=elapsed_ms),
                json_output=json_out,
                title=title,
                exit_code=ExitCode.CONFIG_ERROR,
            )
            return
    else:
        warnings.append("Global KB not initialized; run `epf config init`.")

    providers_report: dict[str, dict[str, Any]] = {}
    rows: list[tuple[str, str]] = []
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
        rows.append(
            (
                pname,
                f"{status} | {entry.remaining_day}/{entry.limit_day} day "
                f"({usage_pct if usage_pct is not None else '?'}%)",
            )
        )

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        {
            "providers": providers_report,
            "warn_threshold_pct": 80.0,
            "hard_stop_threshold_pct": 95.0,
        },
        ok=True,
        warnings=list(dict.fromkeys(warnings)),
        meta=EnvelopeMeta(
            cache_hit=True,
            quota=quota_entries,
            timing_ms=elapsed_ms,
        ),
        json_output=json_out,
        title=title,
        rows=rows if rows else [("providers", "No quota history recorded yet")],
    )


def register_sourcing_commands(app: typer.Typer, config_app: typer.Typer) -> None:
    """Register M1 sourcing commands onto the root ``epf`` and ``config`` Typer apps."""
    app.command("search")(search_command)
    app.add_typer(part_app, name="part")
    config_app.command("quota")(quota_command)


__all__ = [
    "DIGIKEY_PROVIDER",
    "ConstraintVerdict",
    "part_app",
    "part_compare_command",
    "part_get_command",
    "quota_command",
    "register_sourcing_commands",
    "search_command",
    "set_openness_checker",
    "set_openness_policy_validator",
]
