"""Typer CLI commands for ``epf curve`` and ``epf model`` (Layer C behavioral models)."""

from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError

from epf.cli.output import emit_envelope, should_emit_json
from epf.core.blobs import BlobError, BlobStore
from epf.core.config import ConfigError, expand_user_path, load_config
from epf.core.db import (
    Database,
    resolve_epf_home,
    resolve_project_blobs_dir,
    resolve_project_db_path,
)
from epf.core.models import EnvelopeMeta, ExitCode, Scope
from epf.core.units import UnitParseError, parse_quantity
from epf.silicon_truth.curves import (
    CURVE_TYPE_DEFAULTS,
    CurveCsvFormat,
    CurveError,
    CurveType,
    SimulationModelType,
    evaluate_curve,
    get_curve,
    import_curve_csv,
    link_simulation_model,
    list_curves,
    list_simulation_models,
    normalize_package_code,
    package_matches_candidate,
)
from epf.silicon_truth.nda import load_merged_part
from epf.silicon_truth.service import is_target_project_owned

curve_app = typer.Typer(
    name="curve",
    help="Import, inspect, and evaluate Layer-C behavioral & derating curves.",
    no_args_is_help=True,
)

model_app = typer.Typer(
    name="model",
    help="Link and list content-addressed SPICE, IBIS, S2P/S4P, and Touchstone models.",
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
) -> tuple[Path, Path, Path, Path]:
    """Return (global_db_path, global_blobs_dir, project_db_path, project_blobs_dir)."""
    try:
        cfg = load_config()
        epf_home = expand_user_path(
            cfg.epf_home if cfg.epf_home is not None else resolve_epf_home()
        )
        resolved_project_root = expand_user_path(project_root) if project_root is not None else None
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


def _parse_curve_type(raw: str, *, started: float, json_out: bool, title: str) -> CurveType:
    try:
        return CurveType(raw.strip().lower())
    except ValueError:
        valid = ", ".join(t.value for t in CurveType)
        msg = f"Invalid curve type {raw!r}; expected one of: {valid}."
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


def _parse_csv_format(raw: str, *, started: float, json_out: bool, title: str) -> CurveCsvFormat:
    try:
        return CurveCsvFormat(raw.strip().lower())
    except ValueError:
        valid = ", ".join(f.value for f in CurveCsvFormat)
        msg = f"Invalid CSV format {raw!r}; expected one of: {valid}."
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


def _parse_model_type(
    raw: str, *, started: float, json_out: bool, title: str
) -> SimulationModelType:
    try:
        return SimulationModelType(raw.strip().lower())
    except ValueError:
        valid = ", ".join(m.value for m in SimulationModelType)
        msg = f"Invalid model type {raw!r}; expected one of: {valid}."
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
    *,
    include_global_for_identity: bool = False,
) -> tuple[Database | None, Database | None]:
    """Open existing global/project SQLite DBs strictly read-only without creating files."""
    global_db: Database | None = None
    project_db: Database | None = None
    if (scope != Scope.PROJECT or include_global_for_identity) and global_db_path.is_file():
        global_db = Database(global_db_path, read_only=True)
    if scope != Scope.GLOBAL and project_db_path.is_file():
        project_db = Database(project_db_path, read_only=True)
    return global_db, project_db


