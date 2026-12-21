"""Layer-D design collateral storage (errata, PCNs, EOL notices, app notes, EVM BOMs)."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

import orjson
from pydantic import Field, field_validator

from epf.bom.models import contains_private_path
from epf.core.blobs import BlobError, BlobRecord, BlobStore, validate_sha256
from epf.core.db import Database
from epf.core.models import EpfModel, Scope, new_id, utc_now
from epf.core.units import canonicalize_manufacturer, derive_base_electrical_key, normalize_mpn
from epf.silicon_truth.service import (
    contains_project_only_digest,
    is_digest_project_only,
    is_target_project_owned,
)

_STAGE_CHUNK_SIZE = 65536
MAX_COLLATERAL_BLOB_BYTES = 100 * 1024 * 1024


class CollateralType(StrEnum):
    """Canonical Layer-D design collateral categories."""

    ERRATA = "errata"
    PCN = "pcn"
    EOL_NOTICE = "eol_notice"
    APP_NOTE = "app_note"
    EVM_BOM = "evm_bom"
    REF_SCHEMATIC = "ref_schematic"


class CollateralSeverity(StrEnum):
    """Severity level for design collateral items (especially errata and EOL notices)."""

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


class DesignCollateral(EpfModel):
    """Typed Layer-D engineering collateral record anchored to a canonical part key."""

    collateral_id: str = Field(default_factory=new_id)
    scope: Scope = Scope.GLOBAL
    base_electrical_key: str
    package_code: str = ""
    collateral_type: CollateralType
    doc_code: str | None = None
    title: str
    summary: str | None = None
    severity: CollateralSeverity = CollateralSeverity.WARNING
    affected_pins: list[str] = Field(default_factory=list)
    affected_revisions: list[str] = Field(default_factory=list)
    source_url: str | None = None
    blob_sha256: str | None = None
    published_at: datetime | None = None
    acknowledged_default: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @field_validator("base_electrical_key", "title", mode="after")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be empty.")
        return cleaned

    @field_validator("affected_pins", "affected_revisions", mode="after")
    @classmethod
    def _dedup_strings(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for item in value:
            cleaned = item.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                out.append(cleaned)
        return out

    @field_validator("blob_sha256", mode="after")
    @classmethod
    def _norm_blob_sha(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        return validate_sha256(cleaned)


def _dumps(obj: Any) -> str:
    return orjson.dumps(obj, option=orjson.OPT_SORT_KEYS).decode("utf-8")


def _table_exists(db: Database, table_name: str) -> bool:
    row = db.connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


@contextmanager
def _tx(db: Database) -> Iterator[sqlite3.Connection]:
    conn = db.connection
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def _row_to_collateral(row: sqlite3.Row) -> DesignCollateral:
    pub_raw = row["published_at"]
    return DesignCollateral(
        collateral_id=str(row["collateral_id"]),
        scope=Scope(row["scope"]),
        base_electrical_key=str(row["base_electrical_key"]),
        package_code=str(row["package_code"] or ""),
        collateral_type=CollateralType(row["collateral_type"]),
        doc_code=row["doc_code"],
        title=str(row["title"]),
        summary=row["summary"],
        severity=CollateralSeverity(row["severity"]),
        affected_pins=[str(x) for x in orjson.loads(row["affected_pins_json"])],
        affected_revisions=[str(x) for x in orjson.loads(row["affected_revisions_json"])],
        source_url=row["source_url"],
        blob_sha256=row["blob_sha256"],
        published_at=datetime.fromisoformat(str(pub_raw)) if pub_raw else None,
        acknowledged_default=bool(row["acknowledged_default"]),
        metadata=dict(orjson.loads(row["metadata_json"])),
        created_at=datetime.fromisoformat(str(row["created_at"])),
        updated_at=datetime.fromisoformat(str(row["updated_at"])),
    )


def _stage_blob_snapshot(
    source: Path,
    *,
    max_bytes: int = MAX_COLLATERAL_BLOB_BYTES,
) -> tuple[Path, str, int]:
    """Copy ``source`` into an isolated temp file outside any BlobStore and hash it."""
    if not source.is_file():
        raise BlobError(f"Source file does not exist: {source}")

    hasher = hashlib.sha256()
    total = 0
    fd, raw_tmp = tempfile.mkstemp(prefix=".epf-collateral-stage-")
    tmp_path = Path(raw_tmp)
    try:
        with source.open("rb") as src, os.fdopen(fd, "wb") as dst:
            fd = -1
            while True:
                chunk = src.read(_STAGE_CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise BlobError(
                        f"Attachment {source} exceeds maximum allowed size ({max_bytes} bytes)."
                    )
                hasher.update(chunk)
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())
    except BaseException:
        if fd >= 0:
            os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise

    return tmp_path, hasher.hexdigest(), total


def _is_target_nda_in_db(db: Database | None, target: str) -> bool:
    """Return True if ``target`` matches a part with scope='project' or is_custom_nda=1."""
    if db is None or not target.strip() or not _table_exists(db, "parts"):
        return False
    cleaned = target.strip()
    mpn_norm = normalize_mpn(cleaned)
    row = db.connection.execute(
        """
        SELECT 1 FROM parts
        WHERE (
            base_electrical_key = ?
            OR mpn_norm = ?
            OR UPPER(mpn_display) = UPPER(?)
        )
        AND (LOWER(scope) = 'project' OR is_custom_nda != 0)
        LIMIT 1
        """,
        (cleaned, mpn_norm, cleaned),
    ).fetchone()
    return row is not None


def _assert_global_collateral_safe(
    record: DesignCollateral,
    *,
    global_db: Database | None = None,
    project_db: Database | None,
    project_blobs: BlobStore | None,
    global_blobs: BlobStore | None,
) -> None:
    """Block private paths, project-only blobs, or project-owned targets in global collateral."""
    if is_target_project_owned(record.base_electrical_key, project_db=project_db) or (
        _is_target_nda_in_db(global_db, record.base_electrical_key)
    ):
        raise ValueError(
            "Cannot write global design collateral for a project-scoped/NDA target; "
            "use scope='project'."
        )
    if record.blob_sha256 is not None and is_digest_project_only(
        record.blob_sha256,
        project_db=project_db,
        project_blobs=project_blobs,
        global_blobs=global_blobs,
    ):
        raise ValueError("Cannot attach a project-local NDA blob to global design collateral.")

    seen: set[int] = set()
    stack: list[Any] = [record.model_dump(mode="json")]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            if contains_private_path(node):
                raise ValueError(
                    "Cannot write global design collateral containing a private/NDA path."
                )
            if contains_project_only_digest(
                node,
                project_db=project_db,
                project_blobs=project_blobs,
                global_blobs=global_blobs,
            ):
                raise ValueError(
                    "Cannot write global design collateral citing a project-local NDA blob."
                )
        elif isinstance(node, dict):
            nid = id(node)
            if nid in seen:
                continue
            seen.add(nid)
            for k, v in node.items():
                stack.append(k)
                stack.append(v)
        elif isinstance(node, (list, tuple)):
            nid = id(node)
            if nid in seen:
                continue
            seen.add(nid)
            stack.extend(node)


def resolve_collateral_base_key(
    mpn_or_key: str,
    *,
    manufacturer: str | None = None,
    global_db: Database | None = None,
    project_db: Database | None = None,
    require_canonical: bool = True,
) -> str:
    """Resolve an MPN, SKU, or canonical key to a deterministic ``base_electrical_key``.

    Accepts:
      (a) an identifier resolving uniquely to an existing part/pinmap in DB,
      (b) an explicit canonical ``<manufacturer>:<mpn>`` key, or
      (c) an explicit ``manufacturer`` argument deriving ``derive_base_electrical_key``.
    When ``require_canonical=True``, rejects unresolved bare MPNs so errata never detach
    from parts discovered later.
    """
    raw = mpn_or_key.strip()
    if not raw:
        raise ValueError("MPN or canonical base_electrical_key must not be empty.")

    mfr_opt = (manufacturer or "").strip()
    dbs = [d for d in (project_db, global_db) if d is not None]

    # Case 1: Explicit --manufacturer or canonical manufacturer:mpn key.
    if mfr_opt or ":" in raw:
        if ":" in raw:
            prefix, suffix = raw.split(":", 1)
            prefix_clean = prefix.strip()
            suffix_clean = suffix.strip()
            if not prefix_clean or not suffix_clean:
                raise ValueError(
                    f"Malformed canonical key {raw!r}; expected '<manufacturer>:<mpn>'."
                )
            prefix_norm = canonicalize_manufacturer(prefix_clean)
            if prefix_norm == "unknown":
                raise ValueError(
                    f"Invalid manufacturer prefix in canonical key {raw!r}; "
                    "provide a concrete manufacturer name."
                )
            if mfr_opt:
                opt_norm = canonicalize_manufacturer(mfr_opt)
                if opt_norm == "unknown":
                    raise ValueError(f"Invalid --manufacturer value {manufacturer!r}.")
                if opt_norm != prefix_norm:
                    raise ValueError(
                        f"Conflicting manufacturer: key specifies {prefix_norm!r} "
                        f"but --manufacturer is {opt_norm!r}."
                    )
            mfr_norm = prefix_norm
            mpn_part = suffix_clean
        else:
            mfr_norm = canonicalize_manufacturer(mfr_opt)
            if mfr_norm == "unknown":
                raise ValueError(f"Invalid --manufacturer value {manufacturer!r}.")
            mpn_part = raw

        mpn_norm = normalize_mpn(mpn_part)
        if not mpn_norm:
            raise ValueError(f"MPN portion must not be empty in {raw!r}.")
        derived = derive_base_electrical_key(mfr_norm, mpn_norm)

        for target in dbs:
            if _table_exists(target, "parts"):
                row = target.connection.execute(
                    """
                    SELECT base_electrical_key FROM parts
                    WHERE (manufacturer_norm = ? AND (mpn_norm = ? OR base_electrical_key = ?))
                       OR base_electrical_key = ?
                    LIMIT 1
                    """,
                    (mfr_norm, mpn_norm, derived, raw),
                ).fetchone()
                if row is not None:
                    return str(row["base_electrical_key"])
            if _table_exists(target, "pinmaps"):
                row = target.connection.execute(
                    """
                    SELECT base_electrical_key FROM pinmaps
                    WHERE base_electrical_key IN (?, ?)
                    LIMIT 1
                    """,
                    (derived, raw),
                ).fetchone()
                if row is not None:
                    return str(row["base_electrical_key"])
        return derived

    # Case 2: Bare MPN or SKU lookup against existing DBs (strictly reject ambiguity).
    mpn_norm = normalize_mpn(raw)
    matched_keys: set[str] = set()
    for target in dbs:
        if _table_exists(target, "parts"):
            rows = target.connection.execute(
                """
                SELECT DISTINCT base_electrical_key FROM parts
                WHERE UPPER(mpn_norm) = UPPER(?)
                   OR UPPER(mpn_display) = UPPER(?)
                   OR base_electrical_key = ?
                   OR part_id = ?
                """,
                (mpn_norm, raw, raw, raw),
            ).fetchall()
            for row in rows:
                matched_keys.add(str(row["base_electrical_key"]))
        if _table_exists(target, "distributor_offers") and _table_exists(target, "parts"):
            rows = target.connection.execute(
                """
                SELECT DISTINCT p.base_electrical_key FROM parts p
                JOIN distributor_offers o ON p.part_id = o.part_id
                WHERE UPPER(o.distributor_sku) = UPPER(?)
                """,
                (raw,),
            ).fetchall()
            for row in rows:
                matched_keys.add(str(row["base_electrical_key"]))

    if len(matched_keys) > 1:
        keys_list = ", ".join(sorted(matched_keys))
        raise ValueError(
            f"Ambiguous bare identifier {raw!r} matches multiple parts ({keys_list}); "
            "pass --manufacturer <name> or an explicit canonical '<manufacturer>:<mpn>' key."
        )
    if len(matched_keys) == 1:
        return next(iter(matched_keys))

    if require_canonical:
        raise ValueError(
            f"Cannot resolve bare MPN {raw!r} to an existing part in the database. "
            f"Pass --manufacturer <name> or an explicit canonical '<manufacturer>:<mpn>' key "
            f"(e.g. 'stmicroelectronics:{mpn_norm}') so errata stay linked after part discovery."
        )
    return raw


def add_collateral(
    db: Database,
    collateral: DesignCollateral,
    *,
    blob_path: Path | None = None,
    blobs: BlobStore | None = None,
    project_db: Database | None = None,
    project_blobs: BlobStore | None = None,
    global_blobs: BlobStore | None = None,
) -> DesignCollateral:
    """Insert or update a ``DesignCollateral`` record with optional blob attachment and guards."""
    record = collateral
    now = utc_now()
    eff_global_blobs = (
        global_blobs
        if global_blobs is not None
        else (blobs if record.scope == Scope.GLOBAL else None)
    )

    # Preflight cross-scope ID collision before touching any blob store or DB.
    if _table_exists(db, "design_collateral"):
        existing_row = db.connection.execute(
            "SELECT scope FROM design_collateral WHERE collateral_id = ?",
            (record.collateral_id,),
        ).fetchone()
        if (
            existing_row is not None
            and str(existing_row["scope"]).strip().lower() != record.scope.value
        ):
            raise ValueError(
                f"Cross-scope collision for collateral_id {record.collateral_id!r}: "
                f"existing scope is {existing_row['scope']!r}, "
                f"cannot overwrite with {record.scope.value!r}."
            )

    if record.scope == Scope.GLOBAL:
        _assert_global_collateral_safe(
            record,
            global_db=db,
            project_db=project_db,
            project_blobs=project_blobs,
            global_blobs=eff_global_blobs,
        )

    blob_rec: BlobRecord | None = None
    if blob_path is not None:
        if blobs is None:
            raise ValueError("blobs store is required when attaching blob_path.")
        staged_path, staged_sha, _staged_size = _stage_blob_snapshot(blob_path)
        try:
            if record.scope == Scope.GLOBAL:
                if is_digest_project_only(
                    staged_sha,
                    project_db=project_db,
                    project_blobs=project_blobs,
                    global_blobs=eff_global_blobs,
                ):
                    raise ValueError(
                        "Cannot attach a project-local NDA blob to global design collateral."
                    )
                staged_candidate = record.model_copy(update={"blob_sha256": staged_sha})
                _assert_global_collateral_safe(
                    staged_candidate,
                    global_db=db,
                    project_db=project_db,
                    project_blobs=project_blobs,
                    global_blobs=eff_global_blobs,
                )
            blob_rec = blobs.put_file(staged_path)
        finally:
            staged_path.unlink(missing_ok=True)
        record = record.model_copy(update={"blob_sha256": blob_rec.sha256})

    record = record.model_copy(update={"updated_at": now})

    with _tx(db) as conn:
        if blob_rec is not None and _table_exists(db, "blobs"):
            conn.execute(
                """
                INSERT OR IGNORE INTO blobs (
                    sha256, size_bytes, media_type, source_url, scope, rel_path, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    blob_rec.sha256,
                    blob_rec.size_bytes,
                    None,
                    record.source_url,
                    record.scope.value,
                    blob_rec.rel_path,
                    now.isoformat(),
                ),
            )
        row = conn.execute(
            """
            INSERT INTO design_collateral (
                collateral_id, scope, base_electrical_key, package_code, collateral_type,
                doc_code, title, summary, severity, affected_pins_json,
                affected_revisions_json, source_url, blob_sha256, published_at,
                acknowledged_default, metadata_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(collateral_id) DO UPDATE SET
                scope = excluded.scope,
                base_electrical_key = excluded.base_electrical_key,
                package_code = excluded.package_code,
                collateral_type = excluded.collateral_type,
                doc_code = excluded.doc_code,
                title = excluded.title,
                summary = excluded.summary,
                severity = excluded.severity,
                affected_pins_json = excluded.affected_pins_json,
                affected_revisions_json = excluded.affected_revisions_json,
                source_url = excluded.source_url,
                blob_sha256 = excluded.blob_sha256,
                published_at = excluded.published_at,
                acknowledged_default = excluded.acknowledged_default,
                metadata_json = excluded.metadata_json,
                updated_at = excluded.updated_at
            WHERE design_collateral.scope = excluded.scope
            RETURNING created_at
            """,
            (
                record.collateral_id,
                record.scope.value,
                record.base_electrical_key,
                record.package_code,
                record.collateral_type.value,
                record.doc_code,
                record.title,
                record.summary,
                record.severity.value,
                _dumps(record.affected_pins),
                _dumps(record.affected_revisions),
                record.source_url,
                record.blob_sha256,
                record.published_at.isoformat() if record.published_at is not None else None,
                int(record.acknowledged_default),
                _dumps(record.metadata),
                record.created_at.isoformat(),
                record.updated_at.isoformat(),
            ),
        ).fetchone()
        if row is None:
            raise ValueError(
                f"Cross-scope collision for collateral_id {record.collateral_id!r}; "
                "refusing to overwrite across scope boundary."
            )
    return record.model_copy(update={"created_at": datetime.fromisoformat(str(row["created_at"]))})


