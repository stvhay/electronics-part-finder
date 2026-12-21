"""Typer CLI subcommands for ``epf catalog`` (offline distributor catalog mirrors, M3)."""

from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path
from typing import Annotated

import typer

from epf.cli.output import emit_envelope, should_emit_json
from epf.core.config import ConfigError
from epf.core.models import EnvelopeMeta, ExitCode
from epf.sourcing.jlcpcb import (
    CDFER_DEFAULT_URL,
    WARN_STALE_CATALOG_MIRROR,
    CatalogSyncError,
    JlcpcbCatalog,
    JlcpcbCatalogSyncer,
    resolve_jlcpcb_catalog_path,
)

catalog_app = typer.Typer(
    name="catalog",
    help="Sync and inspect offline distributor catalog mirrors.",
    no_args_is_help=True,
)

_SUPPORTED_CATALOG_PROVIDERS = frozenset({"jlcpcb", "lcsc"})


def register_catalog_commands(app: typer.Typer) -> None:
    """Attach the ``catalog`` subcommand group to the root Typer application."""
    app.add_typer(catalog_app, name="catalog")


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


def _validate_provider(provider: str, *, started: float, json_out: bool, title: str) -> str:
    norm = provider.strip().lower()
    if norm not in _SUPPORTED_CATALOG_PROVIDERS:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        msg = (
            f"Unsupported catalog provider {provider!r}; "
            f"supported providers: {', '.join(sorted(_SUPPORTED_CATALOG_PROVIDERS))}."
        )
        emit_envelope(
            {"error": msg, "provider": provider},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        raise AssertionError("unreachable") from None
    return norm


@catalog_app.command("sync")
def catalog_sync(
    provider: Annotated[
        str,
        typer.Option("--provider", help="Catalog provider to sync (jlcpcb or lcsc)."),
    ] = "jlcpcb",
    source_file: Annotated[
        Path | None,
        typer.Option(
            "--source-file",
            help="Local CDFER source-db-v2 SQLite file for offline sync (zero network calls).",
        ),
    ] = None,
    url: Annotated[
        str,
        typer.Option(
            "--url",
            help="Upstream CDFER SQLite mirror URL (ignored when --source-file is given).",
        ),
    ] = CDFER_DEFAULT_URL,
    catalog_path: Annotated[
        Path | None,
        typer.Option(
            "--catalog-path",
            help="Override output path for catalogs/jlcpcb.sqlite.",
        ),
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
    """Sync and build the local SI-indexed JLCPCB/LCSC SQLite catalog mirror."""
    started = time.perf_counter()
    title = "epf catalog sync"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)
    _validate_provider(provider, started=started, json_out=json_out, title=title)

    target_path = catalog_path if catalog_path is not None else resolve_jlcpcb_catalog_path()
    syncer = JlcpcbCatalogSyncer(catalog_path=target_path, source_url=url)
    try:
        result = syncer.sync_catalog(source_file=source_file, source_url=url)
    except CatalogSyncError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {
                "error": str(exc),
                "provider": provider.strip().lower(),
                "catalog_path": str(target_path),
            },
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.UPSTREAM_ERROR,
        )
        return

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        result.model_dump(mode="json"),
        ok=True,
        warnings=result.warnings,
        meta=EnvelopeMeta(
            cache_hit=result.not_modified,
            stale=WARN_STALE_CATALOG_MIRROR in result.warnings,
            timing_ms=elapsed_ms,
        ),
        json_output=json_out,
        title=title,
    )


@catalog_app.command("status")
def catalog_status(
    provider: Annotated[
        str,
        typer.Option("--provider", help="Catalog provider to inspect (jlcpcb or lcsc)."),
    ] = "jlcpcb",
    catalog_path: Annotated[
        Path | None,
        typer.Option(
            "--catalog-path",
            help="Override path to catalogs/jlcpcb.sqlite.",
        ),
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
    """Inspect offline catalog metadata, row counts, and staleness (strictly read-only)."""
    started = time.perf_counter()
    title = "epf catalog status"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)
    _validate_provider(provider, started=started, json_out=json_out, title=title)

    try:
        target_path = catalog_path if catalog_path is not None else resolve_jlcpcb_catalog_path()
        with JlcpcbCatalog(target_path) as catalog:
            status = catalog.status()
    except ConfigError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        msg = str(exc)
        emit_envelope(
            {"error": msg, "exists": False},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
        return
    except sqlite3.DatabaseError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        msg = f"Catalog database error reading {target_path}: {exc}"
        emit_envelope(
            {"error": msg, "catalog_path": str(target_path), "exists": target_path.is_file()},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
        return

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        status.model_dump(mode="json"),
        ok=True,
        warnings=status.warnings,
        meta=EnvelopeMeta(
            cache_hit=status.exists,
            stale=status.is_stale,
            timing_ms=elapsed_ms,
        ),
        json_output=json_out,
        title=title,
    )
