"""Typer CLI commands for ``epf ecad check`` and ``epf ecad link`` (M3)."""

from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError

from epf.cli.output import emit_envelope, should_emit_json
from epf.core.blobs import BlobError
from epf.core.config import ConfigError, expand_user_path, load_config
from epf.core.db import (
    Database,
    resolve_epf_home,
    resolve_project_blobs_dir,
    resolve_project_db_path,
)
from epf.core.models import EnvelopeMeta, ExitCode, Scope
from epf.silicon_truth.ecad import (
    EcadError,
    check_ecad_readiness,
    ecad_gate_passed,
    link_ecad,
)

ecad_app = typer.Typer(
    name="ecad",
    help="Check ECAD readiness (KiCad symbol/footprint, STEP, EasyEDA) and link ECAD assets.",
    no_args_is_help=True,
)


def _elapsed_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def _resolve_json_output(*, json_flag: bool, fmt: str | None, started: float, title: str) -> bool:
    try:
        return should_emit_json(json_flag=json_flag, fmt=fmt)
    except ValueError as exc:
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_flag or not sys.stdout.isatty(),
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        raise AssertionError("unreachable") from None


def _resolve_storage_paths(
    *,
    project_root: Path | None = None,
    started: float,
    json_out: bool,
    title: str,
) -> tuple[Path, Path, Path, Path, Path | None]:
    """Return (global_db, global_blobs, project_db, project_blobs, resolved_project_root)."""
    try:
        cfg = load_config()
        epf_home = expand_user_path(
            cfg.epf_home if cfg.epf_home is not None else resolve_epf_home()
        )
        resolved_project_root = (
            expand_user_path(project_root) if project_root is not None else None
        )
    except (ConfigError, RuntimeError) as exc:
        msg = str(exc) if isinstance(exc, ConfigError) else "Unable to resolve EPF home path"
        emit_envelope(
            {"error": msg},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
        raise AssertionError("unreachable") from None

    return (
        epf_home / "kb.sqlite",
        epf_home / "blobs",
        resolve_project_db_path(resolved_project_root),
        resolve_project_blobs_dir(resolved_project_root),
        resolved_project_root,
    )


def _parse_scope(raw: str | None, *, started: float, json_out: bool, title: str) -> Scope | None:
    if raw is None:
        return None
    try:
        return Scope(raw.strip().lower())
    except ValueError:
        msg = f"Invalid scope {raw!r}; expected 'global' or 'project'."
        emit_envelope(
            {"error": msg},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        raise AssertionError("unreachable") from None


def _open_read_dbs(
    global_db_path: Path,
    project_db_path: Path,
    scope: Scope | None,
) -> tuple[Database | None, Database | None]:
    """Open existing global/project SQLite DBs strictly read-only without creating files."""
    global_db: Database | None = None
    project_db: Database | None = None
    if scope != Scope.PROJECT and global_db_path.is_file():
        global_db = Database(global_db_path, read_only=True)
    if scope != Scope.GLOBAL and project_db_path.is_file():
        project_db = Database(project_db_path, read_only=True)
    return global_db, project_db


@ecad_app.command("check")
def ecad_check(
    mpn: Annotated[str, typer.Argument(help="MPN or canonical base_electrical_key.")],
    package: Annotated[
        str | None,
        typer.Option("--package", "-p", help="Optional canonical package code."),
    ] = None,
    strict: Annotated[
        bool,
        typer.Option(
            "--strict",
            help="Fail with exit 3 if symbol, footprint, or STEP is missing (MISSING_ECAD).",
        ),
    ] = False,
    scope: Annotated[
        str | None,
        typer.Option("--scope", help="Optional storage scope filter: global or project."),
    ] = None,
    project_root: Annotated[
        Path | None,
        typer.Option(
            "--project-root",
            help="Optional project root directory containing .epf/ local overlay.",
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
    """Strictly read-only ECAD readiness and PinMap pin-count parity gate."""
    started = time.perf_counter()
    title = "epf ecad check"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)
    resolved_scope = _parse_scope(scope, started=started, json_out=json_out, title=title)
    global_db_path, _, project_db_path, _, _ = _resolve_storage_paths(
        project_root=project_root, started=started, json_out=json_out, title=title
    )

    global_db: Database | None = None
    project_db: Database | None = None
    try:
        global_db, project_db = _open_read_dbs(global_db_path, project_db_path, resolved_scope)
        report = check_ecad_readiness(
            mpn,
            package_code=package,
            global_db=global_db,
            project_db=project_db,
            scope=resolved_scope,
            strict=strict,
        )
    except EcadError as exc:
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return
    except sqlite3.DatabaseError as exc:
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
        return
    finally:
        if global_db is not None:
            global_db.close()
        if project_db is not None:
            project_db.close()

    passed = ecad_gate_passed(report, strict=strict)
    envelope_warnings = list(report.warnings)
    if not passed:
        for finding in report.findings:
            if finding.severity == "error" and finding.message not in envelope_warnings:
                envelope_warnings.append(finding.message)

    emit_envelope(
        report.model_dump(mode="json"),
        ok=passed,
        warnings=envelope_warnings,
        meta=EnvelopeMeta(
            cache_hit=report.ecad_ref is not None,
            timing_ms=_elapsed_ms(started),
        ),
        json_output=json_out,
        title=title,
        exit_code=ExitCode.OK if passed else ExitCode.GATE_FAIL,
    )


@ecad_app.command("link")
def ecad_link(
    mpn: Annotated[str, typer.Argument(help="MPN or canonical base_electrical_key.")],
    package: Annotated[
        str | None,
        typer.Option("--package", "-p", help="Optional canonical package code."),
    ] = None,
    kicad_lib: Annotated[
        str | None,
        typer.Option(
            "--kicad-lib",
            help="KiCad symbol ref (lib:Symbol, path/to/lib.kicad_sym:Symbol, or path).",
        ),
    ] = None,
    symbol: Annotated[
        Path | None,
        typer.Option("--symbol", "-s", help="Path to KiCad .kicad_sym file."),
    ] = None,
    footprint: Annotated[
        str | None,
        typer.Option(
            "--footprint",
            help="Path to KiCad .kicad_mod file or Library:Footprint reference.",
        ),
    ] = None,
    step: Annotated[
        Path | None,
        typer.Option("--step", help="Path to ISO-10303-21 STEP 3D model file."),
    ] = None,
    step_url: Annotated[
        str | None,
        typer.Option("--step-url", help="Optional source URL for the STEP 3D model."),
    ] = None,
    easyeda: Annotated[
        str | None,
        typer.Option("--easyeda", help="EasyEDA / LCSC component ID (format: C<digits>)."),
    ] = None,
    scope: Annotated[
        str | None,
        typer.Option(
            "--scope",
            help="Storage scope: global or project (defaults to project for NDA/local parts).",
        ),
    ] = None,
    project_root: Annotated[
        Path | None,
        typer.Option(
            "--project-root",
            help="Optional project root directory containing .epf/ local overlay.",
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
    """Link KiCad symbol/footprint, STEP 3D model, and/or EasyEDA ID to a component."""
    started = time.perf_counter()
    title = "epf ecad link"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)
    resolved_scope = _parse_scope(scope, started=started, json_out=json_out, title=title)
    global_db_path, global_blobs_dir, _, _, resolved_project_root = _resolve_storage_paths(
        project_root=project_root, started=started, json_out=json_out, title=title
    )

    try:
        result = link_ecad(
            mpn,
            package_code=package,
            kicad_lib=kicad_lib,
            symbol_path=symbol,
            footprint=footprint,
            step_path=step,
            step_source_url=step_url,
            easyeda_id=easyeda,
            scope=resolved_scope,
            project_root=resolved_project_root,
            global_db_path=global_db_path,
            global_blobs_dir=global_blobs_dir,
        )
    except (EcadError, ValidationError, ValueError) as exc:
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return
    except (BlobError, sqlite3.DatabaseError, OSError) as exc:
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
        return

    emit_envelope(
        result.model_dump(mode="json"),
        ok=True,
        warnings=result.readiness.warnings,
        meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
        json_output=json_out,
        title=title,
    )


def register_ecad_commands(app: typer.Typer) -> None:
    """Register the ``epf ecad`` command subgroup on a Typer app."""
    app.add_typer(ecad_app, name="ecad")
