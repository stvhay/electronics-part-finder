"""SQLite WAL + foreign_keys + FTS5 storage spine and path resolution helpers."""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import quote

import orjson

from epf.core.categories import get_attr_tolerances
from epf.core.config import resolve_effective_epf_home
from epf.core.models import (
    CanonicalPart,
    ClaimGroup,
    DeviceFamily,
    DistributorOffer,
    LifecycleStatus,
    OpennessClass,
    PackagingType,
    PcbaTier,
    PriceBreak,
    Scope,
    SourceRef,
    SourceTier,
    SpecClaim,
    ValueType,
    VerificationStatus,
    any_pair_disagrees,
    utc_now,
    validate_spec_claim_payload,
    validate_tolerances,
)
from epf.core.units import canonical_conditions_json


def _validate_tolerances(rel_tol: float, abs_tol: float) -> None:
    """Validate that numeric tolerances are non-bool, finite, and non-negative."""
    validate_tolerances(rel_tol, abs_tol)


def resolve_epf_home(environ: Mapping[str, str] | None = None) -> Path:
    """Resolve global KB root: $EPF_HOME -> $XDG_DATA_HOME/epf -> ~/.local/share/epf."""
    env = os.environ if environ is None else environ
    if env.get("EPF_HOME"):
        return Path(env["EPF_HOME"]).expanduser()
    if env.get("XDG_DATA_HOME"):
        return Path(env["XDG_DATA_HOME"]).expanduser() / "epf"
    return Path.home() / ".local" / "share" / "epf"


def resolve_global_db_path(environ: Mapping[str, str] | None = None) -> Path:
    """Return path to the global knowledge base SQLite file."""
    return resolve_epf_home(environ) / "kb.sqlite"


def resolve_global_blobs_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Return path to the global content-addressed blobs directory."""
    return resolve_epf_home(environ) / "blobs"


def resolve_catalogs_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Return path to the global offline distributor catalogs directory."""
    return resolve_effective_epf_home(environ) / "catalogs"


def open_readonly_sqlite_connection(
    path: Path,
) -> tuple[sqlite3.Connection, tempfile.TemporaryDirectory[str] | None]:
    """Open a SQLite file read-only without creating sidecars in the source directory.

    When a lone ``-wal`` file exists without a matching ``-shm`` file, copies the main DB
    and ``-wal`` file into a private temporary directory so SQLite can replay pending WAL
    transactions safely without touching the source directory.
    """
    resolved = path.resolve()
    wal_path = Path(f"{resolved}-wal")
    shm_path = Path(f"{resolved}-shm")
    tmpdir: tempfile.TemporaryDirectory[str] | None = None

    if wal_path.exists() and not shm_path.exists():
        tmpdir = tempfile.TemporaryDirectory(prefix="epf-ro-snap-")
        snap = Path(tmpdir.name) / resolved.name
        try:
            shutil.copy2(resolved, snap)
            shutil.copy2(wal_path, Path(f"{snap}-wal"))
            uri = f"file:{quote(str(snap))}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            return conn, tmpdir
        except BaseException:
            tmpdir.cleanup()
            raise

    query = "mode=ro" if (wal_path.exists() or shm_path.exists()) else "mode=ro&immutable=1"
    uri = f"file:{quote(str(resolved))}?{query}"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn, None


def resolve_project_db_path(project_root: Path | None = None) -> Path:
    """Return path to the project-local NDA overlay SQLite file."""
    base = Path.cwd() if project_root is None else project_root
    return base / ".epf" / "local.sqlite"


def resolve_project_blobs_dir(project_root: Path | None = None) -> Path:
    """Return path to the project-local NDA blobs directory."""
    base = Path.cwd() if project_root is None else project_root
    return base / ".epf" / "blobs"


