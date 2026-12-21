"""CLI commands for ``epf bom`` and ``epf part alternates`` (M5)."""

from __future__ import annotations

import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError

from epf.bom.alternates import find_alternates
from epf.bom.audit import _resolve_line_artifacts, audit_bom, matching_constraint_rules
from epf.bom.io import export_bom, import_bom
from epf.bom.lockfile import (
    build_bom_lockfile,
    diff_bom_lockfiles,
    load_bom_lockfile,
    write_bom_lockfile,
)
from epf.bom.models import (
    BomDocument,
    BomExportFormat,
    BomImportFormat,
    BomLine,
    BomSchemaError,
    ConstraintsDocument,
    PcbaProfile,
    load_bom_yaml,
    load_constraints_yaml,
    normalize_i2c_address,
    save_bom_yaml,
    save_constraints_yaml,
)
from epf.bom.pricing import price_bom_ladder
from epf.cli.output import emit_envelope, should_emit_json
from epf.cli.sourcing_cmd import _build_live_providers, _close_providers
from epf.core.config import ConfigError, EpfConfig, expand_user_path, load_config
from epf.core.db import Database, resolve_epf_home, resolve_project_db_path
from epf.core.models import EnvelopeMeta, ExitCode, Scope, SourceTier
from epf.openness.models import get_policy
from epf.sourcing.base import MissingCredentialsError, ProviderAdapter
from epf.sourcing.jlcpcb import JlcpcbCatalog

bom_app = typer.Typer(
    name="bom",
    help="Manage, validate, price, audit, lock, diff, import, and export BOMs.",
    no_args_is_help=True,
)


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


def _fail(
    msg: str,
    *,
    started: float,
    json_out: bool,
    title: str,
    exit_code: ExitCode,
) -> None:
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        {"error": msg},
        ok=False,
        warnings=[msg],
        meta=EnvelopeMeta(timing_ms=elapsed_ms),
        json_output=json_out,
        title=title,
        exit_code=exit_code,
    )
    raise AssertionError("unreachable")


def _load_runtime_paths(
    *,
    project_root: Path | None,
    started: float,
    json_out: bool,
    title: str,
) -> tuple[EpfConfig, Path, Path, Path, Path, Path]:
    try:
        cfg = load_config()
        epf_home = expand_user_path(
            cfg.epf_home if cfg.epf_home is not None else resolve_epf_home()
        )
        eff_root = (
            expand_user_path(project_root).resolve()
            if project_root is not None
            else Path.cwd().resolve()
        )
    except (ConfigError, RuntimeError) as exc:
        msg = str(exc) if isinstance(exc, ConfigError) else "Unable to expand home directory path"
        _fail(msg, started=started, json_out=json_out, title=title, exit_code=ExitCode.CONFIG_ERROR)
        raise AssertionError("unreachable") from None

    global_db_path = epf_home / "kb.sqlite"
    project_db_path = resolve_project_db_path(eff_root)
    jlcpcb_path = epf_home / "catalogs" / "jlcpcb.sqlite"
    openness_path = epf_home / "openness" / "upstream.sqlite"
    return cfg, epf_home, global_db_path, project_db_path, jlcpcb_path, openness_path


@contextmanager
def _open_readonly_sources(
    global_db_path: Path,
    project_db_path: Path,
    jlcpcb_path: Path,
    openness_path: Path,
) -> Iterator[tuple[Database | None, Database | None, JlcpcbCatalog | None, Path | None]]:
    """Open existing KB/project DBs strictly read-only without creating files or directories."""
    global_db: Database | None = None
    project_db: Database | None = None
    jlcpcb_cat: JlcpcbCatalog | None = None
    try:
        if global_db_path.is_file():
            global_db = Database(global_db_path, read_only=True)
        if project_db_path.is_file():
            project_db = Database(project_db_path, read_only=True)
        jlcpcb_cat = JlcpcbCatalog(jlcpcb_path) if jlcpcb_path.is_file() else None
        openness_db = openness_path if openness_path.is_file() else None
        yield global_db, project_db, jlcpcb_cat, openness_db
    finally:
        if jlcpcb_cat is not None:
            jlcpcb_cat.close()
        if project_db is not None:
            project_db.close()
        if global_db is not None:
            global_db.close()


def _parse_build_quantities(raw: str | None) -> list[int] | None:
    if raw is None or not raw.strip():
        return None
    result: list[int] = []
    for part in raw.split(","):
        tok = part.strip()
        if not tok:
            continue
        if not tok.isdigit():
            raise ValueError(f"Invalid build quantity {tok!r}; expected positive integer.")
        val = int(tok)
        if val < 1:
            raise ValueError(f"Invalid build quantity {val}; must be >= 1.")
        result.append(val)
    if not result:
        raise ValueError("At least one build quantity is required.")
    return sorted(set(result))