def get_collateral(
    db: Database | None,
    collateral_id: str,
    *,
    scope: Scope | None = None,
    project_db: Database | None = None,
) -> DesignCollateral | None:
    """Retrieve a single ``DesignCollateral`` record by ID with strict NDA isolation."""
    cid = collateral_id.strip()
    if not cid:
        return None

    def _fetch(target: Database | None, filter_scope: Scope | None) -> DesignCollateral | None:
        if target is None or not _table_exists(target, "design_collateral"):
            return None
        if filter_scope is not None:
            row = target.connection.execute(
                "SELECT * FROM design_collateral WHERE collateral_id = ? AND scope = ?",
                (cid, filter_scope.value),
            ).fetchone()
        else:
            row = target.connection.execute(
                "SELECT * FROM design_collateral WHERE collateral_id = ?",
                (cid,),
            ).fetchone()
        return _row_to_collateral(row) if row is not None else None

    if scope == Scope.PROJECT:
        return _fetch(project_db if project_db is not None else db, Scope.PROJECT)
    if scope == Scope.GLOBAL:
        return _fetch(db, Scope.GLOBAL)

    found = _fetch(project_db, Scope.PROJECT)
    if found is not None:
        return found
    return _fetch(db, Scope.GLOBAL)


def delete_collateral(
    db: Database | None,
    collateral_id: str,
    *,
    scope: Scope | None = None,
    project_db: Database | None = None,
) -> bool:
    """Delete a ``DesignCollateral`` record by ID with strict scope matching.

    Returns ``True`` if a matching row was deleted, else ``False``. A global-scoped
    deletion never deletes ``scope='project'`` rows and a project-scoped deletion
    never deletes ``scope='global'`` rows.
    """
    cid = collateral_id.strip()
    if not cid:
        return False

    def _delete_one(target: Database | None, required_scope: Scope) -> bool:
        if target is None or not _table_exists(target, "design_collateral"):
            return False
        with _tx(target) as conn:
            cur = conn.execute(
                "DELETE FROM design_collateral WHERE collateral_id = ? AND scope = ?",
                (cid, required_scope.value),
            )
            return cur.rowcount > 0

    if scope == Scope.PROJECT:
        return _delete_one(project_db if project_db is not None else db, Scope.PROJECT)
    if scope == Scope.GLOBAL:
        return _delete_one(db, Scope.GLOBAL)

    if _delete_one(project_db, Scope.PROJECT):
        return True
    return _delete_one(db, Scope.GLOBAL)


