"""Typer CLI subcommands for ``epf collateral`` and ``epf pack`` (M7c)."""

from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path
from typing import Annotated, NoReturn

import typer
from pydantic import ValidationError

from epf.cli.output import emit_envelope, should_emit_json
from epf.core.blobs import BlobError, BlobStore
from epf.core.config import ConfigError
from epf.core.db import Database
from epf.core.models import EnvelopeMeta, ExitCode, Scope
from epf.openness.store import resolve_openness_db_path
from epf.silicon_truth.collateral import (
    CollateralSeverity,
    CollateralType,
    DesignCollateral,
    add_collateral,
    delete_collateral,
    get_collateral,
    list_collateral,
    resolve_collateral_base_key,
)
from epf.silicon_truth.service import resolve_global_store_paths, resolve_project_store_paths
from epf.silicon_truth.spec_pack import (
    NdaPackExportError,
    PackIntegrityError,
    SpecPackError,
    ToSViolationError,
    export_spec_pack,
    import_spec_pack,
    verify_spec_pack,
)

collateral_app = typer.Typer(
    name="collateral",
    help="Manage Layer-D design collateral (errata, PCNs, EOL notices, app notes, EVM BOMs).",
    no_args_is_help=True,
)

pack_app = typer.Typer(
    name="pack",
    help="Export, verify, and import ToS-safe, NDA-safe portable engineering spec packs.",
    no_args_is_help=True,
)


def register_collateral_commands(app: typer.Typer) -> None:
    """Attach ``collateral`` and ``pack`` subcommand groups to the root Typer app."""
    app.add_typer(collateral_app, name="collateral")
    app.add_typer(pack_app, name="pack")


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
    message: str,
    *,
    started: float,
    json_out: bool,
    title: str,
    exit_code: ExitCode,
) -> NoReturn:
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        {"error": message},
        ok=False,
        warnings=[message],
        meta=EnvelopeMeta(timing_ms=elapsed_ms),
        json_output=json_out,
        title=title,
        exit_code=exit_code,
    )
    raise AssertionError("unreachable")


def _parse_scope(raw: str) -> Scope:
    try:
        return Scope(raw.strip().lower())
    except ValueError as exc:
        raise ValueError(f"Invalid scope {raw!r}; expected 'global' or 'project'.") from exc


def _resolve_target_key(
    mpn_or_key: str,
    *,
    manufacturer: str | None = None,
    global_db: Database | None,
    project_db: Database | None,
    require_canonical: bool = True,
) -> str:
    return resolve_collateral_base_key(
        mpn_or_key,
        manufacturer=manufacturer,
        global_db=global_db,
        project_db=project_db,
        require_canonical=require_canonical,
    )