def _resolve_target_for_write(
    mpn: str,
    *,
    package: str | None,
    explicit_scope: Scope | None,
    global_db_path: Path,
    project_db_path: Path,
) -> tuple[str, str, Scope]:
    """Resolve ``(base_electrical_key, package_code, target_scope)`` before opening writable DBs."""
    ro_global: Database | None = None
    ro_project: Database | None = None
    try:
        if global_db_path.is_file():
            ro_global = Database(global_db_path, read_only=True)
        if project_db_path.is_file():
            ro_project = Database(project_db_path, read_only=True)

        part = load_merged_part(mpn, global_db=ro_global, project_db=ro_project)
        key = part.base_electrical_key if part is not None else mpn.strip()
        pkg = (
            package.strip()
            if package is not None and package.strip()
            else (part.package_code.strip() if (part is not None and part.package_code) else "")
        )

        proj_owned = is_target_project_owned(mpn, project_db=ro_project) or (
            key != mpn.strip() and is_target_project_owned(key, project_db=ro_project)
        )
        if part is not None and (part.scope == Scope.PROJECT or part.is_custom_nda):
            proj_owned = True

        if proj_owned and explicit_scope == Scope.GLOBAL:
            raise CurveError(
                f"Refusing to write global artifact for project-scoped/NDA target {key!r}; "
                "use --scope project or promote explicitly via 'epf part promote --confirm-public'."
            )

        target_scope = (
            explicit_scope
            if explicit_scope is not None
            else (Scope.PROJECT if proj_owned else Scope.GLOBAL)
        )
        return key, pkg, target_scope
    finally:
        if ro_global is not None:
            ro_global.close()
        if ro_project is not None:
            ro_project.close()


def _resolve_target_for_read(
    mpn: str,
    *,
    package: str | None,
    global_db: Database | None,
    project_db: Database | None,
) -> tuple[str, str | None]:
    part = load_merged_part(mpn, global_db=global_db, project_db=project_db)
    key = part.base_electrical_key if part is not None else mpn.strip()
    if package is not None and package.strip():
        return key, package.strip()
    if part is not None and part.package_code:
        return key, part.package_code.strip()
    return key, None