def _parse_pcba_profile(raw: str) -> PcbaProfile:
    try:
        return PcbaProfile(raw.strip().lower())
    except ValueError:
        valid = ", ".join(p.value for p in PcbaProfile)
        raise ValueError(f"Invalid --pcba profile {raw!r}; expected one of: {valid}.") from None


def _parse_scope(raw: str) -> Scope:
    try:
        return Scope(raw.strip().lower())
    except ValueError:
        raise ValueError(f"Invalid --scope {raw!r}; expected 'global' or 'project'.") from None


def _parse_min_trust(raw: str | None) -> SourceTier | None:
    if raw is None:
        return None
    try:
        return SourceTier(raw.strip().lower())
    except ValueError:
        valid = ", ".join(t.value for t in SourceTier)
        raise ValueError(f"Invalid --min-trust {raw!r}; expected one of: {valid}.") from None


def _load_optional_constraints(
    constraints_path: Path | None,
    *,
    explicit: bool,
) -> tuple[ConstraintsDocument | None, Path | None]:
    if constraints_path is None:
        return None, None
    if constraints_path.is_file():
        return load_constraints_yaml(constraints_path), constraints_path
    if explicit:
        raise BomSchemaError(f"Constraints file not found: {constraints_path}")
    return None, None


@bom_app.command("init")
def bom_init_command(
    bom_path: Annotated[
        Path,
        typer.Option("--bom", help="Path for bom.yaml."),
    ] = Path("bom.yaml"),
    constraints_path: Annotated[
        Path,
        typer.Option("--constraints", help="Path for constraints.yaml."),
    ] = Path("constraints.yaml"),
    project_name: Annotated[
        str | None,
        typer.Option("--project-name", help="Project name stored in bom.yaml."),
    ] = None,
    revision: Annotated[
        str,
        typer.Option("--revision", help="Hardware revision string."),
    ] = "rev-a",
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite existing bom.yaml / constraints.yaml."),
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
    """Create starter bom.yaml and constraints.yaml files."""
    started = time.perf_counter()
    title = "epf bom init"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    if bom_path.resolve() == constraints_path.resolve():
        _fail(
            "Refusing to write bom.yaml and constraints.yaml to the same path.",
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )

    if not force and (bom_path.exists() or constraints_path.exists()):
        existing = [str(p) for p in (bom_path, constraints_path) if p.exists()]
        _fail(
            f"Refusing to overwrite existing file(s): {', '.join(existing)} (pass --force).",
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )

    name = project_name.strip() if project_name and project_name.strip() else Path.cwd().name
    bom_doc = BomDocument(project_name=name, revision=revision)
    constraints_doc = ConstraintsDocument()
    try:
        save_bom_yaml(bom_doc, bom_path)
        save_constraints_yaml(constraints_doc, constraints_path)
    except BomSchemaError as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        {
            "project_name": name,
            "revision": revision,
            "bom_path": str(bom_path),
            "constraints_path": str(constraints_path),
        },
        ok=True,
        meta=EnvelopeMeta(timing_ms=elapsed_ms),
        json_output=json_out,
        title=title,
        rows=[("bom", str(bom_path)), ("constraints", str(constraints_path))],
    )