_MIGRATION_V1_SQL = """
CREATE TABLE IF NOT EXISTS device_families (
    family_id TEXT PRIMARY KEY,
    manufacturer_norm TEXT NOT NULL,
    family_name TEXT NOT NULL,
    description TEXT,
    primary_datasheet_sha256 TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS parts (
    part_id TEXT PRIMARY KEY,
    manufacturer_norm TEXT NOT NULL,
    manufacturer_display TEXT NOT NULL,
    mpn_norm TEXT NOT NULL,
    mpn_display TEXT NOT NULL,
    base_electrical_key TEXT NOT NULL,
    family_id TEXT REFERENCES device_families(family_id) ON DELETE SET NULL,
    category TEXT,
    is_custom_nda INTEGER NOT NULL DEFAULT 0,
    scope TEXT NOT NULL DEFAULT 'global',
    lifecycle_status TEXT NOT NULL DEFAULT 'unknown',
    rohs_status TEXT,
    reach_status TEXT,
    aec_q_grade TEXT,
    msl_level TEXT,
    package_code TEXT,
    length_m REAL,
    width_m REAL,
    max_height_m REAL,
    temp_min_c REAL,
    temp_max_c REAL,
    primary_datasheet_sha256 TEXT,
    primary_datasheet_url TEXT,
    ecad_readiness_summary TEXT,
    pinmap_status_summary TEXT,
    openness_class_summary TEXT NOT NULL DEFAULT 'unknown',
    description TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (manufacturer_norm, mpn_norm)
);

CREATE INDEX IF NOT EXISTS idx_parts_base_electrical_key ON parts(base_electrical_key);
CREATE INDEX IF NOT EXISTS idx_parts_category ON parts(category);
CREATE INDEX IF NOT EXISTS idx_parts_mpn_norm ON parts(mpn_norm);

CREATE VIRTUAL TABLE IF NOT EXISTS parts_fts USING fts5(
    mpn_norm,
    mpn_display,
    manufacturer_norm,
    manufacturer_display,
    category,
    package_code,
    description,
    content='parts',
    content_rowid='rowid'
);

CREATE TRIGGER IF NOT EXISTS parts_ai AFTER INSERT ON parts BEGIN
    INSERT INTO parts_fts(
        rowid, mpn_norm, mpn_display, manufacturer_norm,
        manufacturer_display, category, package_code, description
    ) VALUES (
        new.rowid, new.mpn_norm, new.mpn_display, new.manufacturer_norm,
        new.manufacturer_display, new.category, new.package_code, new.description
    );
END;

CREATE TRIGGER IF NOT EXISTS parts_ad AFTER DELETE ON parts BEGIN
    INSERT INTO parts_fts(
        parts_fts, rowid, mpn_norm, mpn_display, manufacturer_norm,
        manufacturer_display, category, package_code, description
    ) VALUES (
        'delete', old.rowid, old.mpn_norm, old.mpn_display, old.manufacturer_norm,
        old.manufacturer_display, old.category, old.package_code, old.description
    );
END;

CREATE TRIGGER IF NOT EXISTS parts_au AFTER UPDATE ON parts BEGIN
    INSERT INTO parts_fts(
        parts_fts, rowid, mpn_norm, mpn_display, manufacturer_norm,
        manufacturer_display, category, package_code, description
    ) VALUES (
        'delete', old.rowid, old.mpn_norm, old.mpn_display, old.manufacturer_norm,
        old.manufacturer_display, old.category, old.package_code, old.description
    );
    INSERT INTO parts_fts(
        rowid, mpn_norm, mpn_display, manufacturer_norm,
        manufacturer_display, category, package_code, description
    ) VALUES (
        new.rowid, new.mpn_norm, new.mpn_display, new.manufacturer_norm,
        new.manufacturer_display, new.category, new.package_code, new.description
    );
END;

CREATE TABLE IF NOT EXISTS distributor_offers (
    provider TEXT NOT NULL,
    distributor_sku TEXT NOT NULL,
    part_id TEXT NOT NULL REFERENCES parts(part_id) ON DELETE CASCADE,
    packaging_type TEXT NOT NULL DEFAULT 'UNKNOWN',
    moq INTEGER NOT NULL DEFAULT 1,
    order_multiple INTEGER NOT NULL DEFAULT 1,
    stock_qty INTEGER NOT NULL DEFAULT 0,
    lead_time_weeks REAL,
    price_breaks_json TEXT NOT NULL DEFAULT '[]',
    reel_fee TEXT,
    pcba_tier TEXT NOT NULL DEFAULT 'none',
    product_url TEXT,
    fetched_at TEXT NOT NULL,
    ttl_seconds INTEGER NOT NULL DEFAULT 3600,
    PRIMARY KEY (provider, distributor_sku)
);

CREATE INDEX IF NOT EXISTS idx_offers_part_id ON distributor_offers(part_id);

CREATE TABLE IF NOT EXISTS spec_claims (
    claim_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL DEFAULT 'global',
    subject_key TEXT NOT NULL,
    package_code TEXT,
    attr_key TEXT NOT NULL,
    value_type TEXT NOT NULL,
    value_json TEXT NOT NULL,
    conditions_json TEXT NOT NULL DEFAULT '{}',
    source_tier TEXT NOT NULL,
    source_ref_json TEXT NOT NULL,
    verbatim_quote TEXT,
    extractor_id TEXT NOT NULL,
    verification_status TEXT NOT NULL DEFAULT 'unverified',
    confidence REAL NOT NULL DEFAULT 0.8,
    has_conflict INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    superseded_by TEXT REFERENCES spec_claims(claim_id) ON DELETE SET NULL,
    resolution_note TEXT
);

CREATE INDEX IF NOT EXISTS idx_claims_lookup
    ON spec_claims(scope, subject_key, COALESCE(package_code, ''), attr_key, conditions_json);
CREATE INDEX IF NOT EXISTS idx_claims_conflict ON spec_claims(has_conflict);

CREATE TABLE IF NOT EXISTS blobs (
    sha256 TEXT PRIMARY KEY,
    size_bytes INTEGER NOT NULL,
    media_type TEXT,
    source_url TEXT,
    scope TEXT NOT NULL DEFAULT 'global',
    rel_path TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rate_limits (
    provider TEXT PRIMARY KEY,
    remaining_day INTEGER,
    limit_day INTEGER,
    remaining_minute INTEGER,
    limit_minute INTEGER,
    reset_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS negative_cache (
    provider TEXT NOT NULL,
    lookup_key TEXT NOT NULL,
    reason TEXT,
    cached_at TEXT NOT NULL,
    ttl_seconds INTEGER NOT NULL DEFAULT 86400,
    PRIMARY KEY (provider, lookup_key)
);

CREATE TABLE IF NOT EXISTS taxonomy_cache (
    provider TEXT NOT NULL,
    cache_key TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    cached_at TEXT NOT NULL,
    ttl_seconds INTEGER NOT NULL DEFAULT 604800,
    PRIMARY KEY (provider, cache_key)
);
"""