@curve_app.command("import")
def curve_import(
    mpn: Annotated[str, typer.Argument(help="MPN or canonical base_electrical_key.")],
    file_path: Annotated[
        Path,
        typer.Option("--file", "-f", help="Path to vendor or generic SI CSV file."),
    ],
    curve_type: Annotated[
        str,
        typer.Option(
            "--type",
            "-t",
            help=(
                "Curve type: dc_bias_cap_vs_v, inductor_l_vs_i, "
                "efficiency_vs_iout, psrr_vs_freq, or custom."
            ),
        ),
    ],
    source_format: Annotated[
        str,
        typer.Option(
            "--format",
            "-F",
            help="Input CSV format: auto, murata, tdk, kemet, or generic.",
        ),
    ] = "auto",
    package: Annotated[
        str | None,
        typer.Option("--package", "-p", help="Optional canonical package code."),
    ] = None,
    nominal_cap: Annotated[
        str | None,
        typer.Option(
            "--nominal-cap",
            help="Optional nominal capacitance with SI unit (e.g. '10uF') for % Change CSVs.",
        ),
    ] = None,
    source_vendor: Annotated[
        str | None,
        typer.Option(
            "--source-vendor",
            help=(
                "Explicit vendor provenance required to grant manufacturer_structured trust "
                "(otherwise CSV curves import as datasheet_llm_unverified)."
            ),
        ),
    ] = None,
    scope: Annotated[
        str | None,
        typer.Option(
            "--scope",
            help="Optional storage scope: global or project (auto-detected if omitted).",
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
    output_format: Annotated[
        str | None,
        typer.Option("--output-format", help="Output format: json or table."),
    ] = None,
) -> None:
    """Import a behavioral/derating curve CSV and content-address its raw blob."""
    started = time.perf_counter()
    title = "epf curve import"
    json_out = _resolve_json_output(
        json_flag=json_flag, fmt=output_format, started=started, title=title
    )
    ct = _parse_curve_type(curve_type, started=started, json_out=json_out, title=title)
    csv_fmt = _parse_csv_format(source_format, started=started, json_out=json_out, title=title)
    explicit_scope = _parse_scope(scope, started=started, json_out=json_out, title=title)

    nom_cap_f: float | None = None
    if nominal_cap is not None:
        try:
            qty = parse_quantity(nominal_cap)
            if qty.dimension != "capacitance" or qty.value <= 0:
                raise UnitParseError(f"Expected positive capacitance, got {nominal_cap!r}")
            nom_cap_f = qty.value
        except UnitParseError as exc:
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

    global_db_path, global_blobs_dir, project_db_path, project_blobs_dir = _resolve_storage_paths(
        project_root=project_root, started=started, json_out=json_out, title=title
    )

    try:
        key, eff_pkg, eff_scope = _resolve_target_for_write(
            mpn,
            package=package,
            explicit_scope=explicit_scope,
            global_db_path=global_db_path,
            project_db_path=project_db_path,
        )
    except CurveError as exc:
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

    ro_proj_db: Database | None = None
    target_db: Database | None = None
    try:
        if eff_scope == Scope.PROJECT:
            target_db = Database(project_db_path)
            target_db.migrate()
            target_blobs = BlobStore(project_blobs_dir)
            curve = import_curve_csv(
                target_db,
                target_blobs,
                key,
                expand_user_path(file_path),
                curve_type=ct,
                csv_format=csv_fmt,
                package_code=eff_pkg,
                nominal_cap_f=nom_cap_f,
                source_vendor=source_vendor,
                scope=Scope.PROJECT,
            )
        else:
            if project_db_path.is_file():
                ro_proj_db = Database(project_db_path, read_only=True)
            proj_blobs = BlobStore(project_blobs_dir) if project_blobs_dir.is_dir() else None
            target_blobs = BlobStore(global_blobs_dir)
            target_db = Database(global_db_path)
            target_db.migrate()
            curve = import_curve_csv(
                target_db,
                target_blobs,
                key,
                expand_user_path(file_path),
                curve_type=ct,
                csv_format=csv_fmt,
                package_code=eff_pkg,
                nominal_cap_f=nom_cap_f,
                source_vendor=source_vendor,
                scope=Scope.GLOBAL,
                project_db=ro_proj_db,
                project_blobs=proj_blobs,
                global_blobs=target_blobs,
            )
    except (CurveError, ValidationError, ValueError) as exc:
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
    finally:
        if ro_proj_db is not None:
            ro_proj_db.close()
        if target_db is not None:
            target_db.close()

    emit_envelope(
        {
            "curve_id": curve.curve_id,
            "scope": curve.scope.value,
            "base_electrical_key": curve.base_electrical_key,
            "package_code": curve.package_code,
            "curve_type": curve.curve_type.value,
            "x_key": curve.x_key,
            "x_unit": curve.x_unit,
            "y_key": curve.y_key,
            "y_unit": curve.y_unit,
            "domain_min": curve.domain_min,
            "domain_max": curve.domain_max,
            "point_count": len(curve.points),
            "source_tier": curve.source_tier.value,
            "source_vendor": curve.source_vendor,
            "source_blob_sha256": curve.source_blob_sha256,
            "conditions": curve.conditions_json,
        },
        ok=True,
        meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
        json_output=json_out,
        title=title,
    )


@curve_app.command("list")
def curve_list(
    mpn: Annotated[str, typer.Argument(help="MPN or canonical base_electrical_key.")],
    curve_type: Annotated[
        str | None,
        typer.Option("--type", "-t", help="Optional curve type filter."),
    ] = None,
    package: Annotated[
        str | None,
        typer.Option("--package", "-p", help="Optional package code filter."),
    ] = None,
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
    """List behavioral curves stored for a component."""
    started = time.perf_counter()
    title = "epf curve list"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)
    ct = (
        _parse_curve_type(curve_type, started=started, json_out=json_out, title=title)
        if curve_type is not None
        else None
    )
    resolved_scope = _parse_scope(scope, started=started, json_out=json_out, title=title)
    global_db_path, _, project_db_path, _ = _resolve_storage_paths(
        project_root=project_root, started=started, json_out=json_out, title=title
    )

    global_db: Database | None = None
    project_db: Database | None = None
    try:
        global_db, project_db = _open_read_dbs(
            global_db_path,
            project_db_path,
            resolved_scope,
            include_global_for_identity=True,
        )
        key, eff_pkg = _resolve_target_for_read(
            mpn,
            package=package,
            global_db=global_db,
            project_db=project_db,
        )
        artifact_global_db = None if resolved_scope == Scope.PROJECT else global_db
        curves = list_curves(
            artifact_global_db,
            key,
            project_db=project_db,
            curve_type=ct,
            package_code=eff_pkg,
            scope=resolved_scope,
        )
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

    items = [
        {
            "curve_id": c.curve_id,
            "scope": c.scope.value,
            "base_electrical_key": c.base_electrical_key,
            "package_code": c.package_code,
            "curve_type": c.curve_type.value,
            "x_key": c.x_key,
            "x_unit": c.x_unit,
            "y_key": c.y_key,
            "y_unit": c.y_unit,
            "domain_min": c.domain_min,
            "domain_max": c.domain_max,
            "point_count": len(c.points),
            "source_tier": c.source_tier.value,
            "source_vendor": c.source_vendor,
            "source_blob_sha256": c.source_blob_sha256,
        }
        for c in curves
    ]
    rows = [
        (
            c.curve_id[:12],
            f"{c.curve_type.value} | [{c.domain_min:g}, {c.domain_max:g}] {c.x_unit} "
            f"| {len(c.points)} pts | {c.source_tier.value} ({c.scope.value})",
        )
        for c in curves
    ]
    emit_envelope(
        {
            "base_electrical_key": key,
            "count": len(items),
            "curves": items,
        },
        ok=True,
        meta=EnvelopeMeta(cache_hit=bool(items), timing_ms=_elapsed_ms(started)),
        json_output=json_out,
        title=title,
        rows=rows if rows else [("curves", "0 matching curves")],
    )


@curve_app.command("get")
def curve_get(
    curve_id: Annotated[str, typer.Argument(help="Curve identifier (curve_id).")],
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
    """Inspect a full behavioral curve record including all normalized SI sample points."""
    started = time.perf_counter()
    title = "epf curve get"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)
    resolved_scope = _parse_scope(scope, started=started, json_out=json_out, title=title)
    global_db_path, _, project_db_path, _ = _resolve_storage_paths(
        project_root=project_root, started=started, json_out=json_out, title=title
    )

    global_db: Database | None = None
    project_db: Database | None = None
    try:
        global_db, project_db = _open_read_dbs(global_db_path, project_db_path, resolved_scope)
        curve = get_curve(global_db, curve_id, project_db=project_db, scope=resolved_scope)
    except CurveError as exc:
        emit_envelope(
            {"error": str(exc), "curve_id": curve_id},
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

    if curve is None:
        msg = f"Curve not found: {curve_id!r}"
        emit_envelope(
            {"error": msg, "curve_id": curve_id},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return

    emit_envelope(
        curve.model_dump(mode="json"),
        ok=True,
        meta=EnvelopeMeta(cache_hit=True, timing_ms=_elapsed_ms(started)),
        json_output=json_out,
        title=title,
    )


@curve_app.command("eval")
def curve_eval(
    mpn: Annotated[str, typer.Argument(help="MPN or canonical base_electrical_key.")],
    curve_type: Annotated[
        str,
        typer.Option("--type", "-t", help="Curve type to evaluate."),
    ],
    at: Annotated[
        str,
        typer.Option(
            "--at",
            help="X operating point with optional SI unit (e.g. '3.8V', '100kHz').",
        ),
    ],
    package: Annotated[
        str | None,
        typer.Option("--package", "-p", help="Optional package code filter."),
    ] = None,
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
    """Evaluate a stored behavioral curve at an SI operating point."""
    started = time.perf_counter()
    title = "epf curve eval"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)
    ct = _parse_curve_type(curve_type, started=started, json_out=json_out, title=title)
    resolved_scope = _parse_scope(scope, started=started, json_out=json_out, title=title)

    expected_dim = CURVE_TYPE_DEFAULTS[ct][2]
    try:
        qty = parse_quantity(at)
        if expected_dim and qty.dimension not in ("dimensionless", expected_dim):
            raise UnitParseError(
                f"Unit dimension mismatch for {ct.value}: expected {expected_dim!r}, "
                f"got {qty.dimension!r} from {at!r}."
            )
    except UnitParseError as exc:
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

    global_db_path, _, project_db_path, _ = _resolve_storage_paths(
        project_root=project_root, started=started, json_out=json_out, title=title
    )

    global_db: Database | None = None
    project_db: Database | None = None
    try:
        global_db, project_db = _open_read_dbs(
            global_db_path,
            project_db_path,
            resolved_scope,
            include_global_for_identity=True,
        )
        key, eff_pkg = _resolve_target_for_read(
            mpn,
            package=package,
            global_db=global_db,
            project_db=project_db,
        )
        artifact_global_db = None if resolved_scope == Scope.PROJECT else global_db
        curves = list_curves(
            artifact_global_db,
            key,
            project_db=project_db,
            curve_type=ct,
            package_code=eff_pkg,
            scope=resolved_scope,
        )
        # Enforce strict canonical key & package applicability (unknown package never matches
        # a package-specific curve; package-neutral curves apply to any package).
        curves = [
            c
            for c in curves
            if c.base_electrical_key == key and package_matches_candidate(c.package_code, eff_pkg)
        ]
        if not curves:
            pkg_hint = (
                f" for package {eff_pkg!r}"
                if eff_pkg
                else " (specify --package if only package-specific curves are stored)"
            )
            msg = f"No applicable {ct.value!r} curve found for {key!r}{pkg_hint}."
            emit_envelope(
                {"error": msg, "base_electrical_key": key, "curve_type": ct.value},
                ok=False,
                warnings=[msg],
                meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
                json_output=json_out,
                title=title,
                exit_code=ExitCode.USAGE_ERROR,
            )
            return

        # Prefer project scope, then in-domain coverage, then exact package, then highest trust.
        pkg_upper = normalize_package_code(eff_pkg)
        curves.sort(
            key=lambda c: (
                0 if c.scope == Scope.PROJECT else 1,
                0 if (c.domain_min <= qty.value <= c.domain_max) else 1,
                0 if (pkg_upper and normalize_package_code(c.package_code) == pkg_upper) else 1,
                c.source_tier.rank,
                -c.updated_at.timestamp(),
            )
        )
        best = curves[0]
        eval_res = evaluate_curve(best, qty.value)
    except CurveError as exc:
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

    warnings: list[str] = []
    if eval_res.extrapolated:
        warnings.append(
            f"EXTRAPOLATED_OUT_OF_DOMAIN: requested {eval_res.x_value:g} {best.x_unit} "
            f"is outside measured [{eval_res.domain_min:g}, {eval_res.domain_max:g}] "
            f"{best.x_unit}."
        )

    payload = {
        **eval_res.model_dump(mode="json"),
        "base_electrical_key": best.base_electrical_key,
        "package_code": best.package_code,
        "curve_type": best.curve_type.value,
        "scope": best.scope.value,
    }
    emit_envelope(
        payload,
        ok=True,
        warnings=warnings,
        meta=EnvelopeMeta(cache_hit=True, timing_ms=_elapsed_ms(started)),
        json_output=json_out,
        title=title,
    )


@model_app.command("link")
def model_link(
    mpn: Annotated[str, typer.Argument(help="MPN or canonical base_electrical_key.")],
    model_type: Annotated[
        str,
        typer.Option(
            "--type",
            "-t",
            help="Model type: spice, ibis, s2p, s4p, touchstone, or other.",
        ),
    ],
    file_path: Annotated[
        Path,
        typer.Option("--file", "-f", help="Path to simulation model file."),
    ],
    package: Annotated[
        str | None,
        typer.Option("--package", "-p", help="Optional canonical package code."),
    ] = None,
    source_url: Annotated[
        str | None,
        typer.Option("--source-url", help="Optional upstream vendor URL for provenance."),
    ] = None,
    scope: Annotated[
        str | None,
        typer.Option(
            "--scope",
            help="Optional storage scope: global or project (auto-detected if omitted).",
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
    """Content-address and link a SPICE, IBIS, S2P/S4P, or Touchstone model to a component."""
    started = time.perf_counter()
    title = "epf model link"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)
    mtype = _parse_model_type(model_type, started=started, json_out=json_out, title=title)
    explicit_scope = _parse_scope(scope, started=started, json_out=json_out, title=title)

    global_db_path, global_blobs_dir, project_db_path, project_blobs_dir = _resolve_storage_paths(
        project_root=project_root, started=started, json_out=json_out, title=title
    )

    try:
        key, eff_pkg, eff_scope = _resolve_target_for_write(
            mpn,
            package=package,
            explicit_scope=explicit_scope,
            global_db_path=global_db_path,
            project_db_path=project_db_path,
        )
    except CurveError as exc:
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

    ro_proj_db: Database | None = None
    target_db: Database | None = None
    try:
        if eff_scope == Scope.PROJECT:
            target_db = Database(project_db_path)
            target_db.migrate()
            target_blobs = BlobStore(project_blobs_dir)
            link = link_simulation_model(
                target_db,
                target_blobs,
                key,
                mtype,
                expand_user_path(file_path),
                package_code=eff_pkg,
                source_url=source_url,
                scope=Scope.PROJECT,
            )
        else:
            if project_db_path.is_file():
                ro_proj_db = Database(project_db_path, read_only=True)
            proj_blobs = BlobStore(project_blobs_dir) if project_blobs_dir.is_dir() else None
            target_blobs = BlobStore(global_blobs_dir)
            target_db = Database(global_db_path)
            target_db.migrate()
            link = link_simulation_model(
                target_db,
                target_blobs,
                key,
                mtype,
                expand_user_path(file_path),
                package_code=eff_pkg,
                source_url=source_url,
                scope=Scope.GLOBAL,
                project_db=ro_proj_db,
                project_blobs=proj_blobs,
                global_blobs=target_blobs,
            )
    except (CurveError, ValidationError, ValueError) as exc:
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
    finally:
        if ro_proj_db is not None:
            ro_proj_db.close()
        if target_db is not None:
            target_db.close()

    emit_envelope(
        link.model_dump(mode="json"),
        ok=True,
        meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
        json_output=json_out,
        title=title,
    )


@model_app.command("list")
def model_list(
    mpn: Annotated[str, typer.Argument(help="MPN or canonical base_electrical_key.")],
    model_type: Annotated[
        str | None,
        typer.Option("--type", "-t", help="Optional model type filter."),
    ] = None,
    package: Annotated[
        str | None,
        typer.Option("--package", "-p", help="Optional package code filter."),
    ] = None,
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
    """List simulation models linked to a component."""
    started = time.perf_counter()
    title = "epf model list"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)
    mtype = (
        _parse_model_type(model_type, started=started, json_out=json_out, title=title)
        if model_type is not None
        else None
    )
    resolved_scope = _parse_scope(scope, started=started, json_out=json_out, title=title)
    global_db_path, _, project_db_path, _ = _resolve_storage_paths(
        project_root=project_root, started=started, json_out=json_out, title=title
    )

    global_db: Database | None = None
    project_db: Database | None = None
    try:
        global_db, project_db = _open_read_dbs(
            global_db_path,
            project_db_path,
            resolved_scope,
            include_global_for_identity=True,
        )
        key, eff_pkg = _resolve_target_for_read(
            mpn,
            package=package,
            global_db=global_db,
            project_db=project_db,
        )
        artifact_global_db = None if resolved_scope == Scope.PROJECT else global_db
        models = list_simulation_models(
            artifact_global_db,
            key,
            project_db=project_db,
            model_type=mtype,
            package_code=eff_pkg,
            scope=resolved_scope,
        )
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

    rows = [
        (
            m.model_id[:12],
            f"{m.model_type.value} | {m.filename or '-'} | {m.blob_sha256[:12]} ({m.scope.value})",
        )
        for m in models
    ]
    emit_envelope(
        {
            "base_electrical_key": key,
            "count": len(models),
            "models": [m.model_dump(mode="json") for m in models],
        },
        ok=True,
        meta=EnvelopeMeta(cache_hit=bool(models), timing_ms=_elapsed_ms(started)),
        json_output=json_out,
        title=title,
        rows=rows if rows else [("models", "0 linked models")],
    )


def register_curve_commands(app: typer.Typer) -> None:
    """Register the ``epf curve`` and ``epf model`` command subgroups on a Typer app."""
    app.add_typer(curve_app, name="curve")
    app.add_typer(model_app, name="model")


__all__ = [
    "curve_app",
    "model_app",
    "register_curve_commands",
]
