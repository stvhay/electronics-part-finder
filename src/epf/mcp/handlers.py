"""Shared MCP tool handler implementations wrapping EPF services (M6, SPEC §13.2)."""

from __future__ import annotations

import hashlib
import sqlite3
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from pydantic import ValidationError

from epf.bom.audit import audit_bom
from epf.bom.models import (
    BomSchemaError,
    PcbaProfile,
    load_bom_yaml,
)
from epf.bom.pricing import price_bom_ladder
from epf.bom.service import (
    load_optional_constraints,
    open_readonly_bom_sources,
    resolve_bom_runtime_paths,
    run_part_alternates_service,
)
from epf.core.blobs import BlobError, BlobStore
from epf.core.config import ConfigError
from epf.core.db import Database
from epf.core.models import (
    ConstraintVerdict,
    EnvelopeMeta,
    OpennessClass,
    Scope,
    SourceTier,
)
from epf.core.status import build_doctor_report
from epf.mcp.budget import (
    DEFAULT_MAX_PAYLOAD_BYTES,
    MIN_MAX_PAYLOAD_BYTES,
    enforce_payload_budget,
)
from epf.openness.gate import check_openness, evaluate_part_openness
from epf.openness.models import (
    OpennessCheckResult,
    OpennessRiskFlag,
    get_policy,
)
from epf.openness.store import OpennessStore, resolve_openness_db_path
from epf.silicon_truth.nda import load_merged_part
from epf.silicon_truth.pdf_indexer import (
    DatasheetError,
    DatasheetNotIndexedError,
    fetch_datasheet,
    index_datasheet,
    locate_in_datasheet,
    parse_page_spec,
    slice_datasheet,
)
from epf.silicon_truth.pinmap_models import (
    DefectSeverity,
    OpenSymbolV1,
    PinMap,
    SymbolDefect,
    SymbolDefectCode,
)
from epf.silicon_truth.pinmap_quote import verify_pinmap_quote
from epf.silicon_truth.pinmap_store import (
    get_pinmap,
    merge_pinmap_overlay,
    resolve_base_electrical_key,
    sanitize_pinmap_put,
    upsert_pinmap,
)
from epf.silicon_truth.service import (
    assert_global_claims_non_nda,
    assert_global_pinmap_non_nda,
    is_digest_project_only,
    is_target_project_owned,
    resolve_doc_target,
    resolve_global_store_paths,
    resolve_pinmap_put_scope,
    resolve_project_store_paths,
    resolve_subject_key,
    validate_spec_put_claims,
)
from epf.silicon_truth.specs import SpecService, SpecVerificationError
from epf.silicon_truth.verify_symbol import SymbolLoadError, verify_symbol, verify_symbol_file
from epf.sourcing.jlcpcb import JlcpcbCatalog, resolve_jlcpcb_catalog_path
from epf.sourcing.service import (
    run_part_compare_service,
    run_part_get_service,
    run_quota_report,
    run_search_service,
)

MCP_MAX_SLICE_PAGES = 10


def _elapsed_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def _envelope(
    data: dict[str, Any],
    *,
    ok: bool = True,
    warnings: list[str] | None = None,
    meta: EnvelopeMeta | None = None,
    started: float,
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
) -> dict[str, Any]:
    eff_meta = meta if meta is not None else EnvelopeMeta()
    eff_meta = eff_meta.model_copy(update={"timing_ms": _elapsed_ms(started)})
    raw_env: dict[str, Any] = {
        "ok": ok,
        "data": data,
        "warnings": list(dict.fromkeys(warnings or [])),
        "meta": eff_meta.model_dump(mode="json"),
    }
    return enforce_payload_budget(raw_env, max_bytes=max_payload_bytes)


def _error_envelope(
    message: str,
    *,
    started: float,
    warnings: list[str] | None = None,
    meta: EnvelopeMeta | None = None,
    extra: dict[str, Any] | None = None,
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
) -> dict[str, Any]:
    data: dict[str, Any] = {"error": message}
    if extra:
        data.update(extra)
    eff_warnings = warnings if warnings is not None else [message]
    return _envelope(
        data,
        ok=False,
        warnings=eff_warnings,
        meta=meta,
        started=started,
        max_payload_bytes=max_payload_bytes,
    )


def _resolve_root(project_root: str | None, default_root: Path | None) -> Path | None:
    if project_root is not None and project_root.strip():
        return Path(project_root).expanduser()
    return default_root


def _resolve_project_file(raw: str, eff_root: Path | None) -> Path:
    path = Path(raw).expanduser()
    return path if path.is_absolute() or eff_root is None else (eff_root / path)


def _parse_scope(raw: str | None, *, default: Scope | None = None) -> Scope | None:
    if raw is None or not raw.strip():
        return default
    norm = raw.strip().lower()
    if norm not in (Scope.GLOBAL.value, Scope.PROJECT.value):
        raise ValueError(f"Invalid scope {raw!r}; expected 'global' or 'project'.")
    return Scope(norm)


def _parse_min_trust(raw: str | None) -> SourceTier | None:
    if raw is None or not raw.strip():
        return None
    try:
        return SourceTier(raw.strip().lower())
    except ValueError:
        valid = ", ".join(t.value for t in SourceTier)
        raise ValueError(f"Invalid min_trust {raw!r}; expected one of: {valid}.") from None


def _open_optional_global_store(
    *, read_only: bool = True
) -> tuple[Database | None, BlobStore | None]:
    db_path, blobs_dir = resolve_global_store_paths()
    if not db_path.is_file():
        return (None, None)
    return (Database(db_path, read_only=read_only), BlobStore(blobs_dir))


def _open_optional_project_store(
    project_root: Path | None,
    *,
    create: bool = False,
    read_only: bool = False,
) -> tuple[Database | None, BlobStore | None]:
    db_path, blobs_dir = resolve_project_store_paths(project_root)
    if not create and not db_path.is_file():
        return (None, None)
    db = Database(db_path, read_only=read_only and not create)
    if create:
        db.migrate()
    return (db, BlobStore(blobs_dir))


