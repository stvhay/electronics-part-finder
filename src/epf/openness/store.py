"""Dedicated SQLite WAL + FTS5 store for upstream openness indexes (M4)."""

from __future__ import annotations

import re
import sqlite3
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import orjson

from epf.core.config import resolve_effective_epf_home
from epf.core.db import open_readonly_sqlite_connection
from epf.core.models import OpennessClass, utc_now
from epf.openness.models import (
    BusOrMatchType,
    OpennessOverride,
    SyncMetadata,
    UpstreamDriverEntry,
    UpstreamRepoName,
    WhenceEntry,
    WhenceRedistributableClass,
    validate_commit_sha40,
)

# Token splitter mirroring FTS5 unicode61 separators for safe query construction.
_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")

# Weighted BM25 column order for driver_entries_fts:
# (compatible_string, driver_symbol, kconfig_symbol, subsystem, file_path)
_DRIVER_BM25_WEIGHTS = (10.0, 4.0, 2.0, 1.0, 0.5)

# Weighted BM25 column order for whence_firmware_fts:
# (driver_name, soc_scopes_text, firmware_files_text, license_summary)
_WHENCE_BM25_WEIGHTS = (6.0, 5.0, 4.0, 0.5)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sync_metadata (
    repo TEXT PRIMARY KEY,
    commit_sha TEXT NOT NULL CHECK (
        length(commit_sha) = 40 AND lower(commit_sha) NOT GLOB '*[^0-9a-f]*'
    ),
    synced_at TEXT NOT NULL,
    entry_count INTEGER NOT NULL CHECK (entry_count >= 0)
);

CREATE TABLE IF NOT EXISTS driver_entries (
    id INTEGER PRIMARY KEY,
    repo TEXT NOT NULL,
    commit_sha TEXT NOT NULL CHECK (
        length(commit_sha) = 40 AND lower(commit_sha) NOT GLOB '*[^0-9a-f]*'
    ),
    file_path TEXT NOT NULL,
    line_start INTEGER NOT NULL CHECK (line_start >= 1),
    line_end INTEGER NOT NULL CHECK (line_end >= line_start),
    compatible_string TEXT NOT NULL,
    subsystem TEXT NOT NULL,
    driver_symbol TEXT,
    bus_or_match_type TEXT NOT NULL,
    kconfig_symbol TEXT
);

CREATE INDEX IF NOT EXISTS idx_driver_repo ON driver_entries(repo);
CREATE INDEX IF NOT EXISTS idx_driver_compat ON driver_entries(compatible_string);
CREATE INDEX IF NOT EXISTS idx_driver_repo_type ON driver_entries(repo, bus_or_match_type);