_MIGRATION_V2_SQL = """
CREATE TABLE IF NOT EXISTS datasheet_documents (
    sha256 TEXT PRIMARY KEY,
    part_id TEXT REFERENCES parts(part_id) ON DELETE SET NULL,
    subject_key TEXT,
    scope TEXT NOT NULL DEFAULT 'global',
    source_url TEXT,
    page_count INTEGER NOT NULL,
    has_corrupted_cmap INTEGER NOT NULL DEFAULT 0,
    corrupted_pages_json TEXT NOT NULL DEFAULT '[]',
    toc_json TEXT NOT NULL DEFAULT '[]',
    indexed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_datasheet_docs_subject ON datasheet_documents(subject_key);
CREATE INDEX IF NOT EXISTS idx_datasheet_docs_part_id ON datasheet_documents(part_id);

CREATE TABLE IF NOT EXISTS datasheet_pages (
    doc_sha256 TEXT NOT NULL REFERENCES datasheet_documents(sha256) ON DELETE CASCADE,
    page_num INTEGER NOT NULL,
    raw_text TEXT NOT NULL,
    norm_text TEXT NOT NULL,
    has_corrupted_cmap INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (doc_sha256, page_num)
);

CREATE VIRTUAL TABLE IF NOT EXISTS datasheet_pages_fts USING fts5(
    doc_sha256 UNINDEXED,
    page_num UNINDEXED,
    raw_text,
    norm_text,
    content='datasheet_pages',
    content_rowid='rowid'
);

CREATE TRIGGER IF NOT EXISTS datasheet_pages_ai AFTER INSERT ON datasheet_pages BEGIN
    INSERT INTO datasheet_pages_fts(rowid, doc_sha256, page_num, raw_text, norm_text)
    VALUES (new.rowid, new.doc_sha256, new.page_num, new.raw_text, new.norm_text);
END;

CREATE TRIGGER IF NOT EXISTS datasheet_pages_ad AFTER DELETE ON datasheet_pages BEGIN
    INSERT INTO datasheet_pages_fts(
        datasheet_pages_fts, rowid, doc_sha256, page_num, raw_text, norm_text
    ) VALUES ('delete', old.rowid, old.doc_sha256, old.page_num, old.raw_text, old.norm_text);
END;

CREATE TRIGGER IF NOT EXISTS datasheet_pages_au AFTER UPDATE ON datasheet_pages BEGIN
    INSERT INTO datasheet_pages_fts(
        datasheet_pages_fts, rowid, doc_sha256, page_num, raw_text, norm_text
    ) VALUES ('delete', old.rowid, old.doc_sha256, old.page_num, old.raw_text, old.norm_text);
    INSERT INTO datasheet_pages_fts(rowid, doc_sha256, page_num, raw_text, norm_text)
    VALUES (new.rowid, new.doc_sha256, new.page_num, new.raw_text, new.norm_text);
END;

CREATE TABLE IF NOT EXISTS datasheet_tables (
    table_id TEXT PRIMARY KEY,
    doc_sha256 TEXT NOT NULL REFERENCES datasheet_documents(sha256) ON DELETE CASCADE,
    page_num INTEGER NOT NULL,
    table_index INTEGER NOT NULL,
    extractor TEXT NOT NULL,
    headers_json TEXT NOT NULL DEFAULT '[]',
    rows_json TEXT NOT NULL DEFAULT '[]',
    bbox_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_datasheet_tables_doc_page
    ON datasheet_tables(doc_sha256, page_num);

CREATE TABLE IF NOT EXISTS pinmaps (
    pinmap_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL DEFAULT 'global',
    base_electrical_key TEXT NOT NULL,
    package_code TEXT NOT NULL,
    pin_count INTEGER NOT NULL,
    primary_source_tier TEXT NOT NULL,
    source_doc_sha256 TEXT,
    verification_status TEXT NOT NULL DEFAULT 'unverified',
    content_hash TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (scope, base_electrical_key, package_code)
);

CREATE INDEX IF NOT EXISTS idx_pinmaps_key ON pinmaps(base_electrical_key, package_code);

CREATE TABLE IF NOT EXISTS pin_records (
    pinmap_id TEXT NOT NULL REFERENCES pinmaps(pinmap_id) ON DELETE CASCADE,
    pin_number TEXT NOT NULL,
    ball_coord TEXT,
    pin_name TEXT NOT NULL,
    alt_functions_json TEXT NOT NULL DEFAULT '[]',
    power_domain TEXT,
    abs_max_min_v REAL,
    abs_max_max_v REAL,
    direction TEXT NOT NULL,
    active_polarity TEXT NOT NULL DEFAULT 'na',
    diff_pair_group TEXT,
    diff_polarity TEXT NOT NULL DEFAULT 'na',
    strapping_role TEXT,
    power_sequence_group TEXT,
    errata_notes_json TEXT NOT NULL DEFAULT '[]',
    source_tier TEXT NOT NULL,
    source_doc_sha256 TEXT,
    pdf_page INTEGER,
    verbatim_quote TEXT,
    PRIMARY KEY (pinmap_id, pin_number)
);

CREATE INDEX IF NOT EXISTS idx_pin_records_ball ON pin_records(pinmap_id, ball_coord);
CREATE INDEX IF NOT EXISTS idx_pin_records_diff ON pin_records(pinmap_id, diff_pair_group);

CREATE TABLE IF NOT EXISTS power_sequencing (
    seq_id TEXT PRIMARY KEY,
    pinmap_id TEXT NOT NULL REFERENCES pinmaps(pinmap_id) ON DELETE CASCADE,
    rail_name TEXT NOT NULL,
    nominal_v REAL,
    min_v REAL,
    max_v REAL,
    direction_phase TEXT NOT NULL,
    order_index INTEGER NOT NULL,
    dependency_rule TEXT,
    min_delay_s REAL,
    max_delay_s REAL,
    monotonic_required INTEGER NOT NULL DEFAULT 0,
    source_doc_sha256 TEXT,
    pdf_page INTEGER,
    verbatim_quote TEXT
);

CREATE INDEX IF NOT EXISTS idx_power_seq_pinmap ON power_sequencing(pinmap_id, order_index);

CREATE VIEW IF NOT EXISTS extra_specs AS
    SELECT * FROM spec_claims WHERE superseded_by IS NULL;
"""