def _open_read_pinmap_dbs(
    global_db_path: Path,
    project_db_path: Path,
    scope: Scope | None,
) -> tuple[Database | None, Database | None]:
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


# ---------------------------------------------------------------------------
# 14 Cohesive Tool Handlers (SPEC §13.2)
# ---------------------------------------------------------------------------


def handle_parts_search(
    *,
    query: str = "",
    category: str | None = None,
    where: Sequence[str] | None = None,
    strict: bool = False,
    include_unknown: bool = False,
    include_failed: bool = False,
    min_trust: str | None = None,
    openness: str | None = None,
    source: str = "auto",
    in_stock: bool = False,
    pcba_basic: bool = False,
    sort: str | None = None,
    limit: int = 20,
    fields: Sequence[str] | None = None,
    project_root: str | None = None,
    default_project_root: Path | None = None,
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
) -> dict[str, Any]:
    started = time.perf_counter()
    if sort is not None and sort.strip().lower() not in ("verdict", "price", "stock", "mpn"):
        return _error_envelope(
            f"Invalid sort {sort!r}; expected 'verdict', 'price', 'stock', or 'mpn'.",
            started=started,
            max_payload_bytes=max_payload_bytes,
        )
    try:
        min_trust_tier = _parse_min_trust(min_trust)
        if openness is not None:
            get_policy(openness)
        eff_root = _resolve_root(project_root, default_project_root)
    except ValueError as exc:
        return _error_envelope(str(exc), started=started, max_payload_bytes=max_payload_bytes)

    svc = run_search_service(
        query=query,
        category=category,
        where=where,
        strict=strict,
        include_unknown=include_unknown,
        include_failed=include_failed,
        min_trust=min_trust_tier,
        openness_policy=openness,
        openness_checker=evaluate_part_openness,
        source=source,
        in_stock=in_stock,
        pcba_basic=pcba_basic,
        sort=sort,
        limit=limit,
        fields=fields,
        raw=False,
        project_root=eff_root,
    )
    return _envelope(
        svc.data,
        ok=svc.ok,
        warnings=svc.warnings,
        meta=svc.meta,
        started=started,
        max_payload_bytes=max_payload_bytes,
    )


def handle_part_get(
    *,
    mpn: str,
    source: str = "auto",
    fields: Sequence[str] | None = None,
    project_root: str | None = None,
    default_project_root: Path | None = None,
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
) -> dict[str, Any]:
    started = time.perf_counter()
    eff_root = _resolve_root(project_root, default_project_root)
    svc = run_part_get_service(
        mpn,
        source=source,
        fields=fields,
        raw=False,
        project_root=eff_root,
    )
    return _envelope(
        svc.data,
        ok=svc.ok,
        warnings=svc.warnings,
        meta=svc.meta,
        started=started,
        max_payload_bytes=max_payload_bytes,
    )


