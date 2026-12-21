"""Typer CLI subcommands for datasheets, quote-verified specs, and NDA custom parts."""

from __future__ import annotations

import base64
import hashlib
import sqlite3
import sys
import time
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import unquote, urlparse

import typer

from epf.cli.output import emit_envelope, should_emit_json
from epf.core.blobs import BlobError, BlobStore, validate_sha256
from epf.core.config import ConfigError, expand_user_path, load_config
from epf.core.db import (
    Database,
    resolve_epf_home,
    resolve_project_blobs_dir,
    resolve_project_db_path,
)
from epf.core.models import (
    CanonicalPart,
    EnvelopeMeta,
    ExitCode,
    Scope,
    SpecClaim,
)
from epf.silicon_truth.docling_backend import DoclingNotAvailableError
from epf.silicon_truth.enricher import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    DEFAULT_MODELS,
    DEFAULT_RATES_PER_1M,
    EnrichBudget,
    EnricherConfigError,
    EnricherProvider,
    EnrichRequestItem,
    NdaRemoteSendError,
    assert_nda_endpoint_allowed,
    resolve_endpoint,
    run_enrich_batch,
)
from epf.silicon_truth.nda import add_custom_part, load_merged_part, promote_part
from epf.silicon_truth.pdf_indexer import (
    DEFAULT_MAX_SLICE_PAGES,
    DatasheetError,
    DatasheetFetchError,
    DatasheetNotIndexedError,
    fetch_datasheet,
    index_datasheet,
    locate_in_datasheet,
    parse_page_spec,
    render_pages_png_bytes,
    slice_datasheet,
)
from epf.silicon_truth.service import (
    assert_global_claims_non_nda,
    is_digest_project_only,
    is_target_project_owned,
    parse_claims_json_bytes,
    resolve_doc_target,
    resolve_subject_key,
)
from epf.silicon_truth.specs import (
    SpecService,
    SpecVerificationError,
)

datasheet_app = typer.Typer(
    name="datasheet",
    help="Fetch, index, locate, and slice PDF datasheets.",
    no_args_is_help=True,
)