CREATE VIRTUAL TABLE IF NOT EXISTS driver_entries_fts USING fts5(
    compatible_string,
    driver_symbol,
    kconfig_symbol,
    subsystem,
    file_path,
    content='driver_entries',
    content_rowid='id',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS driver_entries_ai AFTER INSERT ON driver_entries BEGIN
    INSERT INTO driver_entries_fts(
        rowid, compatible_string, driver_symbol, kconfig_symbol, subsystem, file_path
    ) VALUES (
        new.id, new.compatible_string, new.driver_symbol,
        new.kconfig_symbol, new.subsystem, new.file_path
    );
END;

CREATE TRIGGER IF NOT EXISTS driver_entries_ad AFTER DELETE ON driver_entries BEGIN
    INSERT INTO driver_entries_fts(
        driver_entries_fts, rowid, compatible_string, driver_symbol,
        kconfig_symbol, subsystem, file_path
    ) VALUES (
        'delete', old.id, old.compatible_string, old.driver_symbol,
        old.kconfig_symbol, old.subsystem, old.file_path
    );
END;

CREATE TRIGGER IF NOT EXISTS driver_entries_au AFTER UPDATE ON driver_entries BEGIN
    INSERT INTO driver_entries_fts(
        driver_entries_fts, rowid, compatible_string, driver_symbol,
        kconfig_symbol, subsystem, file_path
    ) VALUES (
        'delete', old.id, old.compatible_string, old.driver_symbol,
        old.kconfig_symbol, old.subsystem, old.file_path
    );
    INSERT INTO driver_entries_fts(
        rowid, compatible_string, driver_symbol, kconfig_symbol, subsystem, file_path
    ) VALUES (
        new.id, new.compatible_string, new.driver_symbol,
        new.kconfig_symbol, new.subsystem, new.file_path
    );
END;

CREATE TABLE IF NOT EXISTS whence_firmware (
    id INTEGER PRIMARY KEY,
    driver_name TEXT NOT NULL,
    firmware_files_json TEXT NOT NULL DEFAULT '[]',
    license_summary TEXT,
    redistributable_class TEXT NOT NULL,
    soc_scopes_json TEXT NOT NULL DEFAULT '[]',
    file_soc_scopes_json TEXT NOT NULL DEFAULT '{}',
    no_source_visible INTEGER NOT NULL DEFAULT 0,
    spdx_ids_json TEXT NOT NULL DEFAULT '[]',
    commit_sha TEXT NOT NULL CHECK (
        length(commit_sha) = 40 AND lower(commit_sha) NOT GLOB '*[^0-9a-f]*'
    ),
    line_start INTEGER NOT NULL CHECK (line_start >= 1),
    line_end INTEGER NOT NULL CHECK (line_end >= line_start)
);

CREATE INDEX IF NOT EXISTS idx_whence_driver ON whence_firmware(driver_name);
CREATE INDEX IF NOT EXISTS idx_whence_class ON whence_firmware(redistributable_class);

CREATE VIRTUAL TABLE IF NOT EXISTS whence_firmware_fts USING fts5(
    driver_name,
    soc_scopes_json,
    firmware_files_json,
    license_summary,
    content='whence_firmware',
    content_rowid='id',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS whence_firmware_ai AFTER INSERT ON whence_firmware BEGIN
    INSERT INTO whence_firmware_fts(
        rowid, driver_name, soc_scopes_json, firmware_files_json, license_summary
    ) VALUES (
        new.id, new.driver_name, new.soc_scopes_json,
        new.firmware_files_json, new.license_summary
    );
END;

CREATE TRIGGER IF NOT EXISTS whence_firmware_ad AFTER DELETE ON whence_firmware BEGIN
    INSERT INTO whence_firmware_fts(
        whence_firmware_fts, rowid, driver_name, soc_scopes_json,
        firmware_files_json, license_summary
    ) VALUES (
        'delete', old.id, old.driver_name, old.soc_scopes_json,
        old.firmware_files_json, old.license_summary
    );
END;

CREATE TRIGGER IF NOT EXISTS whence_firmware_au AFTER UPDATE ON whence_firmware BEGIN
    INSERT INTO whence_firmware_fts(
        whence_firmware_fts, rowid, driver_name, soc_scopes_json,
        firmware_files_json, license_summary
    ) VALUES (
        'delete', old.id, old.driver_name, old.soc_scopes_json,
        old.firmware_files_json, old.license_summary
    );
    INSERT INTO whence_firmware_fts(
        rowid, driver_name, soc_scopes_json, firmware_files_json, license_summary
    ) VALUES (
        new.id, new.driver_name, new.soc_scopes_json,
        new.firmware_files_json, new.license_summary
    );
END;

CREATE TABLE IF NOT EXISTS openness_overrides (
    identifier TEXT PRIMARY KEY,
    identifier_raw TEXT NOT NULL,
    openness_class TEXT NOT NULL,
    evidence_url_or_ref TEXT NOT NULL,
    commit_sha TEXT CHECK (
        commit_sha IS NULL
        OR (length(commit_sha) = 40 AND lower(commit_sha) NOT GLOB '*[^0-9a-f]*')
    ),
    file_path TEXT,
    line_range TEXT,
    compatible_string TEXT,
    note TEXT,
    created_at TEXT NOT NULL
);
"""


def resolve_openness_db_path(environ: Mapping[str, str] | None = None) -> Path:
    """Return default path to ``openness/upstream.sqlite`` under effective ``epf_home``."""
    return resolve_effective_epf_home(environ) / "openness" / "upstream.sqlite"


def normalize_identifier(identifier: str) -> str:
    """Normalize an identifier key for case-insensitive override lookups."""
    return identifier.strip().lower()


def _build_fts_query(query: str) -> str | None:
    """Build a safe unicode61-compatible exact-token FTS5 MATCH expression."""
    tokens = _FTS_TOKEN_RE.findall(query)
    if not tokens:
        return None
    parts = [f'"{tok}"' for tok in tokens]
    return " ".join(parts)


def _dumps(obj: Any) -> str:
    return orjson.dumps(obj).decode("utf-8")


class OpennessStore:
    """SQLite WAL + FTS5 metadata store for upstream openness & WHENCE records."""

    def __init__(self, path: Path | None = None, *, read_only: bool = False) -> None:
        self.path = resolve_openness_db_path() if path is None else path
        self._read_only = read_only
        self._ro_tmpdir: tempfile.TemporaryDirectory[str] | None = None
        if read_only:
            self._conn, self._ro_tmpdir = open_readonly_sqlite_connection(self.path)
        else:
            if str(self.path) != ":memory:":
                self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.path), isolation_level=None)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode = WAL;")
            self._conn.execute("PRAGMA foreign_keys = ON;")
            self._conn.execute("PRAGMA busy_timeout = 5000;")
            self.init_schema()

    def __enter__(self) -> OpennessStore:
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

    @contextmanager
    def _write_tx(self) -> Iterator[None]:
        if self._read_only:
            raise sqlite3.OperationalError("OpennessStore is opened in read-only mode")
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    def init_schema(self) -> None:
        """Create openness tables, indexes, FTS5 virtual tables, and sync triggers."""
        if self._read_only:
            raise sqlite3.OperationalError("OpennessStore is opened in read-only mode")
        self._conn.executescript(_SCHEMA_SQL)
        cols = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(whence_firmware)").fetchall()
        }
        if "file_soc_scopes_json" not in cols:
            self._conn.execute(
                "ALTER TABLE whence_firmware "
                "ADD COLUMN file_soc_scopes_json TEXT NOT NULL DEFAULT '{}'"
            )

    def replace_repo_drivers(
        self,
        repo: UpstreamRepoName,
        commit_sha: str,
        entries: Sequence[UpstreamDriverEntry],
    ) -> int:
        """Atomically replace all driver entries for ``repo`` and record ``sync_metadata``."""
        sha = validate_commit_sha40(commit_sha)
        now_iso = utc_now().isoformat()
        payload = [
            (
                entry.repo.value,
                entry.commit_sha,
                entry.file_path,
                entry.line_start,
                entry.line_end,
                entry.compatible_string,
                entry.subsystem,
                entry.driver_symbol,
                entry.bus_or_match_type.value,
                entry.kconfig_symbol,
            )
            for entry in entries
        ]
        with self._write_tx():
            self._conn.execute("DELETE FROM driver_entries WHERE repo = ?", (repo.value,))
            if payload:
                self._conn.executemany(
                    """
                    INSERT INTO driver_entries (
                        repo, commit_sha, file_path, line_start, line_end,
                        compatible_string, subsystem, driver_symbol,
                        bus_or_match_type, kconfig_symbol
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    payload,
                )
            self._conn.execute(
                """
                INSERT INTO sync_metadata (repo, commit_sha, synced_at, entry_count)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(repo) DO UPDATE SET
                    commit_sha = excluded.commit_sha,
                    synced_at = excluded.synced_at,
                    entry_count = excluded.entry_count
                """,
                (repo.value, sha, now_iso, len(payload)),
            )
        return len(payload)

    def replace_whence_entries(
        self,
        commit_sha: str,
        entries: Sequence[WhenceEntry],
    ) -> int:
        """Atomically replace all ``whence_firmware`` rows and record ``sync_metadata``."""
        sha = validate_commit_sha40(commit_sha)
        now_iso = utc_now().isoformat()
        payload = [
            (
                entry.driver_name,
                _dumps(entry.firmware_files),
                entry.license_summary,
                entry.redistributable_class.value,
                _dumps(entry.soc_scopes),
                _dumps(entry.file_soc_scopes),
                int(entry.no_source_visible),
                _dumps(entry.spdx_ids),
                entry.commit_sha,
                entry.line_start,
                entry.line_end,
            )
            for entry in entries
        ]
        with self._write_tx():
            self._conn.execute("DELETE FROM whence_firmware")
            if payload:
                self._conn.executemany(
                    """
                    INSERT INTO whence_firmware (
                        driver_name, firmware_files_json, license_summary,
                        redistributable_class, soc_scopes_json, file_soc_scopes_json,
                        no_source_visible, spdx_ids_json, commit_sha, line_start, line_end
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    payload,
                )
            self._conn.execute(
                """
                INSERT INTO sync_metadata (repo, commit_sha, synced_at, entry_count)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(repo) DO UPDATE SET
                    commit_sha = excluded.commit_sha,
                    synced_at = excluded.synced_at,
                    entry_count = excluded.entry_count
                """,
                (UpstreamRepoName.LINUX_FIRMWARE.value, sha, now_iso, len(payload)),
            )
        return len(payload)

    @staticmethod
    def _row_to_driver(row: sqlite3.Row) -> UpstreamDriverEntry:
        return UpstreamDriverEntry(
            repo=UpstreamRepoName(row["repo"]),
            commit_sha=str(row["commit_sha"]),
            file_path=str(row["file_path"]),
            line_start=int(row["line_start"]),
            line_end=int(row["line_end"]),
            compatible_string=str(row["compatible_string"]),
            subsystem=str(row["subsystem"]),
            driver_symbol=row["driver_symbol"],
            bus_or_match_type=BusOrMatchType(row["bus_or_match_type"]),
            kconfig_symbol=row["kconfig_symbol"],
        )

    @staticmethod
    def _row_to_whence(row: sqlite3.Row) -> WhenceEntry:
        row_keys = set(row.keys())
        file_soc_scopes: dict[str, list[str]] = {}
        if "file_soc_scopes_json" in row_keys and row["file_soc_scopes_json"]:
            raw_map = orjson.loads(row["file_soc_scopes_json"])
            if isinstance(raw_map, dict):
                file_soc_scopes = {
                    str(k): [str(s) for s in v] for k, v in raw_map.items() if isinstance(v, list)
                }
        return WhenceEntry(
            driver_name=str(row["driver_name"]),
            firmware_files=[str(x) for x in orjson.loads(row["firmware_files_json"])],
            license_summary=row["license_summary"],
            redistributable_class=WhenceRedistributableClass(row["redistributable_class"]),
            soc_scopes=[str(x) for x in orjson.loads(row["soc_scopes_json"])],
            file_soc_scopes=file_soc_scopes,
            no_source_visible=bool(row["no_source_visible"]),
            spdx_ids=[str(x) for x in orjson.loads(row["spdx_ids_json"])],
            commit_sha=str(row["commit_sha"]),
            line_start=int(row["line_start"]),
            line_end=int(row["line_end"]),
        )

    @staticmethod
    def _row_to_override(row: sqlite3.Row) -> OpennessOverride:
        return OpennessOverride(
            identifier=str(row["identifier_raw"]),
            openness_class=OpennessClass(row["openness_class"]),
            evidence_url_or_ref=str(row["evidence_url_or_ref"]),
            commit_sha=row["commit_sha"],
            file_path=row["file_path"],
            line_range=row["line_range"],
            compatible_string=row["compatible_string"],
            note=row["note"],
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    def search_drivers(
        self,
        query: str,
        *,
        repo: UpstreamRepoName | None = None,
        bus_types: Sequence[BusOrMatchType] | None = None,
        limit: int = 50,
    ) -> list[UpstreamDriverEntry]:
        """Search driver entries via FTS5 with weighted ``bm25()`` ranking (FU-006)."""
        fts_query = _build_fts_query(query)
        if fts_query is None or limit <= 0:
            return []

        w_compat, w_sym, w_kcfg, w_sub, w_path = _DRIVER_BM25_WEIGHTS
        where_clauses = ["driver_entries_fts MATCH ?"]
        params: list[Any] = [fts_query]

        if repo is not None:
            where_clauses.append("d.repo = ?")
            params.append(repo.value)
        if bus_types:
            placeholders = ", ".join("?" for _ in bus_types)
            where_clauses.append(f"d.bus_or_match_type IN ({placeholders})")
            params.extend(bt.value for bt in bus_types)

        params.append(limit)
        sql = f"""
            SELECT d.*,
                   bm25(
                       driver_entries_fts,
                       {w_compat}, {w_sym}, {w_kcfg}, {w_sub}, {w_path}
                   ) AS score
            FROM driver_entries_fts
            JOIN driver_entries d ON d.id = driver_entries_fts.rowid
            WHERE {" AND ".join(where_clauses)}
            ORDER BY score ASC, d.id ASC
            LIMIT ?
        """
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_driver(row) for row in rows]

    def search_whence(self, query: str, *, limit: int = 20) -> list[WhenceEntry]:
        """Search ``whence_firmware`` entries via FTS5 with weighted ``bm25()`` ranking."""
        fts_query = _build_fts_query(query)
        if fts_query is None or limit <= 0:
            return []

        w_drv, w_soc, w_fw, w_lic = _WHENCE_BM25_WEIGHTS
        sql = f"""
            SELECT w.*,
                   bm25(whence_firmware_fts, {w_drv}, {w_soc}, {w_fw}, {w_lic}) AS score
            FROM whence_firmware_fts
            JOIN whence_firmware w ON w.id = whence_firmware_fts.rowid
            WHERE whence_firmware_fts MATCH ?
            ORDER BY score ASC, w.id ASC
            LIMIT ?
        """
        rows = self._conn.execute(sql, (fts_query, limit)).fetchall()
        return [self._row_to_whence(row) for row in rows]

    def put_override(self, override: OpennessOverride) -> OpennessOverride:
        """Insert or update a curated openness override."""
        key = normalize_identifier(override.identifier)
        with self._write_tx():
            self._conn.execute(
                """
                INSERT INTO openness_overrides (
                    identifier, identifier_raw, openness_class, evidence_url_or_ref,
                    commit_sha, file_path, line_range, compatible_string, note, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(identifier) DO UPDATE SET
                    identifier_raw = excluded.identifier_raw,
                    openness_class = excluded.openness_class,
                    evidence_url_or_ref = excluded.evidence_url_or_ref,
                    commit_sha = excluded.commit_sha,
                    file_path = excluded.file_path,
                    line_range = excluded.line_range,
                    compatible_string = excluded.compatible_string,
                    note = excluded.note,
                    created_at = excluded.created_at
                """,
                (
                    key,
                    override.identifier,
                    override.openness_class.value,
                    override.evidence_url_or_ref,
                    override.commit_sha,
                    override.file_path,
                    override.line_range,
                    override.compatible_string,
                    override.note,
                    override.created_at.isoformat(),
                ),
            )
        return override

    def get_override(self, identifier: str) -> OpennessOverride | None:
        """Return the openness override for ``identifier``, or None if absent."""
        row = self._conn.execute(
            "SELECT * FROM openness_overrides WHERE identifier = ?",
            (normalize_identifier(identifier),),
        ).fetchone()
        return self._row_to_override(row) if row is not None else None

    def delete_override(self, identifier: str) -> bool:
        """Delete an openness override; return True if a row was removed."""
        with self._write_tx():
            cur = self._conn.execute(
                "DELETE FROM openness_overrides WHERE identifier = ?",
                (normalize_identifier(identifier),),
            )
        return cur.rowcount > 0

    def list_overrides(self) -> list[OpennessOverride]:
        """Return all stored openness overrides sorted by normalized identifier."""
        rows = self._conn.execute(
            "SELECT * FROM openness_overrides ORDER BY identifier ASC"
        ).fetchall()
        return [self._row_to_override(row) for row in rows]

    def get_sync_metadata(self) -> list[SyncMetadata]:
        """Return sync metadata rows for all indexed upstream repositories."""
        rows = self._conn.execute("SELECT * FROM sync_metadata ORDER BY repo ASC").fetchall()
        return [
            SyncMetadata(
                repo=UpstreamRepoName(row["repo"]),
                commit_sha=str(row["commit_sha"]),
                synced_at=datetime.fromisoformat(row["synced_at"]),
                entry_count=int(row["entry_count"]),
            )
            for row in rows
        ]

    def status(self) -> dict[str, Any]:
        """Return summary statistics and per-repo sync metadata for ``upstream.sqlite``."""
        driver_count = int(self._conn.execute("SELECT COUNT(*) FROM driver_entries").fetchone()[0])
        whence_count = int(self._conn.execute("SELECT COUNT(*) FROM whence_firmware").fetchone()[0])
        override_count = int(
            self._conn.execute("SELECT COUNT(*) FROM openness_overrides").fetchone()[0]
        )
        is_file = str(self.path) != ":memory:" and self.path.is_file()
        size_bytes = self.path.stat().st_size if is_file else 0
        repos = [m.model_dump(mode="json") for m in self.get_sync_metadata()]
        return {
            "db_path": str(self.path),
            "db_exists": is_file,
            "db_size_bytes": size_bytes,
            "total_driver_entries": driver_count,
            "total_whence_entries": whence_count,
            "total_overrides": override_count,
            "repos": repos,
        }