@bom_app.command("add")
def bom_add_command(
    refdes: Annotated[
        str,
        typer.Argument(help="Reference designator(s), e.g. 'U1' or 'C1,C2'."),
    ],
    mpn: Annotated[
        str,
        typer.Argument(help="Manufacturer Part Number (MPN)."),
    ],
    qty: Annotated[
        int | None,
        typer.Option("--qty", help="Quantity per board (defaults to refdes count)."),
    ] = None,
    manufacturer: Annotated[
        str | None,
        typer.Option("--manufacturer", help="Manufacturer name."),
    ] = None,
    package: Annotated[
        str | None,
        typer.Option("--package", help="Package code, e.g. 0402, DSBGA-6."),
    ] = None,
    category: Annotated[
        str | None,
        typer.Option("--category", help="Canonical category name."),
    ] = None,
    value: Annotated[
        str | None,
        typer.Option("--value", help="Component value label, e.g. 10uF."),
    ] = None,
    group: Annotated[
        str | None,
        typer.Option("--group", help="Logical group for constraints.yaml rules."),
    ] = None,
    bus: Annotated[
        str | None,
        typer.Option("--bus", help="Bus segment name, e.g. I2C1_1V8."),
    ] = None,
    i2c_addr: Annotated[
        str | None,
        typer.Option("--i2c-addr", help="7-bit I2C address, e.g. 0x68."),
    ] = None,
    io_voltage: Annotated[
        float | None,
        typer.Option("--io-voltage", help="I/O voltage in volts, e.g. 1.8."),
    ] = None,
    scope: Annotated[
        str,
        typer.Option("--scope", help="Part scope: global or project."),
    ] = "global",
    dnp: Annotated[
        bool,
        typer.Option("--dnp", help="Mark line Do-Not-Populate."),
    ] = False,
    bom_path: Annotated[
        Path,
        typer.Option("--bom", help="Path to bom.yaml."),
    ] = Path("bom.yaml"),
    json_flag: Annotated[
        bool,
        typer.Option("--json", help="Emit structured JSON envelope."),
    ] = False,
    fmt: Annotated[
        str | None,
        typer.Option("--format", help="Output format: json or table."),
    ] = None,
) -> None:
    """Append a component line to bom.yaml."""
    started = time.perf_counter()
    title = "epf bom add"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    try:
        parsed_scope = _parse_scope(scope)
        norm_addr = normalize_i2c_address(i2c_addr) if i2c_addr is not None else None
        bom_doc = load_bom_yaml(bom_path) if bom_path.is_file() else BomDocument()
        line = BomLine(
            refdes=refdes,  # type: ignore[arg-type]
            qty_per_board=qty if qty is not None else 0,
            mpn=mpn,
            manufacturer=manufacturer,
            package_code=package,
            category=category,
            value=value,
            group=group,
            dnp=dnp,
            scope=parsed_scope,
            bus_segment=bus,
            i2c_address=norm_addr,
            io_voltage_v=io_voltage,
        )
        updated = BomDocument.model_validate(
            {**bom_doc.model_dump(mode="python"), "lines": [*bom_doc.lines, line]}
        )
        save_bom_yaml(updated, bom_path)
    except (BomSchemaError, ValidationError, ValueError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        {
            "bom_path": str(bom_path),
            "line_count": len(updated.lines),
            "added": line.model_dump(mode="json"),
        },
        ok=True,
        meta=EnvelopeMeta(timing_ms=elapsed_ms),
        json_output=json_out,
        title=title,
        rows=[(line.line_id, f"{line.mpn} (qty={line.qty_per_board})")],
    )


@bom_app.command("import")
def bom_import_command(
    source_file: Annotated[
        Path,
        typer.Argument(help="Input KiCad CSV/XML, generic CSV, or JSON BOM file."),
    ],
    in_fmt: Annotated[
        str,
        typer.Option("--format", help="Import format: kicad, csv, or json."),
    ] = "kicad",
    bom_path: Annotated[
        Path,
        typer.Option("--bom", help="Destination bom.yaml path."),
    ] = Path("bom.yaml"),
    project_name: Annotated[
        str | None,
        typer.Option("--project-name", help="Override project name in output bom.yaml."),
    ] = None,
    merge: Annotated[
        bool,
        typer.Option("--merge", help="Append imported lines onto an existing bom.yaml."),
    ] = False,
    json_flag: Annotated[
        bool,
        typer.Option("--json", help="Emit structured JSON envelope."),
    ] = False,
) -> None:
    """Import an external BOM (KiCad CSV/XML, CSV, or JSON) into bom.yaml."""
    started = time.perf_counter()
    title = "epf bom import"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=None, started=started, title=title)

    try:
        imported = import_bom(
            source_file, BomImportFormat(in_fmt.strip().lower()), project_name=project_name
        )
        if merge and bom_path.is_file():
            existing = load_bom_yaml(bom_path)
            result_doc = BomDocument.model_validate(
                {
                    **existing.model_dump(mode="python"),
                    "lines": [*existing.lines, *imported.lines],
                }
            )
        else:
            result_doc = imported
        save_bom_yaml(result_doc, bom_path)
    except (BomSchemaError, ValidationError, ValueError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        {
            "source_file": str(source_file),
            "bom_path": str(bom_path),
            "imported_lines": len(imported.lines),
            "total_lines": len(result_doc.lines),
        },
        ok=True,
        meta=EnvelopeMeta(timing_ms=elapsed_ms),
        json_output=json_out,
        title=title,
        rows=[("imported", str(len(imported.lines))), ("bom", str(bom_path))],
    )


