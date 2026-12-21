"""CLI commands for component search, part inspection/comparison, and quota status (M1)."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

import typer

from epf.cli.output import emit_envelope, should_emit_json
from epf.core.config import ConfigError, EpfConfig, expand_user_path, load_config
from epf.core.db import resolve_epf_home, resolve_project_db_path
from epf.core.models import (
    ConstraintVerdict,
    EnvelopeMeta,
    ExitCode,
    SourceTier,
)
from epf.sourcing.digikey import DIGIKEY_PROVIDER
from epf.sourcing.query import (
    VALID_SOURCES,
    ConstraintParseError,
    OpennessChecker,
    parse_constraint,
)
from epf.sourcing.service import (
    build_live_providers as _build_live_providers,
)
from epf.sourcing.service import (
    run_part_compare_service,
    run_part_get_service,
    run_quota_report,
    run_search_service,
)
from epf.sourcing.service import (
    summarize_offers as _summarize_offers,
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
            help=(
                "Search source: auto, local, jlcpcb, lcsc, digikey, mouser, "
                "arrow, nexar, or farnell."
            ),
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
            "auto, local, jlcpcb, lcsc, digikey, mouser, arrow, nexar, farnell."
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
                raise ValueError(f"Unknown openness policy {openness!r}; expected one of: {valid}")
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

    field_list = _parse_fields(fields)
    svc = run_search_service(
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
        fields=field_list,
        raw=raw,
        live_providers_builder=lambda db, c, h, s: _build_live_providers(db, c, h, source=s),
    )
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    svc.meta.timing_ms = elapsed_ms
    rows = [
        (
            f"{ev.part.mpn_display} ({ev.part.manufacturer_display})",
            f"{ev.verdict.value} | stock={_summarize_offers(ev.offers)['total_stock']} "
            f"| pkg={ev.part.package_code or '-'}",
        )
        for ev in svc.evaluated_candidates
    ]
    emit_envelope(
        svc.data,
        ok=svc.ok,
        warnings=svc.warnings,
        meta=svc.meta,
        json_output=json_out,
        title=title,
        rows=rows if rows else [("results", "0 matching parts")],
        exit_code=svc.exit_code,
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
            help=(
                "Lookup source: auto, local, jlcpcb, lcsc, digikey, mouser, "
                "arrow, nexar, or farnell."
            ),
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
            "auto, local, jlcpcb, lcsc, digikey, mouser, arrow, nexar, farnell."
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

    field_list = _parse_fields(fields)
    svc = run_part_get_service(
        mpn,
        source=src_norm,
        fields=field_list,
        raw=raw,
        live_providers_builder=lambda db, c, h, s: _build_live_providers(db, c, h, source=s),
    )
    svc.meta.timing_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        svc.data,
        ok=svc.ok,
        warnings=svc.warnings,
        meta=svc.meta,
        json_output=json_out,
        title=title,
        exit_code=svc.exit_code,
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
            help=(
                "Lookup source: auto, local, jlcpcb, lcsc, digikey, mouser, "
                "arrow, nexar, or farnell."
            ),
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
            "auto, local, jlcpcb, lcsc, digikey, mouser, arrow, nexar, farnell."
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
        for expr in where or []:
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

    svc = run_part_compare_service(
        mpns,
        where=where,
        min_trust=min_trust_tier,
        source=src_norm,
        live_providers_builder=lambda db, c, h, s: _build_live_providers(db, c, h, source=s),
    )
    svc.meta.timing_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        svc.data,
        ok=svc.ok,
        warnings=svc.warnings,
        meta=svc.meta,
        json_output=json_out,
        title=title,
        exit_code=svc.exit_code,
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

    svc = run_quota_report(provider=provider)
    svc.meta.timing_ms = int((time.perf_counter() - started) * 1000)
    providers_report = svc.data.get("providers", {})
    rows = (
        [
            (
                pname,
                f"{entry['status']} | {entry['remaining_day']}/{entry['limit_day']} day "
                f"({entry['usage_pct'] if entry['usage_pct'] is not None else '?'}%)",
            )
            for pname, entry in sorted(providers_report.items())
        ]
        if isinstance(providers_report, dict)
        else []
    )
    emit_envelope(
        svc.data,
        ok=svc.ok,
        warnings=svc.warnings,
        meta=svc.meta,
        json_output=json_out,
        title=title,
        rows=rows if rows else [("providers", "No quota history recorded yet")],
        exit_code=svc.exit_code,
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