spec_app = typer.Typer(
    name="spec",
    help="Read, quote-verify, resolve, and audit SpecClaims.",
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


def _fail(
    message: str,
    *,
    started: float,
    json_out: bool,
    title: str,
    exit_code: ExitCode,
    code: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    payload: dict[str, Any] = {"error": message}
    if code is not None:
        payload["code"] = code
    if details:
        payload["details"] = details
    emit_envelope(
        payload,
        ok=False,
        warnings=[message],
        meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
        json_output=json_out,
        title=title,
        exit_code=exit_code,
    )


def _resolve_global_paths() -> tuple[Path, Path]:
    cfg = load_config()
    epf_home = expand_user_path(cfg.epf_home if cfg.epf_home is not None else resolve_epf_home())
    return (epf_home / "kb.sqlite", epf_home / "blobs")


def _open_global_store() -> tuple[Database, BlobStore]:
    db_path, blobs_dir = _resolve_global_paths()
    db = Database(db_path)
    db.migrate()
    return (db, BlobStore(blobs_dir))


def _open_optional_global_store(
    *,
    read_only: bool = True,
) -> tuple[Database | None, BlobStore | None]:
    db_path, blobs_dir = _resolve_global_paths()
    if not db_path.is_file():
        return (None, None)
    db = Database(db_path, read_only=read_only)
    if not read_only:
        db.migrate()
    return (db, BlobStore(blobs_dir))


def _open_optional_project_store(
    project_root: Path | None,
    *,
    create: bool = False,
    read_only: bool = False,
) -> tuple[Database | None, BlobStore | None]:
    db_path = resolve_project_db_path(project_root)
    blobs_dir = resolve_project_blobs_dir(project_root)
    if not create and not db_path.is_file():
        return (None, None)
    eff_ro = read_only and not create
    db = Database(db_path, read_only=eff_ro)
    if not eff_ro:
        db.migrate()
    return (db, BlobStore(blobs_dir))


def _parse_scope(raw: str) -> Scope:
    norm = raw.strip().lower()
    if norm == Scope.GLOBAL.value:
        return Scope.GLOBAL
    if norm == Scope.PROJECT.value:
        return Scope.PROJECT
    raise ValueError(f"Invalid scope {raw!r}; expected 'global' or 'project'.")


def _is_sha256(value: str) -> bool:
    try:
        validate_sha256(value)
    except BlobError:
        return False
    return True


def _resolve_doc_target(
    target: str,
    *,
    global_db: Database | None,
    global_blobs: BlobStore | None,
    project_db: Database | None,
    project_blobs: BlobStore | None,
) -> tuple[str, Database, BlobStore, CanonicalPart | None]:
    return resolve_doc_target(
        target,
        global_db=global_db,
        global_blobs=global_blobs,
        project_db=project_db,
        project_blobs=project_blobs,
    )


def _resolve_subject_key(
    target: str,
    *,
    global_db: Database | None,
    project_db: Database | None,
) -> tuple[str, CanonicalPart | None]:
    return resolve_subject_key(target, global_db=global_db, project_db=project_db)


def _load_claims_payload(
    *,
    claims_arg: str | None,
    file_arg: Path | None,
    default_subject_key: str,
    default_scope: Scope,
) -> list[SpecClaim]:
    raw_bytes: bytes
    if file_arg is not None:
        if not file_arg.is_file():
            raise ValueError(f"Claims JSON file not found: {file_arg}")
        raw_bytes = file_arg.read_bytes()
    elif claims_arg is not None:
        stripped = claims_arg.strip()
        if stripped.startswith("@"):
            path = Path(stripped[1:]).expanduser()
            if not path.is_file():
                raise ValueError(f"Claims JSON file not found: {path}")
            raw_bytes = path.read_bytes()
        elif not stripped.startswith(("{", "[")) and Path(stripped).expanduser().is_file():
            raw_bytes = Path(stripped).expanduser().read_bytes()
        else:
            raw_bytes = stripped.encode("utf-8")
    else:
        raise ValueError("Provide either --claims <json|@file> or --file <path>.")

    return parse_claims_json_bytes(
        raw_bytes,
        default_subject_key=default_subject_key,
        default_scope=default_scope,
    )


@datasheet_app.command("fetch")
def datasheet_fetch_cmd(
    source: Annotated[
        str,
        typer.Argument(
            help="PDF URL, local file path, or MPN with a stored primary_datasheet_url."
        ),
    ],
    mpn: Annotated[
        str | None,
        typer.Option("--mpn", help="Optional MPN to link primary_datasheet_sha256."),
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
    """Download or ingest a PDF datasheet into the content-addressed BlobStore."""
    started = time.perf_counter()
    title = "epf datasheet fetch"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    try:
        target_scope = _parse_scope(scope)
    except ValueError as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return

    global_db: Database | None = None
    project_db: Database | None = None
    try:
        if target_scope == Scope.PROJECT:
            project_db, project_blobs = _open_optional_project_store(project_root, create=True)
            assert project_db is not None and project_blobs is not None
            target_db, target_blobs = project_db, project_blobs
        else:
            global_db, global_blobs = _open_global_store()
            target_db, target_blobs = global_db, global_blobs

        fetch_target: str | Path = source
        linked_part: CanonicalPart | None = None

        # If source is not an HTTP URL and not an existing local file, check if it's an MPN.
        is_url = source.strip().lower().startswith(("http://", "https://"))
        is_local = not is_url and Path(source).expanduser().is_file()
        if not is_url and not is_local:
            part = load_merged_part(source, global_db=target_db, project_db=project_db)
            if part is not None and part.primary_datasheet_url:
                fetch_target = part.primary_datasheet_url
                linked_part = part

        pre_store_validator = None
        if target_scope == Scope.GLOBAL:
            g_db_path, g_blobs_dir = _resolve_global_paths()
            p_db_path = resolve_project_db_path(project_root)
            p_blobs_dir = resolve_project_blobs_dir(project_root)
            proj_blobs_probe = BlobStore(p_blobs_dir) if p_blobs_dir.is_dir() else None
            glob_blobs_probe = BlobStore(g_blobs_dir) if g_blobs_dir.is_dir() else None
            _ = g_db_path

            src_text = str(fetch_target).strip()
            lower_src = src_text.lower()
            if not lower_src.startswith(("http://", "https://")):
                local_candidate = (
                    Path(unquote(urlparse(src_text).path))
                    if lower_src.startswith("file://")
                    else Path(src_text)
                )
                resolved_local = local_candidate.expanduser().resolve()
                proj_dir_resolved = p_db_path.parent.resolve()
                proj_blobs_resolved = p_blobs_dir.resolve()
                if (
                    ".epf" in resolved_local.parts
                    or resolved_local.is_relative_to(proj_dir_resolved)
                    or resolved_local.is_relative_to(proj_blobs_resolved)
                ):
                    raise ValueError(
                        "Refusing to copy project-local NDA PDF into global storage; "
                        "use --scope project or 'epf part promote --confirm-public'."
                    )
                if resolved_local.is_file():
                    ro_proj: Database | None = None
                    try:
                        if p_db_path.is_file():
                            ro_proj = Database(p_db_path, read_only=True)
                        hasher = hashlib.sha256()
                        with resolved_local.open("rb") as fh:
                            for chunk in iter(lambda: fh.read(65536), b""):
                                hasher.update(chunk)
                        if is_digest_project_only(
                            hasher.hexdigest(),
                            project_db=ro_proj,
                            project_blobs=proj_blobs_probe,
                            global_blobs=glob_blobs_probe,
                        ):
                            raise ValueError(
                                "Refusing to copy project-local NDA PDF into global storage; "
                                "use --scope project or 'epf part promote --confirm-public'."
                            )
                    finally:
                        if ro_proj is not None:
                            ro_proj.close()
                fetch_target = resolved_local

            def _cli_pre_store_global_check(digest_hex: str) -> None:
                ro_check: Database | None = None
                try:
                    if p_db_path.is_file():
                        ro_check = Database(p_db_path, read_only=True)
                    if is_digest_project_only(
                        digest_hex,
                        project_db=ro_check,
                        project_blobs=proj_blobs_probe,
                        global_blobs=glob_blobs_probe,
                    ):
                        raise ValueError(
                            "Refusing to copy project-local NDA PDF into global storage; "
                            "use --scope project or 'epf part promote --confirm-public'."
                        )
                finally:
                    if ro_check is not None:
                        ro_check.close()

            pre_store_validator = _cli_pre_store_global_check

        sha256, size_bytes, rel_path = fetch_datasheet(
            fetch_target,
            target_blobs,
            db=target_db,
            scope=target_scope,
            pre_store_validator=pre_store_validator,
        )

        if mpn is not None:
            linked_part = load_merged_part(mpn, global_db=target_db, project_db=project_db)
        if linked_part is not None:
            updated = linked_part.model_copy(update={"primary_datasheet_sha256": sha256})
            target_db.upsert_part(updated)

        emit_envelope(
            {
                "sha256": sha256,
                "size_bytes": size_bytes,
                "rel_path": rel_path,
                "scope": target_scope.value,
                "linked_part_id": linked_part.part_id if linked_part else None,
            },
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
        )
    except ConfigError as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
    except sqlite3.DatabaseError as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
    except (ValueError, DatasheetFetchError) as exc:
        is_net = isinstance(exc, DatasheetFetchError) and "Failed to download" in str(exc)
        code = ExitCode.UPSTREAM_ERROR if is_net else ExitCode.USAGE_ERROR
        _fail(str(exc), started=started, json_out=json_out, title=title, exit_code=code)
    finally:
        if global_db is not None:
            global_db.close()
        if project_db is not None:
            project_db.close()


@datasheet_app.command("index")
def datasheet_index_cmd(
    target: Annotated[str, typer.Argument(help="Datasheet SHA-256 digest or part MPN.")],
    scope: Annotated[
        str | None,
        typer.Option("--scope", help="Optional explicit scope: global or project."),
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
    """Index a fetched datasheet PDF into SQLite FTS5 tables."""
    started = time.perf_counter()
    title = "epf datasheet index"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    explicit_scope: Scope | None = None
    if scope is not None:
        try:
            explicit_scope = _parse_scope(scope)
        except ValueError as exc:
            _fail(
                str(exc),
                started=started,
                json_out=json_out,
                title=title,
                exit_code=ExitCode.USAGE_ERROR,
            )
            return

    global_db: Database | None = None
    global_blobs: BlobStore | None = None
    project_db: Database | None = None
    project_blobs: BlobStore | None = None
    try:
        if explicit_scope == Scope.PROJECT:
            project_db, project_blobs = _open_optional_project_store(project_root, create=True)
        elif explicit_scope == Scope.GLOBAL:
            global_db, global_blobs = _open_global_store()
        else:
            project_db, project_blobs = _open_optional_project_store(project_root, create=False)
            global_db, global_blobs = _open_optional_global_store(read_only=False)
            if global_db is None and _is_sha256(target):
                _g_db_path, g_blobs_dir = _resolve_global_paths()
                if BlobStore(g_blobs_dir).exists(validate_sha256(target)):
                    global_db, global_blobs = _open_global_store()
        sha256, target_db, target_blobs, part = _resolve_doc_target(
            target,
            global_db=global_db,
            global_blobs=global_blobs,
            project_db=project_db,
            project_blobs=project_blobs,
        )
        doc_scope = explicit_scope or (
            Scope.PROJECT if (project_db is not None and target_db is project_db) else Scope.GLOBAL
        )
        if doc_scope == Scope.PROJECT and project_db is not None and project_blobs is not None:
            target_db, target_blobs = project_db, project_blobs

        result = index_datasheet(
            target_db,
            target_blobs,
            sha256,
            part_id=part.part_id if part else None,
            subject_key=part.base_electrical_key if part else None,
            scope=doc_scope,
            source_url=part.primary_datasheet_url if part else None,
        )
        emit_envelope(
            result.model_dump(mode="json"),
            warnings=result.warnings,
            meta=EnvelopeMeta(cache_hit=result.already_indexed, timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
        )
    except (ConfigError, sqlite3.DatabaseError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
    except (ValueError, BlobError, DatasheetError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
    finally:
        if global_db is not None:
            global_db.close()
        if project_db is not None:
            project_db.close()


@datasheet_app.command("locate")
def datasheet_locate_cmd(
    target: Annotated[str, typer.Argument(help="Datasheet SHA-256 digest or part MPN.")],
    query: Annotated[str, typer.Argument(help="Search terms (e.g., 'RDS(on) 1.8V').")],
    limit: Annotated[int, typer.Option("--limit", min=1, max=50, help="Max page hits.")] = 5,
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
    """Locate relevant pages and TOC sections in an indexed datasheet via FTS5."""
    started = time.perf_counter()
    title = "epf datasheet locate"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    global_db: Database | None = None
    project_db: Database | None = None
    try:
        global_db, global_blobs = _open_optional_global_store(read_only=True)
        project_db, project_blobs = _open_optional_project_store(
            project_root, create=False, read_only=True
        )
        sha256, target_db, _target_blobs, _part = _resolve_doc_target(
            target,
            global_db=global_db,
            global_blobs=global_blobs,
            project_db=project_db,
            project_blobs=project_blobs,
        )
        result = locate_in_datasheet(target_db, sha256, query, limit=limit)
        emit_envelope(
            result.model_dump(mode="json"),
            warnings=result.warnings,
            meta=EnvelopeMeta(cache_hit=True, timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
        )
    except (ConfigError, sqlite3.DatabaseError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
    except (ValueError, BlobError, DatasheetNotIndexedError, DatasheetError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
    finally:
        if global_db is not None:
            global_db.close()
        if project_db is not None:
            project_db.close()


@datasheet_app.command("slice")
def datasheet_slice_cmd(
    target: Annotated[str, typer.Argument(help="Datasheet SHA-256 digest or part MPN.")],
    pages: Annotated[
        str,
        typer.Option("--pages", help="1-indexed page spec (e.g., '2' or '1,3-5')."),
    ],
    dpi: Annotated[int, typer.Option("--dpi", min=72, max=600, help="PNG render DPI.")] = 200,
    tables: Annotated[
        bool,
        typer.Option("--tables/--no-tables", help="Extract tables on sliced pages."),
    ] = True,
    png: Annotated[
        bool,
        typer.Option("--png/--no-png", help="Render high-DPI PNG crops into BlobStore."),
    ] = True,
    table_backend: Annotated[
        str,
        typer.Option(
            "--table-backend",
            help="Table extraction backend: auto, pdfplumber, or docling.",
        ),
    ] = "auto",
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
    """Slice text, extracted tables, and high-DPI PNG renders for selected datasheet pages."""
    started = time.perf_counter()
    title = "epf datasheet slice"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    norm_backend = table_backend.strip().lower()
    if norm_backend not in {"auto", "pdfplumber", "docling"}:
        _fail(
            f"Invalid --table-backend {table_backend!r}; expected auto, pdfplumber, or docling.",
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return
    eff_backend: Literal["auto", "pdfplumber", "docling"] = norm_backend  # type: ignore[assignment]

    try:
        page_nums = parse_page_spec(pages, max_pages=DEFAULT_MAX_SLICE_PAGES)
    except ValueError as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return

    global_db: Database | None = None
    global_blobs: BlobStore | None = None
    project_db: Database | None = None
    project_blobs: BlobStore | None = None
    try:
        project_db, project_blobs = _open_optional_project_store(project_root, create=False)
        resolved_in_project = False
        if project_db is not None and project_blobs is not None:
            try:
                sha256, target_db, target_blobs, _part = _resolve_doc_target(
                    target,
                    global_db=None,
                    global_blobs=None,
                    project_db=project_db,
                    project_blobs=project_blobs,
                )
                resolved_in_project = True
            except ValueError:
                resolved_in_project = False

        if not resolved_in_project:
            global_db, global_blobs = _open_optional_global_store(read_only=False)
            sha256, target_db, target_blobs, _part = _resolve_doc_target(
                target,
                global_db=global_db,
                global_blobs=global_blobs,
                project_db=project_db,
                project_blobs=project_blobs,
            )
        sliced = slice_datasheet(
            target_db,
            target_blobs,
            sha256,
            page_nums,
            dpi=dpi,
            include_tables=tables,
            render_png=png,
            max_pages=DEFAULT_MAX_SLICE_PAGES,
            scope=Scope.PROJECT if resolved_in_project else Scope.GLOBAL,
            table_backend=eff_backend,
        )
        emit_envelope(
            sliced.model_dump(mode="json"),
            warnings=sliced.warnings,
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
        )
    except DoclingNotAvailableError as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
            code="DOCLING_NOT_AVAILABLE",
        )
    except (ConfigError, sqlite3.DatabaseError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
    except (ValueError, BlobError, DatasheetError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
    finally:
        if global_db is not None:
            global_db.close()
        if project_db is not None:
            project_db.close()


@spec_app.command("get")
def spec_get_cmd(
    target: Annotated[str, typer.Argument(help="Part MPN or canonical subject_key.")],
    attr: Annotated[
        str | None, typer.Option("--attr", help="Filter by canonical attr_key.")
    ] = None,
    package: Annotated[
        str | None, typer.Option("--package", help="Filter by package_code.")
    ] = None,
    strict: Annotated[
        bool,
        typer.Option("--strict", help="Exit with code 3 if unresolved spec conflicts exist."),
    ] = False,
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
    """Retrieve merged SpecClaim groups (project overlay over global KB)."""
    started = time.perf_counter()
    title = "epf spec get"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    global_db: Database | None = None
    project_db: Database | None = None
    try:
        global_db, _global_blobs = _open_optional_global_store(read_only=True)
        project_db, _project_blobs = _open_optional_project_store(
            project_root, create=False, read_only=True
        )
        subject_key, _part = _resolve_subject_key(
            target, global_db=global_db, project_db=project_db
        )
        groups = SpecService.get_specs(
            subject_key,
            global_db=global_db,
            project_db=project_db,
            attr_key=attr,
            package_code=package,
        )
        conflicted = [g for g in groups if g.has_conflict]
        warnings = [
            f"SPEC_CONFLICT: {g.subject_key} {g.attr_key} has "
            f"{len(g.active_claims)} conflicting active claims."
            for g in conflicted
        ]
        exit_code = ExitCode.GATE_FAIL if (strict and conflicted) else ExitCode.OK
        emit_envelope(
            {
                "subject_key": subject_key,
                "groups": [g.model_dump(mode="json") for g in groups],
                "conflict_count": len(conflicted),
            },
            ok=(exit_code == ExitCode.OK),
            warnings=warnings,
            meta=EnvelopeMeta(cache_hit=True, timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
            exit_code=exit_code,
        )
    except (ConfigError, sqlite3.DatabaseError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
    finally:
        if global_db is not None:
            global_db.close()
        if project_db is not None:
            project_db.close()


@spec_app.command("put")
def spec_put_cmd(
    target: Annotated[str, typer.Argument(help="Part MPN or canonical subject_key.")],
    claims: Annotated[
        str | None,
        typer.Option("--claims", help="Inline JSON claim/list or @path/to/claims.json."),
    ] = None,
    file: Annotated[
        Path | None,
        typer.Option("--file", help="Path to a JSON file containing claim object or list."),
    ] = None,
    require_verified: Annotated[
        bool,
        typer.Option(
            "--require-verified",
            help="Reject claims (exit 2) if verbatim quote verification fails or CMap is corrupt.",
        ),
    ] = False,
    category: Annotated[
        str | None,
        typer.Option("--category", help="Optional category_id for attribute tolerance lookup."),
    ] = None,
    scope: Annotated[
        str | None,
        typer.Option("--scope", help="Target scope: global or project."),
    ] = None,
    strict: Annotated[
        bool,
        typer.Option(
            "--strict", help="Exit with code 3 if newly inserted claims create conflicts."
        ),
    ] = False,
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
    """Validate, physics-check, quote-verify, and write SpecClaims."""
    started = time.perf_counter()
    title = "epf spec put"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    explicit_scope: Scope | None = None
    if scope is not None:
        try:
            explicit_scope = _parse_scope(scope)
        except ValueError as exc:
            _fail(
                str(exc),
                started=started,
                json_out=json_out,
                title=title,
                exit_code=ExitCode.USAGE_ERROR,
            )
            return

    global_db: Database | None = None
    project_db: Database | None = None
    try:
        if explicit_scope == Scope.PROJECT:
            project_db, project_blobs = _open_optional_project_store(project_root, create=True)
            assert project_db is not None and project_blobs is not None
            target_db, target_blobs = project_db, project_blobs
            subject_key, part = _resolve_subject_key(target, global_db=None, project_db=project_db)
            eff_scope = Scope.PROJECT
        elif explicit_scope == Scope.GLOBAL:
            project_db, project_blobs = _open_optional_project_store(
                project_root, create=False, read_only=True
            )
            global_db, global_blobs = _open_global_store()
            subject_key, part = _resolve_subject_key(
                target, global_db=global_db, project_db=project_db
            )
            target_db, target_blobs = global_db, global_blobs
            eff_scope = Scope.GLOBAL
        else:
            project_db, project_blobs = _open_optional_project_store(project_root, create=False)
            proj_part = (
                load_merged_part(target, global_db=None, project_db=project_db)
                if project_db is not None
                else None
            )
            if (
                proj_part is not None
                and (proj_part.scope == Scope.PROJECT or proj_part.is_custom_nda)
                and project_db is not None
                and project_blobs is not None
            ):
                target_db, target_blobs = project_db, project_blobs
                subject_key, part = proj_part.base_electrical_key, proj_part
                eff_scope = Scope.PROJECT
            else:
                global_db, global_blobs = _open_global_store()
                subject_key, part = _resolve_subject_key(
                    target, global_db=global_db, project_db=project_db
                )
                target_db, target_blobs = global_db, global_blobs
                eff_scope = Scope.GLOBAL

        parsed_claims = _load_claims_payload(
            claims_arg=claims,
            file_arg=file,
            default_subject_key=subject_key,
            default_scope=eff_scope,
        )
        if eff_scope == Scope.GLOBAL:
            p_blobs_dir = resolve_project_blobs_dir(project_root)
            eff_proj_blobs = (
                project_blobs
                if project_blobs is not None
                else (BlobStore(p_blobs_dir) if p_blobs_dir.is_dir() else None)
            )
            assert_global_claims_non_nda(
                parsed_claims,
                target_is_project_owned=(
                    (part is not None and (part.scope == Scope.PROJECT or part.is_custom_nda))
                    or is_target_project_owned(target, project_db=project_db)
                ),
                project_db=project_db,
                project_blobs=eff_proj_blobs,
                global_blobs=target_blobs,
            )
        eff_category = category or (part.category if part is not None else None)

        result = SpecService.put_specs(
            parsed_claims,
            db=target_db,
            blobs=target_blobs,
            require_verified=require_verified,
            category_id=eff_category,
            target_scope=eff_scope,
        )
        warnings = list(result.warnings)
        if result.has_conflicts:
            warnings.append(
                f"SPEC_CONFLICT: one or more claims for {subject_key} conflict with active claims."
            )
        exit_code = ExitCode.GATE_FAIL if (strict and result.has_conflicts) else ExitCode.OK
        emit_envelope(
            result.model_dump(mode="json"),
            ok=(exit_code == ExitCode.OK),
            warnings=warnings,
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
            exit_code=exit_code,
        )
    except SpecVerificationError as exc:
        _fail(
            exc.message,
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
            code=exc.code,
            details=exc.details,
        )
    except ValueError as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
    except (ConfigError, sqlite3.DatabaseError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
    finally:
        if global_db is not None:
            global_db.close()
        if project_db is not None:
            project_db.close()


@spec_app.command("verify")
def spec_verify_cmd(
    claim_id: Annotated[str, typer.Argument(help="SpecClaim ID to accept or reject.")],
    accept: Annotated[
        bool,
        typer.Option("--accept/--reject", help="Accept (default) or reject the specified claim."),
    ] = True,
    reject_id: Annotated[
        list[str] | None,
        typer.Option("--reject-id", help="Explicit sibling claim ID(s) to supersede on accept."),
    ] = None,
    note: Annotated[str | None, typer.Option("--note", help="Audit resolution note.")] = None,
    scope: Annotated[
        str | None,
        typer.Option("--scope", help="Optional explicit scope: global or project."),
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
    """Resolve a SpecClaim conflict while preserving complete audit history."""
    started = time.perf_counter()
    title = "epf spec verify"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    explicit_scope: Scope | None = None
    if scope is not None:
        try:
            explicit_scope = _parse_scope(scope)
        except ValueError as exc:
            _fail(
                str(exc),
                started=started,
                json_out=json_out,
                title=title,
                exit_code=ExitCode.USAGE_ERROR,
            )
            return

    global_db: Database | None = None
    project_db: Database | None = None
    try:
        if explicit_scope == Scope.PROJECT:
            project_db, _pb = _open_optional_project_store(project_root, create=False)
            if project_db is None:
                raise ValueError("Project-local database (.epf/local.sqlite) does not exist.")
            target_db = project_db
        elif explicit_scope == Scope.GLOBAL:
            global_db, _gb = _open_optional_global_store(read_only=False)
            if global_db is None:
                raise ValueError("Global database (kb.sqlite) does not exist.")
            target_db = global_db
        else:
            project_db, _pb = _open_optional_project_store(project_root, create=False)
            if project_db is not None and project_db.get_claim(claim_id) is not None:
                target_db = project_db
            else:
                global_db, _gb = _open_optional_global_store(read_only=False)
                if global_db is None:
                    raise ValueError(f"Claim not found: {claim_id!r}")
                target_db = global_db

        if accept:
            group = SpecService.verify_spec(
                target_db,
                claim_id,
                reject_ids=reject_id,
                note=note,
            )
        else:
            group = SpecService.reject_spec(target_db, claim_id, note=note)

        emit_envelope(
            group.model_dump(mode="json"),
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
        )
    except ValueError as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
    except (ConfigError, sqlite3.DatabaseError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
    finally:
        if global_db is not None:
            global_db.close()
        if project_db is not None:
            project_db.close()


@spec_app.command("conflicts")
def spec_conflicts_cmd(
    target: Annotated[
        str | None,
        typer.Argument(help="Optional MPN or subject_key to filter conflicts."),
    ] = None,
    strict: Annotated[
        bool,
        typer.Option("--strict", help="Exit with code 3 if any active conflicts exist."),
    ] = False,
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
    """List all active conflicted SpecClaim groups across global and project scopes."""
    started = time.perf_counter()
    title = "epf spec conflicts"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    global_db: Database | None = None
    project_db: Database | None = None
    try:
        global_db, _gb = _open_optional_global_store(read_only=True)
        project_db, _pb = _open_optional_project_store(project_root, create=False, read_only=True)
        subject_key: str | None = None
        if target is not None:
            subject_key, _part = _resolve_subject_key(
                target, global_db=global_db, project_db=project_db
            )

        conflicts = SpecService.list_conflicts(
            global_db,
            project_db=project_db,
            subject_key=subject_key,
        )
        warnings = [
            f"SPEC_CONFLICT: {g.subject_key} {g.attr_key} ({len(g.active_claims)} active claims)"
            for g in conflicts
        ]
        exit_code = ExitCode.GATE_FAIL if (strict and conflicts) else ExitCode.OK
        emit_envelope(
            {
                "subject_key": subject_key,
                "conflict_count": len(conflicts),
                "conflicts": [g.model_dump(mode="json") for g in conflicts],
            },
            ok=(exit_code == ExitCode.OK),
            warnings=warnings,
            meta=EnvelopeMeta(cache_hit=True, timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
            exit_code=exit_code,
        )
    except (ConfigError, sqlite3.DatabaseError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
    finally:
        if global_db is not None:
            global_db.close()
        if project_db is not None:
            project_db.close()


@spec_app.command("enrich")
def spec_enrich_cmd(
    targets: Annotated[
        list[str],
        typer.Argument(help="Part MPN(s), canonical subject_key(s), or datasheet SHA-256(s)."),
    ],
    auto_enrich: Annotated[
        bool,
        typer.Option(
            "--auto-enrich",
            help="Explicitly opt in to Tier-3 LLM/VLM extraction calls.",
        ),
    ] = False,
    attr: Annotated[
        list[str] | None,
        typer.Option("--attr", help="Target canonical attr_key to extract (repeatable)."),
    ] = None,
    provider: Annotated[
        str,
        typer.Option(
            "--provider",
            help="LLM provider: openrouter, gemini, anthropic, openai, or local.",
        ),
    ] = "openrouter",
    model: Annotated[
        str | None,
        typer.Option("--model", help="Provider model name override."),
    ] = None,
    endpoint: Annotated[
        str | None,
        typer.Option(
            "--endpoint",
            help=(
                "Custom HTTP(S) endpoint URL override. Loopback NDA checks allow strictly "
                "'127.0.0.1', 'localhost', or '::1' (trailing-dot hostnames such as "
                "'localhost.' are rejected as non-loopback)."
            ),
        ),
    ] = None,
    max_cost_usd: Annotated[
        float,
        typer.Option("--max-cost-usd", min=0.0, help="Hard USD budget cap for this batch."),
    ] = 1.0,
    max_tokens: Annotated[
        int,
        typer.Option("--max-tokens", min=0, help="Hard total token cap for this batch."),
    ] = 100_000,
    max_output_tokens: Annotated[
        int,
        typer.Option(
            "--max-output-tokens",
            min=1,
            help=(f"Maximum output tokens per LLM call (default: {DEFAULT_MAX_OUTPUT_TOKENS})."),
        ),
    ] = DEFAULT_MAX_OUTPUT_TOKENS,
    include_png: Annotated[
        bool,
        typer.Option(
            "--include-png/--no-include-png",
            help="Render selected datasheet pages to PNG and attach them to VLM requests.",
        ),
    ] = False,
    dpi: Annotated[
        int,
        typer.Option(
            "--dpi",
            min=72,
            max=600,
            help="PNG render DPI when --include-png is enabled (72-600).",
        ),
    ] = 200,
    input_cost_per_1m: Annotated[
        float | None,
        typer.Option(
            "--input-cost-per-1m",
            min=0.0,
            help="USD cost per 1M input tokens (required when --model overrides the default).",
        ),
    ] = None,
    output_cost_per_1m: Annotated[
        float | None,
        typer.Option(
            "--output-cost-per-1m",
            min=0.0,
            help="USD cost per 1M output tokens (required when --model overrides the default).",
        ),
    ] = None,
    allow_remote_nda: Annotated[
        bool,
        typer.Option(
            "--allow-remote-nda",
            help="Allow sending project/NDA datasheet content to a non-loopback endpoint.",
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Estimate token/cost budget and validate NDA guard without HTTP or DB writes.",
        ),
    ] = False,
    scope: Annotated[
        str | None,
        typer.Option("--scope", help="Optional explicit scope: global or project."),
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
    """Opt-in Tier-3 batch LLM/VLM spec extraction routed through SpecService quote checks."""
    started = time.perf_counter()
    title = "epf spec enrich"
    json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

    if not auto_enrich and not dry_run:
        _fail(
            "Tier-3 LLM/VLM enrichment is opt-in and disabled by default. "
            "Pass --auto-enrich to run extraction (or --dry-run to estimate budget and check NDA).",
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
            code="AUTO_ENRICH_REQUIRED",
        )
        return

    try:
        eff_provider = EnricherProvider(provider.strip().lower())
    except ValueError:
        _fail(
            f"Invalid --provider {provider!r}; expected openrouter, gemini, anthropic, openai, "
            "or local.",
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
        return

    default_model = DEFAULT_MODELS[eff_provider]
    model_name = model.strip() if model is not None else ""
    custom_model = bool(model_name) and model_name != default_model
    if (
        custom_model
        and eff_provider != EnricherProvider.LOCAL
        and (input_cost_per_1m is None or output_cost_per_1m is None)
    ):
        _fail(
            f"Custom --model {model_name!r} differs from default {default_model!r} for "
            f"provider {eff_provider.value!r}. Pass both --input-cost-per-1m and "
            "--output-cost-per-1m.",
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
            code="CUSTOM_MODEL_RATES_REQUIRED",
        )
        return

    explicit_scope: Scope | None = None
    if scope is not None:
        try:
            explicit_scope = _parse_scope(scope)
        except ValueError as exc:
            _fail(
                str(exc),
                started=started,
                json_out=json_out,
                title=title,
                exit_code=ExitCode.USAGE_ERROR,
            )
            return

    global_db: Database | None = None
    global_blobs: BlobStore | None = None
    project_db: Database | None = None
    project_blobs: BlobStore | None = None
    try:
        cfg = load_config()
        secret_hook = cfg.secrets.get("llm_api_key")
        secret_cmd = secret_hook.command if secret_hook is not None else None

        if explicit_scope == Scope.PROJECT:
            project_db, project_blobs = _open_optional_project_store(
                project_root, create=False, read_only=dry_run
            )
            if project_db is None or project_blobs is None:
                raise ValueError("Project-local database (.epf/local.sqlite) does not exist.")
        elif explicit_scope == Scope.GLOBAL:
            global_db, global_blobs = _open_optional_global_store(read_only=dry_run)
            if global_db is None or global_blobs is None:
                raise ValueError("Global database (kb.sqlite) does not exist.")
        else:
            project_db, project_blobs = _open_optional_project_store(
                project_root, create=False, read_only=dry_run
            )
            global_db, global_blobs = _open_optional_global_store(read_only=dry_run)

        items: list[EnrichRequestItem] = []
        attr_keys = [a.strip().lower() for a in (attr or []) if a.strip()]
        target_stores: set[Scope] = set()

        for raw_target in targets:
            sha256, owner_db, _owner_blobs, part = _resolve_doc_target(
                raw_target,
                global_db=global_db,
                global_blobs=global_blobs,
                project_db=project_db,
                project_blobs=project_blobs,
            )
            is_proj = project_db is not None and owner_db is project_db
            item_scope = explicit_scope or (Scope.PROJECT if is_proj else Scope.GLOBAL)
            is_nda = bool(
                is_proj
                or (part is not None and (part.is_custom_nda or part.scope == Scope.PROJECT))
            )
            subj_key = part.base_electrical_key if part is not None else sha256

            page_nums: list[int] = []
            if attr_keys:
                try:
                    located = locate_in_datasheet(owner_db, sha256, " ".join(attr_keys), limit=3)
                    page_nums = [h.page_num for h in located.hits]
                except DatasheetError:
                    page_nums = []
            if not page_nums:
                rows = owner_db.connection.execute(
                    "SELECT page_num FROM datasheet_pages WHERE doc_sha256 = ? "
                    "ORDER BY page_num ASC LIMIT 3",
                    (sha256,),
                ).fetchall()
                page_nums = [int(r["page_num"]) for r in rows]

            target_stores.add(item_scope)
            items.append(
                EnrichRequestItem(
                    target=raw_target,
                    subject_key=subj_key,
                    attr_keys=attr_keys,
                    doc_sha256=sha256,
                    page_nums=page_nums,
                    scope=item_scope,
                    is_custom_nda=is_nda,
                    category_id=part.category if part is not None else None,
                )
            )

        # Build per-scope store map from opened stores, then enforce NDA guard across ALL
        # items BEFORE any further store error, PNG rendering, or dispatch.
        stores_by_scope: dict[Scope, tuple[Database, BlobStore]] = {}
        if global_db is not None and global_blobs is not None:
            stores_by_scope[Scope.GLOBAL] = (global_db, global_blobs)
        if project_db is not None and project_blobs is not None:
            stores_by_scope[Scope.PROJECT] = (project_db, project_blobs)

        eff_url, eff_host = resolve_endpoint(
            eff_provider,
            (model or "").strip() or DEFAULT_MODELS[eff_provider],
            endpoint,
        )
        _ = eff_url
        assert_nda_endpoint_allowed(
            items,
            provider=eff_provider,
            host=eff_host,
            allow_remote_nda=allow_remote_nda,
            stores_by_scope=stores_by_scope or None,
        )

        active_stores: dict[Scope, tuple[Database, BlobStore]] = {}
        if Scope.GLOBAL in target_stores:
            if Scope.GLOBAL not in stores_by_scope:
                raise ValueError("Global database/BlobStore is not initialized.")
            active_stores[Scope.GLOBAL] = stores_by_scope[Scope.GLOBAL]
        if Scope.PROJECT in target_stores:
            if Scope.PROJECT not in stores_by_scope:
                raise ValueError("Project-local database/BlobStore is not initialized.")
            active_stores[Scope.PROJECT] = stores_by_scope[Scope.PROJECT]
        if not active_stores:
            raise ValueError("Target database/BlobStore is not initialized.")

        if include_png:
            attached_items: list[EnrichRequestItem] = []
            for item in items:
                if item.doc_sha256 and item.page_nums:
                    _item_db, item_blobs = active_stores[item.scope]
                    png_by_page = render_pages_png_bytes(
                        item_blobs,
                        item.doc_sha256,
                        item.page_nums,
                        dpi=dpi,
                    )
                    item = item.model_copy(
                        update={
                            "page_png_b64": {
                                pnum: base64.b64encode(raw).decode("ascii")
                                for pnum, raw in sorted(png_by_page.items())
                            }
                        }
                    )
                attached_items.append(item)
            items = attached_items

        default_scope = Scope.PROJECT if Scope.PROJECT in active_stores else Scope.GLOBAL
        eff_db, eff_blobs = active_stores[default_scope]

        default_in_rate, default_out_rate = DEFAULT_RATES_PER_1M[eff_provider]
        if eff_provider == EnricherProvider.LOCAL:
            in_rate, out_rate = (0.0, 0.0)
        else:
            in_rate = input_cost_per_1m if input_cost_per_1m is not None else default_in_rate
            out_rate = output_cost_per_1m if output_cost_per_1m is not None else default_out_rate
        budget = EnrichBudget(
            max_cost_usd=max_cost_usd,
            max_tokens=max_tokens,
            max_output_tokens_per_call=max_output_tokens,
            estimated_input_cost_per_1m=in_rate,
            estimated_output_cost_per_1m=out_rate,
        )
        report = run_enrich_batch(
            items,
            db=eff_db,
            blobs=eff_blobs,
            stores_by_scope=active_stores,
            provider=eff_provider,
            model=model,
            endpoint=endpoint,
            budget=budget,
            allow_remote_nda=allow_remote_nda,
            dry_run=dry_run,
            secret_command=secret_cmd,
        )
        emit_envelope(
            report.model_dump(mode="json"),
            warnings=report.warnings,
            meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
            json_output=json_out,
            title=title,
        )
    except NdaRemoteSendError as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.GATE_FAIL,
            code="NDA_REMOTE_SEND_BLOCKED",
        )
    except EnricherConfigError as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
            code="ENRICHER_CONFIG_ERROR",
        )
    except (ConfigError, sqlite3.DatabaseError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.CONFIG_ERROR,
        )
    except (ValueError, BlobError, DatasheetError) as exc:
        _fail(
            str(exc),
            started=started,
            json_out=json_out,
            title=title,
            exit_code=ExitCode.USAGE_ERROR,
        )
    finally:
        if global_db is not None:
            global_db.close()
        if project_db is not None:
            project_db.close()


def _register_part_nda_commands(part_app: typer.Typer) -> None:
    @part_app.command("add-custom")
    def part_add_custom_cmd(
        manufacturer: Annotated[
            str,
            typer.Option("--manufacturer", help="Manufacturer name (e.g., 'Qualcomm')."),
        ],
        mpn: Annotated[
            str,
            typer.Option("--mpn", help="Manufacturer part number."),
        ],
        datasheet: Annotated[
            Path | None,
            typer.Option("--datasheet", help="Local PDF datasheet path."),
        ] = None,
        category: Annotated[
            str | None,
            typer.Option("--category", help="Optional category profile ID."),
        ] = None,
        package: Annotated[
            str | None,
            typer.Option("--package", help="Optional package code (e.g., 'BGA-196')."),
        ] = None,
        description: Annotated[
            str | None,
            typer.Option("--description", help="Short part description."),
        ] = None,
        scope: Annotated[
            str,
            typer.Option("--scope", help="Storage scope: project (default, NDA) or global."),
        ] = "project",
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
        """Register a custom/NDA part (isolated in .epf/ when --scope project)."""
        started = time.perf_counter()
        title = "epf part add-custom"
        json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

        try:
            target_scope = _parse_scope(scope)
        except ValueError as exc:
            _fail(
                str(exc),
                started=started,
                json_out=json_out,
                title=title,
                exit_code=ExitCode.USAGE_ERROR,
            )
            return

        root = Path.cwd() if project_root is None else project_root
        global_db: Database | None = None
        try:
            global_blobs: BlobStore | None = None
            if target_scope == Scope.GLOBAL:
                global_db, global_blobs = _open_global_store()

            result = add_custom_part(
                root,
                manufacturer=manufacturer,
                mpn=mpn,
                datasheet_path=datasheet,
                category=category,
                package_code=package,
                description=description,
                scope=target_scope,
                global_db=global_db,
                global_blobs=global_blobs,
            )
            warnings = result.indexed_datasheet.warnings if result.indexed_datasheet else []
            emit_envelope(
                result.model_dump(mode="json"),
                warnings=warnings,
                meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
                json_output=json_out,
                title=title,
            )
        except (ConfigError, sqlite3.DatabaseError) as exc:
            _fail(
                str(exc),
                started=started,
                json_out=json_out,
                title=title,
                exit_code=ExitCode.CONFIG_ERROR,
            )
        except (ValueError, DatasheetError, BlobError) as exc:
            _fail(
                str(exc),
                started=started,
                json_out=json_out,
                title=title,
                exit_code=ExitCode.USAGE_ERROR,
            )
        finally:
            if global_db is not None:
                global_db.close()

    @part_app.command("promote")
    def part_promote_cmd(
        mpn: Annotated[str, typer.Argument(help="Project-scoped part MPN or subject key.")],
        confirm_public: Annotated[
            bool,
            typer.Option(
                "--confirm-public",
                help="Explicitly confirm copying NDA/project artifacts into the global KB.",
            ),
        ] = False,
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
        """Promote a project-local/NDA part to the global KB (requires --confirm-public)."""
        started = time.perf_counter()
        title = "epf part promote"
        json_out = _resolve_json_output(json_flag=json_flag, fmt=fmt, started=started, title=title)

        if not confirm_public:
            _fail(
                "Refusing to promote project-scoped/NDA part without --confirm-public.",
                started=started,
                json_out=json_out,
                title=title,
                exit_code=ExitCode.GATE_FAIL,
                code="NDA_PROMOTE_CONFIRM_REQUIRED",
            )
            return

        global_db: Database | None = None
        project_db: Database | None = None
        try:
            project_db, project_blobs = _open_optional_project_store(project_root, create=False)
            if project_db is None or project_blobs is None:
                raise ValueError("Project-local database (.epf/local.sqlite) does not exist.")
            global_db, global_blobs = _open_global_store()
            result = promote_part(
                mpn,
                project_db=project_db,
                project_blobs=project_blobs,
                global_db=global_db,
                global_blobs=global_blobs,
                confirm_public=True,
            )
            emit_envelope(
                result.model_dump(mode="json"),
                meta=EnvelopeMeta(timing_ms=_elapsed_ms(started)),
                json_output=json_out,
                title=title,
            )
        except PermissionError as exc:
            _fail(
                str(exc),
                started=started,
                json_out=json_out,
                title=title,
                exit_code=ExitCode.GATE_FAIL,
            )
        except ValueError as exc:
            _fail(
                str(exc),
                started=started,
                json_out=json_out,
                title=title,
                exit_code=ExitCode.USAGE_ERROR,
            )
        except (ConfigError, sqlite3.DatabaseError) as exc:
            _fail(
                str(exc),
                started=started,
                json_out=json_out,
                title=title,
                exit_code=ExitCode.CONFIG_ERROR,
            )
        finally:
            if global_db is not None:
                global_db.close()
            if project_db is not None:
                project_db.close()


def register_datasheet_commands(app: typer.Typer, part_app: typer.Typer) -> None:
    """Attach ``datasheet`` and ``spec`` subapps to ``app``, and NDA commands to ``part_app``."""
    app.add_typer(datasheet_app, name="datasheet")
    app.add_typer(spec_app, name="spec")
    _register_part_nda_commands(part_app)