@bom_app.command("export")
def bom_export_command(
    out_fmt: Annotated[
        str,
        typer.Option("--format", help="Export format: digikey, jlcpcb, kicad, json, or csv."),
    ] = "json",
    qty: Annotated[
        int,
        typer.Option("--qty", help="Build quantity for export quantities."),
    ] = 1,
    no_attrition: Annotated[
        bool,
        typer.Option("--no-attrition", help="Exclude SMT attrition from export quantities."),
    ] = False,
    out_path: Annotated[
        Path | None,
        typer.Option("--out", help="Write exported content atomically to this file."),
    ] = None,
    bom_path: Annotated[
        Path,
        typer.Option("--bom", help="Path to bom.yaml."),
    ] = Path("bom.yaml"),
    project_root: Annotated[
        Path | None,
        typer.Option("--project-root", help="Hardware project root for .epf/ overlay."),
    ] = None,
    json_flag: Annotated[
        bool,
        typer.Option("--json", help="Emit structured JSON envelope."),
    ] = False,
) -> None:
    """Export bom.yaml to DigiKey, JLCPCB, KiCad, JSON, or generic CSV (read-only on DBs)."""
    started = time.perf_counter()
    title = "epf bom export"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=None, started=started, title=title)

    if qty < 1:
        _fail(
            f"Invalid --qty {qty}; must be >= 1.",
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )

    try:
        export_fmt = BomExportFormat(out_fmt.strip().lower())
        bom_doc = load_bom_yaml(bom_path)
    except (BomSchemaError, ValueError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )

    _cfg, _home, global_db_path, project_db_path, jlcpcb_path, openness_path = _load_runtime_paths(
        project_root=project_root, started=started, json_out=json_out, title=title
    )
    try:
        with _open_readonly_sources(
            global_db_path, project_db_path, jlcpcb_path, openness_path
        ) as (global_db, project_db, jlcpcb_cat, _openness_db):
            res = export_bom(
                bom_doc,
                export_fmt,
                build_qty=qty,
                include_attrition=not no_attrition,
                global_db=global_db,
                project_db=project_db,
                jlcpcb_catalog=jlcpcb_cat,
                output_path=out_path,
            )
    except (BomSchemaError, sqlite3.DatabaseError) as exc:
        code = (
            ExitCode.CONFIG_ERROR
            if isinstance(exc, sqlite3.DatabaseError)
            else ExitCode.USAGE_ERROR
        )
        _fail(str(exc), started=started, json_out=json_out, title=title, exit_code=code)

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        res.model_dump(mode="json"),
        ok=True,
        warnings=res.warnings,
        meta=EnvelopeMeta(cache_hit=True, timing_ms=elapsed_ms),
        json_output=json_out,
        title=title,
        rows=[("format", res.format.value), ("rows", str(res.row_count))],
    )