_MIGRATION_V3_SQL = """
CREATE TABLE IF NOT EXISTS ecad_refs (
    ecad_ref_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL DEFAULT 'global' CHECK (scope IN ('global', 'project')),
    base_electrical_key TEXT NOT NULL,
    package_code TEXT NOT NULL DEFAULT '',
    kicad_symbol_ref TEXT,
    kicad_symbol_path TEXT,
    kicad_footprint_ref TEXT,
    kicad_footprint_path TEXT,
    kicad_pad_count INTEGER,
    kicad_pin_count INTEGER,
    footprint_mount_type TEXT,
    footprint_pitch_m REAL,
    has_exposed_pad INTEGER NOT NULL DEFAULT 0,
    kicad_3d_model_ref TEXT,
    step_blob_sha256 TEXT,
    step_source_url TEXT,
    easyeda_id TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (scope, base_electrical_key, package_code)
);

CREATE INDEX IF NOT EXISTS idx_ecad_refs_key
    ON ecad_refs(base_electrical_key, package_code);
CREATE INDEX IF NOT EXISTS idx_ecad_refs_lcsc
    ON ecad_refs(easyeda_id)
    WHERE easyeda_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS mpn_aliases (
    alias_id TEXT PRIMARY KEY,
    alias_manufacturer_norm TEXT NOT NULL,
    alias_mpn_norm TEXT NOT NULL,
    canonical_part_id TEXT REFERENCES parts(part_id) ON DELETE SET NULL,
    canonical_base_electrical_key TEXT NOT NULL,
    provider TEXT,
    reason TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 1.0,
    created_at TEXT NOT NULL,
    UNIQUE (alias_manufacturer_norm, alias_mpn_norm, canonical_base_electrical_key)
);

CREATE INDEX IF NOT EXISTS idx_mpn_aliases_lookup
    ON mpn_aliases(alias_manufacturer_norm, alias_mpn_norm);
CREATE INDEX IF NOT EXISTS idx_mpn_aliases_key
    ON mpn_aliases(canonical_base_electrical_key);
"""

_MIGRATION_V4_SQL = """
CREATE TABLE IF NOT EXISTS behavioral_curves (
    curve_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL DEFAULT 'global' CHECK (scope IN ('global', 'project')),
    base_electrical_key TEXT NOT NULL,
    package_code TEXT NOT NULL DEFAULT '',
    curve_type TEXT NOT NULL,
    x_key TEXT NOT NULL,
    x_unit TEXT NOT NULL DEFAULT '',
    y_key TEXT NOT NULL,
    y_unit TEXT NOT NULL DEFAULT '',
    conditions_json TEXT NOT NULL DEFAULT '{}',
    points_json TEXT NOT NULL,
    source_tier TEXT NOT NULL,
    source_vendor TEXT,
    source_blob_sha256 TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_curves_lookup
    ON behavioral_curves(scope, base_electrical_key, package_code, curve_type);

CREATE TABLE IF NOT EXISTS simulation_models (
    model_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL DEFAULT 'global' CHECK (scope IN ('global', 'project')),
    base_electrical_key TEXT NOT NULL,
    package_code TEXT NOT NULL DEFAULT '',
    model_type TEXT NOT NULL,
    blob_sha256 TEXT NOT NULL,
    filename TEXT,
    source_url TEXT,
    source_tier TEXT NOT NULL DEFAULT 'manufacturer_structured',
    conditions_json TEXT NOT NULL DEFAULT '{}',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE (scope, base_electrical_key, package_code, model_type, blob_sha256)
);

CREATE INDEX IF NOT EXISTS idx_sim_models_lookup
    ON simulation_models(scope, base_electrical_key, package_code, model_type);

CREATE TABLE IF NOT EXISTS design_collateral (
    collateral_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL DEFAULT 'global' CHECK (scope IN ('global', 'project')),
    base_electrical_key TEXT NOT NULL,
    package_code TEXT NOT NULL DEFAULT '',
    collateral_type TEXT NOT NULL,
    doc_code TEXT,
    title TEXT NOT NULL,
    summary TEXT,
    severity TEXT NOT NULL DEFAULT 'warning',
    affected_pins_json TEXT NOT NULL DEFAULT '[]',
    affected_revisions_json TEXT NOT NULL DEFAULT '[]',
    source_url TEXT,
    blob_sha256 TEXT,
    published_at TEXT,
    acknowledged_default INTEGER NOT NULL DEFAULT 0,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_collateral_lookup
    ON design_collateral(scope, base_electrical_key, package_code, collateral_type);
"""

MIGRATIONS: list[tuple[int, str, str]] = [
    (1, "initial_core_schema", _MIGRATION_V1_SQL),
    (2, "silicon_truth_datasheet_and_pinmap_tables", _MIGRATION_V2_SQL),
    (3, "m3_ecad_refs_and_mpn_aliases", _MIGRATION_V3_SQL),
    (4, "m7_curves_sim_models_and_design_collateral", _MIGRATION_V4_SQL),
]


def _dumps(obj: Any) -> str:
    return orjson.dumps(obj, option=orjson.OPT_SORT_KEYS).decode("utf-8")


def _dumps_price_breaks(breaks: list[PriceBreak]) -> str:
    payload = [
        {"qty": pb.qty, "unit_price": str(pb.unit_price), "currency": pb.currency} for pb in breaks
    ]
    return _dumps(payload)


def _loads_price_breaks(raw: str) -> list[PriceBreak]:
    data = orjson.loads(raw)
    return [
        PriceBreak(
            qty=int(item["qty"]),
            unit_price=Decimal(str(item["unit_price"])),
            currency=str(item.get("currency", "USD")),
        )
        for item in data
    ]


