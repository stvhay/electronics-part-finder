"""Typer CLI entrypoint for ``epf``."""

from __future__ import annotations

import sqlite3
import sys
import time
from typing import Annotated

import typer

from epf import __version__
from epf.cli.bom_cmd import register_bom_commands
from epf.cli.catalog_cmd import register_catalog_commands
from epf.cli.collateral_cmd import register_collateral_commands
from epf.cli.curve_cmd import register_curve_commands
from epf.cli.datasheet_cmd import register_datasheet_commands
from epf.cli.ecad_cmd import register_ecad_commands
from epf.cli.mcp_cmd import register_mcp_commands
from epf.cli.openness_cmd import register_openness_commands
from epf.cli.output import emit_envelope, should_emit_json
from epf.cli.pinmap_cmd import register_pinmap_commands, set_pinmap_quote_verifier
from epf.cli.sourcing_cmd import (
    part_app,
    register_sourcing_commands,
    set_openness_checker,
    set_openness_policy_validator,
)
from epf.core.config import (
    ConfigError,
    expand_user_path,
    load_config,
    resolve_config_path,
    write_default_config,
)
from epf.core.db import Database, resolve_epf_home
from epf.core.models import EnvelopeMeta, ExitCode
from epf.core.status import build_doctor_report
from epf.openness.gate import evaluate_part_openness
from epf.openness.models import get_policy
from epf.silicon_truth.pinmap_quote import verify_pinmap_quote

app = typer.Typer(
    name="epf",
    help="Local-first Silicon Truth, Component Intelligence, Openness & BOM Engine.",
    no_args_is_help=True,
    add_completion=False,
)

config_app = typer.Typer(
    name="config",
    help="Manage configuration and inspect local environment health.",
    no_args_is_help=True,
)
app.add_typer(config_app, name="config")

register_sourcing_commands(app, config_app)
register_datasheet_commands(app, part_app)
register_curve_commands(app)
register_pinmap_commands(app)
register_collateral_commands(app)
register_openness_commands(app)
register_catalog_commands(app)
register_ecad_commands(app)
register_bom_commands(app, part_app)
register_mcp_commands(app)
set_openness_checker(evaluate_part_openness)
set_openness_policy_validator(get_policy)
set_pinmap_quote_verifier(verify_pinmap_quote)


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


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"epf {__version__}")
        raise typer.Exit(code=int(ExitCode.OK))


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            help="Show the epf version and exit.",
            callback=_version_callback,
            is_eager=True,
        ),
    ] = False,
) -> None:
    """electronics-part-finder CLI."""


@config_app.command("init")
def config_init(
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite existing config.toml."),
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
    """Initialize default user config and global KB database schema."""
    started = time.perf_counter()
    json_out = _resolve_json_output(
        json_flag=json_flag, fmt=fmt, started=started, title="epf config init"
    )
    try:
        cfg_path = expand_user_path(resolve_config_path())
    except ConfigError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {"config_valid": False, "error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title="epf config init",
            exit_code=ExitCode.CONFIG_ERROR,
        )
        return
    existed = cfg_path.exists()

    if existed and not force:
        try:
            cfg = load_config(cfg_path)
        except ConfigError as exc:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            emit_envelope(
                {
                    "config_path": str(cfg_path),
                    "config_valid": False,
                    "error": str(exc),
                },
                ok=False,
                warnings=[str(exc)],
                meta=EnvelopeMeta(timing_ms=elapsed_ms),
                json_output=json_out,
                title="epf config init",
                exit_code=ExitCode.CONFIG_ERROR,
            )
            return
        written_path = cfg_path
    else:
        try:
            written_path = write_default_config(cfg_path, force=force)
        except OSError as exc:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            msg = f"Failed to write configuration file {cfg_path}: {exc.strerror or exc}"
            emit_envelope(
                {
                    "config_path": str(cfg_path),
                    "config_valid": False,
                    "error": msg,
                },
                ok=False,
                warnings=[msg],
                meta=EnvelopeMeta(timing_ms=elapsed_ms),
                json_output=json_out,
                title="epf config init",
                exit_code=ExitCode.CONFIG_ERROR,
            )
            return
        try:
            cfg = load_config(written_path)
        except ConfigError as exc:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            emit_envelope(
                {
                    "config_path": str(written_path),
                    "config_valid": False,
                    "error": str(exc),
                },
                ok=False,
                warnings=[str(exc)],
                meta=EnvelopeMeta(timing_ms=elapsed_ms),
                json_output=json_out,
                title="epf config init",
                exit_code=ExitCode.CONFIG_ERROR,
            )
            return

    try:
        epf_home = expand_user_path(
            cfg.epf_home if cfg.epf_home is not None else resolve_epf_home()
        )
    except (ConfigError, RuntimeError) as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        msg = str(exc) if isinstance(exc, ConfigError) else "Unable to expand home directory path"
        emit_envelope(
            {"config_path": str(written_path), "config_valid": False, "error": msg},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title="epf config init",
            exit_code=ExitCode.CONFIG_ERROR,
        )
        return
    db_path = epf_home / "kb.sqlite"
    try:
        with Database(db_path) as db:
            applied = db.migrate()
            schema_ver = db.schema_version()
    except sqlite3.DatabaseError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        emit_envelope(
            {
                "config_path": str(written_path),
                "epf_home": str(epf_home),
                "global_db_path": str(db_path),
                "global_db_valid": False,
                "error": f"Database error initializing {db_path}: {exc}",
            },
            ok=False,
            warnings=[f"Database error initializing {db_path}: {exc}"],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title="epf config init",
            exit_code=ExitCode.CONFIG_ERROR,
        )
        return

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    warnings: list[str] = []
    if existed and not force:
        warnings.append(f"Config already existed at {written_path}; kept existing file.")

    emit_envelope(
        {
            "config_path": str(written_path),
            "config_created": (not existed) or force,
            "epf_home": str(epf_home),
            "global_db_path": str(db_path),
            "schema_version": schema_ver,
            "migrations_applied": applied,
        },
        warnings=warnings,
        meta=EnvelopeMeta(timing_ms=elapsed_ms),
        json_output=json_out,
        title="epf config init",
    )


@config_app.command("doctor")
def config_doctor(
    json_flag: Annotated[
        bool,
        typer.Option("--json", help="Emit structured JSON envelope."),
    ] = False,
    fmt: Annotated[
        str | None,
        typer.Option("--format", help="Output format: json or table."),
    ] = None,
) -> None:
    """Inspect local configuration, SQLite spine status, and secret-source configuration."""
    started = time.perf_counter()
    json_out = _resolve_json_output(
        json_flag=json_flag, fmt=fmt, started=started, title="epf config doctor"
    )
    data, warnings, ok, exit_code = build_doctor_report()
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        data,
        ok=ok,
        warnings=warnings,
        meta=EnvelopeMeta(timing_ms=elapsed_ms),
        json_output=json_out,
        title="epf config doctor",
        exit_code=exit_code,
    )
