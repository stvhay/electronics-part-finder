"""Project-local NDA isolation, merged part resolution, and explicit public promotion.

Enforces docs/SPEC.md §10.2-§10.3: project-scoped parts, PDF blobs, indexed pages/tables,
and SpecClaims never leak into the global KB unless promoted with ``confirm_public=True``.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import orjson
from pydantic import Field

from epf.core.blobs import BlobStore
from epf.core.categories import get_attr_tolerances
from epf.core.db import (
    Database,
    resolve_global_blobs_dir,
    resolve_global_db_path,
    resolve_project_blobs_dir,
    resolve_project_db_path,
)
from epf.core.models import (
    CanonicalPart,
    EpfModel,
    Scope,
    any_pair_disagrees,
    utc_now,
)
from epf.core.units import canonicalize_manufacturer, normalize_mpn
from epf.silicon_truth.pdf_indexer import (
    IndexedDatasheet,
    fetch_datasheet,
    index_datasheet,
)


class CustomPartResult(EpfModel):
    """Result returned by ``add_custom_part``."""

    part: CanonicalPart
    indexed_datasheet: IndexedDatasheet | None = None
    db_path: str
    blobs_dir: str


class PromotePartResult(EpfModel):
    """Summary of artifacts promoted from project-local NDA overlay to global KB."""

    part: CanonicalPart
    copied_blobs: list[str] = Field(default_factory=list)
    copied_docs: list[str] = Field(default_factory=list)
    copied_tables: int = 0
    copied_claims: int = 0
    copied_curves: int = 0
    copied_models: int = 0


def _has_table(db: Database, table_name: str) -> bool:
    return (
        db.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        ).fetchone()
        is not None
    )


def _find_part_in_db(db: Database, mpn_or_key: str) -> CanonicalPart | None:
    raw = mpn_or_key.strip()
    if not raw:
        return None

    # 1. Exact part_id lookup.
    by_id = db.get_part(raw)
    if by_id is not None:
        return by_id

    # 2. Exact base_electrical_key lookup (case-insensitive mpn half if colon-delimited).
    row = db.connection.execute(
        "SELECT part_id FROM parts WHERE base_electrical_key = ? LIMIT 1",
        (raw,),
    ).fetchone()
    if row is not None:
        return db.get_part(str(row["part_id"]))

    if ":" in raw:
        mfg_raw, mpn_raw = raw.split(":", 1)
        mfg_norm = canonicalize_manufacturer(mfg_raw)
        mpn_norm = normalize_mpn(mpn_raw)
        exact = db.find_part_by_mpn(mfg_norm, mpn_norm)
        if exact is not None:
            return exact
        row = db.connection.execute(
            "SELECT part_id FROM parts WHERE base_electrical_key = ? LIMIT 1",
            (f"{mfg_norm}:{mpn_norm}",),
        ).fetchone()
        if row is not None:
            return db.get_part(str(row["part_id"]))

    # 3. Normalized MPN lookup.
    mpn_norm = normalize_mpn(raw)
    row = db.connection.execute(
        "SELECT part_id FROM parts WHERE mpn_norm = ? ORDER BY updated_at DESC LIMIT 1",
        (mpn_norm,),
    ).fetchone()
    if row is not None:
        return db.get_part(str(row["part_id"]))

    # 4. Distributor SKU lookup (resolves project-only offer SKUs to their owning part).
    has_offers = (
        db.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='distributor_offers'"
        ).fetchone()
        is not None
    )
    if has_offers:
        row = db.connection.execute(
            """
            SELECT p.part_id FROM parts p
            JOIN distributor_offers o ON p.part_id = o.part_id
            WHERE UPPER(o.distributor_sku) = UPPER(?)
            ORDER BY p.updated_at DESC
            LIMIT 1
            """,
            (raw,),
        ).fetchone()
        if row is not None:
            return db.get_part(str(row["part_id"]))

    return None


def add_custom_part(
    project_root: Path,
    *,
    manufacturer: str,
    mpn: str,
    datasheet_path: Path | str | None = None,
    category: str | None = None,
    package_code: str | None = None,
    description: str | None = None,
    scope: Scope = Scope.PROJECT,
    global_db: Database | None = None,
    global_blobs: BlobStore | None = None,
) -> CustomPartResult:
    """Register a custom or NDA part, strictly isolated to ``.epf/`` when ``scope=PROJECT``."""
    mfg_display = manufacturer.strip()
    mpn_display = mpn.strip()
    if not mfg_display:
        raise ValueError("manufacturer must not be empty.")
    if not mpn_display:
        raise ValueError("mpn must not be empty.")

    mfg_norm = canonicalize_manufacturer(mfg_display)
    mpn_norm = normalize_mpn(mpn_display)
    base_key = f"{mfg_norm}:{mpn_norm}"

    if scope == Scope.PROJECT:
        # Strict NDA isolation: ONLY touch <project_root>/.epf/local.sqlite & blobs/.
        target_db_path = resolve_project_db_path(project_root)
        target_blobs_dir = resolve_project_blobs_dir(project_root)
        target_blobs = BlobStore(target_blobs_dir)
        target_db = Database(target_db_path)
        target_db.migrate()
        close_db = True
        is_nda = True
    else:
        if global_db is not None:
            target_db = global_db
            target_db_path = global_db.path
            close_db = False
        else:
            target_db_path = resolve_global_db_path()
            target_db = Database(target_db_path)
            target_db.migrate()
            close_db = True

        if global_blobs is not None:
            target_blobs = global_blobs
            target_blobs_dir = global_blobs.root
        else:
            target_blobs_dir = resolve_global_blobs_dir()
            target_blobs = BlobStore(target_blobs_dir)
        is_nda = False

    try:
        ds_sha256: str | None = None
        if datasheet_path is not None:
            ds_sha256, _size, _rel = fetch_datasheet(
                datasheet_path,
                target_blobs,
                db=target_db,
                scope=scope,
            )

        part = CanonicalPart(
            manufacturer_norm=mfg_norm,
            manufacturer_display=mfg_display,
            mpn_norm=mpn_norm,
            mpn_display=mpn_display,
            base_electrical_key=base_key,
            category=category.strip().lower() if category else None,
            is_custom_nda=is_nda,
            scope=scope,
            package_code=package_code.strip() if package_code else None,
            primary_datasheet_sha256=ds_sha256,
            description=description.strip() if description else None,
        )
        persisted = target_db.upsert_part(part)

        indexed: IndexedDatasheet | None = None
        if ds_sha256 is not None:
            indexed = index_datasheet(
                target_db,
                target_blobs,
                ds_sha256,
                part_id=persisted.part_id,
                subject_key=persisted.base_electrical_key,
                scope=scope,
            )

        return CustomPartResult(
            part=persisted,
            indexed_datasheet=indexed,
            db_path=str(target_db_path),
            blobs_dir=str(target_blobs_dir),
        )
    finally:
        if close_db:
            target_db.close()


def load_merged_part(
    mpn_or_key: str,
    *,
    global_db: Database | None = None,
    project_db: Database | None = None,
) -> CanonicalPart | None:
    """Resolve a part by MPN, key, or ID with ``project_local`` taking precedence over global KB."""
    if project_db is not None:
        local = _find_part_in_db(project_db, mpn_or_key)
        if local is not None:
            return local
    if global_db is not None:
        return _find_part_in_db(global_db, mpn_or_key)
    return None


def promote_part(
    mpn_or_key: str,
    *,
    project_db: Database,
    project_blobs: BlobStore,
    global_db: Database,
    global_blobs: BlobStore,
    confirm_public: bool = False,
) -> PromotePartResult:
    """Explicitly promote a project-scoped/NDA part and its artifacts into the global KB."""
    if not confirm_public:
        raise PermissionError(
            "Refusing to promote project-scoped/NDA part to the global KB without "
            "explicit confirm_public=True (--confirm-public)."
        )

    src_part = _find_part_in_db(project_db, mpn_or_key)
    if src_part is None:
        raise ValueError(f"Part not found in project-local database: {mpn_or_key!r}")

    promoted = src_part.model_copy(
        update={
            "scope": Scope.GLOBAL,
            "is_custom_nda": False,
            "updated_at": utc_now(),
        }
    )
    persisted_global = global_db.upsert_part(promoted)

    # Identify all datasheet documents and claims associated with this part.
    subject_keys = {src_part.base_electrical_key, src_part.mpn_norm}
    doc_rows = project_db.connection.execute(
        """
        SELECT * FROM datasheet_documents
        WHERE part_id = ?
           OR subject_key = ?
           OR subject_key = ?
           OR sha256 = ?
        """,
        (
            src_part.part_id,
            src_part.base_electrical_key,
            src_part.mpn_norm,
            src_part.primary_datasheet_sha256 or "",
        ),
    ).fetchall()

    claim_rows = project_db.connection.execute(
        """
        SELECT * FROM spec_claims
        WHERE subject_key IN (?, ?)
        ORDER BY created_at ASC
        """,
        (src_part.base_electrical_key, src_part.mpn_norm),
    ).fetchall()

    curve_rows: list[sqlite3.Row] = []
    if _has_table(project_db, "behavioral_curves"):
        curve_rows = project_db.connection.execute(
            """
            SELECT * FROM behavioral_curves
            WHERE base_electrical_key IN (?, ?)
            ORDER BY created_at ASC
            """,
            (src_part.base_electrical_key, src_part.mpn_norm),
        ).fetchall()

    model_rows: list[sqlite3.Row] = []
    if _has_table(project_db, "simulation_models"):
        model_rows = project_db.connection.execute(
            """
            SELECT * FROM simulation_models
            WHERE base_electrical_key IN (?, ?)
            ORDER BY created_at ASC
            """,
            (src_part.base_electrical_key, src_part.mpn_norm),
        ).fetchall()

    # Gather every referenced blob SHA-256 (primary datasheet, indexed docs, claim refs,
    # behavioral curves, and simulation models).
    blob_shas: set[str] = set()
    default_media_types: dict[str, str] = {}
    if src_part.primary_datasheet_sha256:
        blob_shas.add(src_part.primary_datasheet_sha256)
    for drow in doc_rows:
        blob_shas.add(str(drow["sha256"]))
    for crow in claim_rows:
        ref_data = orjson.loads(crow["source_ref_json"])
        ref_sha = ref_data.get("source_doc_sha256")
        if isinstance(ref_sha, str) and ref_sha:
            blob_shas.add(ref_sha)
    for cvrow in curve_rows:
        curve_sha = cvrow["source_blob_sha256"]
        if isinstance(curve_sha, str) and curve_sha:
            blob_shas.add(curve_sha)
            default_media_types.setdefault(curve_sha, "text/csv")
    for mrow in model_rows:
        model_sha = mrow["blob_sha256"]
        if isinstance(model_sha, str) and model_sha:
            blob_shas.add(model_sha)
            default_media_types.setdefault(
                model_sha,
                "application/octet-stream" if mrow["model_type"] == "other" else "text/plain",
            )

    copied_blobs: list[str] = []
    for sha in sorted(blob_shas):
        if not project_blobs.exists(sha):
            continue
        blob_meta = project_db.connection.execute(
            "SELECT media_type, source_url FROM blobs WHERE sha256 = ?",
            (sha,),
        ).fetchone()
        data = project_blobs.read_bytes(sha)
        rec = global_blobs.put_bytes(data)
        global_db.register_blob(
            sha256=rec.sha256,
            size_bytes=rec.size_bytes,
            rel_path=rec.rel_path,
            media_type=str(blob_meta["media_type"])
            if blob_meta is not None and blob_meta["media_type"] is not None
            else default_media_types.get(sha, "application/pdf"),
            source_url=str(blob_meta["source_url"])
            if blob_meta is not None and blob_meta["source_url"] is not None
            else None,
            scope=Scope.GLOBAL,
        )
        copied_blobs.append(rec.sha256)

    copied_docs: list[str] = []
    copied_tables = 0
    copied_claims = 0
    copied_curves = 0
    copied_models = 0

    gconn = global_db.connection
    gconn.execute("BEGIN IMMEDIATE")
    try:
        # 1. Copy indexed documents, pages (triggers FTS5), and extracted tables.
        for drow in doc_rows:
            doc_sha = str(drow["sha256"])
            gconn.execute(
                """
                INSERT INTO datasheet_documents (
                    sha256, part_id, subject_key, scope, source_url,
                    page_count, has_corrupted_cmap, corrupted_pages_json,
                    toc_json, indexed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sha256) DO UPDATE SET
                    part_id = COALESCE(datasheet_documents.part_id, excluded.part_id),
                    subject_key = COALESCE(datasheet_documents.subject_key, excluded.subject_key),
                    scope = excluded.scope
                """,
                (
                    doc_sha,
                    persisted_global.part_id,
                    drow["subject_key"] or persisted_global.base_electrical_key,
                    Scope.GLOBAL.value,
                    drow["source_url"],
                    int(drow["page_count"]),
                    int(drow["has_corrupted_cmap"]),
                    drow["corrupted_pages_json"],
                    drow["toc_json"],
                    drow["indexed_at"],
                ),
            )
            copied_docs.append(doc_sha)

            page_rows = project_db.connection.execute(
                "SELECT * FROM datasheet_pages WHERE doc_sha256 = ? ORDER BY page_num ASC",
                (doc_sha,),
            ).fetchall()
            for prow in page_rows:
                gconn.execute(
                    """
                    INSERT OR IGNORE INTO datasheet_pages (
                        doc_sha256, page_num, raw_text, norm_text, has_corrupted_cmap
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        doc_sha,
                        int(prow["page_num"]),
                        prow["raw_text"],
                        prow["norm_text"],
                        int(prow["has_corrupted_cmap"]),
                    ),
                )

            table_rows = project_db.connection.execute(
                """
                SELECT * FROM datasheet_tables
                WHERE doc_sha256 = ?
                ORDER BY page_num, table_index
                """,
                (doc_sha,),
            ).fetchall()
            for trow in table_rows:
                cur = gconn.execute(
                    """
                    INSERT OR IGNORE INTO datasheet_tables (
                        table_id, doc_sha256, page_num, table_index,
                        extractor, headers_json, rows_json, bbox_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        trow["table_id"],
                        doc_sha,
                        int(trow["page_num"]),
                        int(trow["table_index"]),
                        trow["extractor"],
                        trow["headers_json"],
                        trow["rows_json"],
                        trow["bbox_json"],
                    ),
                )
                copied_tables += cur.rowcount

        # 2. Copy SpecClaims (two-pass so superseded_by FK chains are always satisfied).
        supersede_links: list[tuple[str, str]] = []
        for crow in claim_rows:
            if crow["subject_key"] not in subject_keys:
                continue
            cur = gconn.execute(
                """
                INSERT OR IGNORE INTO spec_claims (
                    claim_id, scope, subject_key, package_code, attr_key,
                    value_type, value_json, conditions_json, source_tier,
                    source_ref_json, verbatim_quote, extractor_id,
                    verification_status, confidence, has_conflict,
                    created_at, superseded_by, resolution_note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    crow["claim_id"],
                    Scope.GLOBAL.value,
                    crow["subject_key"],
                    crow["package_code"],
                    crow["attr_key"],
                    crow["value_type"],
                    crow["value_json"],
                    crow["conditions_json"],
                    crow["source_tier"],
                    crow["source_ref_json"],
                    crow["verbatim_quote"],
                    crow["extractor_id"],
                    crow["verification_status"],
                    float(crow["confidence"]),
                    int(crow["has_conflict"]),
                    crow["created_at"],
                    None,
                    crow["resolution_note"],
                ),
            )
            copied_claims += cur.rowcount
            if crow["superseded_by"] is not None:
                supersede_links.append((str(crow["superseded_by"]), str(crow["claim_id"])))

        for sup_id, cid in supersede_links:
            gconn.execute(
                "UPDATE spec_claims SET superseded_by = ? WHERE claim_id = ?",
                (sup_id, cid),
            )

        # Recompute has_conflict across promoted claim groups in global_db.
        promoted_groups: set[tuple[str, str, str, str]] = {
            (
                str(crow["subject_key"]),
                str(crow["package_code"] or ""),
                str(crow["attr_key"]),
                str(crow["conditions_json"]),
            )
            for crow in claim_rows
            if crow["subject_key"] in subject_keys
        }
        for subj, pkg_key, attr, cond_str in promoted_groups:
            active_rows = gconn.execute(
                """
                SELECT claim_id FROM spec_claims
                WHERE scope = ?
                  AND subject_key = ?
                  AND COALESCE(package_code, '') = ?
                  AND attr_key = ?
                  AND conditions_json = ?
                  AND superseded_by IS NULL
                """,
                (Scope.GLOBAL.value, subj, pkg_key, attr, cond_str),
            ).fetchall()
            active_ids = [str(r["claim_id"]) for r in active_rows]
            if active_ids:
                active_claims = [
                    c for cid in active_ids if (c := global_db.get_claim(cid)) is not None
                ]
                rel_tol, abs_tol = get_attr_tolerances(attr)
                group_conflict = any_pair_disagrees(active_claims, rel_tol=rel_tol, abs_tol=abs_tol)
                placeholders = ",".join("?" for _ in active_ids)
                gconn.execute(
                    f"UPDATE spec_claims SET has_conflict = ? WHERE claim_id IN ({placeholders})",
                    [int(group_conflict), *active_ids],
                )

        # 3. Copy Layer-C behavioral curves and simulation models.
        if curve_rows and _has_table(global_db, "behavioral_curves"):
            for cvrow in curve_rows:
                cur = gconn.execute(
                    """
                    INSERT OR IGNORE INTO behavioral_curves (
                        curve_id, scope, base_electrical_key, package_code, curve_type,
                        x_key, x_unit, y_key, y_unit, conditions_json, points_json,
                        source_tier, source_vendor, source_blob_sha256, metadata_json,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cvrow["curve_id"],
                        Scope.GLOBAL.value,
                        cvrow["base_electrical_key"],
                        cvrow["package_code"],
                        cvrow["curve_type"],
                        cvrow["x_key"],
                        cvrow["x_unit"],
                        cvrow["y_key"],
                        cvrow["y_unit"],
                        cvrow["conditions_json"],
                        cvrow["points_json"],
                        cvrow["source_tier"],
                        cvrow["source_vendor"],
                        cvrow["source_blob_sha256"],
                        cvrow["metadata_json"],
                        cvrow["created_at"],
                        cvrow["updated_at"],
                    ),
                )
                copied_curves += cur.rowcount

        if model_rows and _has_table(global_db, "simulation_models"):
            for mrow in model_rows:
                cur = gconn.execute(
                    """
                    INSERT OR IGNORE INTO simulation_models (
                        model_id, scope, base_electrical_key, package_code, model_type,
                        blob_sha256, filename, source_url, source_tier, conditions_json,
                        metadata_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        mrow["model_id"],
                        Scope.GLOBAL.value,
                        mrow["base_electrical_key"],
                        mrow["package_code"],
                        mrow["model_type"],
                        mrow["blob_sha256"],
                        mrow["filename"],
                        mrow["source_url"],
                        mrow["source_tier"],
                        mrow["conditions_json"],
                        mrow["metadata_json"],
                        mrow["created_at"],
                    ),
                )
                copied_models += cur.rowcount

        gconn.execute("COMMIT")
    except BaseException:
        if gconn.in_transaction:
            gconn.execute("ROLLBACK")
        raise

    return PromotePartResult(
        part=persisted_global,
        copied_blobs=copied_blobs,
        copied_docs=copied_docs,
        copied_tables=copied_tables,
        copied_claims=copied_claims,
        copied_curves=copied_curves,
        copied_models=copied_models,
    )