class Database:
    """SQLite WAL + foreign_keys + FTS5 storage spine for global and project KBs."""

    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        self.path = path
        self._read_only = read_only
        self._ro_tmpdir: tempfile.TemporaryDirectory[str] | None = None
        if read_only:
            self._conn, self._ro_tmpdir = open_readonly_sqlite_connection(path)
        else:
            if str(path) != ":memory:":
                path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(path), isolation_level=None)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode = WAL;")
            self._conn.execute("PRAGMA foreign_keys = ON;")
            self._conn.execute("PRAGMA busy_timeout = 5000;")

    @contextmanager
    def _write_tx(self) -> Iterator[None]:
        if self._read_only:
            raise sqlite3.OperationalError("Database is opened in read-only mode")
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def __enter__(self) -> Database:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        try:
            self._conn.close()
        finally:
            if self._ro_tmpdir is not None:
                self._ro_tmpdir.cleanup()
                self._ro_tmpdir = None

    @staticmethod
    def _validate_schema_version_value(raw: object) -> int:
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            raise sqlite3.DatabaseError("Corrupt schema_migrations version")
        return raw

    def migrate(self) -> list[int]:
        """Apply pending schema migrations idempotently; return applied version numbers."""
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL
            )
            """
        )
        existing = {
            self._validate_schema_version_value(row["version"])
            for row in self._conn.execute("SELECT version FROM schema_migrations").fetchall()
        }
        applied: list[int] = []
        for version, name, sql in MIGRATIONS:
            if version in existing:
                continue
            self._conn.executescript(sql)
            with self._write_tx():
                self._conn.execute(
                    "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                    (version, name, utc_now().isoformat()),
                )
            applied.append(version)
        return applied

    def schema_version(self) -> int:
        """Return highest applied schema migration version, or 0 if uninitialized."""
        row = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        if row is None:
            return 0
        rows = self._conn.execute("SELECT version FROM schema_migrations").fetchall()
        if not rows:
            return 0
        versions = [self._validate_schema_version_value(r["version"]) for r in rows]
        return max(versions)

    def upsert_family(self, family: DeviceFamily) -> DeviceFamily:
        with self._write_tx():
            self._conn.execute(
                """
                INSERT INTO device_families (
                    family_id, manufacturer_norm, family_name, description,
                    primary_datasheet_sha256, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(family_id) DO UPDATE SET
                    manufacturer_norm = excluded.manufacturer_norm,
                    family_name = excluded.family_name,
                    description = excluded.description,
                    primary_datasheet_sha256 = excluded.primary_datasheet_sha256,
                    metadata_json = excluded.metadata_json
                """,
                (
                    family.family_id,
                    family.manufacturer_norm,
                    family.family_name,
                    family.description,
                    family.primary_datasheet_sha256,
                    _dumps(family.metadata_json),
                    family.created_at.isoformat(),
                ),
            )
        return family

    def upsert_part(self, part: CanonicalPart) -> CanonicalPart:
        with self._write_tx():
            row = self._conn.execute(
                """
                INSERT INTO parts (
                    part_id, manufacturer_norm, manufacturer_display, mpn_norm, mpn_display,
                    base_electrical_key, family_id, category, is_custom_nda, scope,
                    lifecycle_status, rohs_status, reach_status, aec_q_grade, msl_level,
                    package_code, length_m, width_m, max_height_m, temp_min_c, temp_max_c,
                    primary_datasheet_sha256, primary_datasheet_url,
                    ecad_readiness_summary, pinmap_status_summary, openness_class_summary,
                    description, created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                ON CONFLICT(manufacturer_norm, mpn_norm) DO UPDATE SET
                    manufacturer_display = excluded.manufacturer_display,
                    mpn_display = excluded.mpn_display,
                    base_electrical_key = excluded.base_electrical_key,
                    family_id = excluded.family_id,
                    category = excluded.category,
                    is_custom_nda = excluded.is_custom_nda,
                    scope = excluded.scope,
                    lifecycle_status = excluded.lifecycle_status,
                    rohs_status = excluded.rohs_status,
                    reach_status = excluded.reach_status,
                    aec_q_grade = excluded.aec_q_grade,
                    msl_level = excluded.msl_level,
                    package_code = excluded.package_code,
                    length_m = excluded.length_m,
                    width_m = excluded.width_m,
                    max_height_m = excluded.max_height_m,
                    temp_min_c = excluded.temp_min_c,
                    temp_max_c = excluded.temp_max_c,
                    primary_datasheet_sha256 = excluded.primary_datasheet_sha256,
                    primary_datasheet_url = excluded.primary_datasheet_url,
                    ecad_readiness_summary = excluded.ecad_readiness_summary,
                    pinmap_status_summary = excluded.pinmap_status_summary,
                    openness_class_summary = excluded.openness_class_summary,
                    description = excluded.description,
                    updated_at = excluded.updated_at
                RETURNING part_id
                """,
                (
                    part.part_id,
                    part.manufacturer_norm,
                    part.manufacturer_display,
                    part.mpn_norm,
                    part.mpn_display,
                    part.base_electrical_key,
                    part.family_id,
                    part.category,
                    int(part.is_custom_nda),
                    part.scope.value,
                    part.lifecycle_status.value,
                    part.rohs_status,
                    part.reach_status,
                    part.aec_q_grade,
                    part.msl_level,
                    part.package_code,
                    part.length_m,
                    part.width_m,
                    part.max_height_m,
                    part.temp_min_c,
                    part.temp_max_c,
                    part.primary_datasheet_sha256,
                    part.primary_datasheet_url,
                    part.ecad_readiness_summary,
                    part.pinmap_status_summary,
                    part.openness_class_summary.value,
                    part.description,
                    part.created_at.isoformat(),
                    part.updated_at.isoformat(),
                ),
            ).fetchone()
        assert row is not None
        persisted_id = str(row["part_id"])
        if persisted_id != part.part_id:
            return part.model_copy(update={"part_id": persisted_id})
        return part

    def _row_to_part(self, row: sqlite3.Row) -> CanonicalPart:
        return CanonicalPart(
            part_id=row["part_id"],
            manufacturer_norm=row["manufacturer_norm"],
            manufacturer_display=row["manufacturer_display"],
            mpn_norm=row["mpn_norm"],
            mpn_display=row["mpn_display"],
            base_electrical_key=row["base_electrical_key"],
            family_id=row["family_id"],
            category=row["category"],
            is_custom_nda=bool(row["is_custom_nda"]),
            scope=Scope(row["scope"]),
            lifecycle_status=LifecycleStatus(row["lifecycle_status"]),
            rohs_status=row["rohs_status"],
            reach_status=row["reach_status"],
            aec_q_grade=row["aec_q_grade"],
            msl_level=row["msl_level"],
            package_code=row["package_code"],
            length_m=row["length_m"],
            width_m=row["width_m"],
            max_height_m=row["max_height_m"],
            temp_min_c=row["temp_min_c"],
            temp_max_c=row["temp_max_c"],
            primary_datasheet_sha256=row["primary_datasheet_sha256"],
            primary_datasheet_url=row["primary_datasheet_url"],
            ecad_readiness_summary=row["ecad_readiness_summary"],
            pinmap_status_summary=row["pinmap_status_summary"],
            openness_class_summary=OpennessClass(row["openness_class_summary"]),
            description=row["description"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    def get_part(self, part_id: str) -> CanonicalPart | None:
        row = self._conn.execute("SELECT * FROM parts WHERE part_id = ?", (part_id,)).fetchone()
        return self._row_to_part(row) if row is not None else None

    def find_part_by_mpn(self, manufacturer_norm: str, mpn_norm: str) -> CanonicalPart | None:
        row = self._conn.execute(
            "SELECT * FROM parts WHERE manufacturer_norm = ? AND mpn_norm = ?",
            (manufacturer_norm, mpn_norm),
        ).fetchone()
        return self._row_to_part(row) if row is not None else None

    def delete_part(self, part_id: str) -> bool:
        with self._write_tx():
            cur = self._conn.execute("DELETE FROM parts WHERE part_id = ?", (part_id,))
        return cur.rowcount > 0

    @staticmethod
    def _escape_fts_query(query: str) -> str:
        """Quote whitespace-separated tokens so hyphenated MPNs/terms never break FTS5 MATCH."""
        tokens = [tok.strip() for tok in query.split() if tok.strip()]
        if not tokens:
            return '""'
        return " ".join('"' + tok.replace('"', '""') + '"' for tok in tokens)

    def search_parts_fts(self, query: str, *, limit: int = 20) -> list[CanonicalPart]:
        fts_query = self._escape_fts_query(query)
        rows = self._conn.execute(
            """
            SELECT p.* FROM parts p
            JOIN parts_fts f ON p.rowid = f.rowid
            WHERE parts_fts MATCH ?
            ORDER BY rank
            LIMIT ?
            """,
            (fts_query, limit),
        ).fetchall()
        return [self._row_to_part(row) for row in rows]

    def upsert_offer(self, offer: DistributorOffer) -> DistributorOffer:
        with self._write_tx():
            self._conn.execute(
                """
                INSERT INTO distributor_offers (
                    provider, distributor_sku, part_id, packaging_type, moq,
                    order_multiple, stock_qty, lead_time_weeks, price_breaks_json,
                    reel_fee, pcba_tier, product_url, fetched_at, ttl_seconds
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider, distributor_sku) DO UPDATE SET
                    part_id = excluded.part_id,
                    packaging_type = excluded.packaging_type,
                    moq = excluded.moq,
                    order_multiple = excluded.order_multiple,
                    stock_qty = excluded.stock_qty,
                    lead_time_weeks = excluded.lead_time_weeks,
                    price_breaks_json = excluded.price_breaks_json,
                    reel_fee = excluded.reel_fee,
                    pcba_tier = excluded.pcba_tier,
                    product_url = excluded.product_url,
                    fetched_at = excluded.fetched_at,
                    ttl_seconds = excluded.ttl_seconds
                """,
                (
                    offer.provider,
                    offer.distributor_sku,
                    offer.part_id,
                    offer.packaging_type.value,
                    offer.moq,
                    offer.order_multiple,
                    offer.stock_qty,
                    offer.lead_time_weeks,
                    _dumps_price_breaks(offer.price_breaks),
                    str(offer.reel_fee) if offer.reel_fee is not None else None,
                    offer.pcba_tier.value,
                    offer.product_url,
                    offer.fetched_at.isoformat(),
                    offer.ttl_seconds,
                ),
            )
        return offer

    def get_offers_for_part(self, part_id: str) -> list[DistributorOffer]:
        rows = self._conn.execute(
            "SELECT * FROM distributor_offers WHERE part_id = ? ORDER BY provider, distributor_sku",
            (part_id,),
        ).fetchall()
        return [
            DistributorOffer(
                provider=row["provider"],
                distributor_sku=row["distributor_sku"],
                part_id=row["part_id"],
                packaging_type=PackagingType(row["packaging_type"]),
                moq=int(row["moq"]),
                order_multiple=int(row["order_multiple"]),
                stock_qty=int(row["stock_qty"]),
                lead_time_weeks=row["lead_time_weeks"],
                price_breaks=_loads_price_breaks(row["price_breaks_json"]),
                reel_fee=Decimal(row["reel_fee"]) if row["reel_fee"] is not None else None,
                pcba_tier=PcbaTier(row["pcba_tier"]),
                product_url=row["product_url"],
                fetched_at=datetime.fromisoformat(row["fetched_at"]),
                ttl_seconds=int(row["ttl_seconds"]),
            )
            for row in rows
        ]

    def _row_to_claim(self, row: sqlite3.Row) -> SpecClaim:
        ref_data = orjson.loads(row["source_ref_json"])
        cond_data = orjson.loads(row["conditions_json"])
        val_data = orjson.loads(row["value_json"])
        return SpecClaim(
            claim_id=row["claim_id"],
            scope=Scope(row["scope"]),
            subject_key=row["subject_key"],
            package_code=row["package_code"],
            attr_key=row["attr_key"],
            value_type=ValueType(row["value_type"]),
            value_json=val_data,
            conditions_json=cond_data,
            source_tier=SourceTier(row["source_tier"]),
            source_ref=SourceRef.model_validate(ref_data),
            verbatim_quote=row["verbatim_quote"],
            extractor_id=row["extractor_id"],
            verification_status=VerificationStatus(row["verification_status"]),
            confidence=float(row["confidence"]),
            has_conflict=bool(row["has_conflict"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            superseded_by=row["superseded_by"],
            resolution_note=row["resolution_note"],
        )

    def insert_claim(
        self,
        claim: SpecClaim,
        *,
        rel_tol: float | None = None,
        abs_tol: float | None = None,
    ) -> SpecClaim:
        """Insert a SpecClaim, retaining disagreements and flagging ``has_conflict``."""
        default_rel, default_abs = get_attr_tolerances(claim.attr_key)
        eff_rel = default_rel if rel_tol is None else rel_tol
        eff_abs = default_abs if abs_tol is None else abs_tol
        _validate_tolerances(eff_rel, eff_abs)
        validate_spec_claim_payload(claim.value_type, claim.value_json, claim.conditions_json)
        cond_str = canonical_conditions_json(claim.conditions_json)
        norm_cond = orjson.loads(cond_str)
        pkg_key = claim.package_code or ""

        with self._write_tx():
            existing_rows = self._conn.execute(
                """
                SELECT * FROM spec_claims
                WHERE scope = ?
                  AND subject_key = ?
                  AND COALESCE(package_code, '') = ?
                  AND attr_key = ?
                  AND conditions_json = ?
                  AND superseded_by IS NULL
                """,
                (claim.scope.value, claim.subject_key, pkg_key, claim.attr_key, cond_str),
            ).fetchall()
            existing = [self._row_to_claim(r) for r in existing_rows]

            candidate = claim.model_copy(update={"conditions_json": norm_cond})
            active_claims = [*existing, candidate] if candidate.is_active else list(existing)
            group_has_conflict = any_pair_disagrees(active_claims, eff_rel, eff_abs) or any(
                c.has_conflict for c in active_claims
            )
            stored_conflict = group_has_conflict if candidate.is_active else candidate.has_conflict
            stored = candidate.model_copy(update={"has_conflict": stored_conflict})

            self._conn.execute(
                """
                INSERT INTO spec_claims (
                    claim_id, scope, subject_key, package_code, attr_key,
                    value_type, value_json, conditions_json, source_tier,
                    source_ref_json, verbatim_quote, extractor_id,
                    verification_status, confidence, has_conflict,
                    created_at, superseded_by, resolution_note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    stored.claim_id,
                    stored.scope.value,
                    stored.subject_key,
                    stored.package_code,
                    stored.attr_key,
                    stored.value_type.value,
                    _dumps(stored.value_json),
                    cond_str,
                    stored.source_tier.value,
                    stored.source_ref.model_dump_json(),
                    stored.verbatim_quote,
                    stored.extractor_id,
                    stored.verification_status.value,
                    stored.confidence,
                    int(stored.has_conflict),
                    stored.created_at.isoformat(),
                    stored.superseded_by,
                    stored.resolution_note,
                ),
            )

            if active_claims:
                active_ids = [c.claim_id for c in active_claims]
                placeholders = ",".join("?" for _ in active_ids)
                self._conn.execute(
                    f"UPDATE spec_claims SET has_conflict = ? WHERE claim_id IN ({placeholders})",
                    [int(group_has_conflict), *active_ids],
                )

        return stored

    def get_claim(self, claim_id: str) -> SpecClaim | None:
        row = self._conn.execute(
            "SELECT * FROM spec_claims WHERE claim_id = ?", (claim_id,)
        ).fetchone()
        return self._row_to_claim(row) if row is not None else None

    def get_claim_group(
        self,
        subject_key: str,
        attr_key: str,
        *,
        scope: Scope = Scope.GLOBAL,
        conditions_json: dict[str, Any] | None = None,
        package_code: str | None = None,
        rel_tol: float | None = None,
        abs_tol: float | None = None,
    ) -> ClaimGroup:
        default_rel, default_abs = get_attr_tolerances(attr_key)
        eff_rel = default_rel if rel_tol is None else rel_tol
        eff_abs = default_abs if abs_tol is None else abs_tol
        _validate_tolerances(eff_rel, eff_abs)
        cond_str = canonical_conditions_json(conditions_json)
        norm_cond = orjson.loads(cond_str)
        pkg_key = package_code or ""
        rows = self._conn.execute(
            """
            SELECT * FROM spec_claims
            WHERE scope = ?
              AND subject_key = ?
              AND COALESCE(package_code, '') = ?
              AND attr_key = ?
              AND conditions_json = ?
            ORDER BY created_at ASC
            """,
            (scope.value, subject_key, pkg_key, attr_key, cond_str),
        ).fetchall()
        claims = [self._row_to_claim(r) for r in rows]
        return ClaimGroup(
            scope=scope,
            subject_key=subject_key,
            package_code=package_code,
            attr_key=attr_key,
            conditions_json=norm_cond,
            claims=claims,
            rel_tol=eff_rel,
            abs_tol=eff_abs,
        )

    def resolve_claim(
        self,
        accepted_claim_id: str,
        *,
        note: str | None = None,
        reject_ids: list[str] | None = None,
        rel_tol: float | None = None,
        abs_tol: float | None = None,
    ) -> ClaimGroup:
        """Accept one claim and supersede conflicting siblings while retaining full history."""
        if rel_tol is not None:
            _validate_tolerances(rel_tol, 0.0)
        if abs_tol is not None:
            _validate_tolerances(0.0, abs_tol)
        with self._write_tx():
            accepted_row = self._conn.execute(
                "SELECT * FROM spec_claims WHERE claim_id = ?",
                (accepted_claim_id,),
            ).fetchone()
            if accepted_row is None:
                raise ValueError(f"Claim not found: {accepted_claim_id!r}")
            if accepted_row["superseded_by"] is not None:
                raise ValueError(f"Cannot accept already superseded claim: {accepted_claim_id!r}")

            accepted = self._row_to_claim(accepted_row)
            default_rel, default_abs = get_attr_tolerances(accepted.attr_key)
            eff_rel = default_rel if rel_tol is None else rel_tol
            eff_abs = default_abs if abs_tol is None else abs_tol
            _validate_tolerances(eff_rel, eff_abs)
            cond_str = str(accepted_row["conditions_json"])
            pkg_key = accepted.package_code or ""
            group_key = (
                accepted.scope.value,
                accepted.subject_key,
                pkg_key,
                accepted.attr_key,
                cond_str,
            )

            if reject_ids is None:
                siblings = self._conn.execute(
                    """
                    SELECT claim_id FROM spec_claims
                    WHERE scope = ?
                      AND subject_key = ?
                      AND COALESCE(package_code, '') = ?
                      AND attr_key = ?
                      AND conditions_json = ?
                      AND superseded_by IS NULL
                      AND claim_id != ?
                    """,
                    (*group_key, accepted_claim_id),
                ).fetchall()
                to_reject = [str(r["claim_id"]) for r in siblings]
            else:
                to_reject = []
                seen: set[str] = set()
                for cid in reject_ids:
                    if cid == accepted_claim_id:
                        raise ValueError(f"Cannot reject accepted claim: {cid!r}")
                    if cid in seen:
                        continue
                    seen.add(cid)
                    rej_row = self._conn.execute(
                        "SELECT * FROM spec_claims WHERE claim_id = ?",
                        (cid,),
                    ).fetchone()
                    if rej_row is None:
                        raise ValueError(f"Rejected claim not found: {cid!r}")
                    if rej_row["superseded_by"] is not None:
                        raise ValueError(f"Rejected claim is already superseded: {cid!r}")
                    rej_key = (
                        str(rej_row["scope"]),
                        str(rej_row["subject_key"]),
                        str(rej_row["package_code"] or ""),
                        str(rej_row["attr_key"]),
                        str(rej_row["conditions_json"]),
                    )
                    if rej_key != group_key:
                        raise ValueError(
                            f"Rejected claim {cid!r} does not belong to the same claim group "
                            f"as {accepted_claim_id!r}"
                        )
                    to_reject.append(cid)

            self._conn.execute(
                """
                UPDATE spec_claims
                SET verification_status = ?, resolution_note = ?
                WHERE claim_id = ?
                """,
                (VerificationStatus.HUMAN_VERIFIED.value, note, accepted_claim_id),
            )
            if to_reject:
                placeholders = ",".join("?" for _ in to_reject)
                self._conn.execute(
                    f"""
                    UPDATE spec_claims
                    SET superseded_by = ?, has_conflict = 0, resolution_note = ?
                    WHERE claim_id IN ({placeholders})
                    """,
                    [accepted_claim_id, note, *to_reject],
                )

            # Recompute has_conflict across all remaining active claims in the group.
            active_rows = self._conn.execute(
                """
                SELECT * FROM spec_claims
                WHERE scope = ?
                  AND subject_key = ?
                  AND COALESCE(package_code, '') = ?
                  AND attr_key = ?
                  AND conditions_json = ?
                  AND superseded_by IS NULL
                """,
                group_key,
            ).fetchall()
            active_claims = [self._row_to_claim(r) for r in active_rows]
            group_has_conflict = any_pair_disagrees(active_claims, eff_rel, eff_abs)

            if active_claims:
                active_ids = [c.claim_id for c in active_claims]
                placeholders = ",".join("?" for _ in active_ids)
                self._conn.execute(
                    f"UPDATE spec_claims SET has_conflict = ? WHERE claim_id IN ({placeholders})",
                    [int(group_has_conflict), *active_ids],
                )

        return self.get_claim_group(
            accepted.subject_key,
            accepted.attr_key,
            scope=accepted.scope,
            conditions_json=accepted.conditions_json,
            package_code=accepted.package_code,
            rel_tol=eff_rel,
            abs_tol=eff_abs,
        )

    def register_blob(
        self,
        *,
        sha256: str,
        size_bytes: int,
        rel_path: str,
        media_type: str | None = None,
        source_url: str | None = None,
        scope: Scope = Scope.GLOBAL,
    ) -> None:
        with self._write_tx():
            self._conn.execute(
                """
                INSERT INTO blobs(
                    sha256, size_bytes, media_type, source_url, scope, rel_path, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sha256) DO NOTHING
                """,
                (
                    sha256,
                    size_bytes,
                    media_type,
                    source_url,
                    scope.value,
                    rel_path,
                    utc_now().isoformat(),
                ),
            )
