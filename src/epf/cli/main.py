"""Typer CLI entrypoint for ``epf``."""

from __future__ import annotations

import os
import platform
import re
import sqlite3
import sys
import time
from typing import Annotated

import typer

from epf import __version__
from epf.cli.bom_cmd import register_bom_commands
from epf.cli.catalog_cmd import register_catalog_commands
from epf.cli.datasheet_cmd import register_datasheet_commands
from epf.cli.ecad_cmd import register_ecad_commands
from epf.cli.openness_cmd import register_openness_commands
from epf.cli.output import emit_envelope, should_emit_json
from epf.cli.pinmap_cmd import register_pinmap_commands, set_pinmap_quote_verifier
from epf.cli.sourcing_cmd import (
    part_app,
    register_sourcing_commands,
    set_openness_checker,
    set_openness_policy_validator,
)
from epf.core.blobs import BlobError, BlobStore, validate_sha256
from epf.core.config import (
    ConfigError,
    expand_user_path,
    load_config,
    resolve_config_path,
    write_default_config,
)
from epf.core.db import (
    Database,
    resolve_epf_home,
    resolve_project_db_path,
)
from epf.core.models import EnvelopeMeta, ExitCode, Scope
from epf.openness.gate import evaluate_part_openness
from epf.openness.models import get_policy
from epf.silicon_truth.pdf_indexer import DatasheetError, index_datasheet
from epf.silicon_truth.pdf_normalize import normalize_for_quote_match, verify_quote_on_page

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

_MIN_PINMAP_QUOTE_NON_WS_CHARS = 8
_MIN_PINMAP_QUOTE_TOKENS = 2


def _verify_pinmap_quote(
    db: Database,
    blobs: BlobStore,
    doc_sha: str,
    page_num: int,
    quote: str,
) -> bool:
    """Verify a PinMap verbatim quote against an indexed datasheet page (M2b <-> M2a hook)."""
    if page_num < 1:
        return False
    try:
        digest = validate_sha256(doc_sha)
    except BlobError:
        return False

    norm_quote = normalize_for_quote_match(quote)
    if (
        len(re.sub(r"\s+", "", norm_quote)) < _MIN_PINMAP_QUOTE_NON_WS_CHARS
        or len(re.findall(r"[a-z0-9]+", norm_quote)) < _MIN_PINMAP_QUOTE_TOKENS
    ):
        return False

    doc_row = db.connection.execute(
        "SELECT sha256 FROM datasheet_documents WHERE sha256 = ?",
        (digest,),
    ).fetchone()
    if doc_row is None:
        if not blobs.exists(digest):
            return False
        try:
            inferred_scope = (
                Scope.PROJECT
                if (db.path.parent.name == ".epf" and db.path.name == "local.sqlite")
                else Scope.GLOBAL
            )
            index_datasheet(db, blobs, digest, scope=inferred_scope)
        except (BlobError, DatasheetError, RuntimeError, ValueError):
            return False

    page_row = db.connection.execute(
        """
        SELECT raw_text, has_corrupted_cmap
        FROM datasheet_pages
        WHERE doc_sha256 = ? AND page_num = ?
        """,
        (digest, page_num),
    ).fetchone()
    if page_row is None or bool(page_row["has_corrupted_cmap"]):
        return False

    match = verify_quote_on_page(quote, str(page_row["raw_text"]))
    return bool(match.matched and not match.corrupted_cmap)


register_sourcing_commands(app, config_app)
register_datasheet_commands(app, part_app)
register_pinmap_commands(app)
register_openness_commands(app)
register_catalog_commands(app)
register_ecad_commands(app)
register_bom_commands(app, part_app)
set_openness_checker(evaluate_part_openness)
set_openness_policy_validator(get_policy)
set_pinmap_quote_verifier(_verify_pinmap_quote)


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
            title="epf config doctor",
            exit_code=ExitCode.CONFIG_ERROR,
        )
        return
    warnings: list[str] = []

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
            title="epf config doctor",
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
            {"config_path": str(cfg_path), "config_valid": False, "error": msg},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=elapsed_ms),
            json_output=json_out,
            title="epf config doctor",
            exit_code=ExitCode.CONFIG_ERROR,
        )
        return
    global_db_path = epf_home / "kb.sqlite"
    global_db_exists = global_db_path.is_file()
    global_schema_version = 0
    if global_db_exists:
        try:
            with Database(global_db_path, read_only=True) as db:
                global_schema_version = db.schema_version()
        except sqlite3.DatabaseError as exc:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            emit_envelope(
                {
                    "config_path": str(cfg_path),
                    "config_valid": True,
                    "epf_home": str(epf_home),
                    "global_db_path": str(global_db_path),
                    "global_db_exists": True,
                    "global_db_valid": False,
                    "error": f"Database error reading {global_db_path}: {exc}",
                },
                ok=False,
                warnings=[f"Database error reading {global_db_path}: {exc}"],
                meta=EnvelopeMeta(timing_ms=elapsed_ms),
                json_output=json_out,
                title="epf config doctor",
                exit_code=ExitCode.CONFIG_ERROR,
            )
            return
    else:
        warnings.append("Global KB not initialized; run `epf config init`.")

    project_db_path = resolve_project_db_path()
    project_db_exists = project_db_path.is_file()

    # Check only env-var presence or hook existence; never invoke secret commands or print values.
    configured_env_vars = sorted(
        key for key, val in os.environ.items() if key.startswith("EPF_") and val.strip()
    )
    secret_hooks = sorted(cfg.secrets.keys())

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        {
            "version": __version__,
            "python_version": platform.python_version(),
            "config_path": str(cfg_path),
            "config_exists": cfg_path.is_file(),
            "config_valid": True,
            "epf_home": str(epf_home),
            "global_db_path": str(global_db_path),
            "global_db_exists": global_db_exists,
            "global_schema_version": global_schema_version,
            "project_db_path": str(project_db_path),
            "project_db_exists": project_db_exists,
            "configured_secret_hooks": secret_hooks,
            "epf_env_vars_present": configured_env_vars,
            "default_limit": cfg.default_limit,
        },
        ok=True,
        warnings=warnings,
        meta=EnvelopeMeta(timing_ms=elapsed_ms),
        json_output=json_out,
        title="epf config doctor",
    )