def list_collateral(
    db: Database | None,
    *,
    base_electrical_key: str | None = None,
    package_code: str | None = None,
    collateral_type: CollateralType | None = None,
    scope: Scope | None = None,
    project_db: Database | None = None,
) -> list[DesignCollateral]:
    """List ``DesignCollateral`` records with optional filtering and project-over-global overlay."""

    def _query(target: Database | None, filter_scope: Scope | None) -> list[DesignCollateral]:
        if target is None or not _table_exists(target, "design_collateral"):
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if base_electrical_key is not None:
            clauses.append("base_electrical_key = ?")
            params.append(base_electrical_key.strip())
        if package_code is not None:
            pkg = package_code.strip()
            if pkg:
                clauses.append("(package_code = '' OR UPPER(package_code) = UPPER(?))")
                params.append(pkg)
            else:
                clauses.append("package_code = ''")
        if collateral_type is not None:
            clauses.append("collateral_type = ?")
            params.append(collateral_type.value)
        if filter_scope is not None:
            clauses.append("scope = ?")
            params.append(filter_scope.value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = target.connection.execute(
            f"""
            SELECT * FROM design_collateral {where}
            ORDER BY base_electrical_key ASC, collateral_type ASC,
                     COALESCE(doc_code, '') ASC, title ASC, collateral_id ASC
            """,
            params,
        ).fetchall()
        return [_row_to_collateral(r) for r in rows]

    if scope == Scope.PROJECT:
        return _query(project_db if project_db is not None else db, Scope.PROJECT)
    if scope == Scope.GLOBAL:
        return _query(db, Scope.GLOBAL)

    merged: dict[str, DesignCollateral] = {}
    for rec in _query(db, Scope.GLOBAL):
        merged[rec.collateral_id] = rec
    for rec in _query(project_db, Scope.PROJECT):
        merged[rec.collateral_id] = rec
    return sorted(
        merged.values(),
        key=lambda r: (
            r.base_electrical_key,
            r.collateral_type.value,
            r.doc_code or "",
            r.title,
            r.collateral_id,
        ),
    )


def _erratum_is_acknowledged(
    record: DesignCollateral,
    ack_norm: set[str],
) -> bool:
    """Return True if ``record`` is covered by ``ack_norm`` (lowercased acknowledgment keys)."""
    if record.acknowledged_default:
        return True
    if not ack_norm:
        return False
    keys: set[str] = {
        record.collateral_id.strip().lower(),
        record.title.strip().lower(),
    }
    doc_code_clean = (record.doc_code or "").strip().lower()
    if doc_code_clean:
        keys.add(doc_code_clean)
        for pin in record.affected_pins:
            pin_clean = pin.strip().lower()
            if pin_clean:
                keys.add(f"{pin_clean}:{doc_code_clean}")
    return bool(keys & ack_norm)


def load_unacknowledged_errata(
    base_electrical_key: str,
    *,
    package_code: str | None = None,
    acknowledged: Collection[str] | None = None,
    global_db: Database | None = None,
    project_db: Database | None = None,
    scope: Scope = Scope.GLOBAL,
) -> list[DesignCollateral]:
    """Return unacknowledged ``errata`` collateral for a part with strict NDA isolation.

    - ``scope == Scope.GLOBAL``: reads only ``global_db`` (never ``project_db``).
    - ``scope == Scope.PROJECT``: reads ``project_db`` overlaying ``global_db`` if provided.
    """
    if scope == Scope.GLOBAL:
        records = list_collateral(
            global_db,
            base_electrical_key=base_electrical_key,
            package_code=package_code if package_code else None,
            collateral_type=CollateralType.ERRATA,
            scope=Scope.GLOBAL,
            project_db=None,
        )
    else:
        records = list_collateral(
            global_db,
            base_electrical_key=base_electrical_key,
            package_code=package_code if package_code else None,
            collateral_type=CollateralType.ERRATA,
            scope=None,
            project_db=project_db,
        )

    ack_norm = {item.strip().lower() for item in (acknowledged or ()) if item.strip()}
    return [rec for rec in records if not _erratum_is_acknowledged(rec, ack_norm)]


__all__ = [
    "MAX_COLLATERAL_BLOB_BYTES",
    "CollateralSeverity",
    "CollateralType",
    "DesignCollateral",
    "add_collateral",
    "delete_collateral",
    "get_collateral",
    "list_collateral",
    "load_unacknowledged_errata",
    "resolve_collateral_base_key",
]