@collateral_app.command("add")
def collateral_add(
    mpn: Annotated[str, typer.Argument(help="MPN or canonical base_electrical_key.")],
    collateral_type: Annotated[
        str,
        typer.Option(
            "--type",
            help="Collateral type: errata, pcn, eol_notice, app_note, evm_bom, ref_schematic.",
        ),
    ],
    title: Annotated[str, typer.Option("--title", help="Concise collateral title.")],
    manufacturer: Annotated[
        str | None,
        typer.Option(
            "--manufacturer",
            "-m",
            help="Manufacturer name to derive canonical base_electrical_key for unresolved MPNs.",
        ),
    ] = None,
    doc_code: Annotated[
        str | None,
        typer.Option("--doc-code", help="Vendor document/errata code (e.g. ES0514)."),
    ] = None,
    summary: Annotated[
        str | None,
        typer.Option("--summary", help="Optional engineering summary."),
    ] = None,
    severity: Annotated[
        str,
        typer.Option("--severity", help="Severity: info, warning, error, or critical."),
    ] = "warning",
    pins: Annotated[
        list[str] | None,
        typer.Option("--pin", help="Affected pin number or name (repeatable)."),
    ] = None,
    package: Annotated[
        str,
        typer.Option("--package", help="Package code scope (empty means all packages)."),
    ] = "",
    source_url: Annotated[
        str | None,
        typer.Option("--source-url", help="Public vendor source URL."),
    ] = None,
    blob_file: Annotated[
        Path | None,
        typer.Option("--file", help="Optional local file to attach into the BlobStore."),
    ] = None,
    scope: Annotated[
        str,
        typer.Option("--scope", help="Storage scope: global or project."),
    ] = "global",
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
    """Record a Layer-D design collateral item (errata, PCN, EOL notice, app note, EVM BOM)."""
    started = time.perf_counter()
    cmd_title = "epf collateral add"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=cmd_title)

    try:
        parsed_type = CollateralType(collateral_type.strip().lower())
        parsed_sev = CollateralSeverity(severity.strip().lower())
        parsed_scope = _parse_scope(scope)
        global_db_path, global_blobs_dir = resolve_global_store_paths()
        proj_db_path, proj_blobs_dir = resolve_project_store_paths(project_root)
    except (ConfigError, ValueError) as exc:
        code = ExitCode.CONFIG_ERROR if isinstance(exc, ConfigError) else ExitCode.USAGE_ERROR
        _fail(str(exc), started=started, json_out=json_out, title=cmd_title, exit_code=code)

    global_db_ro: Database | None = None
    project_db_ro: Database | None = None
    try:
        if global_db_path.is_file():
            global_db_ro = Database(global_db_path, read_only=True)
        if proj_db_path.is_file():
            project_db_ro = Database(proj_db_path, read_only=True)

        # Resolve and validate canonical identity before creating/mutating any DB or blob store.
        base_key = _resolve_target_key(
            mpn,
            manufacturer=manufacturer,
            global_db=global_db_ro,
            project_db=project_db_ro,
            require_canonical=True,
        )
        record = DesignCollateral(
            scope=parsed_scope,
            base_electrical_key=base_key,
            package_code=package.strip(),
            collateral_type=parsed_type,
            doc_code=doc_code,
            title=title,
            summary=summary,
            severity=parsed_sev,
            affected_pins=list(pins or ()),
            source_url=source_url,
        )

        if parsed_scope == Scope.GLOBAL:
            if global_db_ro is not None:
                global_db_ro.close()
                global_db_ro = None
            with Database(global_db_path) as target_db:
                target_db.migrate()
                saved = add_collateral(
                    target_db,
                    record,
                    blob_path=blob_file,
                    blobs=BlobStore(global_blobs_dir) if blob_file is not None else None,
                    project_db=project_db_ro,
                    project_blobs=BlobStore(proj_blobs_dir) if proj_blobs_dir.is_dir() else None,
                    global_blobs=BlobStore(global_blobs_dir) if global_blobs_dir.is_dir() else None,
                )
        else:
            if project_db_ro is not None:
                project_db_ro.close()
                project_db_ro = None
            with Database(proj_db_path) as target_db:
                target_db.migrate()
                saved = add_collateral(
                    target_db,
                    record,
                    blob_path=blob_file,
                    blobs=BlobStore(proj_blobs_dir) if blob_file is not None else None,
                )
    except (BlobError, ValidationError, ValueError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=cmd_title,
            exit_code=ExitCode.USAGE_ERROR,
        )
    except sqlite3.DatabaseError as exc:
        _fail(
            f"Database error: {exc}",
            started=started,
            json_out=json_out,
            title=cmd_title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
    finally:
        if global_db_ro is not None:
            global_db_ro.close()
        if project_db_ro is not None:
            project_db_ro.close()

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        saved.model_dump(mode="json"),
        ok=True,
        meta=EnvelopeMeta(timing_ms=elapsed_ms),
        json_output=json_out,
        title=cmd_title,
        rows=[
            ("collateral_id", saved.collateral_id),
            ("base_electrical_key", saved.base_electrical_key),
            ("type", saved.collateral_type.value),
            ("severity", saved.severity.value),
            ("title", saved.title),
        ],
    )