@bom_app.command("check")
def bom_check_command(
    strict: Annotated[
        bool,
        typer.Option("--strict", help="Fail gate on unknowns, unverified pinmaps, or errata."),
    ] = False,
    openness: Annotated[
        str | None,
        typer.Option("--openness", help="Openness policy preset (e.g. open-phone-strict)."),
    ] = None,
    bom_path: Annotated[
        Path,
        typer.Option("--bom", help="Path to bom.yaml."),
    ] = Path("bom.yaml"),
    constraints_path: Annotated[
        Path | None,
        typer.Option("--constraints", help="Path to constraints.yaml."),
    ] = None,
    project_root: Annotated[
        Path | None,
        typer.Option("--project-root", help="Hardware project root for .epf/ overlay."),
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
    """Audit BOM lines against constraints, bus/domain rules, pin-truth, ECAD & openness."""
    started = time.perf_counter()
    title = "epf bom check"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    try:
        if openness is not None:
            get_policy(openness)
        bom_doc = load_bom_yaml(bom_path)
        eff_c_path = constraints_path if constraints_path is not None else Path("constraints.yaml")
        constraints_doc, _ = _load_optional_constraints(
            eff_c_path, explicit=constraints_path is not None
        )
    except (BomSchemaError, ValueError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )

    _cfg, _home, global_db_path, project_db_path, jlcpcb_path, openness_path = _load_runtime_paths(
        project_root=project_root, started=started, json_out=json_out, title=title
    )
    try:
        with _open_readonly_sources(
            global_db_path, project_db_path, jlcpcb_path, openness_path
        ) as (global_db, project_db, jlcpcb_cat, openness_db):
            report = audit_bom(
                bom_doc,
                constraints=constraints_doc,
                global_db=global_db,
                project_db=project_db,
                jlcpcb_catalog=jlcpcb_cat,
                openness_db_path=openness_db,
                openness_policy=openness,
                strict=strict,
            )
    except (sqlite3.DatabaseError, ValueError) as exc:
        code = (
            ExitCode.CONFIG_ERROR
            if isinstance(exc, sqlite3.DatabaseError)
            else ExitCode.USAGE_ERROR
        )
        _fail(str(exc), started=started, json_out=json_out, title=title, exit_code=code)

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    exit_code = ExitCode.OK if report.ok else ExitCode.GATE_FAIL
    rows = [(f.code.value, f.message) for f in report.all_flags[:20]]
    emit_envelope(
        report.model_dump(mode="json"),
        ok=report.ok,
        warnings=report.warnings,
        meta=EnvelopeMeta(cache_hit=True, timing_ms=elapsed_ms),
        json_output=json_out,
        title=title,
        rows=rows if rows else [("status", "ok (0 flags)")],
        exit_code=exit_code,
    )


@bom_app.command("price")
def bom_price_command(
    qty: Annotated[
        str | None,
        typer.Option("--qty", help="Comma-separated build quantities, e.g. 5,100,1000,10000."),
    ] = None,
    pcba: Annotated[
        str,
        typer.Option("--pcba", help="PCBA feeder-fee profile: none or jlcpcb."),
    ] = "none",
    bom_path: Annotated[
        Path,
        typer.Option("--bom", help="Path to bom.yaml."),
    ] = Path("bom.yaml"),
    project_root: Annotated[
        Path | None,
        typer.Option("--project-root", help="Hardware project root for .epf/ overlay."),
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
    """Compute packaging-aware BOM pricing and multi-quantity build ladders (read-only)."""
    started = time.perf_counter()
    title = "epf bom price"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    try:
        build_qtys = _parse_build_quantities(qty)
        pcba_profile = _parse_pcba_profile(pcba)
        bom_doc = load_bom_yaml(bom_path)
    except (BomSchemaError, ValueError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )

    _cfg, _home, global_db_path, project_db_path, jlcpcb_path, openness_path = _load_runtime_paths(
        project_root=project_root, started=started, json_out=json_out, title=title
    )
    try:
        with _open_readonly_sources(
            global_db_path, project_db_path, jlcpcb_path, openness_path
        ) as (global_db, project_db, jlcpcb_cat, _openness_db):
            report = price_bom_ladder(
                bom_doc,
                build_quantities=build_qtys,
                global_db=global_db,
                project_db=project_db,
                jlcpcb_catalog=jlcpcb_cat,
                pcba_profile=pcba_profile,
                fee_schedule=bom_doc.pcba_fees,
            )
    except sqlite3.DatabaseError as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    rows = [
        (
            f"qty={t.build_qty}",
            f"amort={t.amortized_per_board} {t.currency}/bd | outlay={t.total_cash_outlay}",
        )
        for t in report.tiers
    ]
    emit_envelope(
        report.model_dump(mode="json"),
        ok=True,
        warnings=report.warnings,
        meta=EnvelopeMeta(cache_hit=True, timing_ms=elapsed_ms),
        json_output=json_out,
        title=title,
        rows=rows,
    )


@bom_app.command("risk")
def bom_risk_command(
    strict: Annotated[
        bool,
        typer.Option("--strict", help="Fail gate on unknowns, unverified pinmaps, or errata."),
    ] = False,
    openness: Annotated[
        str | None,
        typer.Option("--openness", help="Openness policy preset."),
    ] = None,
    qty: Annotated[
        str | None,
        typer.Option("--qty", help="Comma-separated build quantities for cliff/MOQ checks."),
    ] = None,
    pcba: Annotated[
        str,
        typer.Option("--pcba", help="PCBA feeder-fee profile: none or jlcpcb."),
    ] = "none",
    bom_path: Annotated[
        Path,
        typer.Option("--bom", help="Path to bom.yaml."),
    ] = Path("bom.yaml"),
    constraints_path: Annotated[
        Path | None,
        typer.Option("--constraints", help="Path to constraints.yaml."),
    ] = None,
    project_root: Annotated[
        Path | None,
        typer.Option("--project-root", help="Hardware project root for .epf/ overlay."),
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
    """Run unified supply + engineering + silicon-truth + openness BOM risk audit."""
    started = time.perf_counter()
    title = "epf bom risk"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    try:
        if openness is not None:
            get_policy(openness)
        build_qtys = _parse_build_quantities(qty)
        pcba_profile = _parse_pcba_profile(pcba)
        bom_doc = load_bom_yaml(bom_path)
        eff_c_path = constraints_path if constraints_path is not None else Path("constraints.yaml")
        constraints_doc, _ = _load_optional_constraints(
            eff_c_path, explicit=constraints_path is not None
        )
    except (BomSchemaError, ValueError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )

    _cfg, _home, global_db_path, project_db_path, jlcpcb_path, openness_path = _load_runtime_paths(
        project_root=project_root, started=started, json_out=json_out, title=title
    )
    try:
        with _open_readonly_sources(
            global_db_path, project_db_path, jlcpcb_path, openness_path
        ) as (global_db, project_db, jlcpcb_cat, openness_db):
            pricing = price_bom_ladder(
                bom_doc,
                build_quantities=build_qtys,
                global_db=global_db,
                project_db=project_db,
                jlcpcb_catalog=jlcpcb_cat,
                pcba_profile=pcba_profile,
                fee_schedule=bom_doc.pcba_fees,
            )
            report = audit_bom(
                bom_doc,
                constraints=constraints_doc,
                global_db=global_db,
                project_db=project_db,
                jlcpcb_catalog=jlcpcb_cat,
                pricing=pricing,
                openness_db_path=openness_db,
                openness_policy=openness,
                strict=strict,
            )
    except (sqlite3.DatabaseError, ValueError) as exc:
        code = (
            ExitCode.CONFIG_ERROR
            if isinstance(exc, sqlite3.DatabaseError)
            else ExitCode.USAGE_ERROR
        )
        _fail(str(exc), started=started, json_out=json_out, title=title, exit_code=code)

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    exit_code = ExitCode.OK if report.ok else ExitCode.GATE_FAIL
    warnings = list(dict.fromkeys([*pricing.warnings, *report.warnings]))
    rows = [(code, str(count)) for code, count in sorted(report.flag_counts.items())]
    emit_envelope(
        report.model_dump(mode="json"),
        ok=report.ok,
        warnings=warnings,
        meta=EnvelopeMeta(cache_hit=True, timing_ms=elapsed_ms),
        json_output=json_out,
        title=title,
        rows=rows if rows else [("risk", "0 flags")],
        exit_code=exit_code,
    )


@bom_app.command("lock")
def bom_lock_command(
    out_path: Annotated[
        Path,
        typer.Option("--out", help="Output path for bom.lock.json."),
    ] = Path("bom.lock.json"),
    qty: Annotated[
        str | None,
        typer.Option("--qty", help="Comma-separated build quantities."),
    ] = None,
    pcba: Annotated[
        str,
        typer.Option("--pcba", help="PCBA feeder-fee profile: none or jlcpcb."),
    ] = "none",
    openness: Annotated[
        str | None,
        typer.Option("--openness", help="Openness policy preset."),
    ] = None,
    bom_path: Annotated[
        Path,
        typer.Option("--bom", help="Path to bom.yaml."),
    ] = Path("bom.yaml"),
    constraints_path: Annotated[
        Path | None,
        typer.Option("--constraints", help="Path to constraints.yaml."),
    ] = None,
    project_root: Annotated[
        Path | None,
        typer.Option("--project-root", help="Hardware project root for .epf/ overlay."),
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
    """Write a deterministic, reproducible bom.lock.json snapshot (read-only on DBs)."""
    started = time.perf_counter()
    title = "epf bom lock"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    try:
        if openness is not None:
            get_policy(openness)
        build_qtys = _parse_build_quantities(qty)
        pcba_profile = _parse_pcba_profile(pcba)
        bom_doc = load_bom_yaml(bom_path)
        eff_c_path = constraints_path if constraints_path is not None else Path("constraints.yaml")
        constraints_doc, resolved_c_path = _load_optional_constraints(
            eff_c_path, explicit=constraints_path is not None
        )
    except (BomSchemaError, ValueError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )

    _cfg, _home, global_db_path, project_db_path, jlcpcb_path, openness_path = _load_runtime_paths(
        project_root=project_root, started=started, json_out=json_out, title=title
    )
    try:
        with _open_readonly_sources(
            global_db_path, project_db_path, jlcpcb_path, openness_path
        ) as (global_db, project_db, jlcpcb_cat, openness_db):
            pricing = price_bom_ladder(
                bom_doc,
                build_quantities=build_qtys,
                global_db=global_db,
                project_db=project_db,
                jlcpcb_catalog=jlcpcb_cat,
                pcba_profile=pcba_profile,
                fee_schedule=bom_doc.pcba_fees,
            )
            audit = audit_bom(
                bom_doc,
                constraints=constraints_doc,
                global_db=global_db,
                project_db=project_db,
                jlcpcb_catalog=jlcpcb_cat,
                pricing=pricing,
                openness_db_path=openness_db,
                openness_policy=openness,
                strict=False,
            )
            lockfile = build_bom_lockfile(
                bom_doc,
                pricing=pricing,
                audit=audit,
                constraints=constraints_doc,
                bom_path=bom_path,
                constraints_path=resolved_c_path,
                global_db=global_db,
                project_db=project_db,
            )
            write_bom_lockfile(lockfile, out_path)
    except (BomSchemaError, sqlite3.DatabaseError, ValueError) as exc:
        code = (
            ExitCode.CONFIG_ERROR
            if isinstance(exc, sqlite3.DatabaseError)
            else ExitCode.USAGE_ERROR
        )
        _fail(str(exc), started=started, json_out=json_out, title=title, exit_code=code)

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    warnings = list(dict.fromkeys([*pricing.warnings, *audit.warnings]))
    emit_envelope(
        {
            "lockfile_path": str(out_path),
            "lockfile": lockfile.model_dump(mode="json"),
        },
        ok=True,
        warnings=warnings,
        meta=EnvelopeMeta(cache_hit=True, timing_ms=elapsed_ms),
        json_output=json_out,
        title=title,
        rows=[("lockfile", str(out_path)), ("lines", str(len(lockfile.lines)))],
    )


@bom_app.command("diff")
def bom_diff_command(
    old_lock: Annotated[
        Path,
        typer.Argument(help="Baseline bom.lock.json path."),
    ],
    new_lock: Annotated[
        Path,
        typer.Argument(help="Updated bom.lock.json path."),
    ],
    fail_on_breaking: Annotated[
        bool,
        typer.Option("--fail-on-breaking", help="Exit 3 when breaking changes are detected."),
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
    """Diff two reproducible bom.lock.json snapshots."""
    started = time.perf_counter()
    title = "epf bom diff"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    try:
        old_obj = load_bom_lockfile(old_lock)
        new_obj = load_bom_lockfile(new_lock)
        report = diff_bom_lockfiles(old_obj, new_obj)
    except BomSchemaError as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    gate_failed = fail_on_breaking and report.has_breaking_changes
    exit_code = ExitCode.GATE_FAIL if gate_failed else ExitCode.OK
    rows = [
        (e.line_id, f"{e.kind} ({'breaking' if e.breaking else 'info'}): {e.summary}")
        for e in report.entries[:20]
    ]
    emit_envelope(
        report.model_dump(mode="json"),
        ok=not gate_failed,
        meta=EnvelopeMeta(cache_hit=True, timing_ms=elapsed_ms),
        json_output=json_out,
        title=title,
        rows=rows if rows else [("diff", "no changes")],
        exit_code=exit_code,
    )


def part_alternates_command(
    mpn: Annotated[
        str,
        typer.Argument(help="Target MPN to find alternates for."),
    ],
    bom_line: Annotated[
        str | None,
        typer.Option("--bom-line", help="Reference designator in bom.yaml to pull context/rules."),
    ] = None,
    bom_path: Annotated[
        Path | None,
        typer.Option("--bom", help="Path to bom.yaml (used with --bom-line)."),
    ] = None,
    constraints_path: Annotated[
        Path | None,
        typer.Option("--constraints", help="Path to constraints.yaml."),
    ] = None,
    where: Annotated[
        list[str] | None,
        typer.Option("--where", "-w", help="Typed SI constraint(s) to evaluate alternates."),
    ] = None,
    openness: Annotated[
        str | None,
        typer.Option("--openness", help="Openness policy preset."),
    ] = None,
    min_trust: Annotated[
        str | None,
        typer.Option("--min-trust", help="Minimum SourceTier for constraint checks."),
    ] = None,
    source: Annotated[
        str,
        typer.Option("--source", help="Source: auto, local, jlcpcb, digikey, or mouser."),
    ] = "auto",
    limit: Annotated[
        int,
        typer.Option("--limit", help="Maximum alternates returned (1-100)."),
    ] = 10,
    project_root: Annotated[
        Path | None,
        typer.Option("--project-root", help="Hardware project root for .epf/ overlay."),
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
    """Find and rank PinMap-compatible, constraint-checked alternate parts."""
    started = time.perf_counter()
    title = f"epf part alternates {mpn}"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    src_norm = source.strip().lower()
    if src_norm not in ("auto", "local", "jlcpcb", "lcsc", "digikey", "mouser"):
        _fail(
            f"Invalid --source {source!r}; expected auto, local, jlcpcb, lcsc, digikey, or mouser.",
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
    if not (1 <= limit <= 100):
        _fail(
            f"Invalid --limit {limit}; must be between 1 and 100.",
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )

    try:
        min_trust_tier = _parse_min_trust(min_trust)
        if openness is not None:
            get_policy(openness)

        matched_line: BomLine | None = None
        constraints_doc: ConstraintsDocument | None = None
        if bom_line is not None:
            target_bom = bom_path if bom_path is not None else Path("bom.yaml")
            bom_doc = load_bom_yaml(target_bom)
            target_ref = bom_line.strip().upper()
            for line in bom_doc.lines:
                if (
                    target_ref in {r.upper() for r in line.refdes}
                    or line.line_id.upper() == target_ref
                ):
                    matched_line = line
                    break
            if matched_line is None:
                raise BomSchemaError(f"BOM line {bom_line!r} not found in {target_bom}.")

            eff_c = constraints_path if constraints_path is not None else Path("constraints.yaml")
            constraints_doc, _ = _load_optional_constraints(
                eff_c, explicit=constraints_path is not None
            )
        elif constraints_path is not None:
            constraints_doc, _ = _load_optional_constraints(constraints_path, explicit=True)
    except (BomSchemaError, ValueError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )

    def _resolve_effective_constraints(
        eff_global_db: Database | None,
        eff_project_db: Database | None,
        eff_jlcpcb_cat: JlcpcbCatalog | None,
    ) -> tuple[list[str], str | None, SourceTier | None]:
        rule_where: list[str] = []
        rule_openness: str | None = None
        trust_candidates: list[SourceTier] = []
        if constraints_doc is not None:
            if constraints_doc.min_trust is not None:
                trust_candidates.append(constraints_doc.min_trust)
            if matched_line is not None:
                part_cat: str | None = None
                if matched_line.category is None:
                    resolved_part, _o, _c, _found = _resolve_line_artifacts(
                        matched_line,
                        global_db=eff_global_db,
                        project_db=eff_project_db,
                        jlcpcb_catalog=eff_jlcpcb_cat,
                    )
                    part_cat = resolved_part.category
                matched_rules = matching_constraint_rules(
                    matched_line, constraints_doc, part_category=part_cat
                )
            else:
                matched_rules = [
                    r
                    for r in constraints_doc.rules
                    if not r.refdes and r.group is None and r.category is None
                ]
            for rule in matched_rules:
                rule_where.extend(rule.where)
                if rule_openness is None and rule.openness_policy is not None:
                    rule_openness = rule.openness_policy
                if rule.min_trust is not None:
                    trust_candidates.append(rule.min_trust)
        combined_where = list(dict.fromkeys([*rule_where, *(where or [])]))
        eff_open = (
            openness
            if openness is not None
            else (
                rule_openness
                or (constraints_doc.openness_policy if constraints_doc is not None else None)
            )
        )
        eff_trust = (
            min_trust_tier
            if min_trust_tier is not None
            else (min(trust_candidates, key=lambda t: t.rank) if trust_candidates else None)
        )
        return combined_where, eff_open, eff_trust

    cfg, epf_home, global_db_path, project_db_path, jlcpcb_path, openness_path = (
        _load_runtime_paths(
            project_root=project_root, started=started, json_out=json_out, title=title
        )
    )

    try:
        if src_norm in ("digikey", "mouser"):
            # Explicit live provider calls need writable global_db only for quota persistence.
            with Database(global_db_path) as global_db:
                global_db.migrate()
                project_db: Database | None = None
                jlcpcb_cat: JlcpcbCatalog | None = None
                providers: list[ProviderAdapter] = []
                try:
                    if project_db_path.is_file():
                        project_db = Database(project_db_path, read_only=True)
                    jlcpcb_cat = JlcpcbCatalog(jlcpcb_path) if jlcpcb_path.is_file() else None
                    eff_where, eff_openness, eff_min_trust = _resolve_effective_constraints(
                        global_db, project_db, jlcpcb_cat
                    )
                    providers = _build_live_providers(global_db, cfg, epf_home, source=src_norm)
                    report = find_alternates(
                        mpn,
                        global_db=global_db,
                        project_db=project_db,
                        jlcpcb_catalog=jlcpcb_cat,
                        providers=providers,
                        bom_line=matched_line,
                        where=eff_where,
                        openness_policy=eff_openness,
                        openness_db_path=openness_path if openness_path.is_file() else None,
                        min_trust=eff_min_trust,
                        limit=limit,
                    )
                finally:
                    _close_providers(providers)
                    if jlcpcb_cat is not None:
                        jlcpcb_cat.close()
                    if project_db is not None:
                        project_db.close()
        else:
            # FU-014: offline auto/local/jlcpcb modes stay strictly read-only with 0 secret hooks!
            with _open_readonly_sources(
                global_db_path, project_db_path, jlcpcb_path, openness_path
            ) as (ro_global_db, ro_project_db, ro_jlcpcb_cat, openness_db):
                eff_gdb = None if src_norm in ("jlcpcb", "lcsc") else ro_global_db
                eff_pdb = None if src_norm in ("jlcpcb", "lcsc") else ro_project_db
                eff_jlc = None if src_norm == "local" else ro_jlcpcb_cat
                eff_where, eff_openness, eff_min_trust = _resolve_effective_constraints(
                    eff_gdb, eff_pdb, eff_jlc
                )
                report = find_alternates(
                    mpn,
                    global_db=eff_gdb,
                    project_db=eff_pdb,
                    jlcpcb_catalog=eff_jlc,
                    providers=None,
                    bom_line=matched_line,
                    where=eff_where,
                    openness_policy=eff_openness,
                    openness_db_path=openness_db,
                    min_trust=eff_min_trust,
                    limit=limit,
                )
    except MissingCredentialsError as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
    except (sqlite3.DatabaseError, ValueError) as exc:
        code = (
            ExitCode.CONFIG_ERROR
            if isinstance(exc, sqlite3.DatabaseError)
            else ExitCode.USAGE_ERROR
        )
        _fail(str(exc), started=started, json_out=json_out, title=title, exit_code=code)

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    rows = [
        (
            c.mpn,
            f"{c.verdict.value} | pin={c.pin_compatibility.value if c.pin_compatibility else '-'} "
            f"| score={c.rank_score}",
        )
        for c in report.candidates
    ]
    emit_envelope(
        report.model_dump(mode="json"),
        ok=True,
        warnings=report.warnings,
        meta=EnvelopeMeta(
            cache_hit=(src_norm not in ("digikey", "mouser")),
            degraded=report.degraded,
            timing_ms=elapsed_ms,
        ),
        json_output=json_out,
        title=title,
        rows=rows if rows else [("alternates", "0 candidates")],
    )


def register_bom_commands(app: typer.Typer, part_app: typer.Typer) -> None:
    """Register ``epf bom`` and ``epf part alternates`` onto the CLI."""
    app.add_typer(bom_app, name="bom")
    part_app.command("alternates")(part_alternates_command)


__all__ = [
    "bom_app",
    "part_alternates_command",
    "register_bom_commands",
]
