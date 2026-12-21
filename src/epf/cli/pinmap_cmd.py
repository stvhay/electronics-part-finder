"""Typer CLI commands for ``epf pinmap`` and ``epf verify-symbol`` (M2b)."""

from __future__ import annotations

import csv
import hashlib
import io
import re
import sqlite3
import sys
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

import orjson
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
from epf.core.models import EnvelopeMeta, ExitCode, Scope, SourceTier, VerificationStatus
from epf.silicon_truth.parsers.bsdl import BsdlParseError, parse_bsdl_text
from epf.silicon_truth.parsers.ibis import IbisParseError, parse_ibis_text
from epf.silicon_truth.parsers.pinmux import (
    PinmuxParseError,
    parse_pinmux_csv_text,
    parse_pinmux_xml_text,
    prepare_pinmux_csv,
)
from epf.silicon_truth.pinmap_models import (
    DefectSeverity,
    PinMap,
    SymbolDefect,
    SymbolDefectCode,
)
from epf.silicon_truth.pinmap_store import (
    get_pinmap,
    get_pinmap_by_id,
    merge_pinmap_overlay,
    resolve_base_electrical_key,
    sanitize_pinmap_put,
    upsert_pinmap,
    verify_pinmap,
)
from epf.silicon_truth.service import (
    assert_global_object_non_nda,
    assert_global_pinmap_non_nda,
    assert_global_text_non_nda,
    is_digest_project_only,
    resolve_pinmap_put_scope,
)
from epf.silicon_truth.verify_symbol import (
    SymbolLoadError,
    diff_pinmaps,
    verify_symbol_file,
)

pinmap_app = typer.Typer(
    name="pinmap",
    help="Import, inspect, update, verify, and diff structured PinMaps & PowerSequencing.",
    no_args_is_help=True,
)

PinmapQuoteVerifier = Callable[[Database, BlobStore, str, int, str], bool]
_PINMAP_QUOTE_VERIFIER: PinmapQuoteVerifier | None = None


def set_pinmap_quote_verifier(verifier: PinmapQuoteVerifier | None) -> None:
    """Register an optional quote-verification hook for ``epf pinmap put``."""
    global _PINMAP_QUOTE_VERIFIER
    _PINMAP_QUOTE_VERIFIER = verifier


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


def _parse_source_tier(raw: str, *, started: float, json_out: bool, title: str) -> SourceTier:
    try:
        return SourceTier(raw.strip().lower())
    except ValueError:
        valid = ", ".join(t.value for t in SourceTier)
        msg = f"Invalid trust tier {raw!r}; expected one of: {valid}."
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


def _parse_verification_status(
    raw: str, *, started: float, json_out: bool, title: str
) -> VerificationStatus:
    try:
        return VerificationStatus(raw.strip().lower())
    except ValueError:
        valid = ", ".join(s.value for s in VerificationStatus)
        msg = f"Invalid verification status {raw!r}; expected one of: {valid}."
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
    """Open existing global and/or project DBs read-only without creating missing files."""
    global_db: Database | None = None
    project_db: Database | None = None
    if scope != Scope.PROJECT and global_db_path.is_file():
        global_db = Database(global_db_path, read_only=True)
    if scope != Scope.GLOBAL and project_db_path.is_file():
        project_db = Database(project_db_path, read_only=True)
    return global_db, project_db


def _lookup_pinmap_for_mpn(
    mpn: str,
    package: str,
    *,
    scope: Scope | None,
    global_db: Database | None,
    project_db: Database | None,
) -> tuple[str, PinMap | None]:
    if global_db is None and project_db is None:
        return mpn.strip(), None

    primary = global_db if global_db is not None else project_db
    assert primary is not None
    overlay = project_db if global_db is not None else None

    key = resolve_base_electrical_key(primary, mpn, project_db=overlay)
    if scope == Scope.PROJECT:
        if project_db is None:
            return key, None
        return key, get_pinmap(project_db, key, package, scope=Scope.PROJECT)
    if scope == Scope.GLOBAL:
        if global_db is None:
            return key, None
        return key, get_pinmap(global_db, key, package, scope=Scope.GLOBAL)
    return key, get_pinmap(primary, key, package, project_db=overlay)