@collateral_app.command("list")
def collateral_list(
    mpn: Annotated[str, typer.Argument(help="MPN or canonical base_electrical_key.")],
    manufacturer: Annotated[
        str | None,
        typer.Option(
            "--manufacturer",
            "-m",
            help="Manufacturer name to disambiguate or derive canonical base_electrical_key.",
        ),
    ] = None,
    collateral_type: Annotated[
        str | None,
        typer.Option("--type", help="Filter by collateral type."),
    ] = None,
    package: Annotated[
        str | None,
        typer.Option("--package", help="Filter by package code."),
    ] = None,
    scope: Annotated[
        str | None,
        typer.Option("--scope", help="Restrict to global or project scope."),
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
    """List Layer-D design collateral records for a part."""
    started = time.perf_counter()
    cmd_title = "epf collateral list"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=cmd_title)

    try:
        parsed_type = (
            CollateralType(collateral_type.strip().lower()) if collateral_type is not None else None
        )
        parsed_scope = _parse_scope(scope) if scope is not None else None
        global_db_path, _ = resolve_global_store_paths()
        proj_db_path, _ = resolve_project_store_paths(project_root)
    except (ConfigError, ValueError) as exc:
        code = ExitCode.CONFIG_ERROR if isinstance(exc, ConfigError) else ExitCode.USAGE_ERROR
        _fail(str(exc), started=started, json_out=json_out, title=cmd_title, exit_code=code)

    global_db: Database | None = None
    project_db: Database | None = None
    try:
        if parsed_scope != Scope.PROJECT and global_db_path.is_file():
            global_db = Database(global_db_path, read_only=True)
        if parsed_scope != Scope.GLOBAL and proj_db_path.is_file():
            project_db = Database(proj_db_path, read_only=True)
        base_key = _resolve_target_key(
            mpn,
            manufacturer=manufacturer,
            global_db=global_db,
            project_db=project_db,
            require_canonical=True,
        )
        items = list_collateral(
            global_db,
            base_electrical_key=base_key,
            package_code=package,
            collateral_type=parsed_type,
            scope=parsed_scope,
            project_db=project_db,
        )
    except (BlobError, ValueError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=cmd_title,
            exit_code=ExitCode.USAGE_ERROR,
        )
    except sqlite3.DatabaseError as exc:
        _fail(
            f"Database error: {exc}",
            started=started,
            json_out=json_out,
            title=cmd_title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
    finally:
        if global_db is not None:
            global_db.close()
        if project_db is not None:
            project_db.close()

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        {
            "base_electrical_key": base_key,
            "count": len(items),
            "items": [item.model_dump(mode="json") for item in items],
        },
        ok=True,
        meta=EnvelopeMeta(cache_hit=True, timing_ms=elapsed_ms),
        json_output=json_out,
        title=cmd_title,
        rows=[(it.collateral_id[:8], f"{it.collateral_type.value}: {it.title}") for it in items]
        or [("items", "0")],
    )


@collateral_app.command("get")
def collateral_get(
    collateral_id: Annotated[str, typer.Argument(help="Collateral record ID.")],
    scope: Annotated[
        str | None,
        typer.Option("--scope", help="Restrict lookup to global or project scope."),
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
    """Fetch a single Layer-D design collateral record by ID."""
    started = time.perf_counter()
    cmd_title = "epf collateral get"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=cmd_title)

    try:
        parsed_scope = _parse_scope(scope) if scope is not None else None
        global_db_path, _ = resolve_global_store_paths()
        proj_db_path, _ = resolve_project_store_paths(project_root)
    except (ConfigError, ValueError) as exc:
        code = ExitCode.CONFIG_ERROR if isinstance(exc, ConfigError) else ExitCode.USAGE_ERROR
        _fail(str(exc), started=started, json_out=json_out, title=cmd_title, exit_code=code)

    global_db: Database | None = None
    project_db: Database | None = None
    try:
        if parsed_scope != Scope.PROJECT and global_db_path.is_file():
            global_db = Database(global_db_path, read_only=True)
        if parsed_scope != Scope.GLOBAL and proj_db_path.is_file():
            project_db = Database(proj_db_path, read_only=True)
        found = get_collateral(
            global_db,
            collateral_id,
            scope=parsed_scope,
            project_db=project_db,
        )
    except (BlobError, ValueError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=cmd_title,
            exit_code=ExitCode.USAGE_ERROR,
        )
    except sqlite3.DatabaseError as exc:
        _fail(
            f"Database error: {exc}",
            started=started,
            json_out=json_out,
            title=cmd_title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
    finally:
        if global_db is not None:
            global_db.close()
        if project_db is not None:
            project_db.close()

    if found is None:
        _fail(
            f"Collateral record {collateral_id!r} not found.",
            started=started,
            json_out=json_out,
            title=cmd_title,
            exit_code=ExitCode.USAGE_ERROR,
        )

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        found.model_dump(mode="json"),
        ok=True,
        meta=EnvelopeMeta(cache_hit=True, timing_ms=elapsed_ms),
        json_output=json_out,
        title=cmd_title,
        rows=[
            ("collateral_id", found.collateral_id),
            ("base_electrical_key", found.base_electrical_key),
            ("type", found.collateral_type.value),
            ("severity", found.severity.value),
            ("title", found.title),
        ],
    )


@collateral_app.command("delete")
def collateral_delete(
    collateral_id: Annotated[str, typer.Argument(help="Collateral record ID to delete.")],
    scope: Annotated[
        str | None,
        typer.Option("--scope", help="Restrict deletion to global or project scope."),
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
    """Delete a single Layer-D design collateral record by ID with strict scope matching."""
    started = time.perf_counter()
    cmd_title = "epf collateral delete"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=cmd_title)

    try:
        parsed_scope = _parse_scope(scope) if scope is not None else None
        global_db_path, _ = resolve_global_store_paths()
        proj_db_path, _ = resolve_project_store_paths(project_root)
    except (ConfigError, ValueError) as exc:
        code = ExitCode.CONFIG_ERROR if isinstance(exc, ConfigError) else ExitCode.USAGE_ERROR
        _fail(str(exc), started=started, json_out=json_out, title=cmd_title, exit_code=code)

    global_db: Database | None = None
    project_db: Database | None = None
    try:
        if parsed_scope != Scope.PROJECT and global_db_path.is_file():
            global_db = Database(global_db_path)
        if parsed_scope != Scope.GLOBAL and proj_db_path.is_file():
            project_db = Database(proj_db_path)
        deleted = delete_collateral(
            global_db,
            collateral_id,
            scope=parsed_scope,
            project_db=project_db,
        )
    except (BlobError, ValueError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=cmd_title,
            exit_code=ExitCode.USAGE_ERROR,
        )
    except sqlite3.DatabaseError as exc:
        _fail(
            f"Database error: {exc}",
            started=started,
            json_out=json_out,
            title=cmd_title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
    finally:
        if global_db is not None:
            global_db.close()
        if project_db is not None:
            project_db.close()

    if not deleted:
        _fail(
            f"Collateral record {collateral_id!r} not found.",
            started=started,
            json_out=json_out,
            title=cmd_title,
            exit_code=ExitCode.USAGE_ERROR,
        )

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    cid = collateral_id.strip()
    emit_envelope(
        {
            "collateral_id": cid,
            "deleted": True,
            "scope": parsed_scope.value if parsed_scope is not None else None,
        },
        ok=True,
        meta=EnvelopeMeta(timing_ms=elapsed_ms),
        json_output=json_out,
        title=cmd_title,
        rows=[
            ("collateral_id", cid),
            ("deleted", "true"),
        ],
    )


@pack_app.command("export")
def pack_export(
    out: Annotated[Path, typer.Option("--out", help="Destination path (.json or .tar.gz).")],
    pack_format: Annotated[
        str | None,
        typer.Option("--pack-format", help="Pack format: json or tar.gz (inferred from --out)."),
    ] = None,
    mpns: Annotated[
        list[str] | None,
        typer.Option(
            "--mpn",
            help="Filter export to specific MPN/base_electrical_key (repeatable).",
        ),
    ] = None,
    openness_db: Annotated[
        Path | None,
        typer.Option("--openness-db", help="Optional path to openness/upstream.sqlite."),
    ] = None,
    project_root: Annotated[
        Path | None,
        typer.Option("--project-root", help="Optional project root to guard against NDA leaks."),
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
    """Export ToS-safe, NDA-safe durable engineering knowledge to a portable spec pack."""
    started = time.perf_counter()
    cmd_title = "epf pack export"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=cmd_title)

    try:
        global_db_path, global_blobs_dir = resolve_global_store_paths()
        proj_db_path, proj_blobs_dir = resolve_project_store_paths(project_root)
        eff_openness = openness_db if openness_db is not None else resolve_openness_db_path()
    except ConfigError as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=cmd_title,
            exit_code=ExitCode.CONFIG_ERROR,
        )

    if not global_db_path.is_file():
        _fail(
            f"Global database does not exist: {global_db_path}",
            started=started,
            json_out=json_out,
            title=cmd_title,
            exit_code=ExitCode.CONFIG_ERROR,
        )

    project_db_ro: Database | None = None
    try:
        if proj_db_path.is_file():
            project_db_ro = Database(proj_db_path, read_only=True)
        with Database(global_db_path, read_only=True) as global_db:
            report = export_spec_pack(
                global_db,
                out,
                pack_format=pack_format,
                mpn_filters=mpns,
                openness_db_path=eff_openness if eff_openness.is_file() else None,
                project_db=project_db_ro,
                project_blobs=BlobStore(proj_blobs_dir) if proj_blobs_dir.is_dir() else None,
                global_blobs=BlobStore(global_blobs_dir) if global_blobs_dir.is_dir() else None,
            )
    except (ToSViolationError, NdaPackExportError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=cmd_title,
            exit_code=ExitCode.GATE_FAIL,
        )
    except (SpecPackError, BlobError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=cmd_title,
            exit_code=ExitCode.USAGE_ERROR,
        )
    except sqlite3.DatabaseError as exc:
        _fail(
            f"Database error: {exc}",
            started=started,
            json_out=json_out,
            title=cmd_title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
    finally:
        if project_db_ro is not None:
            project_db_ro.close()

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        report.model_dump(mode="json"),
        ok=True,
        meta=EnvelopeMeta(timing_ms=elapsed_ms),
        json_output=json_out,
        title=cmd_title,
        rows=[
            ("out_path", report.out_path),
            ("format", report.format),
            ("sha256", report.sha256),
            ("claims", str(report.counts.get("claims", 0))),
            ("pinmaps", str(report.counts.get("pinmaps", 0))),
            ("collateral", str(report.counts.get("design_collateral", 0))),
        ],
    )


@pack_app.command("verify")
def pack_verify(
    pack_path: Annotated[Path, typer.Argument(help="Path to spec pack (.json or .tar.gz).")],
    json_flag: Annotated[
        bool,
        typer.Option("--json", help="Emit structured JSON envelope."),
    ] = False,
    fmt: Annotated[
        str | None,
        typer.Option("--format", help="Output format: json or table."),
    ] = None,
) -> None:
    """Verify integrity checksums, tar safety, ToS hygiene, and NDA safety of a spec pack."""
    started = time.perf_counter()
    cmd_title = "epf pack verify"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=cmd_title)

    try:
        report = verify_spec_pack(pack_path)
    except (
        ToSViolationError,
        NdaPackExportError,
        PackIntegrityError,
        SpecPackError,
        BlobError,
    ) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=cmd_title,
            exit_code=ExitCode.GATE_FAIL,
        )

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        report.model_dump(mode="json"),
        ok=report.ok,
        warnings=report.warnings,
        meta=EnvelopeMeta(timing_ms=elapsed_ms),
        json_output=json_out,
        title=cmd_title,
        rows=[
            ("pack_path", report.pack_path),
            ("format", report.format),
            ("schema_version", report.schema_version),
            ("sha256", report.sha256),
        ],
    )


@pack_app.command("import")
def pack_import(
    pack_path: Annotated[Path, typer.Argument(help="Path to spec pack (.json or .tar.gz).")],
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Verify and preview counts without mutating any DB."),
    ] = False,
    openness_db: Annotated[
        Path | None,
        typer.Option("--openness-db", help="Optional path to openness/upstream.sqlite."),
    ] = None,
    project_root: Annotated[
        Path | None,
        typer.Option("--project-root", help="Optional project root to guard against NDA leaks."),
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
    """Strictly verify and import a spec pack into the global knowledge base."""
    started = time.perf_counter()
    cmd_title = "epf pack import"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=cmd_title)

    try:
        global_db_path, global_blobs_dir = resolve_global_store_paths()
        proj_db_path, proj_blobs_dir = resolve_project_store_paths(project_root)
        eff_openness = openness_db if openness_db is not None else resolve_openness_db_path()
    except ConfigError as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=cmd_title,
            exit_code=ExitCode.CONFIG_ERROR,
        )

    project_db_ro: Database | None = None
    try:
        if proj_db_path.is_file():
            project_db_ro = Database(proj_db_path, read_only=True)
        proj_blobs = BlobStore(proj_blobs_dir) if proj_blobs_dir.is_dir() else None
        glob_blobs = BlobStore(global_blobs_dir) if global_blobs_dir.is_dir() else None

        if dry_run and global_db_path.is_file():
            with Database(global_db_path, read_only=True) as global_db:
                report = import_spec_pack(
                    pack_path,
                    global_db,
                    openness_db_path=eff_openness,
                    dry_run=True,
                    project_db=project_db_ro,
                    project_blobs=proj_blobs,
                    global_blobs=glob_blobs,
                )
        elif dry_run:
            report = import_spec_pack(
                pack_path,
                None,
                openness_db_path=eff_openness,
                dry_run=True,
                project_db=project_db_ro,
                project_blobs=proj_blobs,
                global_blobs=glob_blobs,
            )
        else:
            with Database(global_db_path) as global_db:
                global_db.migrate()
                report = import_spec_pack(
                    pack_path,
                    global_db,
                    openness_db_path=eff_openness,
                    dry_run=False,
                    project_db=project_db_ro,
                    project_blobs=proj_blobs,
                    global_blobs=glob_blobs,
                )
    except (
        ToSViolationError,
        NdaPackExportError,
        PackIntegrityError,
        SpecPackError,
        BlobError,
    ) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=cmd_title,
            exit_code=ExitCode.GATE_FAIL,
        )
    except sqlite3.DatabaseError as exc:
        _fail(
            f"Database error: {exc}",
            started=started,
            json_out=json_out,
            title=cmd_title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
    finally:
        if project_db_ro is not None:
            project_db_ro.close()

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    emit_envelope(
        report.model_dump(mode="json"),
        ok=True,
        warnings=report.warnings,
        meta=EnvelopeMeta(timing_ms=elapsed_ms),
        json_output=json_out,
        title=cmd_title,
        rows=[
            ("pack_path", report.pack_path),
            ("dry_run", str(report.dry_run)),
            ("imported_claims", str(report.imported.get("claims", 0))),
            ("imported_pinmaps", str(report.imported.get("pinmaps", 0))),
            ("imported_collateral", str(report.imported.get("design_collateral", 0))),
        ],
    )


__all__ = [
    "collateral_app",
    "pack_app",
    "register_collateral_commands",
]