def handle_parts_compare(
    *,
    mpns: Sequence[str],
    where: Sequence[str] | None = None,
    min_trust: str | None = None,
    source: str = "auto",
    project_root: str | None = None,
    default_project_root: Path | None = None,
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        min_trust_tier = _parse_min_trust(min_trust)
        eff_root = _resolve_root(project_root, default_project_root)
    except ValueError as exc:
        return _error_envelope(str(exc), started=started, max_payload_bytes=max_payload_bytes)

    svc = run_part_compare_service(
        mpns,
        where=where,
        min_trust=min_trust_tier,
        source=source,
        project_root=eff_root,
    )
    return _envelope(
        svc.data,
        ok=svc.ok,
        warnings=svc.warnings,
        meta=svc.meta,
        started=started,
        max_payload_bytes=max_payload_bytes,
    )


def handle_part_alternates(
    *,
    mpn: str,
    bom_path: str | None = None,
    bom_line: str | None = None,
    constraints_path: str | None = None,
    where: Sequence[str] | None = None,
    openness: str | None = None,
    min_trust: str | None = None,
    source: str = "auto",
    limit: int = 10,
    project_root: str | None = None,
    default_project_root: Path | None = None,
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
) -> dict[str, Any]:
    started = time.perf_counter()
    eff_root = _resolve_root(project_root, default_project_root)

    resolved_bom_path: Path | None = None
    if bom_path is not None:
        resolved_bom_path = _resolve_project_file(bom_path, eff_root)
    elif bom_line is not None and eff_root is not None:
        resolved_bom_path = eff_root / "bom.yaml"

    resolved_constraints_path: Path | None = None
    if constraints_path is not None:
        resolved_constraints_path = _resolve_project_file(constraints_path, eff_root)
    elif bom_line is not None and eff_root is not None:
        base_dir = resolved_bom_path.parent if resolved_bom_path is not None else eff_root
        candidate_c = base_dir / "constraints.yaml"
        if candidate_c.is_file():
            resolved_constraints_path = candidate_c

    svc = run_part_alternates_service(
        mpn,
        bom_line=bom_line,
        bom_path=resolved_bom_path,
        constraints_path=resolved_constraints_path,
        where=where,
        openness=openness,
        min_trust=min_trust,
        source=source,
        limit=limit,
        project_root=eff_root,
    )
    return _envelope(
        svc.data,
        ok=svc.ok,
        warnings=svc.warnings,
        meta=svc.meta,
        started=started,
        max_payload_bytes=max_payload_bytes,
    )


def handle_datasheet_locate(
    *,
    target: str,
    query: str,
    limit: int = 5,
    url: str | None = None,
    fetch_if_missing: bool = False,
    scope: str | None = None,
    project_root: str | None = None,
    default_project_root: Path | None = None,
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
) -> dict[str, Any]:
    started = time.perf_counter()
    if not (1 <= limit <= 50):
        return _error_envelope(
            f"Invalid limit {limit}; must be between 1 and 50.",
            started=started,
            max_payload_bytes=max_payload_bytes,
        )
    try:
        explicit_scope = _parse_scope(scope, default=None)
        eff_root = _resolve_root(project_root, default_project_root)
    except ValueError as exc:
        return _error_envelope(str(exc), started=started, max_payload_bytes=max_payload_bytes)

    global_db: Database | None = None
    project_db: Database | None = None
    fetched_new = False
    try:
        if fetch_if_missing or (url is not None and url.strip()):
            g_path, g_blobs_dir = resolve_global_store_paths()
            p_path, p_blobs_dir = resolve_project_store_paths(eff_root)

            # Probe project ownership read-only BEFORE opening any writable DB.
            ro_proj_db: Database | None = None
            proj_blobs_probe = BlobStore(p_blobs_dir) if p_blobs_dir.is_dir() else None
            glob_blobs_probe = BlobStore(g_blobs_dir) if g_blobs_dir.is_dir() else None
            try:
                if p_path.is_file():
                    ro_proj_db = Database(p_path, read_only=True)
                target_proj_owned = is_target_project_owned(
                    target, project_db=ro_proj_db
                ) or is_digest_project_only(
                    target,
                    project_db=ro_proj_db,
                    project_blobs=proj_blobs_probe,
                    global_blobs=glob_blobs_probe,
                )
                if target_proj_owned:
                    if explicit_scope == Scope.GLOBAL:
                        raise ValueError(
                            "Cannot fetch/index datasheet for project-scoped/NDA target into "
                            "global scope; use scope='project' or "
                            "'epf part promote --confirm-public'."
                        )
                    eff_scope = Scope.PROJECT
                else:
                    eff_scope = explicit_scope if explicit_scope is not None else Scope.GLOBAL

                # Guard against copying local project/NDA PDFs or project-only HTTP blobs
                # into global storage.
                def _validate_global_fetch_src(raw_source: str | Path) -> Path | None:
                    src_text = str(raw_source).strip()
                    lower_src = src_text.lower()
                    if lower_src.startswith(("http://", "https://")):
                        return None
                    if lower_src.startswith("file://"):
                        local_candidate = Path(unquote(urlparse(src_text).path))
                    else:
                        local_candidate = Path(src_text)
                    resolved = _resolve_project_file(str(local_candidate), eff_root).resolve()
                    if eff_scope == Scope.GLOBAL:
                        proj_dir_resolved = p_path.parent.resolve()
                        proj_blobs_resolved = p_blobs_dir.resolve()
                        if (
                            ".epf" in resolved.parts
                            or resolved.is_relative_to(proj_dir_resolved)
                            or resolved.is_relative_to(proj_blobs_resolved)
                        ):
                            raise ValueError(
                                "Refusing to copy project-local NDA PDF into global storage; "
                                "use scope='project' or 'epf part promote --confirm-public'."
                            )
                        if resolved.is_file():
                            hasher = hashlib.sha256()
                            with resolved.open("rb") as fh:
                                for chunk in iter(lambda: fh.read(65536), b""):
                                    hasher.update(chunk)
                            if is_digest_project_only(
                                hasher.hexdigest(),
                                project_db=ro_proj_db,
                                project_blobs=proj_blobs_probe,
                                global_blobs=glob_blobs_probe,
                            ):
                                raise ValueError(
                                    "Refusing to copy project-local NDA PDF into global "
                                    "storage; use scope='project' or "
                                    "'epf part promote --confirm-public'."
                                )
                    return resolved

                def _pre_store_global_check(digest_hex: str) -> None:
                    ro_check: Database | None = None
                    try:
                        if p_path.is_file():
                            ro_check = Database(p_path, read_only=True)
                        if is_digest_project_only(
                            digest_hex,
                            project_db=ro_check,
                            project_blobs=BlobStore(p_blobs_dir) if p_blobs_dir.is_dir() else None,
                            global_blobs=BlobStore(g_blobs_dir) if g_blobs_dir.is_dir() else None,
                        ):
                            raise ValueError(
                                "Refusing to copy project-local NDA PDF into global "
                                "storage; use scope='project' or "
                                "'epf part promote --confirm-public'."
                            )
                    finally:
                        if ro_check is not None:
                            ro_check.close()

                resolved_local_url: Path | None = None
                if url is not None and url.strip():
                    resolved_local_url = _validate_global_fetch_src(url.strip())
            finally:
                if ro_proj_db is not None:
                    ro_proj_db.close()

            if eff_scope == Scope.PROJECT:
                project_db, project_blobs = _open_optional_project_store(eff_root, create=True)
                if project_db is None or project_blobs is None:
                    raise ConfigError("Unable to open project-local database.")
                target_db, target_blobs = project_db, project_blobs
            else:
                global_db = Database(g_path)
                global_db.migrate()
                global_blobs = BlobStore(g_blobs_dir)
                target_db, target_blobs = global_db, global_blobs

            sha256: str | None = None
            if url is None or not url.strip():
                try:
                    sha256, target_db, target_blobs, _part = resolve_doc_target(
                        target,
                        global_db=global_db,
                        global_blobs=BlobStore(g_blobs_dir) if global_db is not None else None,
                        project_db=project_db,
                        project_blobs=BlobStore(p_blobs_dir) if project_db is not None else None,
                    )
                except ValueError:
                    sha256 = None

            if sha256 is None:
                fetch_src: str | Path | None = None
                if url is not None and url.strip():
                    fetch_src = (
                        resolved_local_url if resolved_local_url is not None else url.strip()
                    )
                linked_part = load_merged_part(target, global_db=target_db, project_db=project_db)
                if fetch_src is None and linked_part is not None:
                    fallback_url = linked_part.primary_datasheet_url
                    if fallback_url is not None and fallback_url.strip():
                        if eff_scope == Scope.GLOBAL:
                            ro_proj_fb: Database | None = None
                            try:
                                if p_path.is_file():
                                    ro_proj_fb = Database(p_path, read_only=True)
                                ro_proj_db = ro_proj_fb
                                proj_blobs_probe = (
                                    BlobStore(p_blobs_dir) if p_blobs_dir.is_dir() else None
                                )
                                glob_blobs_probe = (
                                    BlobStore(g_blobs_dir) if g_blobs_dir.is_dir() else None
                                )
                                fb_local = _validate_global_fetch_src(fallback_url.strip())
                                fetch_src = (
                                    fb_local if fb_local is not None else fallback_url.strip()
                                )
                            finally:
                                ro_proj_db = None
                                if ro_proj_fb is not None:
                                    ro_proj_fb.close()
                        else:
                            fetch_src = fallback_url.strip()
                if fetch_src is None:
                    raise ValueError(
                        f"Cannot locate or fetch datasheet for {target!r}; "
                        "provide an explicit url or run `epf datasheet fetch`."
                    )
                sha256, _sz, _rel = fetch_datasheet(
                    fetch_src,
                    target_blobs,
                    db=target_db,
                    scope=eff_scope,
                    pre_store_validator=(
                        _pre_store_global_check if eff_scope == Scope.GLOBAL else None
                    ),
                )
                if linked_part is not None:
                    target_db.upsert_part(
                        linked_part.model_copy(update={"primary_datasheet_sha256": sha256})
                    )
                fetched_new = True

            doc_exists = (
                target_db.connection.execute(
                    "SELECT 1 FROM datasheet_documents WHERE sha256 = ?", (sha256,)
                ).fetchone()
                is not None
            )
            if not doc_exists:
                index_datasheet(target_db, target_blobs, sha256, scope=eff_scope)
            result = locate_in_datasheet(target_db, sha256, query, limit=limit)
            return _envelope(
                result.model_dump(mode="json"),
                ok=True,
                warnings=result.warnings,
                meta=EnvelopeMeta(cache_hit=not fetched_new),
                started=started,
                max_payload_bytes=max_payload_bytes,
            )

        # Strictly read-only path (default): zero network calls, zero file creation.
        ro_global_db, ro_global_blobs = _open_optional_global_store(read_only=True)
        global_db = ro_global_db
        ro_project_db, ro_project_blobs = _open_optional_project_store(
            eff_root, create=False, read_only=True
        )
        project_db = ro_project_db
        sha256, target_db, _target_blobs, _part = resolve_doc_target(
            target,
            global_db=ro_global_db,
            global_blobs=ro_global_blobs,
            project_db=ro_project_db,
            project_blobs=ro_project_blobs,
        )
        result = locate_in_datasheet(target_db, sha256, query, limit=limit)
        return _envelope(
            result.model_dump(mode="json"),
            ok=True,
            warnings=result.warnings,
            meta=EnvelopeMeta(cache_hit=True),
            started=started,
            max_payload_bytes=max_payload_bytes,
        )
    except (ConfigError, sqlite3.DatabaseError) as exc:
        return _error_envelope(str(exc), started=started, max_payload_bytes=max_payload_bytes)
    except (ValueError, BlobError, DatasheetNotIndexedError, DatasheetError) as exc:
        return _error_envelope(str(exc), started=started, max_payload_bytes=max_payload_bytes)
    finally:
        if global_db is not None:
            global_db.close()
        if project_db is not None:
            project_db.close()


def handle_datasheet_slice(
    *,
    target: str,
    pages: str,
    dpi: int = 200,
    tables: bool = True,
    render_png: bool = True,
    project_root: str | None = None,
    default_project_root: Path | None = None,
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
) -> dict[str, Any]:
    started = time.perf_counter()
    if not (72 <= dpi <= 600):
        return _error_envelope(
            f"Invalid dpi {dpi}; must be between 72 and 600.",
            started=started,
            max_payload_bytes=max_payload_bytes,
        )
    try:
        page_nums = parse_page_spec(pages, max_pages=MCP_MAX_SLICE_PAGES)
        eff_root = _resolve_root(project_root, default_project_root)
    except ValueError as exc:
        return _error_envelope(str(exc), started=started, max_payload_bytes=max_payload_bytes)

    global_db: Database | None = None
    project_db: Database | None = None
    try:
        # Always probe read-only first so already-indexed docs avoid RW opens and sidecars.
        project_db, project_blobs = _open_optional_project_store(
            eff_root, create=False, read_only=True
        )
        resolved_in_project = False
        sha256 = ""
        target_db: Database | None = None
        target_blobs: BlobStore | None = None
        if project_db is not None and project_blobs is not None:
            try:
                sha256, target_db, target_blobs, _part = resolve_doc_target(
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
            global_db, global_blobs = _open_optional_global_store(read_only=True)
            sha256, target_db, target_blobs, _part = resolve_doc_target(
                target,
                global_db=global_db,
                global_blobs=global_blobs,
                project_db=project_db,
                project_blobs=project_blobs,
            )

        assert target_db is not None and target_blobs is not None
        is_indexed = (
            target_db.connection.execute(
                "SELECT 1 FROM datasheet_documents WHERE sha256 = ?", (sha256,)
            ).fetchone()
            is not None
        )
        # slice_datasheet writes to SQLite when indexing, persisting extracted tables,
        # or registering rendered PNG blobs. Stay read-only for text-only slices.
        if (not is_indexed) or tables or render_png:
            if resolved_in_project:
                if project_db is not None:
                    project_db.close()
                project_db, project_blobs = _open_optional_project_store(
                    eff_root, create=False, read_only=False
                )
                assert project_db is not None and project_blobs is not None
                target_db, target_blobs = project_db, project_blobs
            else:
                if global_db is not None:
                    global_db.close()
                global_db, global_blobs = _open_optional_global_store(read_only=False)
                assert global_db is not None and global_blobs is not None
                target_db, target_blobs = global_db, global_blobs

        sliced = slice_datasheet(
            target_db,
            target_blobs,
            sha256,
            page_nums,
            dpi=dpi,
            include_tables=tables,
            render_png=render_png,
            max_pages=MCP_MAX_SLICE_PAGES,
            scope=Scope.PROJECT if resolved_in_project else Scope.GLOBAL,
        )
        return _envelope(
            sliced.model_dump(mode="json"),
            ok=True,
            warnings=sliced.warnings,
            started=started,
            max_payload_bytes=max_payload_bytes,
        )
    except (ConfigError, sqlite3.DatabaseError, ValueError, BlobError, DatasheetError) as exc:
        return _error_envelope(str(exc), started=started, max_payload_bytes=max_payload_bytes)
    finally:
        if global_db is not None:
            global_db.close()
        if project_db is not None:
            project_db.close()


def handle_spec_put(
    *,
    target: str,
    claims: list[dict[str, Any]],
    require_verified: bool = False,
    category: str | None = None,
    scope: str | None = None,
    strict: bool = False,
    project_root: str | None = None,
    default_project_root: Path | None = None,
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
) -> dict[str, Any]:
    started = time.perf_counter()
    if not claims:
        return _error_envelope(
            "claims list must not be empty.",
            started=started,
            max_payload_bytes=max_payload_bytes,
        )
    try:
        explicit_scope = _parse_scope(scope, default=None)
        eff_root = _resolve_root(project_root, default_project_root)
    except ValueError as exc:
        return _error_envelope(str(exc), started=started, max_payload_bytes=max_payload_bytes)

    global_db: Database | None = None
    project_db: Database | None = None
    try:
        if explicit_scope == Scope.PROJECT:
            project_db, project_blobs = _open_optional_project_store(eff_root, create=True)
            if project_db is None or project_blobs is None:
                raise ConfigError("Unable to open project-local database.")
            target_db, target_blobs = project_db, project_blobs
            subject_key, part = resolve_subject_key(target, global_db=None, project_db=project_db)
            eff_scope = Scope.PROJECT
            proj_blobs_for_check: BlobStore | None = project_blobs
        elif explicit_scope == Scope.GLOBAL:
            project_db, proj_blobs_for_check = _open_optional_project_store(
                eff_root, create=False, read_only=True
            )
            g_path, g_blobs_dir = resolve_global_store_paths()
            global_db = Database(g_path)
            global_db.migrate()
            global_blobs = BlobStore(g_blobs_dir)
            subject_key, part = resolve_subject_key(
                target, global_db=global_db, project_db=project_db
            )
            target_db, target_blobs = global_db, global_blobs
            eff_scope = Scope.GLOBAL
        else:
            project_db, proj_blobs_for_check = _open_optional_project_store(eff_root, create=False)
            proj_part = (
                load_merged_part(target, global_db=None, project_db=project_db)
                if project_db is not None
                else None
            )
            if (
                proj_part is not None
                and (proj_part.scope == Scope.PROJECT or proj_part.is_custom_nda)
                and project_db is not None
                and proj_blobs_for_check is not None
            ):
                target_db, target_blobs = project_db, proj_blobs_for_check
                subject_key, part = proj_part.base_electrical_key, proj_part
                eff_scope = Scope.PROJECT
            else:
                g_path, g_blobs_dir = resolve_global_store_paths()
                global_db = Database(g_path)
                global_db.migrate()
                global_blobs = BlobStore(g_blobs_dir)
                subject_key, part = resolve_subject_key(
                    target, global_db=global_db, project_db=project_db
                )
                target_db, target_blobs = global_db, global_blobs
                eff_scope = Scope.GLOBAL

        parsed_claims = validate_spec_put_claims(
            claims,
            default_subject_key=subject_key,
            default_scope=eff_scope,
        )
        if eff_scope == Scope.GLOBAL:
            _, p_blobs_dir = resolve_project_store_paths(eff_root)
            eff_proj_blobs = (
                proj_blobs_for_check
                if proj_blobs_for_check is not None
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
        ok = not (strict and result.has_conflicts)
        return _envelope(
            result.model_dump(mode="json"),
            ok=ok,
            warnings=warnings,
            started=started,
            max_payload_bytes=max_payload_bytes,
        )
    except SpecVerificationError as exc:
        return _error_envelope(
            exc.message,
            started=started,
            extra={"code": exc.code, "details": exc.details},
            max_payload_bytes=max_payload_bytes,
        )
    except (ConfigError, sqlite3.DatabaseError, ValueError) as exc:
        return _error_envelope(str(exc), started=started, max_payload_bytes=max_payload_bytes)
    finally:
        if global_db is not None:
            global_db.close()
        if project_db is not None:
            project_db.close()


def handle_spec_conflicts(
    *,
    target: str | None = None,
    strict: bool = False,
    project_root: str | None = None,
    default_project_root: Path | None = None,
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
) -> dict[str, Any]:
    started = time.perf_counter()
    eff_root = _resolve_root(project_root, default_project_root)
    global_db: Database | None = None
    project_db: Database | None = None
    try:
        global_db, _gb = _open_optional_global_store(read_only=True)
        project_db, _pb = _open_optional_project_store(eff_root, create=False, read_only=True)
        subject_key: str | None = None
        if target is not None and target.strip():
            subject_key, _part = resolve_subject_key(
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
        ok = not (strict and conflicts)
        return _envelope(
            {
                "subject_key": subject_key,
                "conflict_count": len(conflicts),
                "conflicts": [g.model_dump(mode="json") for g in conflicts],
            },
            ok=ok,
            warnings=warnings,
            meta=EnvelopeMeta(cache_hit=True),
            started=started,
            max_payload_bytes=max_payload_bytes,
        )
    except (ConfigError, sqlite3.DatabaseError) as exc:
        return _error_envelope(str(exc), started=started, max_payload_bytes=max_payload_bytes)
    finally:
        if global_db is not None:
            global_db.close()
        if project_db is not None:
            project_db.close()


def handle_pinmap_get(
    *,
    mpn: str,
    package: str,
    scope: str | None = None,
    include_pins: bool = True,
    pin_limit: int = 200,
    pin_offset: int = 0,
    project_root: str | None = None,
    default_project_root: Path | None = None,
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
) -> dict[str, Any]:
    started = time.perf_counter()
    if pin_limit < 1 or pin_limit > 1000:
        return _error_envelope(
            f"Invalid pin_limit {pin_limit}; must be between 1 and 1000.",
            started=started,
            max_payload_bytes=max_payload_bytes,
        )
    if pin_offset < 0:
        return _error_envelope(
            f"Invalid pin_offset {pin_offset}; must be >= 0.",
            started=started,
            max_payload_bytes=max_payload_bytes,
        )
    try:
        resolved_scope = _parse_scope(scope, default=None)
        eff_root = _resolve_root(project_root, default_project_root)
        global_db_path, _gb = resolve_global_store_paths()
        project_db_path, _pb = resolve_project_store_paths(eff_root)
    except (ConfigError, RuntimeError, ValueError) as exc:
        return _error_envelope(str(exc), started=started, max_payload_bytes=max_payload_bytes)

    global_db: Database | None = None
    project_db: Database | None = None
    try:
        global_db, project_db = _open_read_pinmap_dbs(
            global_db_path, project_db_path, resolved_scope
        )
        key, pinmap = _lookup_pinmap_for_mpn(
            mpn,
            package,
            scope=resolved_scope,
            global_db=global_db,
            project_db=project_db,
        )
    except sqlite3.DatabaseError as exc:
        return _error_envelope(str(exc), started=started, max_payload_bytes=max_payload_bytes)
    finally:
        if global_db is not None:
            global_db.close()
        if project_db is not None:
            project_db.close()

    if pinmap is None:
        msg = f"PinMap not found for ({key}, {package})."
        return _error_envelope(
            msg,
            started=started,
            extra={"base_electrical_key": key, "package_code": package},
            max_payload_bytes=max_payload_bytes,
        )

    payload = pinmap.model_dump(mode="json")
    total_pins = len(payload["pins"])
    if not include_pins:
        payload["pins"] = []
    elif pin_offset > 0 or total_pins > pin_limit:
        payload["pins"] = payload["pins"][pin_offset : pin_offset + pin_limit]

    # Reserve space for paging metadata before running the budget pass so post-budget
    # metadata accurately reflects the actual returned pin slice.
    inner_budget = (
        max(MIN_MAX_PAYLOAD_BYTES, max_payload_bytes - 256)
        if total_pins > 0 and max_payload_bytes > MIN_MAX_PAYLOAD_BYTES + 256
        else max_payload_bytes
    )
    env = _envelope(
        payload,
        ok=True,
        meta=EnvelopeMeta(cache_hit=True),
        started=started,
        max_payload_bytes=inner_budget,
    )

    def _sync_paging_meta(target_env: dict[str, Any]) -> bool:
        data = target_env.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("pins"), list):
            return False
        returned = len(data["pins"])
        was_paged = (
            (not include_pins)
            or (pin_offset > 0)
            or (total_pins > pin_limit)
            or (returned < total_pins)
            or bool(data.get("truncated"))
        )
        if not was_paged:
            return False
        has_more = (pin_offset + returned) < total_pins if include_pins else (total_pins > 0)
        data["pin_total"] = total_pins
        data["pin_offset"] = pin_offset
        data["pin_returned"] = returned
        data["pin_limit"] = 0 if not include_pins else pin_limit
        data["pins_truncated"] = has_more
        data["next_pin_offset"] = (pin_offset + returned) if (include_pins and has_more) else None
        return True

    if _sync_paging_meta(env):
        env = enforce_payload_budget(env, max_bytes=max_payload_bytes)
        if _sync_paging_meta(env):
            env = enforce_payload_budget(env, max_bytes=max_payload_bytes)
    return env


def handle_pinmap_put(
    *,
    mpn: str,
    package: str,
    pinmap: dict[str, Any],
    scope: str | None = None,
    merge: bool = False,
    project_root: str | None = None,
    default_project_root: Path | None = None,
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        explicit_scope = _parse_scope(scope, default=None)
        eff_root = _resolve_root(project_root, default_project_root)
        global_db_path, global_blobs_dir = resolve_global_store_paths()
        project_db_path, project_blobs_dir = resolve_project_store_paths(eff_root)
        resolved_scope = resolve_pinmap_put_scope(
            mpn,
            package,
            pinmap,
            explicit_scope=explicit_scope,
            project_db_path=project_db_path,
            project_blobs_dir=project_blobs_dir,
            global_blobs_dir=global_blobs_dir,
        )
    except (ConfigError, RuntimeError, ValueError, sqlite3.DatabaseError) as exc:
        return _error_envelope(str(exc), started=started, max_payload_bytes=max_payload_bytes)

    target_db_path = project_db_path if resolved_scope == Scope.PROJECT else global_db_path
    target_blobs_dir = project_blobs_dir if resolved_scope == Scope.PROJECT else global_blobs_dir

    try:
        with Database(target_db_path) as db:
            db.migrate()
            key = resolve_base_electrical_key(db, mpn)
            payload = dict(pinmap)
            raw_key = payload.get("base_electrical_key")
            if raw_key is not None and str(raw_key).strip() != key:
                raise ValueError(
                    f"Payload base_electrical_key {raw_key!r} does not match target {key!r}."
                )
            raw_pkg = payload.get("package_code")
            if raw_pkg is not None and str(raw_pkg).strip().upper() != package.strip().upper():
                raise ValueError(
                    f"Payload package_code {raw_pkg!r} does not match package {package!r}."
                )
            payload["base_electrical_key"] = key
            payload["package_code"] = package
            payload["scope"] = resolved_scope.value
            candidate = PinMap.model_validate(payload)

            blobs = BlobStore(target_blobs_dir)

            def _verify_quote(doc_sha256: str, page: int, quote: str) -> bool:
                return verify_pinmap_quote(db, blobs, doc_sha256, page, quote)

            quote_fn: Callable[[str, int, str], bool] = _verify_quote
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
    except (ValidationError, ValueError, sqlite3.DatabaseError) as exc:
        return _error_envelope(str(exc), started=started, max_payload_bytes=max_payload_bytes)

    return _envelope(
        {"pinmap": stored.model_dump(mode="json"), "merged": merged_flag},
        ok=True,
        warnings=put_warnings,
        started=started,
        max_payload_bytes=max_payload_bytes,
    )


def handle_symbol_verify(
    *,
    mpn: str,
    package: str,
    symbol_path: str | None = None,
    symbol_data: dict[str, Any] | None = None,
    min_trust: str = "datasheet_verified",
    strict: bool = False,
    ack_errata: Sequence[str] | None = None,
    symbol_name: str | None = None,
    scope: str | None = None,
    project_root: str | None = None,
    default_project_root: Path | None = None,
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
) -> dict[str, Any]:
    started = time.perf_counter()
    has_path = symbol_path is not None and bool(symbol_path.strip())
    has_data = symbol_data is not None
    if has_path == has_data:
        return _error_envelope(
            "Provide exactly one of symbol_path or symbol_data.",
            started=started,
            max_payload_bytes=max_payload_bytes,
        )
    if not min_trust or not min_trust.strip():
        return _error_envelope(
            "min_trust must not be blank; expected a valid SourceTier.",
            started=started,
            max_payload_bytes=max_payload_bytes,
        )
    try:
        resolved_scope = _parse_scope(scope, default=None)
        resolved_min_trust = _parse_min_trust(min_trust)
        if resolved_min_trust is None:
            raise ValueError("min_trust must not be blank; expected a valid SourceTier.")
        eff_root = _resolve_root(project_root, default_project_root)
        global_db_path, _gb = resolve_global_store_paths()
        project_db_path, _pb = resolve_project_store_paths(eff_root)
    except (ConfigError, RuntimeError, ValueError) as exc:
        return _error_envelope(str(exc), started=started, max_payload_bytes=max_payload_bytes)

    global_db: Database | None = None
    project_db: Database | None = None
    try:
        global_db, project_db = _open_read_pinmap_dbs(
            global_db_path, project_db_path, resolved_scope
        )
        key, pinmap = _lookup_pinmap_for_mpn(
            mpn,
            package,
            scope=resolved_scope,
            global_db=global_db,
            project_db=project_db,
        )
    except sqlite3.DatabaseError as exc:
        return _error_envelope(str(exc), started=started, max_payload_bytes=max_payload_bytes)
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
        return _envelope(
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
            started=started,
            max_payload_bytes=max_payload_bytes,
        )

    ack_set = set(ack_errata) if ack_errata else None
    try:
        if has_path:
            assert symbol_path is not None
            report = verify_symbol_file(
                pinmap,
                _resolve_project_file(symbol_path, eff_root),
                min_trust=resolved_min_trust,
                strict=strict,
                acknowledged_errata=ack_set,
                symbol_name=symbol_name,
            )
        else:
            assert symbol_data is not None
            symbol_obj = OpenSymbolV1.model_validate(symbol_data)
            report = verify_symbol(
                pinmap,
                symbol_obj,
                min_trust=resolved_min_trust,
                strict=strict,
                acknowledged_errata=ack_set,
            )
    except (SymbolLoadError, ValidationError, ValueError) as exc:
        return _error_envelope(str(exc), started=started, max_payload_bytes=max_payload_bytes)

    warnings = [d.message for d in report.defects if d.severity == DefectSeverity.WARNING]
    return _envelope(
        report.model_dump(mode="json"),
        ok=report.ok,
        warnings=warnings,
        meta=EnvelopeMeta(cache_hit=True),
        started=started,
        max_payload_bytes=max_payload_bytes,
    )


def handle_openness_check(
    *,
    identifiers: Sequence[str],
    policy: str = "open-phone-strict",
    category: str | None = None,
    strict: bool = False,
    db_path: str | None = None,
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
) -> dict[str, Any]:
    started = time.perf_counter()
    if not identifiers:
        return _error_envelope(
            "identifiers list must not be empty.",
            started=started,
            max_payload_bytes=max_payload_bytes,
        )
    try:
        policy_obj = get_policy(policy)
        target_db = (
            Path(db_path).expanduser() if db_path is not None else resolve_openness_db_path()
        )
    except (ConfigError, RuntimeError, ValueError) as exc:
        return _error_envelope(str(exc), started=started, max_payload_bytes=max_payload_bytes)

    warnings: list[str] = []
    results_payload: list[dict[str, object]] = []
    gate_failed = False

    if not target_db.is_file():
        warnings.append(f"Openness index not found at {target_db}; run `epf openness sync`.")
        for ident in identifiers:
            res = OpennessCheckResult(
                identifier=ident.strip(),
                verdict=ConstraintVerdict.UNKNOWN_OPENNESS,
                openness_class=OpennessClass.UNKNOWN,
                policy=policy_obj.name,
                risk_flags=[OpennessRiskFlag.UNKNOWN_OPENNESS],
                warnings=[],
                driver_hits=[],
                whence_hits=[],
                override_used=None,
            )
            results_payload.append(res.model_dump(mode="json"))
            if strict:
                gate_failed = True
    else:
        try:
            with OpennessStore(target_db, read_only=True) as store:
                for ident in identifiers:
                    res = check_openness(
                        ident,
                        store=store,
                        category=category,
                        policy=policy_obj,
                    )
                    results_payload.append(res.model_dump(mode="json"))
                    warnings.extend(res.warnings)
                    if res.verdict == ConstraintVerdict.FAIL or (
                        strict and res.verdict == ConstraintVerdict.UNKNOWN_OPENNESS
                    ):
                        gate_failed = True
        except sqlite3.DatabaseError as exc:
            return _error_envelope(
                f"Openness database error: {exc}",
                started=started,
                extra={"db_path": str(target_db)},
                max_payload_bytes=max_payload_bytes,
            )

    return _envelope(
        {
            "policy": policy_obj.name,
            "strict": strict,
            "results": results_payload,
        },
        ok=not gate_failed,
        warnings=warnings,
        meta=EnvelopeMeta(cache_hit=target_db.is_file()),
        started=started,
        max_payload_bytes=max_payload_bytes,
    )


def handle_bom_evaluate(
    *,
    bom_path: str = "bom.yaml",
    constraints_path: str | None = None,
    project_root: str | None = None,
    build_quantities: Sequence[int] | None = None,
    pcba_profile: str = "none",
    openness_policy: str | None = None,
    strict: bool = False,
    include_pricing: bool = True,
    include_audit: bool = True,
    default_project_root: Path | None = None,
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
) -> dict[str, Any]:
    started = time.perf_counter()
    if not include_pricing and not include_audit:
        return _error_envelope(
            "At least one of include_pricing or include_audit must be true.",
            started=started,
            max_payload_bytes=max_payload_bytes,
        )
    try:
        profile_enum = PcbaProfile(pcba_profile.strip().lower())
    except ValueError:
        valid = ", ".join(p.value for p in PcbaProfile)
        return _error_envelope(
            f"Invalid pcba_profile {pcba_profile!r}; expected one of: {valid}.",
            started=started,
            max_payload_bytes=max_payload_bytes,
        )

    eff_root = _resolve_root(project_root, default_project_root)
    resolved_bom_path = _resolve_project_file(bom_path, eff_root)
    try:
        if openness_policy is not None:
            get_policy(openness_policy)
        bom_doc = load_bom_yaml(resolved_bom_path)
        if constraints_path is not None:
            eff_c_path = _resolve_project_file(constraints_path, eff_root)
            constraints_doc, _ = load_optional_constraints(eff_c_path, explicit=True)
        else:
            default_c = resolved_bom_path.parent / "constraints.yaml"
            constraints_doc, _ = load_optional_constraints(default_c, explicit=False)
        _cfg, _home, global_db_path, project_db_path, jlcpcb_path, openness_path = (
            resolve_bom_runtime_paths(project_root=eff_root)
        )
    except (BomSchemaError, ConfigError, RuntimeError, ValueError) as exc:
        return _error_envelope(str(exc), started=started, max_payload_bytes=max_payload_bytes)

    warnings: list[str] = []
    pricing_report = None
    audit_report = None
    try:
        with open_readonly_bom_sources(
            global_db_path, project_db_path, jlcpcb_path, openness_path
        ) as (global_db, project_db, jlcpcb_cat, openness_db):
            if include_pricing:
                pricing_report = price_bom_ladder(
                    bom_doc,
                    build_quantities=build_quantities,
                    global_db=global_db,
                    project_db=project_db,
                    jlcpcb_catalog=jlcpcb_cat,
                    pcba_profile=profile_enum,
                    fee_schedule=bom_doc.pcba_fees,
                )
                warnings.extend(pricing_report.warnings)
            if include_audit:
                audit_report = audit_bom(
                    bom_doc,
                    constraints=constraints_doc,
                    global_db=global_db,
                    project_db=project_db,
                    jlcpcb_catalog=jlcpcb_cat,
                    pricing=pricing_report,
                    openness_db_path=openness_db,
                    openness_policy=openness_policy,
                    strict=strict,
                )
                warnings.extend(audit_report.warnings)
    except (sqlite3.DatabaseError, ValueError) as exc:
        return _error_envelope(str(exc), started=started, max_payload_bytes=max_payload_bytes)

    data: dict[str, Any] = {
        "bom_path": str(resolved_bom_path),
        "pricing": pricing_report.model_dump(mode="json") if pricing_report is not None else None,
        "audit": audit_report.model_dump(mode="json") if audit_report is not None else None,
    }
    ok = audit_report.ok if audit_report is not None else True
    return _envelope(
        data,
        ok=ok,
        warnings=warnings,
        meta=EnvelopeMeta(cache_hit=True),
        started=started,
        max_payload_bytes=max_payload_bytes,
    )


def handle_system_status(
    *,
    project_root: str | None = None,
    default_project_root: Path | None = None,
    max_payload_bytes: int = DEFAULT_MAX_PAYLOAD_BYTES,
) -> dict[str, Any]:
    started = time.perf_counter()
    eff_root = _resolve_root(project_root, default_project_root)

    warnings: list[str] = []
    stale = False

    # 1. Doctor (never invokes secret command hooks or prints secret values).
    doctor_data, doctor_warnings, doctor_ok, _exit = build_doctor_report(project_root=eff_root)
    warnings.extend(doctor_warnings)

    # 2. Quota status (strictly read-only).
    quota_svc = run_quota_report(project_root=eff_root)
    warnings.extend(quota_svc.warnings)
    quota_data = quota_svc.data

    # 3. Offline JLCPCB catalog status (strictly read-only; shared effective epf_home).
    catalog_ok = True
    catalog_data: dict[str, Any]
    try:
        cat_path = resolve_jlcpcb_catalog_path()
        with JlcpcbCatalog(cat_path) as catalog:
            cat_status = catalog.status()
        catalog_data = cat_status.model_dump(mode="json")
        warnings.extend(cat_status.warnings)
        stale = stale or cat_status.is_stale
    except (ConfigError, sqlite3.DatabaseError) as exc:
        catalog_ok = False
        msg = f"Catalog database error: {exc}"
        catalog_data = {"error": msg, "exists": False}
        warnings.append(msg)

    # 4. Upstream openness status (strictly read-only; shared effective epf_home).
    openness_ok = True
    openness_data: dict[str, Any]
    try:
        op_path = resolve_openness_db_path()
        if not op_path.is_file():
            openness_data = {
                "db_path": str(op_path),
                "db_exists": False,
                "db_size_bytes": 0,
                "total_driver_entries": 0,
                "total_whence_entries": 0,
                "total_overrides": 0,
                "repos": [],
            }
            warnings.append(f"Openness index not found at {op_path}; run `epf openness sync`.")
        else:
            with OpennessStore(op_path, read_only=True) as store:
                openness_data = store.status()
    except (ConfigError, sqlite3.DatabaseError) as exc:
        openness_ok = False
        msg = f"Openness database error: {exc}"
        openness_data = {"error": msg, "db_exists": False}
        warnings.append(msg)

    return _envelope(
        {
            "doctor": doctor_data,
            "quota": quota_data,
            "catalog": catalog_data,
            "openness": openness_data,
        },
        ok=doctor_ok and quota_svc.ok and catalog_ok and openness_ok,
        warnings=warnings,
        meta=EnvelopeMeta(
            cache_hit=True,
            stale=stale,
            quota=quota_svc.meta.quota,
        ),
        started=started,
        max_payload_bytes=max_payload_bytes,
    )