@pinmap_app.command("import")
def pinmap_import(
    mpn: Annotated[str, typer.Argument(help="MPN or canonical base_electrical_key.")],
    package: Annotated[str, typer.Option("--package", "-p", help="Canonical package code.")],
    source_format: Annotated[
        str,
        typer.Option(
            "--format",
            "-F",
            help="Input file format: bsdl, ibis, pinmux_csv, or pinmux_xml.",
        ),
    ],
    file_path: Annotated[
        Path,
        typer.Option("--file", "-f", help="Path to BSDL, IBIS, or vendor pinmux file."),
    ],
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
    merge: Annotated[
        bool,
        typer.Option("--merge", help="Merge imported pins over an existing PinMap if present."),
    ] = False,
    component: Annotated[
        str | None,
        typer.Option("--component", help="Optional IBIS [Component] name to select."),
    ] = None,
    pin_map_name: Annotated[
        str | None,
        typer.Option("--pin-map-name", help="Optional BSDL PIN_MAP_STRING constant name."),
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
    """Import a PinMap from a machine-readable BSDL, IBIS, or vendor pinmux CSV/XML file."""
    started = time.perf_counter()
    title = "epf pinmap import"
    json_out = _resolve_json_output(
        json_flag=json_flag, fmt=output_format, started=started, title=title
    )
    explicit_scope = _parse_scope(scope, started=started, json_out=json_out, title=title)

    fmt_norm = source_format.strip().lower()
    if fmt_norm not in ("bsdl", "ibis", "pinmux_csv", "pinmux_xml"):
        msg = (
            f"Unsupported import format {source_format!r}; "
            "expected one of: bsdl, ibis, pinmux_csv, pinmux_xml."
        )
        emit_envelope(
            {"error": msg},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return

    if not file_path.is_file():
        msg = f"Input file does not exist: {file_path}"
        emit_envelope(
            {"error": msg},
            ok=False,
            warnings=[msg],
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
        resolved_scope = resolve_pinmap_put_scope(
            mpn,
            package,
            {},
            explicit_scope=explicit_scope,
            project_db_path=project_db_path,
            project_blobs_dir=project_blobs_dir,
            global_blobs_dir=global_blobs_dir,
        )
        resolved_file = file_path.expanduser().resolve()
        if resolved_scope == Scope.GLOBAL:
            proj_dir_resolved = project_db_path.parent.resolve()
            proj_blobs_resolved = project_blobs_dir.resolve()
            if (
                ".epf" in resolved_file.parts
                or resolved_file.is_relative_to(proj_dir_resolved)
                or resolved_file.is_relative_to(proj_blobs_resolved)
            ):
                raise ValueError(
                    "Refusing to copy project-local NDA file into global storage; "
                    "use --scope project or 'epf part promote --confirm-public'."
                )
        # Read a single immutable snapshot so validation, parsing, and persistence
        # always operate on identical bytes (no TOCTOU window).
        raw_bytes = resolved_file.read_bytes()
        source_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        if resolved_scope == Scope.GLOBAL:
            ro_proj: Database | None = None
            try:
                if project_db_path.is_file():
                    ro_proj = Database(project_db_path, read_only=True)
                if is_digest_project_only(
                    source_sha256,
                    project_db=ro_proj,
                    project_blobs=BlobStore(project_blobs_dir)
                    if project_blobs_dir.is_dir()
                    else None,
                    global_blobs=BlobStore(global_blobs_dir) if global_blobs_dir.is_dir() else None,
                ):
                    raise ValueError(
                        "Refusing to copy project-local NDA file into global storage; "
                        "use --scope project or 'epf part promote --confirm-public'."
                    )
            finally:
                if ro_proj is not None:
                    ro_proj.close()
            if fmt_norm == "pinmux_csv":
                comment_lines, data_lines, delimiter = prepare_pinmux_csv(raw_text)
                try:
                    csv_rows = list(
                        csv.reader(io.StringIO("\n".join(data_lines)), delimiter=delimiter)
                    )
                except csv.Error as exc:
                    raise ValueError(f"Malformed CSV input: {exc}") from exc
                assert_global_object_non_nda(
                    [comment_lines, csv_rows],
                    label="PinMap CSV cell",
                    project_db_path=project_db_path,
                    project_blobs_dir=project_blobs_dir,
                    global_blobs_dir=global_blobs_dir,
                )
            elif fmt_norm == "pinmux_xml":
                xml_comments = re.findall(r"<!--(.*?)-->", raw_text, re.DOTALL)
                try:
                    xml_root = ET.fromstring(raw_text)
                except ET.ParseError:
                    xml_root = None
                if xml_root is not None:
                    xml_tokens: list[str] = []
                    for elem in xml_root.iter():
                        if elem.text:
                            xml_tokens.append(elem.text)
                        if elem.tail:
                            xml_tokens.append(elem.tail)
                        for attr_k, attr_v in elem.attrib.items():
                            xml_tokens.append(attr_k)
                            xml_tokens.append(attr_v)
                    assert_global_object_non_nda(
                        [xml_comments, xml_tokens],
                        label="PinMap XML node",
                        project_db_path=project_db_path,
                        project_blobs_dir=project_blobs_dir,
                        global_blobs_dir=global_blobs_dir,
                    )
                else:
                    assert_global_text_non_nda(
                        raw_text,
                        label="PinMap import source",
                        project_db_path=project_db_path,
                        project_blobs_dir=project_blobs_dir,
                        global_blobs_dir=global_blobs_dir,
                    )
            else:
                assert_global_text_non_nda(
                    raw_text,
                    label="PinMap import source",
                    project_db_path=project_db_path,
                    project_blobs_dir=project_blobs_dir,
                    global_blobs_dir=global_blobs_dir,
                )
    except (PinmuxParseError, ValueError, sqlite3.DatabaseError, OSError) as exc:
        code = (
            ExitCode.CONFIG_ERROR
            if isinstance(exc, (sqlite3.DatabaseError, OSError))
            else ExitCode.USAGE_ERROR
        )
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
            exit_code=code,
        )
        return

    target_db_path = project_db_path if resolved_scope == Scope.PROJECT else global_db_path
    target_blobs_dir = project_blobs_dir if resolved_scope == Scope.PROJECT else global_blobs_dir

    try:
        # Resolve key and optional merge base read-only, then parse and validate
        # completely from the immutable snapshot BEFORE persisting anything.
        key = mpn.strip()
        existing: PinMap | None = None
        if target_db_path.is_file():
            with Database(target_db_path, read_only=True) as ro_target:
                key = resolve_base_electrical_key(ro_target, mpn)
                if merge:
                    existing = get_pinmap(ro_target, key, package, scope=resolved_scope)

        if fmt_norm == "bsdl":
            parsed = parse_bsdl_text(
                raw_text,
                base_electrical_key=key,
                package_code=package,
                source_doc_sha256=source_sha256,
                scope=resolved_scope,
                pin_map_name=pin_map_name,
            )
        elif fmt_norm == "ibis":
            parsed = parse_ibis_text(
                raw_text,
                base_electrical_key=key,
                package_code=package,
                component_name=component,
                source_doc_sha256=source_sha256,
                scope=resolved_scope,
            )
        elif fmt_norm == "pinmux_xml":
            parsed = parse_pinmux_xml_text(
                raw_text,
                base_electrical_key=key,
                package_code=package,
                source_doc_sha256=source_sha256,
                scope=resolved_scope,
            )
        else:
            parsed = parse_pinmux_csv_text(
                raw_text,
                base_electrical_key=key,
                package_code=package,
                source_doc_sha256=source_sha256,
                scope=resolved_scope,
            )

        to_store = parsed
        merged_flag = False
        if merge and existing is not None:
            to_store = merge_pinmap_overlay(existing, parsed)
            merged_flag = True

        if resolved_scope == Scope.GLOBAL:
            assert_global_pinmap_non_nda(
                to_store,
                project_db_path=project_db_path,
                project_blobs_dir=project_blobs_dir,
                global_blobs_dir=global_blobs_dir,
            )

        with Database(target_db_path) as db:
            db.migrate()
            blobs = BlobStore(target_blobs_dir)
            blob_rec = blobs.put_bytes(raw_bytes)
            db.register_blob(
                sha256=blob_rec.sha256,
                size_bytes=blob_rec.size_bytes,
                rel_path=blob_rec.rel_path,
                media_type=f"application/x-epf-{fmt_norm}",
                scope=resolved_scope,
            )
            stored = upsert_pinmap(db, to_store)
    except (BsdlParseError, IbisParseError, PinmuxParseError, ValidationError, ValueError) as exc:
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
        {
            "pinmap": stored.model_dump(mode="json"),
            "source_format": fmt_norm,
            "blob_sha256": blob_rec.sha256,
            "merged": merged_flag,
        },
        ok=True,
        meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
        json_output=json_out,
        title=title,
    )


@pinmap_app.command("get")
def pinmap_get(
    mpn: Annotated[str, typer.Argument(help="MPN or canonical base_electrical_key.")],
    package: Annotated[str, typer.Option("--package", "-p", help="Canonical package code.")],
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
    """Retrieve a stored PinMap + PowerSequencing record by (MPN, package)."""
    started = time.perf_counter()
    title = "epf pinmap get"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)
    resolved_scope = _parse_scope(scope, started=started, json_out=json_out, title=title)
    global_db_path, _, project_db_path, _ = _resolve_storage_paths(
        project_root=project_root, started=started, json_out=json_out, title=title
    )

    global_db: Database | None = None
    project_db: Database | None = None
    try:
        global_db, project_db = _open_read_dbs(global_db_path, project_db_path, resolved_scope)
        key, pinmap = _lookup_pinmap_for_mpn(
            mpn,
            package,
            scope=resolved_scope,
            global_db=global_db,
            project_db=project_db,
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

    if pinmap is None:
        msg = f"PinMap not found for ({key}, {package})."
        emit_envelope(
            {"error": msg, "base_electrical_key": key, "package_code": package},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return

    emit_envelope(
        pinmap.model_dump(mode="json"),
        ok=True,
        meta=EnvelopeMeta(cache_hit=True, timing_ms=_elapsed_ms(started)),
        json_output=json_out,
        title=title,
    )


@pinmap_app.command("put")
def pinmap_put(
    mpn: Annotated[str, typer.Argument(help="MPN or canonical base_electrical_key.")],
    package: Annotated[str, typer.Option("--package", "-p", help="Canonical package code.")],
    file_path: Annotated[
        Path,
        typer.Option(
            "--file",
            "--json-file",
            "-f",
            help="Path to JSON payload describing PinMap pins and/or power_sequencing.",
        ),
    ],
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
    merge: Annotated[
        bool,
        typer.Option("--merge", help="Merge overlay fields onto an existing PinMap if present."),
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
    """Write or merge a structured PinMap / PowerSequencing JSON payload."""
    started = time.perf_counter()
    title = "epf pinmap put"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)
    resolved_scope = _parse_scope(scope, started=started, json_out=json_out, title=title)

    if not file_path.is_file():
        msg = f"JSON payload file does not exist: {file_path}"
        emit_envelope(
            {"error": msg},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return

    try:
        raw_payload: Any = orjson.loads(file_path.read_bytes())
        if not isinstance(raw_payload, dict):
            raise ValueError("PinMap JSON payload must be a JSON object")
    except (orjson.JSONDecodeError, ValueError, OSError) as exc:
        emit_envelope(
            {"error": f"Invalid JSON payload: {exc}"},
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
        resolved_scope = resolve_pinmap_put_scope(
            mpn,
            package,
            raw_payload,
            explicit_scope=resolved_scope,
            project_db_path=project_db_path,
            project_blobs_dir=project_blobs_dir,
            global_blobs_dir=global_blobs_dir,
        )
    except (ValueError, sqlite3.DatabaseError) as exc:
        code = (
            ExitCode.CONFIG_ERROR
            if isinstance(exc, sqlite3.DatabaseError)
            else ExitCode.USAGE_ERROR
        )
        emit_envelope(
            {"error": str(exc)},
            ok=False,
            warnings=[str(exc)],
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
            exit_code=code,
        )
        return

    target_db_path = project_db_path if resolved_scope == Scope.PROJECT else global_db_path
    target_blobs_dir = project_blobs_dir if resolved_scope == Scope.PROJECT else global_blobs_dir

    put_warnings: list[str] = []
    try:
        with Database(target_db_path) as db:
            db.migrate()
            key = resolve_base_electrical_key(db, mpn)
            payload = dict(raw_payload)
            raw_key = payload.get("base_electrical_key")
            if raw_key is not None and str(raw_key).strip() != key:
                raise ValueError(
                    f"Payload base_electrical_key {raw_key!r} does not match CLI target {key!r}."
                )
            raw_pkg = payload.get("package_code")
            if raw_pkg is not None and str(raw_pkg).strip().upper() != package.strip().upper():
                raise ValueError(
                    f"Payload package_code {raw_pkg!r} does not match --package {package!r}."
                )
            payload["base_electrical_key"] = key
            payload["package_code"] = package
            payload["scope"] = resolved_scope.value
            candidate = PinMap.model_validate(payload)

            quote_fn: Callable[[str, int, str], bool] | None = None
            if _PINMAP_QUOTE_VERIFIER is not None:
                blobs = BlobStore(target_blobs_dir)
                hook = _PINMAP_QUOTE_VERIFIER

                def _verify_quote(doc_sha256: str, page: int, quote: str) -> bool:
                    return bool(hook(db, blobs, doc_sha256, page, quote))

                quote_fn = _verify_quote

            sanitized, put_warnings = sanitize_pinmap_put(candidate, quote_verifier=quote_fn)

            to_store = sanitized
            merged_flag = False
            if merge:
                existing = get_pinmap(
                    db,
                    sanitized.base_electrical_key,
                    sanitized.package_code,
                    scope=resolved_scope,
                )
                if existing is not None:
                    to_store = merge_pinmap_overlay(existing, sanitized)
                    merged_flag = True

            if resolved_scope == Scope.GLOBAL:
                assert_global_pinmap_non_nda(
                    to_store,
                    project_db_path=project_db_path,
                    project_blobs_dir=project_blobs_dir,
                    global_blobs_dir=global_blobs_dir,
                )
            stored = upsert_pinmap(db, to_store)
    except (ValidationError, ValueError) as exc:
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

    emit_envelope(
        {"pinmap": stored.model_dump(mode="json"), "merged": merged_flag},
        ok=True,
        warnings=put_warnings,
        meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
        json_output=json_out,
        title=title,
    )


@pinmap_app.command("verify")
def pinmap_verify(
    pinmap_id: Annotated[str, typer.Argument(help="PinMap ID to mark verified.")],
    status: Annotated[
        str,
        typer.Option(
            "--status", help="Target verification status: human_verified or cross_checked."
        ),
    ] = VerificationStatus.HUMAN_VERIFIED.value,
    note: Annotated[
        str | None,
        typer.Option("--note", help="Optional audit note recorded in PinMap metadata."),
    ] = None,
    scope: Annotated[
        str | None,
        typer.Option("--scope", help="Optional storage scope: global or project."),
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
    """Update a PinMap's verification status (default: human_verified)."""
    started = time.perf_counter()
    title = "epf pinmap verify"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)
    resolved_scope = _parse_scope(scope, started=started, json_out=json_out, title=title)
    target_status = _parse_verification_status(
        status, started=started, json_out=json_out, title=title
    )
    if target_status == VerificationStatus.UNVERIFIED:
        msg = "pinmap verify requires --status human_verified or cross_checked."
        emit_envelope(
            {"error": msg},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return
    global_db_path, _, project_db_path, _ = _resolve_storage_paths(
        project_root=project_root, started=started, json_out=json_out, title=title
    )

    candidate_paths: list[Path] = []
    if resolved_scope == Scope.PROJECT:
        candidate_paths = [project_db_path]
    elif resolved_scope == Scope.GLOBAL:
        candidate_paths = [global_db_path]
    else:
        if project_db_path.is_file():
            candidate_paths.append(project_db_path)
        if global_db_path.is_file():
            candidate_paths.append(global_db_path)

    verified: PinMap | None = None
    try:
        for path in candidate_paths:
            if not path.is_file():
                continue
            with Database(path) as db:
                db.migrate()
                if get_pinmap_by_id(db, pinmap_id) is not None:
                    verified = verify_pinmap(db, pinmap_id, status=target_status, note=note)
                    break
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

    if verified is None:
        msg = f"PinMap not found: {pinmap_id!r}."
        emit_envelope(
            {"error": msg, "pinmap_id": pinmap_id},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return

    emit_envelope(
        verified.model_dump(mode="json"),
        ok=True,
        meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
        json_output=json_out,
        title=title,
    )


@pinmap_app.command("diff")
def pinmap_diff(
    mpn_a: Annotated[str, typer.Argument(help="First MPN or base_electrical_key.")],
    mpn_b: Annotated[str, typer.Argument(help="Second MPN or base_electrical_key.")],
    package: Annotated[
        str | None,
        typer.Option(
            "--package", "-p", help="Package code applied to both parts unless overridden."
        ),
    ] = None,
    package_a: Annotated[
        str | None,
        typer.Option("--package-a", help="Package code for first part."),
    ] = None,
    package_b: Annotated[
        str | None,
        typer.Option("--package-b", help="Package code for second part."),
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
    """Compare two stored PinMaps pin-for-pin and classify drop-in / repin / re-layout."""
    started = time.perf_counter()
    title = "epf pinmap diff"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)
    resolved_scope = _parse_scope(scope, started=started, json_out=json_out, title=title)

    pkg_a = package_a or package
    pkg_b = package_b or package
    if not pkg_a or not pkg_b:
        msg = "Specify --package (or both --package-a and --package-b) to diff PinMaps."
        emit_envelope(
            {"error": msg},
            ok=False,
            warnings=[msg],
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
        global_db, project_db = _open_read_dbs(global_db_path, project_db_path, resolved_scope)
        key_a, pm_a = _lookup_pinmap_for_mpn(
            mpn_a, pkg_a, scope=resolved_scope, global_db=global_db, project_db=project_db
        )
        key_b, pm_b = _lookup_pinmap_for_mpn(
            mpn_b, pkg_b, scope=resolved_scope, global_db=global_db, project_db=project_db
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

    if pm_a is None or pm_b is None:
        missing = []
        if pm_a is None:
            missing.append(f"({key_a}, {pkg_a})")
        if pm_b is None:
            missing.append(f"({key_b}, {pkg_b})")
        msg = f"PinMap not found for: {', '.join(missing)}."
        emit_envelope(
            {"error": msg},
            ok=False,
            warnings=[msg],
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return

    report = diff_pinmaps(pm_a, pm_b)
    emit_envelope(
        report.model_dump(mode="json"),
        ok=True,
        meta=EnvelopeMeta(cache_hit=True, timing_ms=_elapsed_ms(started)),
        json_output=json_out,
        title=title,
    )


def verify_symbol_command(
    mpn: Annotated[str, typer.Argument(help="MPN or canonical base_electrical_key.")],
    package: Annotated[str, typer.Option("--package", "-p", help="Canonical package code.")],
    symbol: Annotated[
        Path,
        typer.Option("--symbol", "-s", help="Path to KiCad .kicad_sym or epf.symbol.v1 JSON file."),
    ],
    min_trust: Annotated[
        str,
        typer.Option(
            "--min-trust",
            help="Minimum PinMap source trust tier (default: datasheet_verified).",
        ),
    ] = SourceTier.DATASHEET_VERIFIED.value,
    strict: Annotated[
        bool,
        typer.Option("--strict", help="Treat warnings (strapping, errata) as gate failures."),
    ] = False,
    ack_errata: Annotated[
        list[str] | None,
        typer.Option("--ack-errata", help="Acknowledge a specific errata note/pin (repeatable)."),
    ] = None,
    symbol_name: Annotated[
        str | None,
        typer.Option(
            "--symbol-name", help="Optional symbol name inside a multi-symbol .kicad_sym."
        ),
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
    """Deterministically verify a KiCad .kicad_sym or epf.symbol.v1 JSON against PinMap truth."""
    started = time.perf_counter()
    title = "epf verify-symbol"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)
    resolved_scope = _parse_scope(scope, started=started, json_out=json_out, title=title)
    resolved_min_trust = _parse_source_tier(
        min_trust, started=started, json_out=json_out, title=title
    )
    global_db_path, _, project_db_path, _ = _resolve_storage_paths(
        project_root=project_root, started=started, json_out=json_out, title=title
    )

    global_db: Database | None = None
    project_db: Database | None = None
    try:
        global_db, project_db = _open_read_dbs(global_db_path, project_db_path, resolved_scope)
        key, pinmap = _lookup_pinmap_for_mpn(
            mpn,
            package,
            scope=resolved_scope,
            global_db=global_db,
            project_db=project_db,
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

    if pinmap is None:
        missing_defect = SymbolDefect(
            code=SymbolDefectCode.UNVERIFIED_PINMAP_GROUND_TRUTH,
            severity=DefectSeverity.ERROR,
            message=f"No PinMap ground truth stored for ({key}, {package}).",
            expected=resolved_min_trust.value,
            actual="missing",
        )
        emit_envelope(
            {
                "ok": False,
                "base_electrical_key": key,
                "package_code": package,
                "error_count": 1,
                "warning_count": 0,
                "defects": [missing_defect.model_dump(mode="json")],
            },
            ok=False,
            warnings=[missing_defect.message],
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
            exit_code=ExitCode.GATE_FAIL,
        )
        return

    try:
        report = verify_symbol_file(
            pinmap,
            symbol,
            min_trust=resolved_min_trust,
            strict=strict,
            acknowledged_errata=set(ack_errata) if ack_errata else None,
            symbol_name=symbol_name,
        )
    except SymbolLoadError as exc:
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

    warnings = [d.message for d in report.defects if d.severity == DefectSeverity.WARNING]
    emit_envelope(
        report.model_dump(mode="json"),
        ok=report.ok,
        warnings=warnings,
        meta=EnvelopeMeta(cache_hit=True, timing_ms=_elapsed_ms(started)),
        json_output=json_out,
        title=title,
        exit_code=ExitCode.OK if report.ok else ExitCode.GATE_FAIL,
    )


def register_pinmap_commands(app: typer.Typer) -> None:
    """Register ``epf pinmap`` subgroup and ``epf verify-symbol`` command on a Typer app."""
    app.add_typer(pinmap_app, name="pinmap")
    app.command("verify-symbol")(verify_symbol_command)
